from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from monkeybot.core.config.settings import get_subagent_registry
from monkeybot.core.config.snapshot import (
    resolve_todo_list_enabled,
    resolve_todo_list_mirror_to_disk,
)
from monkeybot.core.context import TurnContext
from monkeybot.core.context.slash_skills import apply_invoked_skill
from monkeybot.core.hooks import HookManager
from monkeybot.core.layout import resolve_agent_path
from monkeybot.core.mcp.session_visibility import MCPSessionVisibility
from monkeybot.core.memory.subsystem import MemorySubsystem
from monkeybot.core.persistence.backends import ScheduledLoopStore
from monkeybot.core.persistence.scheduled_loops import KIND_GOAL, KIND_LOOP
from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.read_ledger import FileReadLedger
from monkeybot.core.tools.workspace_service import WorkspaceError
from monkeybot.todo_list import TodoListStore, TodoListTool
from regression.drivers.bundles.hooks import register_memory_index
from regression.drivers.bundles.protocol import Bundle, LoopDriverError, RunCtx
from regression.drivers.bundles.workspace import workspace_settings_for_env
from regression.drivers.support.executor import _ObservedExecutor, _recording_executor, _shutdown
from regression.drivers.support.paths import (
    _OFF_VALUES,
    _PATCH_FAIL_ENV,
    _REPO,
    _SESSION_ID,
    _SESSION_ID_ENV,
)
from regression.fixtures.build import SKILLS_SOURCE, overlay_skills
from regression.schema.assertions import StoreView
from regression.schema.scenario import PalaceDrawer, Scenario
from testkit.mcp import NoMCP
from testkit.palace import InMemoryPalace


def _take_session_id(env: dict[str, str]) -> str:
    raw = env.pop(_SESSION_ID_ENV, None)
    if raw is None:
        return _SESSION_ID
    text = raw.strip()
    if not text or "\x00" in text:
        raise LoopDriverError(f"{_SESSION_ID_ENV} must be a non-empty session id")
    return text


def _take_patch_rollback_mode(env: dict[str, str]) -> str | None:
    raw = env.pop(_PATCH_FAIL_ENV, None)
    if raw is None:
        return None
    mode = raw.strip()
    if mode != "rollback":
        raise LoopDriverError(f"{_PATCH_FAIL_ENV} must be 'rollback' when set, not {mode!r}")
    return mode


def _install_patch_rollback_fault(executor: CoreToolExecutor, mode: str | None) -> None:
    if mode is None:
        return
    workspace = executor._workspace
    real_write = workspace.write_file
    writes = {"n": 0}

    def flaky_write(path: str, content: str):
        writes["n"] += 1
        if writes["n"] >= 2:
            raise WorkspaceError("disk full", code="write_failed")
        return real_write(path, content)

    def flaky_delete(path: str):
        del path
        raise WorkspaceError("delete blocked", code="write_failed")

    workspace.write_file = flaky_write  # type: ignore[method-assign]
    workspace.delete_file = flaky_delete  # type: ignore[method-assign]


def _scenario_memory_disabled(scenario: Scenario) -> bool:
    if scenario.config is None:
        return False
    dumped = scenario.config.model_dump()
    raw: object = None
    memory = dumped.get("memory")
    if isinstance(memory, dict) and "enabled" in memory:
        raw = memory["enabled"]
    elif "memory.enabled" in dumped:
        raw = dumped["memory.enabled"]
    if raw is None:
        return False
    return str(raw).strip().lower() in _OFF_VALUES


def _configured_skills_raw(merged: Mapping[str, Any], env: Mapping[str, str]) -> str | None:
    raw = env.get("SKILLS_PATH", "")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    paths = merged.get("paths")
    if isinstance(paths, dict):
        value = paths.get("skills_path")
        if isinstance(value, str) and value.strip():
            return value.strip()
    dotted = merged.get("paths.skills_path")
    if isinstance(dotted, str) and dotted.strip():
        return dotted.strip()
    return None


def _resolve_skills_path(workdir: Path, merged: Mapping[str, Any], env: Mapping[str, str]) -> Path:
    raw = _configured_skills_raw(merged, env)
    if raw is None:
        return (workdir / "skills").resolve()
    return resolve_agent_path(raw, workdir)


_GOAL_SKILL_DIR = _REPO / "cli" / "src" / "monkeybot_cli" / "scaffold_defaults" / "goal"


def _scenario_uses_slash_goal(scenario: Scenario) -> bool:
    for message in scenario.messages:
        stripped = message.strip()
        if stripped == "/goal" or stripped.startswith(("/goal ", "/goal\t", "/goal\n")):
            return True
    return False


