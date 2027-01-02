from __future__ import annotations

import contextlib
import logging
import os
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from monkeybot.core.config.settings import auto_schema_enabled_from_config, get_provider_config
from monkeybot.core.config.snapshot import context_window_tokens, current_env, get_config_store
from monkeybot.core.context import build_context
from monkeybot.core.hooks import HookManager
from monkeybot.core.llm.provider import Provider
from monkeybot.core.llm.usage import usage_from_totals
from monkeybot.core.mcp.mcp_client import MCPClient, run_cleanup
from monkeybot.core.memory.subsystem import MemoryConfigurationError, MemorySubsystem
from monkeybot.core.persistence.backends import StorageBackend, create_storage_backend
from monkeybot.core.runtime.events import AssistantDelta, Error, TurnComplete
from monkeybot.core.runtime.loop import run as run_loop
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.inspector import load_command_tier_policy

logger = logging.getLogger(__name__)


class PatternBcTurnError(RuntimeError):
    def __init__(self, message: str, *, request_id: str = "") -> None:
        super().__init__(message)
        self.request_id = request_id


@dataclass
class HarnessDeps:
    storage: StorageBackend
    memory: MemorySubsystem | None
    mcp: MCPClient
    provider: Provider
    model: str

    async def close(self) -> None:
        if self.memory is not None:
            await self.memory.close()
        await self.storage.close()
        await self.mcp.disconnect_all()


def _resolve_run_command_allowlists() -> tuple[list[str] | None, list[str] | None]:
    path_str = current_env("COMMAND_ALLOWLIST_CONFIG", "").strip()
    if not path_str:
        return None, None
    path = Path(path_str)
    if not path.is_file():
        logger.info("command allowlist missing (%s); using CoreToolExecutor defaults", path)
        return None, None
    try:
        policy = load_command_tier_policy(path)
        return list(policy.allowed_commands), list(policy.allowed_path_prefixes)
    except Exception as exc:
        logger.warning("command allowlist load failed (%s): %s", path, exc)
        return None, None


def _resolve_grants_path() -> Path | None:
    path_str = current_env("MONKEYBOT_GRANTS_CONFIG", "").strip()
    return Path(path_str) if path_str else None


async def _run_unwind(fn: Callable[[], Awaitable[None]]) -> None:
    await run_cleanup(fn())


async def create_harness_deps(
    db_url: str,
    memory_storage_uri: str | None = None,
    *,
    mcp_config_path: Path | None = None,
    provider: str | None = None,
    model: str | None = None,
    open_mcp: bool = True,
    provider_override: Provider | None = None,
    _provider_override: Provider | None = None,
    workspace_root: Path | None = None,
    agent_scope: str | None = None,
) -> HarnessDeps:
    if workspace_root is not None:
        warnings.warn(
            "create_harness_deps(workspace_root=...) is deprecated and ignored",
            DeprecationWarning,
            stacklevel=2,
        )
    override = provider_override if provider_override is not None else _provider_override
    resolved_agent_scope = (
        current_env("MONKEYBOT_AGENT_ID", "").strip() if agent_scope is None else agent_scope
    )
    async with contextlib.AsyncExitStack() as stack:
        backend = create_storage_backend(db_url, agent_scope=resolved_agent_scope)
        await backend.open(run_schema=auto_schema_enabled_from_config())
        stack.push_async_callback(_run_unwind, backend.close)

        if override is not None:
            prov = override
            model_str = str(model or "test-model")
        else:
            cfg = get_config_store().current_or_none()
            pc = get_provider_config(provider=provider, model_name=model, config=cfg)
            prov = pc.provider
            model_str = pc.model

        memory: MemorySubsystem | None = None
        uri = (memory_storage_uri or "").strip()
        if uri:
            from monkeybot.core.layout import AgentLayout
            from monkeybot.core.memory.config import memory_enabled_from_config

            if not memory_enabled_from_config():
                logger.info("memory disabled (memory.enabled=false)")
            else:
                candidate: MemorySubsystem | None = None
                try:
                    layout = AgentLayout.from_environment()
                    candidate = MemorySubsystem(
                        memory_uri=uri,
                        db_url=db_url,
                        agent_id=layout.agent_root.name,
                        agent_name=layout.agent_root.name,
                        storage=backend,
                    )
                    await candidate.ensure_ready()
                except MemoryConfigurationError:
                    if candidate is not None:
                        await _run_unwind(candidate.close)
                    raise
                except Exception as exc:
                    if candidate is not None:
                        with contextlib.suppress(Exception):
                            await _run_unwind(candidate.close)
                    logger.warning("memory setup failed; continuing without: %r", exc)
                    memory = None
                else:
                    memory = candidate
                    stack.push_async_callback(_run_unwind, memory.close)

        mcp = MCPClient()
        stack.push_async_callback(_run_unwind, mcp.disconnect_all)
        if open_mcp and mcp_config_path is not None:
            strict = os.environ.get("MCP_STRICT_LOAD", "").strip().lower() in ("1", "true", "yes")
            await mcp.load_from_config(mcp_config_path, raise_on_error=strict, wait=strict)

        from monkeybot.providers._openai_compat import warm_provider_connection  # noqa: PLC0415

        await warm_provider_connection(prov)

        deps = HarnessDeps(
            storage=backend,
            memory=memory,
            mcp=mcp,
            provider=prov,
            model=model_str,
        )
        stack.pop_all()
        return deps


async def run_pattern_bc_turn(
    deps: HarnessDeps,
    message: str,
    *,
    session_id: str,
    request_id: str,
    agent_md_path: Path,
    skills_path: Path,
    workspace_root: Path,
    artifacts_path: Path | None = None,
    hook_manager: HookManager | None = None,
) -> str:
    cfg = get_config_store().current_or_none()
    ctx = await build_context(
        session_id,
        request_id,
        agent_md_path=agent_md_path,
        memory=deps.memory,
        skills_path=skills_path,
        mcp_client=deps.mcp,
        model=deps.model,
        include_task_tool=False,
        sse_bus=None,
        workspace_root=workspace_root,
        context_window_tokens=context_window_tokens(cfg),
        config=cfg,
    )

    run_cmds, run_paths = _resolve_run_command_allowlists()
    executor = CoreToolExecutor(
        workspace_root=workspace_root,
        memory=deps.memory,
        skills_path=skills_path,
        artifacts_path=artifacts_path,
        mcp=deps.mcp,
        run_command_allowed_commands=run_cmds,
        run_command_allowed_path_prefixes=run_paths,
        config=cfg,
        grants_path=_resolve_grants_path(),
    )

    parts: list[str] = []
    try:
        async for evt in run_loop(
            message,
            ctx,
            provider=deps.provider,
            history=deps.storage.history(),
            inspectors=[],
            tool_executor=executor,
            hook_manager=hook_manager,
        ):
            if isinstance(evt, Error):
                logger.error(
                    "run_pattern_bc_turn failed request_id=%s: %s",
                    evt.request_id or request_id,
                    evt.error,
                )
                raise PatternBcTurnError(evt.error, request_id=evt.request_id or request_id)
            if isinstance(evt, AssistantDelta) and evt.delta:
                parts.append(evt.delta)
            if isinstance(evt, TurnComplete):
                await deps.storage.usage().record(
                    session_id,
                    deps.model,
                    usage_from_totals(evt.usage),
                    run_id=request_id,
                )
    finally:
        await executor.aclose()
        if deps.memory is not None:
            await deps.memory.drain_writer()

    return "".join(parts)


__all__ = [
    "HarnessDeps",
    "PatternBcTurnError",
    "create_harness_deps",
    "run_pattern_bc_turn",
]
