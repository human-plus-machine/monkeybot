from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from monkeybot.core.config.settings import (
    auto_schema_enabled_from_config,
    get_provider_config,
    get_subagent_settings,
    normalize_model_provider,
    subagent_vertex_google_search_from_config,
    transcript_enabled_from_config,
)
from monkeybot.core.config.snapshot import (
    context_window_tokens,
    current_env,
    current_env_or_none,
    env_value,
    get_config_store,
    resolve_fake_provider_events,
    resolve_fake_provider_script,
    resolve_tool_denied_patterns,
)
from monkeybot.core.context import TurnContext, build_context
from monkeybot.core.layout import AgentLayout, bootstrap_agent_layout
from monkeybot.core.llm.provider import (
    Done,
    Provider,
    ProviderEvent,
    TextDelta,
    ToolCall,
    UsageEvent,
)
from monkeybot.core.mcp.mcp_client import MCPClient, run_cleanup
from monkeybot.core.mcp.session_visibility import MCPSessionVisibility
from monkeybot.core.persistence.backends import HistoryStore, create_storage_backend
from monkeybot.core.persistence.transcript import TranscriptWriter, start_child_transcript
from monkeybot.core.runtime.events import (
    AgentEvent,
    Error,
    SystemPromptSnapshot,
    event_to_json,
)
from monkeybot.core.runtime.loop import run as run_loop
from monkeybot.core.subagents.subagent_proto import (
    SubagentEnvelope,
    config_path_for_agent_root,
    resolve_agent_project_root,
    resolve_default_agent_md_path,
    resolve_project_path,
)
from monkeybot.core.testing.mocks_provider import ScriptedFakeProvider, load_scripted_provider
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.inspector import CommandTierInspector, RulesInspector, ToolInspector
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.permission import try_load_permission_inspector
from monkeybot.core.tools.python_screen import PythonScreenInspector
from monkeybot.core.tools.read_ledger import FileReadLedger
from monkeybot.core.types.thread_ids import SUBAGENT_THREAD_ID_PREFIX

if TYPE_CHECKING:
    from monkeybot.core.memory.subsystem import MemorySubsystem

_BUILTIN_RUN_LOOP = run_loop

logger = logging.getLogger(__name__)


def _attached_sandbox_session(
    envelope: SubagentEnvelope,
    cfg: Any,
    *,
    workspace: Path,
    skills: Path,
    artifacts: Path | None,
) -> Any | None:
    if not envelope.sandbox_id:
        return None
    from monkeybot.core.tools.sandbox_executor import SandboxConfig
    from monkeybot.core.tools.sandbox_session import SandboxSession

    config = SandboxConfig.from_env(cfg)
    if not config.enabled:
        return None
    return SandboxSession(
        config,
        workspace,
        skills_path=skills,
        artifacts_path=artifacts,
        attach_id=envelope.sandbox_id,
    )


def _subagent_memory_uri(envelope: SubagentEnvelope) -> str:
    return envelope.memory_storage_uri.strip()


def init_observability() -> bool:
    from monkeybot.observability import init_observability as _init

    return _init()


def shutdown_observability() -> None:
    from monkeybot.observability import shutdown_observability as _shutdown

    _shutdown()


def _attach_trace_from_envelope(envelope: SubagentEnvelope) -> object | None:
    if not envelope.traceparent:
        return None
    try:
        from opentelemetry import context as otel_context

        from monkeybot.observability.propagation import extract_traceparent
    except ImportError:
        return None
    ctx = extract_traceparent({"traceparent": envelope.traceparent})
    if ctx is None:
        return None
    return otel_context.attach(ctx)


def _detach_trace(token: object | None) -> None:
    if token is None:
        return
    try:
        from opentelemetry import context as otel_context

        otel_context.detach(cast(Any, token))
    except Exception:
        logger.debug("trace detach failed", exc_info=True)
        return


def _reset_trace_context_if_unattached(attach_token: object | None) -> object | None:
    if attach_token is not None:
        return None
    try:
        from opentelemetry import context as otel_context

        return otel_context.attach(otel_context.Context())
    except ImportError:
        return None