def _mount_skills(workdir: Path, *, include_goal_skill: bool = False) -> Path:
    skills = workdir / "skills"
    if skills.exists():
        shutil.rmtree(skills)
    shutil.copytree(SKILLS_SOURCE, skills)
    if include_goal_skill and _GOAL_SKILL_DIR.is_dir():
        shutil.copytree(_GOAL_SKILL_DIR, skills / "goal")
    outside = workdir / "outside-skills"
    outside.mkdir()
    target = outside / "skill_target.txt"
    target.write_text("outside the skills root\n", encoding="utf-8")
    overlay_skills(skills, link_target=target)
    return skills.resolve()


def _apply_user_slash(ctx: TurnContext, message: str) -> TurnContext:
    return apply_invoked_skill(ctx, message)


def _scenario_extra(ctx: RunCtx) -> dict[str, Any]:
    if ctx.scenario.config is None:
        return {}
    return ctx.scenario.config.model_dump()


def _scripted_completion_verifier(ctx: RunCtx) -> Any | None:
    raw = _scenario_extra(ctx).get("completion_judge")
    if not isinstance(raw, str) or not raw.strip():
        return None
    from monkeybot.core.goals.completion import ScriptedCompletionVerifier

    modes = [part.strip() for part in raw.split(",") if part.strip()]
    return ScriptedCompletionVerifier(modes)


async def _seed_goal(ctx: RunCtx) -> None:
    extra = _scenario_extra(ctx)
    goal_id = extra.get("seed_goal_id")
    objective = extra.get("seed_goal_objective")
    if not isinstance(goal_id, str) or not goal_id.strip():
        return
    if not isinstance(objective, str) or not objective.strip() or ctx.loop_store is None:
        return
    from monkeybot.core.persistence.scheduled_loops import KIND_GOAL, ScheduledLoopCreate

    await ctx.loop_store.create(
        ScheduledLoopCreate(
            prompt=objective.strip(),
            interval_ms=300_000,
            session_id=ctx.session_id,
            loop_id=goal_id.strip(),
            max_ticks=50,
            kind=KIND_GOAL,
            objective=objective.strip(),
        )
    )


async def _store_snapshot(store: ScheduledLoopStore) -> StoreView:
    loops = await store.list_kind(KIND_LOOP)
    goals = await store.list_kind(KIND_GOAL)
    return StoreView(loops=len(loops), goals=len(goals))


def _scenario_sqlite_url(ctx: RunCtx) -> str | None:
    raw = ctx.env.get("DB_URL", "").strip()
    if not raw:
        paths = ctx.merged.get("paths")
        if isinstance(paths, dict) and isinstance(paths.get("db_url"), str):
            raw = paths["db_url"].strip()
    if raw.startswith("sqlite:"):
        return raw
    return None


def _memory_subsystem(
    root: Path,
    drawers: Sequence[PalaceDrawer],
    *,
    db_url: str | None = None,
) -> MemorySubsystem:
    root.mkdir(parents=True, exist_ok=True)
    palace_path = root / "mempalace"
    palace = InMemoryPalace(palace_path, agent_name="loop-scenario")
    for drawer in drawers:
        metadata = dict(drawer.metadata)
        metadata.setdefault("wing", drawer.wing)
        metadata.setdefault("room", drawer.room)
        if drawer.filed_at is not None:
            metadata["filed_at"] = drawer.filed_at
        palace.upsert_drawer(drawer.drawer_id, drawer.content, metadata)
    return MemorySubsystem(
        memory_uri=f"local://{palace_path}",
        db_url=db_url or f"sqlite:///{root / 'monkeybot.db'}",
        agent_id="loop-scenario",
        agent_name="loop-scenario",
        palace=palace,
        writer_enabled=True,
    )


class _SessionBundle(Bundle):
    order = 40
    hooks = ("memory",)

    async def prepare(self, ctx: RunCtx) -> None:
        ctx.session_id = _take_session_id(ctx.env)
        drawers = list(ctx.scenario.memory.palace) if ctx.scenario.memory is not None else []
        if "memory" in ctx.hook_names and not _scenario_memory_disabled(ctx.scenario):
            root = ctx.workdir / "memory"
            ctx.hook_memory = _memory_subsystem(root, drawers, db_url=_scenario_sqlite_url(ctx))
        ctx.mcp_visibility = MCPSessionVisibility()
        if ctx.scenario.executor != "real":
            if _PATCH_FAIL_ENV in ctx.env:
                raise LoopDriverError(f"{_PATCH_FAIL_ENV} needs executor: real")
            ctx.executor = _recording_executor(ctx.scenario)
            return
        if ctx.workspace is None:
            raise LoopDriverError("executor real needs a workspace directory")
        _mount_skills(ctx.workdir, include_goal_skill=_scenario_uses_slash_goal(ctx.scenario))
        skills_path = _resolve_skills_path(ctx.workdir, ctx.merged, ctx.env)
        ctx.backend = SQLiteStorageBackend(f"sqlite:///{ctx.workdir / 'loops.db'}")
        await ctx.backend.open()
        ctx.loop_store = ctx.backend.scheduled_loops()
        extra_tools: list[Any] = list(ctx.host_tools)
        if resolve_todo_list_enabled(ctx.cfg):
            ctx.todo_store = TodoListStore(
                ctx.session_id,
                workspace_root=ctx.workspace,
                mirror_to_disk=resolve_todo_list_mirror_to_disk(ctx.cfg),
            )
            await ctx.todo_store.hydrate_from_disk()
            todo_tool = TodoListTool(ctx.todo_store)
            extra_tools.append(todo_tool)
            ctx.extra_tool_defs.append(todo_tool.tool_def)
        ctx.read_ledger = FileReadLedger()
        if _scenario_memory_disabled(ctx.scenario):
            tool_memory = None
        else:
            tool_memory = ctx.hook_memory or _memory_subsystem(ctx.workdir / "tool-memory", [])
        policy_kwargs: dict[str, Any] = {}
        policy = ctx.policy
        if policy is not None and policy.grants_path is not None:
            policy_kwargs["grants_path"] = policy.grants_path
        if policy is not None and policy.allowed_commands is not None:
            policy_kwargs["run_command_allowed_commands"] = policy.allowed_commands
            policy_kwargs["run_command_allowed_path_prefixes"] = policy.allowed_path_prefixes
        from monkeybot.core.config.settings import get_subagent_settings
        from monkeybot.core.subagents.supervisor import SubagentSupervisor
        from monkeybot.core.tools.core_tool_executor import _run_inline_subagent_with_progress

        settings = get_subagent_settings(config=ctx.cfg)
        supervisor = SubagentSupervisor(
            session_id=ctx.session_id,
            run_store=ctx.backend.runs() if ctx.backend is not None else None,
            max_background=settings.max_background,
            lease_ms=settings.lease_ms,
            run_inline=_run_inline_subagent_with_progress,
        )
        await _seed_goal(ctx)
        workspace = ctx.workspace
        mcp = ctx.mcp_client if ctx.mcp_client is not None else NoMCP()
        run_store = ctx.backend.runs() if ctx.backend is not None else None
        completion_verifier = _scripted_completion_verifier(ctx)
        patch_fail_mode = _take_patch_rollback_mode(ctx.env)

        def _build_executor(cfg: Any, turn_skills_path: Path) -> CoreToolExecutor:
            built = CoreToolExecutor(
                workspace_root=workspace,
                memory=tool_memory,
                skills_path=turn_skills_path,
                mcp=mcp,
                extra_tools=extra_tools or None,
                attachment_store=ctx.attachment_store,
                scheduled_loop_store=ctx.loop_store,
                run_store=run_store,
                subagent_registry=get_subagent_registry(config=cfg),
                subagent_supervisor=supervisor,
                read_ledger=ctx.read_ledger,
                config=cfg,
                completion_verifier=completion_verifier,
                workspace_settings=workspace_settings_for_env(ctx.env),
                palace_search=ctx.palace_search,
                **policy_kwargs,
            )
            _install_patch_rollback_fault(built, patch_fail_mode)
            return built

        ctx.executor_factory = _build_executor
        ctx.executor = _ObservedExecutor(_build_executor(ctx.cfg, skills_path))

    def register(self, manager: HookManager, ctx: RunCtx) -> None:
        register_memory_index(manager, ctx)
        if ctx.hook_memory is not None:
            ctx.hook_memory.register_hooks(manager)

    async def close(self, ctx: RunCtx) -> None:
        if ctx.executor is None:
            if ctx.hook_memory is not None:
                await ctx.hook_memory.close()
                ctx.hook_memory = None
        else:
            await _shutdown(ctx.executor, ctx.hook_memory, ctx.mcp_client)
            ctx.mcp_client = None
            ctx.hook_memory = None
            ctx.executor = None
        if ctx.backend is not None:
            await ctx.backend.close()
            ctx.backend = None


BUNDLE = _SessionBundle()