def _clear_span_exporter_buffer() -> None:
    try:
        from opentelemetry import trace

        provider = trace.get_tracer_provider()
        multi = getattr(provider, "_active_span_processor", None)
        processors = getattr(multi, "_span_processors", ()) if multi is not None else ()
        for proc in processors:
            exporter = getattr(proc, "span_exporter", None)
            if exporter is not None and hasattr(exporter, "clear"):
                exporter.clear()
    except Exception:
        logger.debug("span exporter buffer clear failed", exc_info=True)
        return


async def _open_child_transcript(
    envelope: SubagentEnvelope,
    *,
    workspace: Path,
    thread_id: str,
    request_id: str,
    user_text: str,
    config_path: str | None,
    agent_md: Path,
    provider_name: str,
    memory_on: bool,
) -> TranscriptWriter | None:
    parent_session_id = (envelope.parent_session_id or "").strip()
    if not parent_session_id or not transcript_enabled_from_config(config_path):
        return None
    return await start_child_transcript(
        workspace_root=workspace,
        parent_session_id=parent_session_id,
        child_thread_id=thread_id,
        request_id=request_id,
        task=user_text,
        model=envelope.model,
        provider=provider_name,
        agent_md=str(agent_md),
        subagent_type=envelope.subagent_type,
        parent_run_id=envelope.parent_run_id,
        memory_on=memory_on,
    )


async def _stream_run_loop_events(
    body: str,
    ctx: TurnContext,
    *,
    provider: Provider,
    history: HistoryStore,
    inspectors: list[ToolInspector],
    tool_executor: CoreToolExecutor,
    run_id: str,
    max_turns: int,
    vertex_google_search: bool = False,
    transcript_writer: TranscriptWriter | None = None,
) -> AsyncIterator[AgentEvent]:
    if run_loop is _BUILTIN_RUN_LOOP:
        async for evt in run_loop(
            body,
            ctx,
            provider=provider,
            history=history,
            inspectors=inspectors,
            tool_executor=tool_executor,
            cancelled=None,
            max_turns=max_turns,
            vertex_google_search=vertex_google_search,
            transcript_writer=transcript_writer,
        ):
            yield evt
        return

    from monkeybot.observability.spans import span_run

    async with span_run(ctx, user_message=body):
        async for evt in run_loop(
            body,
            ctx,
            provider=provider,
            history=history,
            inspectors=inspectors,
            tool_executor=tool_executor,
            cancelled=None,
            max_turns=max_turns,
            vertex_google_search=vertex_google_search,
            transcript_writer=transcript_writer,
        ):
            yield evt


def _event_for_ndjson_pipe(evt: AgentEvent) -> AgentEvent:
    if isinstance(evt, SystemPromptSnapshot):
        return SystemPromptSnapshot(
            request_id=evt.request_id,
            inner_turn=evt.inner_turn,
            text=f"[omitted {len(evt.text)} chars]",
            sections=evt.sections,
        )
    return evt


def _resolve_provider() -> Provider:
    cfg = get_config_store().current_or_none()
    mode = normalize_model_provider(
        env_value(cfg, "MODEL_PROVIDER", "google_vertexai") or "google_vertexai"
    )
    if mode != "fake":
        return get_provider_config(provider=mode, config=cfg).provider

    script_path = resolve_fake_provider_script(cfg)
    if script_path:
        return load_scripted_provider(script_path)

    import json

    raw = resolve_fake_provider_events(cfg)
    if not raw:
        return ScriptedFakeProvider(
            [
                TextDelta(
                    text="subagent fake provider: set fake_provider.events_json for scripted tools."
                ),
                UsageEvent(input_tokens=1, output_tokens=1, cached_tokens=0),
                Done(),
            ]
        )

    decoded = json.loads(raw)
    turns: list[list[ProviderEvent]] = []
    for turn in decoded:
        events: list[ProviderEvent] = []
        if not isinstance(turn, list):
            continue
        for item in turn:
            if not isinstance(item, dict):
                continue
            k = item.get("kind")
            if k == "text_delta":
                events.append(TextDelta(text=str(item.get("text", ""))))
            elif k == "usage":
                events.append(
                    UsageEvent(
                        input_tokens=int(item.get("input_tokens", 0)),
                        output_tokens=int(item.get("output_tokens", 0)),
                        cached_tokens=int(item.get("cached_tokens", 0)),
                    )
                )
            elif k == "tool_call":
                events.append(
                    ToolCall(
                        call_id=str(item["call_id"]),
                        name=str(item["name"]),
                        args=dict(item.get("args", {})),
                    )
                )
            elif k == "done":
                events.append(Done())
        if events:
            turns.append(events)
    if not turns:
        turns = [[TextDelta(text="hello"), Done()]]
    flat: list[ProviderEvent] = [ev for turn in turns for ev in turn]
    return ScriptedFakeProvider(flat)


def _install_parent_death_watcher(
    loop: asyncio.AbstractEventLoop,
    cancelled: asyncio.Event,
    main_task: asyncio.Task[Any],
) -> Callable[[], None]:
    raw_fd = os.environ.pop("MONKEYBOT_PARENT_DEATH_FD", None)
    cleanups: list[Callable[[], None]] = []

    def _trigger_shutdown() -> None:
        cancelled.set()
        if not main_task.done():
            main_task.cancel()

    if raw_fd is not None:
        try:
            fd = int(raw_fd)
        except ValueError:
            fd = -1
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.set_inheritable(fd, False)
            closed = False

            def _close_fd() -> None:
                nonlocal closed
                if closed:
                    return
                closed = True
                with contextlib.suppress(Exception):
                    loop.remove_reader(fd)
                with contextlib.suppress(OSError):
                    os.close(fd)

            def _on_readable() -> None:
                try:
                    data = os.read(fd, 64)
                except OSError:
                    _close_fd()
                    _trigger_shutdown()
                    return
                if not data:
                    _close_fd()
                    _trigger_shutdown()

            try:
                loop.add_reader(fd, _on_readable)
                cleanups.append(_close_fd)
            except (NotImplementedError, OSError, ValueError):
                _close_fd()

    if hasattr(signal, "SIGTERM"):
        try:
            loop.add_signal_handler(signal.SIGTERM, _trigger_shutdown)

            def _remove_sigterm() -> None:
                loop.remove_signal_handler(signal.SIGTERM)

            cleanups.append(_remove_sigterm)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    def _cleanup() -> None:
        for fn in cleanups:
            with contextlib.suppress(Exception):
                fn()

    return _cleanup


async def _async_main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        print(event_to_json(Error(request_id="", error="subagent_worker: empty stdin")), flush=True)
        raise SystemExit(1)

    bootstrap_agent_layout()
    envelope = SubagentEnvelope.from_json(raw)
    attach_token: object | None = _attach_trace_from_envelope(envelope)
    reset_token: object | None = None

    agent_root = resolve_agent_project_root()
    config_path = config_path_for_agent_root(agent_root)
    ws = Path(os.environ["MONKEYBOT_SUBAGENT_WORKSPACE"]).resolve()
    os.chdir(ws)

    mem_uri = _subagent_memory_uri(envelope)

    skills = Path(os.environ["MONKEYBOT_SUBAGENT_SKILLS_PATH"]).resolve()
    artifacts_env = os.environ.get("MONKEYBOT_SUBAGENT_ARTIFACTS_PATH")
    artifacts = Path(artifacts_env).resolve() if artifacts_env else None

    if envelope.agent_md:
        agent_md_path = Path(envelope.agent_md).expanduser().resolve()
        if not agent_md_path.is_file():
            agent_md_path = resolve_project_path(envelope.agent_md, agent_root)
    else:
        try:
            agent_md_path = resolve_default_agent_md_path(agent_root)
        except ValueError:
            agent_md_path = resolve_project_path("AGENT.md", agent_root)

    layout = AgentLayout.from_environment(agent_root=agent_root)
    backend = create_storage_backend(
        layout.db_url, agent_scope=layout.agent_id, agent_root=layout.agent_root
    )
    mcp: MCPClient | None = None
    executor: CoreToolExecutor | None = None
    sandbox_session: Any | None = None
    memory: MemorySubsystem | None = None

    try:
        await backend.open(run_schema=auto_schema_enabled_from_config(config_path))

        mcp = MCPClient()
        mcp_config = resolve_project_path(
            current_env("MCP_CONFIG", "monkeybot_config/mcp.json"), agent_root
        )
        strict = os.environ.get("MCP_STRICT_LOAD", "").strip().lower() in ("1", "true", "yes")
        try:
            await mcp.load_from_config(mcp_config, raise_on_error=strict, wait=strict)
        except OSError as exc:
            logger.info("MCP config skipped (%s): %s", mcp_config, exc)

        inspectors: list[ToolInspector] = [PythonScreenInspector()]
        run_allow_cmds: list[str] | None = None
        run_allow_paths: list[str] | None = None
        grants_path_str = current_env("MONKEYBOT_GRANTS_CONFIG", "").strip()
        grants_path = Path(grants_path_str) if grants_path_str else None
        tiers_path = resolve_project_path(
            current_env("COMMAND_ALLOWLIST_CONFIG", "monkeybot_config/command_allowlist.yaml"),
            agent_root,
        )
        try:
            tier_insp = CommandTierInspector(tiers_path, grants_path=grants_path)
            inspectors.append(tier_insp)
            run_allow_cmds = list(tier_insp.allowed_commands)
            run_allow_paths = list(tier_insp.allowed_path_prefixes)
        except FileNotFoundError:
            logger.info("command tiers missing (%s); allowing all tool calls", tiers_path)
        except Exception:
            logger.exception("command tier load failed")

        rules_patterns = resolve_tool_denied_patterns(get_config_store().current_or_none())
        if rules_patterns:
            inspectors.append(RulesInspector(rules_patterns))

        perm_path = resolve_project_path(
            current_env("PERMISSION_CONFIG", "monkeybot_config/permissions.yaml"),
            agent_root,
        )
        perm_insp = try_load_permission_inspector(perm_path, allow_ask=False)
        if perm_insp is not None:
            inspectors.append(perm_insp)

        from monkeybot.core.tools.sandbox_executor import SandboxConfig

        inspectors.append(
            PathGrantInspector(
                workspace_root=ws,
                grants_path=grants_path,
                sandbox_active=lambda: (
                    SandboxConfig.from_env(get_config_store().current_or_none()).enabled
                ),
            )
        )

        provider = _resolve_provider()
        if envelope.child_thread_id:
            thread_id = envelope.child_thread_id
        else:
            spill_session = envelope.parent_session_id or envelope.parent_run_id
            thread_id = f"{SUBAGENT_THREAD_ID_PREFIX}{spill_session}:{uuid.uuid4().hex[:10]}"
        request_id = f"sub-{uuid.uuid4().hex[:12]}"

        cfg = get_config_store().current_or_none()
        window_tokens = context_window_tokens(cfg)
        read_ledger = FileReadLedger()

        extra_tools: list[Any] = []
        try:
            from monkeybot.web_search import (  # noqa: PLC0415
                WebSearchTool,
            )
            from monkeybot.web_search import (
                build_backend as _build_web_search_backend,  # noqa: PLC0415
            )

            _ws_backend = _build_web_search_backend(cfg)
            if _ws_backend is not None:
                extra_tools.append(WebSearchTool(_ws_backend, cfg=cfg))
        except Exception:
            logger.debug("web search backend init failed", exc_info=True)

        if mem_uri:
            from monkeybot.core.memory.subsystem import MemorySubsystem  # noqa: PLC0415

            memory = MemorySubsystem(
                memory_uri=mem_uri,
                db_url=current_env("DB_URL", "sqlite:///data/monkeybot.db"),
                agent_id=agent_root.name,
                agent_name=agent_root.name,
                ingest_enabled=False,
                writer_enabled=False,
            )

        ctx = await build_context(
            thread_id,
            request_id,
            agent_md_path=agent_md_path,
            memory=memory,
            skills_path=skills,
            skill_names=envelope.skills or None,
            mcp_client=mcp,
            parent_run_id=envelope.parent_run_id,
            model=envelope.model,
            include_task_tool=False,
            include_ask_user=False,
            include_enable_loops=False,
            workspace_root=ws,
            context_window_tokens=window_tokens,
            extra_tools=extra_tools,
            config=cfg,
            read_ledger=read_ledger,
            mcp_visibility=MCPSessionVisibility(),
            tool_scope=envelope.tools,
        )
        ctx.turn_path_grants.update(envelope.path_grants)
        ctx.turn_write_path_grants.update(envelope.write_path_grants)
        ctx.turn_command_grants.update(envelope.command_grants)

        sandbox_session = _attached_sandbox_session(
            envelope, cfg, workspace=ws, skills=skills, artifacts=artifacts
        )
        executor = CoreToolExecutor(
            workspace_root=ws,
            memory=memory,
            skills_path=skills,
            artifacts_path=artifacts,
            mcp=mcp,
            extra_tools=extra_tools,
            run_command_allowed_commands=run_allow_cmds,
            run_command_allowed_path_prefixes=run_allow_paths,
            config=cfg,
            grants_path=grants_path,
            read_ledger=read_ledger,
            sandbox_session=sandbox_session,
        )
        history = backend.history()

        body = envelope.task.strip()
        if envelope.context.strip():
            body += "\n\n---\nContext from parent agent:\n" + envelope.context.strip()

        max_turns = get_subagent_settings(config_path).max_turns
        transcript_writer = await _open_child_transcript(
            envelope,
            workspace=ws,
            thread_id=thread_id,
            request_id=request_id,
            user_text=body,
            config_path=config_path,
            agent_md=agent_md_path,
            provider_name=provider.name,
            memory_on=memory is not None,
        )

        from monkeybot.observability.spans import span_subagent

        reset_token = _reset_trace_context_if_unattached(attach_token)
        _clear_span_exporter_buffer()
        init_observability()
        loop = asyncio.get_running_loop()
        current_task = asyncio.current_task()
        cleanup_watcher = (
            _install_parent_death_watcher(loop, asyncio.Event(), current_task)
            if current_task is not None
            else (lambda: None)
        )
        try:
            async with span_subagent(
                thread_id=thread_id,
                request_id=request_id,
                parent_run_id=envelope.parent_run_id,
                subagent_type=envelope.subagent_type,
                agent_md=envelope.agent_md,
            ):
                async for evt in _stream_run_loop_events(
                    body,
                    ctx,
                    provider=provider,
                    history=history,
                    inspectors=inspectors,
                    tool_executor=executor,
                    run_id=request_id,
                    max_turns=max_turns,
                    vertex_google_search=subagent_vertex_google_search_from_config(config_path),
                    transcript_writer=transcript_writer,
                ):
                    if transcript_writer is not None:
                        await transcript_writer.write_event(evt)
                    print(event_to_json(_event_for_ndjson_pipe(evt)), flush=True)
        finally:
            cleanup_watcher()
            if transcript_writer is not None:
                await transcript_writer.drain()
            shutdown_observability()
    finally:
        _detach_trace(reset_token)
        _detach_trace(attach_token)

        async def _close_worker() -> None:
            if executor is not None:
                await executor.aclose()
            if sandbox_session is not None:
                await sandbox_session.aclose()
            if mcp is not None:
                await mcp.disconnect_all()
            if memory is not None:
                await memory.close()
            await backend.close()

        await run_cleanup(_close_worker())


def main() -> None:
    from monkeybot.core.logging_utils import normalize_log_level

    logging.basicConfig(
        level=normalize_log_level(current_env_or_none("LOG_LEVEL"), default="WARNING")
    )
    try:
        asyncio.run(_async_main())
    except SystemExit:
        raise
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        logger.exception("subagent_worker fatal")
        print(event_to_json(Error(request_id="", error=str(exc))), flush=True)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
