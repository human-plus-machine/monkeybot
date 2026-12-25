"""Default tool executor: core filesystem, memory search, shell (allowlisted), and MCP."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import json
import logging
import os
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, cast

from monkeybot.core.attachments.config import (
    ALLOWED_MIME_TYPES,
    IMAGE_MIME_TYPES,
    max_image_bytes,
    max_pdf_bytes,
)
from monkeybot.core.attachments.image_preview import (
    ImagePreviewError,
    make_provider_preview,
    provider_preview_metadata,
)
from monkeybot.core.attachments.store import (
    AttachmentStore,
    attachment_workspace_path,
    sniff_mime,
)
from monkeybot.core.coding.diagnostics import DiagnosticsService
from monkeybot.core.config.settings import SubagentConfig, get_subagent_settings
from monkeybot.core.config.snapshot import RuntimeConfig, env_value_or_current
from monkeybot.core.context import (
    SCHEDULED_LOOP_TOOL_DEFS,
    CustomTool,
    LoopsToolRegistry,
    SkillRef,
    TurnContext,
)
from monkeybot.core.context.secret_egress import SecretScanner, get_scanner
from monkeybot.core.context.tool_result_ingress import (
    cap_tool_result_text,
    sanitize_tool_result_text,
    skip_tool_result_sanitize,
)
from monkeybot.core.goals.completion import (
    AuditOnlyVerifier,
    CompletionVerifier,
    audit_blocks_completion,
    completion_evidence_json,
    parse_audit,
    transcript_excerpt,
)
from monkeybot.core.goals.service import (
    DurableGoalService,
    GoalConflictError,
    GoalNotFoundError,
    goal_to_json,
)
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.logging_utils import kv
from monkeybot.core.mcp.mcp_client import (
    MCPConnectionError,
    MCPDiagnosticError,
    MCPServerNotConnectedError,
)
from monkeybot.core.mcp.ports_mcp import MCPClientPort
from monkeybot.core.memory.subsystem import MemorySubsystem
from monkeybot.core.persistence.backends import RunStore, ScheduledLoopStore
from monkeybot.core.persistence.runs import make_run_id
from monkeybot.core.persistence.scheduled_loops import KIND_GOAL, KIND_LOOP, ScheduledLoopCreate
from monkeybot.core.runtime.events import (
    AgentEvent,
    AssistantDelta,
    CredentialEgressBlockedEvent,
    Error,
    SubagentCompleted,
    SubagentStarted,
    ToolCallResult,
    ToolCallStarted,
    TurnComplete,
)
from monkeybot.core.runtime.loop import ToolExecutorPort
from monkeybot.core.runtime.turn_loop import MAX_TURNS_ERROR
from monkeybot.core.subagents.progress_publish import AssistantDeltaCoalescer, safe_publish
from monkeybot.core.subagents.subagent_proto import (
    SUBAGENT_EXIT_ERROR_PREFIX,
    SUBAGENT_STDOUT_LINE_LIMIT,
    SubagentEnvelope,
    normalize_sqlite_db_url,
    resolve_agent_project_root,
    resolve_project_path,
    resolve_subagent_script,
    resolve_task_agent_md_path,
    spawn_subagent,
)
from monkeybot.core.subprocess_groups import (
    SUPPORTS_PROCESS_GROUPS,
    process_group_id,
    stop_subagent_process,
    write_subagent_pid,
)
from monkeybot.core.tools.ask_user import await_ask_user_answer, parse_ask_user_args
from monkeybot.core.tools.background_jobs import (
    JobCapExceededError,
    JobNotFoundError,
    poll_background_job,
)
from monkeybot.core.tools.change_recorder import capture_preimages, commit_file_changes
from monkeybot.core.tools.command_executor import BackgroundCommandExecutor
from monkeybot.core.tools.fs_isolation import (
    JailRoots,
    chroma_onnx_model_dirs,
    isolation_support,
    local_whisper_model_dirs,
    memory_hidden_paths,
    readable_bin_dirs_under_deny,
    toolchain_cache_directory,
    toolchain_cache_env,
)
from monkeybot.core.tools.fs_worker import FsCancel, run_fs
from monkeybot.core.tools.grant_store import (
    PATH_GRANT_TOOLS,
    WRITE_PATH_GRANT_TOOLS,
    GrantStoreCache,
)
from monkeybot.core.tools.inspector import norm_run_command_line, parse_run_command
from monkeybot.core.tools.read_ledger import FileReadLedger, WriteProblem, stamp_of
from monkeybot.core.tools.sandbox_executor import SandboxConfig, SandboxExecutor
from monkeybot.core.tools.scope import ALL_TOOLS
from monkeybot.core.tools.session_jobs import SessionJobs
from monkeybot.core.tools.spill_inventory import (
    collapse_run_command_streams,
    partial_output_tail,
    slice_run_command_streams,
    spill_budgets_from_window,
    write_run_command_output_spill,
    write_run_command_timeout_spill,
    write_spill_with_inventory,
)
from monkeybot.core.tools.terminal import (
    ALLOWED_COMMANDS,
    ALLOWED_PATHS,
    CommandTimeoutError,
    SecurityError,
    TerminalExecutor,
    build_skill_runtime_env,
)
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.tools.workspace_service import (
    AGENT_READ_DEFAULT_LINES,
    WorkspaceError,
    WorkspaceFileService,
    WorkspaceSettings,
    expand_user_path,
)
from monkeybot.core.types.content_blocks import File, Image
from monkeybot.scheduler.interval import parse_interval_ms, parse_optional_duration_ms

logger = logging.getLogger(__name__)

# Workspace snapshot for the file-tool call running on a worker thread.
# Unset on the event loop, so loop callers keep using the executor's service.
_CALL_WORKSPACE: contextvars.ContextVar[WorkspaceFileService | None] = contextvars.ContextVar(
    "monkeybot_call_workspace", default=None
)

_SUBAGENT_OTEL_SERVICE_NAME = "monkeybot-subagent"

_PARENT_CANCEL_TASK_ERR = "task: cancelled (parent)"

_SPILL_DIR = ".monkeybot/spill"

_LIST_DIR_MAX_ENTRIES = 300

_CORE_TOOL_NAMES = frozenset(
    {
        "load_file",
        "read_file",
        "write_file",
        "replace_in_file",
        "glob",
        "grep",
        "list_dir",
        "apply_patch",
        "list_skills",
        "memory_search",
        "task",
        "run_command",
        "await_command",
        "kill_command",
        "enable_mcp",
        "disable_mcp",
        "enable_loops",
        "disable_loops",
        "list_mcp_resources",
        "read_mcp_resource",
        "list_mcp_prompts",
        "get_mcp_prompt",
        "start_loop",
        "loop_status",
        "pause_loop",
        "resume_loop",
        "stop_loop",
        "create_goal",
        "update_goal",
        "ask_user",
    }
)

# run_command self-spills in ``_tool_run_command`` so exit_code and the tail survive.
_SPILL_SKIP_TOOLS = frozenset({"read_file", "load_file", "run_command"})


def _hidden_mcp_server_error(ctx: TurnContext, server: str | None) -> str | None:
    """Error text when ``server`` is hidden from this chat. ``None`` when it may be called."""
    if not server:
        return None
    visibility = ctx.mcp_visibility
    if visibility is None or not visibility.is_hidden(server):
        return None
    return _built_in_tool_error(
        "runtime",
        f"MCP server {server!r} is hidden for this chat after going unused.",
        f"Call enable_mcp with name {server!r} to restore it.",
        {"server": server},
    )


def _match_mcp_skill_path(raw_path: str | None, ctx: TurnContext) -> SkillRef | None:
    """Resolve virtual ``skills/<slug>/SKILL.md`` (or ``skills/<slug>``) to an MCP-hosted skill."""
    if not raw_path:
        return None
    normalized = raw_path.strip().replace("\\", "/").removeprefix("./").rstrip("/")
    if not normalized.startswith("skills/"):
        return None
    parts = [p for p in normalized.split("/") if p]
    if len(parts) == 2 or (len(parts) == 3 and parts[2].lower() == "skill.md"):
        slug = parts[1]
    else:
        return None
    for skill in ctx.skills:
        if skill.mcp_server is not None and skill.name == slug:
            return skill
    return None


def _record_mcp_use(ctx: TurnContext, server: str) -> None:
    """Count a successful call as use so the server stays visible to this chat."""
    visibility = ctx.mcp_visibility
    if visibility is not None and server:
        visibility.record_use(server)


def _without_hidden_servers(ctx: TurnContext, items: list[Any]) -> list[Any]:
    """Drop list rows whose ``server`` is hidden from this chat."""
    visibility = ctx.mcp_visibility
    if visibility is None:
        return items
    kept: list[Any] = []
    for item in items:
        server = item.get("server") if isinstance(item, dict) else None
        if isinstance(server, str) and visibility.is_hidden(server):
            continue
        kept.append(item)
    return kept


def _mcp_call_meta(ctx: TurnContext) -> dict[str, object]:
    """Request ``_meta.monkeybot`` so MCP servers can attribute work to a chat."""
    if not str(ctx.session_id).strip():
        logger.debug("mcp call _meta missing thread_id %s", kv(request_id=ctx.request_id))
    return {
        "monkeybot": {
            "thread_id": ctx.session_id,
            "request_id": ctx.request_id,
            "run_id": os.environ.get("MONKEYBOT_RUN_ID") or None,
        }
    }


def _tool_handler_kind(name: str, *, mcp: MCPClientPort, extra_tools: dict[str, CustomTool]) -> str:
    if name in _CORE_TOOL_NAMES:
        return "core"
    if name in extra_tools:
        return "extra"
    if mcp.split_prefixed_tool(name) is not None:
        return "mcp"
    return "unknown"


def _int_config(raw: object, default: int) -> int:
    """Coerce a YAML scalar to int, falling back to the code default."""
    if not isinstance(raw, int | float | str) or isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@lru_cache(maxsize=4)
def workspace_settings_from_config() -> WorkspaceSettings:
    """Build agent workspace read limits (``read_max_lines`` from YAML; default lines fixed)."""
    from monkeybot.core.config.yaml_loader import load_monkeybot_yaml_dict

    _path, doc = load_monkeybot_yaml_dict()
    tools = doc.get("tools") if isinstance(doc.get("tools"), dict) else {}
    return WorkspaceSettings(
        WORKSPACE_READ_MAX_LINES=_int_config(
            tools.get("read_max_lines") if isinstance(tools, dict) else None,
            5000,
        ),
        WORKSPACE_READ_DEFAULT_LINES=AGENT_READ_DEFAULT_LINES,
    )


def _is_under_spill_path(workspace_root: Path, rel_path: str) -> bool:
    s = str(rel_path).strip().replace("\\", "/").lstrip("/")
    if not s or ".." in s or s.startswith("~"):
        return False
    try:
        resolved = (Path(workspace_root) / s).resolve()
        resolved.relative_to(Path(workspace_root).resolve())
    except ValueError:
        return False
    spill_root = (Path(workspace_root).resolve() / _SPILL_DIR).resolve()
    try:
        resolved.relative_to(spill_root)
        return True
    except ValueError:
        return False


def _task_child_env(
    *,
    repo_root: Path,
    agent_root: Path,
    memory_uri: str,
    skills_path: Path,
    artifacts_path: Path | None,
    config: RuntimeConfig | None = None,
) -> dict[str, str]:
    """Build subprocess env overlays for a nested task worker."""
    child_env = {
        "MONKEYBOT_SUBAGENT_WORKSPACE": str(repo_root),
        "MONKEYBOT_AGENT_ROOT": str(agent_root),
        "MEMORY_STORAGE_URI": memory_uri,
        "MONKEYBOT_SUBAGENT_SKILLS_PATH": str(skills_path),
        "OTEL_SERVICE_NAME": _SUBAGENT_OTEL_SERVICE_NAME,
    }
    if artifacts_path is not None:
        child_env["MONKEYBOT_SUBAGENT_ARTIFACTS_PATH"] = str(artifacts_path)

    for env_key, raw_val in (
        ("MCP_CONFIG", env_value_or_current(config, "MCP_CONFIG")),
        ("COMMAND_ALLOWLIST_CONFIG", env_value_or_current(config, "COMMAND_ALLOWLIST_CONFIG")),
    ):
        if raw_val.strip():
            child_env[env_key] = str(resolve_project_path(raw_val.strip(), agent_root))
    db_raw = env_value_or_current(config, "DB_URL").strip()
    if db_raw:
        child_env["DB_URL"] = normalize_sqlite_db_url(db_raw, agent_root)
    return child_env


def _parse_expect_files(args: dict[str, Any]) -> list[str]:
    """Validate the optional ``expect_files`` list. Raises ValueError with a reason."""
    raw = args.get("expect_files")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("expect_files must be a list of workspace-relative paths.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("expect_files entries must be non-empty strings.")
        out.append(item.strip())
    return out


def _check_expected_artifacts(
    workspace: WorkspaceFileService,
    expect_files: list[str],
) -> tuple[bool | None, list[dict[str, Any]]]:
    """Return (all_present, per-path results). ``(None, [])`` when nothing was asked."""
    if not expect_files:
        return None, []
    results: list[dict[str, Any]] = []
    for rel in expect_files:
        # Paths were validated at the trust boundary; re-resolve to follow any
        # workspace root change during the run rather than caching a stale Path.
        results.append({"path": rel, "exists": workspace.resolve_workspace_path(rel).is_file()})
    return all(bool(r["exists"]) for r in results), results


def _record_subagent_drain_event(
    evt: AgentEvent,
    *,
    deltas: list[str],
    errors: list[str],
    tool_results: list[dict[str, str]],
) -> tuple[int, TurnComplete | None]:
    """Fold one worker event into drain accumulators. Returns (tool_delta, turn_complete)."""
    if isinstance(evt, AssistantDelta):
        deltas.append(evt.delta)
        return 0, None
    if isinstance(evt, ToolCallStarted):
        return 1, None
    if isinstance(evt, ToolCallResult):
        snippet = (evt.result or evt.error or "").strip()
        if len(snippet) > 600:
            snippet = snippet[:600] + "…"
        tool_results.append({"tool": evt.tool, "snippet": snippet})
        return 0, None
    if isinstance(evt, Error):
        errors.append(evt.error)
        return 0, None
    if isinstance(evt, TurnComplete):
        return 0, evt
    return 0, None


@dataclass
class _SubagentDrainAccum:
    """Mutable drain state for an inline ``task`` subprocess (no nonlocal soup)."""

    deltas: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    tool_call_count: int = 0
    tool_results: list[dict[str, str]] = field(default_factory=list)
    turn_complete: TurnComplete | None = None
    exit_reason: str | None = None

    def note_exit_reason(self, reason: str, *, force: bool = False) -> None:
        """Record why the run ended. First writer wins unless ``force``.

        The parent detects ``timeout``/``cancelled`` and forces them, because those
        kill the child and would otherwise be masked by the ``crashed`` its death
        reports moments later.
        """
        if force or self.exit_reason is None:
            self.exit_reason = reason

    def record(self, evt: AgentEvent) -> None:
        tool_delta, maybe_complete = _record_subagent_drain_event(
            evt,
            deltas=self.deltas,
            errors=self.errors,
            tool_results=self.tool_results,
        )
        self.tool_call_count += tool_delta
        if maybe_complete is not None:
            self.turn_complete = maybe_complete
        if isinstance(evt, Error):
            if evt.error == MAX_TURNS_ERROR:
                self.note_exit_reason("max_turns")
            elif evt.error.startswith(SUBAGENT_EXIT_ERROR_PREFIX):
                self.note_exit_reason("crashed")

    def to_payload(
        self,
        *,
        scratch: Path,
        run_id: str,
        child_thread_id: str,
        subagent_type: str | None,
    ) -> dict[str, Any]:
        return _task_result_payload(
            errors=self.errors,
            deltas=self.deltas,
            tool_call_count=self.tool_call_count,
            tool_results=self.tool_results,
            turn_complete=self.turn_complete,
            exit_reason=self.exit_reason,
            scratch=scratch,
            run_id=run_id,
            child_thread_id=child_thread_id,
            subagent_type=subagent_type,
        )


async def _await_subagent_drain(
    *,
    drain_task: asyncio.Task[None],
    cancelled: asyncio.Event | None,
    timeout: float,
    proc_holder: list[asyncio.subprocess.Process | None],
    pgid_holder: list[int | None],
    accum: _SubagentDrainAccum,
    run_id: str,
    cancel_message: str = _PARENT_CANCEL_TASK_ERR,
    cancel_exit_reason: str = "cancelled",
) -> None:
    """Wait for drain with parent cancel + timeout; record errors/exit_reason in place."""
    errors = accum.errors
    cancel_wait = asyncio.create_task(cancelled.wait()) if cancelled is not None else None
    try:
        if cancel_wait is None:
            try:
                await asyncio.wait_for(drain_task, timeout=timeout)
            except TimeoutError:
                errors.append(f"task: subagent exceeded {timeout:g}s timeout")
                accum.note_exit_reason("timeout", force=True)
                await stop_subagent_process(proc_holder[0], pgid=pgid_holder[0])
                if not drain_task.done():
                    drain_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await drain_task
            return

        done, _ = await asyncio.wait(
            {drain_task, cancel_wait},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            errors.append(f"task: subagent exceeded {timeout:g}s timeout")
            accum.note_exit_reason("timeout", force=True)
            await stop_subagent_process(proc_holder[0], pgid=pgid_holder[0])
            cancel_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_wait
            if not drain_task.done():
                drain_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await drain_task
        elif drain_task in done:
            if not cancel_wait.done():
                cancel_wait.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cancel_wait
            try:
                drain_task.result()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning(
                    "subagent drain failed %s",
                    kv(run_id=run_id, error=str(exc)),
                    exc_info=True,
                )
                errors.append(str(exc))
        else:
            errors.append(cancel_message)
            accum.note_exit_reason(cancel_exit_reason, force=True)
            await stop_subagent_process(proc_holder[0], pgid=pgid_holder[0])
            if not drain_task.done():
                drain_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await drain_task
    except asyncio.CancelledError:
        # The tool task itself was cancelled (Send now), not the parent
        # cancel event. Kill the child or it keeps running after the turn moves on.
        await stop_subagent_process(proc_holder[0], pgid=pgid_holder[0])
        if not drain_task.done():
            drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain_task
        raise
    finally:
        if cancel_wait is not None and not cancel_wait.done():
            cancel_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_wait


def _task_result_payload(
    *,
    errors: list[str],
    deltas: list[str],
    tool_call_count: int,
    tool_results: list[dict[str, str]],
    turn_complete: TurnComplete | None,
    exit_reason: str | None = None,
    scratch: Path,
    run_id: str,
    child_thread_id: str,
    subagent_type: str | None,
) -> dict[str, Any]:
    """Assemble the task tool JSON payload from drain accumulators."""
    usage_payload = None
    if turn_complete is not None:
        u = turn_complete.usage
        usage_payload = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cached_tokens": u.cached_tokens,
            "cost_usd": u.cost_usd,
            "duration_ms": u.duration_ms,
        }
    full_text = "".join(deltas).strip()
    ok = len(errors) == 0
    return {
        "ok": ok,
        "exit_reason": exit_reason or ("completed" if ok else "error"),
        "final_message": full_text,
        "tool_call_count": tool_call_count,
        "tool_results": tool_results[-10:],
        "errors": errors,
        "usage": usage_payload,
        # Overwritten by _tool_task when the caller declared expect_files. None means
        # "not asked" — never claim knowledge of artifacts nobody named.
        "artifact_exists": None,
        "artifacts": [],
        "scratch_dir": str(scratch),
        "run_id": run_id,
        "child_thread_id": child_thread_id,
        "subagent_type": subagent_type,
    }


async def _run_inline_subagent_with_progress(
    *,
    script: Path,
    envelope: SubagentEnvelope,
    scratch: Path,
    child_env: dict[str, str],
    timeout: float,
    ctx: TurnContext,
    call: ToolCall,
    run_id: str,
    child_thread_id: str,
    subagent_type: str | None,
    task: str,
    publisher: Any | None = None,
    request_id: str | None = None,
    cancelled: asyncio.Event | None = None,
    cancel_message: str | None = None,
    cancel_exit_reason: str = "cancelled",
) -> dict[str, Any]:
    """Spawn an inline subagent, forward nested SSE, always emit SubagentCompleted."""
    accum = _SubagentDrainAccum()
    proc_holder: list[asyncio.subprocess.Process | None] = [None]
    pgid_holder: list[int | None] = [None]
    fail_count: list[int] = [0]
    label = subagent_type or "subagent"
    pub = ctx.event_publisher if publisher is None else publisher
    rid = ctx.request_id if request_id is None else request_id
    cancel_event = ctx.cancelled if cancelled is None else cancelled
    cancel_text = _PARENT_CANCEL_TASK_ERR if cancel_message is None else cancel_message

    async def _subprocess_exec(*cmd: str | bytes) -> asyncio.subprocess.Process:
        env = dict(os.environ)
        env.update(child_env)
        env["PYTHONUNBUFFERED"] = "1"
        # Detach from the parent process group so timeout/cancel can killpg
        # descendants. A parent SIGKILL/crash will not reap this tree — inline
        # task has no subagent.pid reap path; those orphans are accepted.
        p = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            limit=SUBAGENT_STDOUT_LINE_LIMIT,
            start_new_session=SUPPORTS_PROCESS_GROUPS,
        )
        proc_holder[0] = p
        pgid_holder[0] = process_group_id(p.pid)
        if p.pid is not None:
            await run_fs(write_subagent_pid, scratch, p.pid)
        return p

    logger.info(
        "subagent spawn %s",
        kv(
            run_id=run_id,
            child_thread_id=child_thread_id,
            subagent_type=subagent_type or "",
            parent_call_id=call.call_id,
        ),
    )
    await safe_publish(
        pub,
        SubagentStarted(
            request_id=rid,
            parent_call_id=call.call_id,
            run_id=run_id,
            child_thread_id=child_thread_id,
            subagent_type=subagent_type,
            task=task,
            label=label,
        ),
        fail_count=fail_count,
        run_id=run_id,
    )
    coalescer = AssistantDeltaCoalescer(
        publisher=pub,
        correlation={
            "request_id": rid,
            "parent_call_id": call.call_id,
            "run_id": run_id,
            "child_thread_id": child_thread_id,
            "subagent_type": subagent_type,
        },
        fail_count=fail_count,
    )

    async def _on_event(evt: AgentEvent) -> None:
        await coalescer.handle(evt)

    async def _drain() -> None:
        async for evt in spawn_subagent(
            str(script),
            envelope,
            scratch_dir=scratch,
            subprocess_exec=_subprocess_exec,
            on_event=_on_event,
        ):
            accum.record(evt)

    drain_task = asyncio.create_task(_drain())
    payload: dict[str, Any] | None = None
    try:
        try:
            await _await_subagent_drain(
                drain_task=drain_task,
                cancelled=cancel_event,
                timeout=timeout,
                proc_holder=proc_holder,
                pgid_holder=pgid_holder,
                accum=accum,
                run_id=run_id,
                cancel_message=cancel_text,
                cancel_exit_reason=cancel_exit_reason,
            )
        finally:
            await coalescer.aclose()
        payload = accum.to_payload(
            scratch=scratch,
            run_id=run_id,
            child_thread_id=child_thread_id,
            subagent_type=subagent_type,
        )
    except Exception as exc:
        logger.warning(
            "subagent finalize failed %s",
            kv(run_id=run_id, error=str(exc)),
            exc_info=True,
        )
        if str(exc) not in accum.errors:
            accum.errors.append(str(exc))
        try:
            payload = accum.to_payload(
                scratch=scratch,
                run_id=run_id,
                child_thread_id=child_thread_id,
                subagent_type=subagent_type,
            )
        except Exception:
            payload = {
                "ok": False,
                "exit_reason": accum.exit_reason or "error",
                "final_message": "",
                "artifact_exists": None,
                "artifacts": [],
                "tool_call_count": accum.tool_call_count,
                "tool_results": accum.tool_results[-10:],
                "errors": list(accum.errors),
                "usage": None,
                "scratch_dir": str(scratch),
                "run_id": run_id,
                "child_thread_id": child_thread_id,
                "subagent_type": subagent_type,
            }
    finally:
        # Always emit a terminal event so the parent SSE UI cannot stick on "running".
        done = payload or {
            "ok": False,
            "exit_reason": accum.exit_reason or "error",
            "final_message": "",
            "errors": list(accum.errors) or ["task: subagent finalize failed"],
            "tool_call_count": accum.tool_call_count,
        }
        await safe_publish(
            pub,
            SubagentCompleted(
                request_id=rid,
                parent_call_id=call.call_id,
                run_id=run_id,
                child_thread_id=child_thread_id,
                subagent_type=subagent_type,
                ok=bool(done["ok"]),
                final_message=str(done.get("final_message") or ""),
                errors=list(done.get("errors") or accum.errors),
                tool_call_count=int(done.get("tool_call_count") or accum.tool_call_count),
            ),
            fail_count=fail_count,
            run_id=run_id,
        )

    assert payload is not None
    return payload


def _j(data: object) -> str:
    return json.dumps(data, ensure_ascii=False)


def _built_in_tool_error(
    error_kind: str,
    message: str,
    hint: str,
    details: dict[str, Any] | None = None,
) -> str:
    """JSON tool-error body for built-in tools (helps the model recover without MCP wrapping)."""
    payload: dict[str, Any] = {
        "ok": False,
        "error_kind": error_kind,
        "message": message,
        "hint": hint,
    }
    if details:
        payload["details"] = details
    return _j(payload)


def _task_background_and_context(args: dict[str, Any]) -> tuple[bool, str]:
    """Split ``background`` into the mode flag and the legacy context alias.

    A bool, or the strings true/false/1/0/yes/no/on/off, selects the mode.
    Any other string is the old ``background`` alias for ``context``.
    """
    raw = args.get("background")
    background = False
    legacy = ""
    if isinstance(raw, bool):
        background = raw
    elif isinstance(raw, str) and raw.strip():
        token = raw.strip().lower()
        if token in ("1", "true", "yes", "on"):
            background = True
        elif token in ("0", "false", "no", "off"):
            background = False
        else:
            legacy = raw.strip()
    context = args.get("context") or ""
    if not isinstance(context, str):
        context = str(context) if context else ""
    if not context and legacy:
        context = legacy
    return background, context


def _bool_arg(raw: object, *, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _read_ledger_error(problem: WriteProblem, key: str) -> str:
    """Policy envelope for an edit refused by the read-before-write ledger."""
    if problem == "read_before_write":
        message = f"{key} has not been read in this context; refusing to edit it blind."
        hint = f"Call read_file on {key}, then repeat the edit against what you read."
    else:
        message = f"{key} changed on disk since you last read it (a command, another process, or a compaction)."
        hint = f"Call read_file on {key} again, then redo the edit against its current content."
    return _built_in_tool_error("policy", message, hint, {"code": problem, "path": key})


# Credential broker phase 5.3: tool calls that can route a secret out of the
# process without ever touching the LLM provider (a shell command, a file
# write, a browser navigation/input, or an outbound web request) get their
# serialized arguments scanned before dispatch — a distinct control from the
# provider-egress scan in loop_hooks.py, which only sees text already headed
# to the provider.
_EGRESS_SCAN_FILE_WRITE_TOOLS = frozenset({"write_file", "replace_in_file", "apply_patch"})

# Every browser_* tool is scanned except this small read-only/no-exfil-path
# set (and the sealed browser_login/browser_passkey pair, which never see raw
# credential material — they take a grant-scoped username/origin, not a
# secret). An allowlist of "the browser tools that can leak" bit-rots the
# moment browser-mcp adds one; a denylist of "the ones that provably can't"
# does not.
_EGRESS_SCAN_BROWSER_EXEMPT = frozenset(
    {
        "browser_login",
        "browser_passkey",
        "browser_screenshot",
        "browser_get_elements",
        "browser_get_text",
        "browser_page_info",
        "browser_list_playbooks",
        "browser_read_playbook",
        "browser_read_tabs",
        "browser_tabs",
        "browser_wait_for",
        "browser_wait_idle",
        "browser_stop",
        "browser_switch_tab",
        "browser_close_tab",
        "browser_click_by_index",
        "browser_select_by_index",
        "browser_press_key",
        "browser_scroll",
    }
)


def _bare_tool_name(name: str, mcp: MCPClientPort) -> str:
    """Strips an MCP ``server__`` prefix, if any, so tool-identity checks are prefix-agnostic.

    Defensive against test doubles that implement only the subset of
    ``MCPClientPort`` a given test needs: this runs on every tool call, far
    more callers than originally exercised ``split_prefixed_tool``.
    """
    split = getattr(mcp, "split_prefixed_tool", None)
    if split is None:
        return name
    pair = split(name)
    return pair[1] if pair is not None else name


def _tool_needs_egress_scan(name: str, mcp: MCPClientPort) -> bool:
    if name == "run_command" or name in _EGRESS_SCAN_FILE_WRITE_TOOLS:
        return True
    bare = _bare_tool_name(name, mcp)
    if bare.startswith("web_"):
        return True
    return bare.startswith("browser_") and bare not in _EGRESS_SCAN_BROWSER_EXEMPT


_EGRESS_BLOCKED_TOOL_ERROR = _built_in_tool_error(
    "credential_egress_blocked",
    "This call's arguments contain a detected secret or canary and were refused before running.",
    "Do not retry with the same or an equivalent argument. If you need this credential to "
    "sign in, use browser_login or browser_passkey instead of handling it directly.",
)


async def _scan_tool_args_for_egress(
    name: str,
    args: dict[str, Any],
    *,
    mcp: MCPClientPort,
    ctx: TurnContext,
    scanner: SecretScanner | None = None,
) -> ToolExecutionResult | None:
    """Returns a denial result if `args` trip the scan; ``None`` to proceed normally."""
    if not _tool_needs_egress_scan(name, mcp):
        return None
    # SecretScanner.scan is synchronous urllib — off the event loop so one
    # slow /json/scan round trip can't stall every other in-flight turn.
    hits = await asyncio.to_thread((scanner or get_scanner()).scan, [_j(args)])
    if not hits:
        return None
    scan_kind: Literal["secret", "canary"] = (
        "canary" if any(h.kind == "canary" for h in hits) else "secret"
    )
    await safe_publish(
        ctx.event_publisher,
        CredentialEgressBlockedEvent(request_id=ctx.request_id, scan_kind=scan_kind),
        fail_count=[0],
        run_id="",
    )
    logger.warning(
        "tool argument egress blocked %s",
        kv(request_id=ctx.request_id, thread_id=ctx.thread_id, tool=name, scan_kind=scan_kind),
    )
    return ToolExecutionResult.err(_EGRESS_BLOCKED_TOOL_ERROR)


_RUNTIME_NO_IDENTICAL_RETRY_HINT = (
    "Do not retry identical arguments. Fix the underlying cause if you can act on it; "
    "otherwise stop and report the blocker. If a spill or partial_output_path is present, "
    "read_file that path before changing approach."
)
_TIMEOUT_NO_IDENTICAL_RETRY_HINT = (
    "Do not retry identical arguments and do not bump timeouts. "
    "If a spill or partial_output_path is present, read_file that path first; "
    "otherwise narrow scope or diagnose from the error."
)


def _incomplete_scan_envelope(
    exc: WorkspaceError,
    hint: str,
    valid_options: list[str],
) -> str:
    """Shared ok:false envelope when glob/grep cannot support absence conclusions."""
    details: dict[str, Any] = {}
    extra = getattr(exc, "details", None)
    if isinstance(extra, dict):
        details.update(extra)
    details["code"] = "incomplete_scan"
    details["valid_options"] = valid_options
    return _built_in_tool_error("incomplete_scan", str(exc), hint, details)


def _workspace_error_envelope(exc: WorkspaceError) -> str:
    code = getattr(exc, "code", "workspace_error")
    msg = str(exc)
    error_kind: Literal["validation", "policy", "runtime"] = "validation"
    if code == "path_needs_grant":
        # Distinct from a plain `..`/`~` mistake (invalid_path, below): this
        # path is syntactically fine and points somewhere real, outside the
        # workspace, with no grant covering it. The old hint here used to say
        # "rewrite it as a relative path" — which is exactly the nudge that
        # made copying the file into the workspace look like the sanctioned
        # recovery. There is no relative spelling of a file outside the
        # workspace; the only legitimate path forward is asking for access.
        error_kind = "policy"
        hint = (
            "This is outside your workspace and not (yet) granted. Do not copy, "
            "move, or symlink it into the workspace to get around this — that is "
            "a policy violation, not a workaround. If you need it, say so and ask "
            "the user for access to that folder; retrying with a rewritten path "
            "will not help."
        )
    elif code == "credential_denied":
        error_kind = "policy"
        hint = (
            "A folder grant does not unlock a credential file. Do not copy, move, "
            "or symlink it into the workspace to get around this."
        )
    elif code == "path_escape":
        hint = (
            "Use a path relative to the workspace root with no `..` or `~` "
            '(e.g. {"path": "README.md"}).'
        )
    elif code == "invalid_cwd":
        hint = (
            "cwd must be a directory inside the workspace. Omit cwd to run at the "
            "workspace root, or pass a relative path that does not climb out with `..`."
        )
    elif code == "invalid_path":
        if "unsupported home-directory form" in msg.lower():
            hint = (
                "Use `~` or `~/...` for your own home directory; `~user` forms are not supported."
            )
        else:
            hint = "Remove `..`, `~`, and leading `/`; use a repo-relative path."
    elif code == "not_a_directory":
        hint = (
            "That path is a file, not a directory. Use read_file or grep on the file, "
            "or pass its parent directory."
        )
    elif code == "missing_path":
        hint = 'Include a non-empty "path" argument (workspace-relative).'
    elif code == "write_outside_scope":
        hint = "Write only under the configured write scope, or ask the operator to adjust policy."
    elif code == "not_found":
        if msg.lower().startswith("not a directory"):
            hint = (
                "That directory does not exist. Check the path spelling, "
                "or inspect the parent directory with list_dir."
            )
        elif msg.startswith("Not found:"):
            hint = (
                "That path does not exist. Check the path spelling, "
                "or inspect the parent directory with list_dir or glob."
            )
        else:
            hint = "Create the file with write_file first, or fix the path spelling."
    elif code == "not_found_replace":
        hint = "Re-read the file and provide an exact unique old_string (or rely on fuzzy match with more context)."
    elif code == "ambiguous_replace":
        hint = "Widen old_string until unique, or set replace_all=true."
    elif code == "invalid_offset":
        hint = 'Use "offset" as a positive integer (1 = first line).'
    elif code == "invalid_file_glob":
        hint = (
            'Pass a valid filename glob such as "*.py" or "*.{ts,tsx}", '
            "or a list of globs; fix unbalanced braces."
        )
    elif code in ("write_failed", "glob_failed", "delete_failed"):
        hint = "Check disk permissions and path; retry after fixing the underlying issue."
    else:
        hint = "Fix the path or arguments per read_file/write_file rules, then retry once."
    return _built_in_tool_error(error_kind, msg, hint, {"code": code})


def _run_command_parse_envelope(exc: ValueError) -> str:
    return _built_in_tool_error(
        "validation",
        str(exc),
        'Use a non-empty argv list, e.g. {"argv": ["git", "--version"]} '
        'or {"command": "git", "args": ["--version"]}.',
        {"example": {"argv": ["git", "--version"]}},
    )


def _coerce_int(val: object | None, default: int | None = None) -> int | None:
    if val is None:
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.lstrip("-").isdigit():
            return int(s)
    return default


def _inject_subagent_traceparent() -> str | None:
    try:
        from monkeybot.observability.propagation import inject_traceparent
    except ImportError:
        return None
    carrier: dict[str, str] = {}
    inject_traceparent(carrier)
    return carrier.get("traceparent")


def _str_arg(args: dict[str, Any], *keys: str) -> str | None:
    for k in keys:
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _expanded_grants(grants: Iterable[str]) -> list[Path]:
    """Granted folders as resolved absolute paths; unexpandable entries are dropped."""
    out: list[Path] = []
    for grant in grants:
        with contextlib.suppress(OSError, WorkspaceError):
            out.append(expand_user_path(str(grant)))
    return list(dict.fromkeys(out))


class CoreToolExecutor(ToolExecutorPort):
    """Executes built-in tools and delegates ``server__tool`` calls to :class:`MCPClient`."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        memory: MemorySubsystem | None,
        skills_path: Path,
        artifacts_path: Path | None = None,
        mcp: MCPClientPort,
        terminal: TerminalExecutor | SandboxExecutor | None = None,
        extra_tools: Sequence[CustomTool] | None = None,
        run_command_allowed_commands: list[str] | tuple[str, ...] | None = None,
        run_command_allowed_path_prefixes: list[str] | tuple[str, ...] | None = None,
        attachment_store: AttachmentStore | None = None,
        run_store: RunStore | None = None,
        scheduled_loop_store: ScheduledLoopStore | None = None,
        subagent_registry: dict[str, SubagentConfig] | None = None,
        subagent_supervisor: Any | None = None,
        loops_registry: LoopsToolRegistry | None = None,
        config: RuntimeConfig | None = None,
        grants_path: Path | None = None,
        read_ledger: FileReadLedger | None = None,
        completion_verifier: CompletionVerifier | None = None,
        session_jobs: SessionJobs | None = None,
        sandbox_session: Any | None = None,
        diagnostics: DiagnosticsService | None = None,
    ) -> None:
        ws_settings = workspace_settings_from_config()
        self._skills_path = Path(skills_path).resolve()
        self._artifacts_path = (
            Path(artifacts_path).resolve() if artifacts_path is not None else None
        )
        self._workspace = WorkspaceFileService(
            Path(workspace_root).resolve(),
            settings=ws_settings,
            skills_root=self._skills_path,
            artifacts_root=self._artifacts_path,
            allow_home_reads=True,
        )
        self._memory = memory
        self._mcp = mcp
        # Coding mode only: with a ledger, edits require a prior read of the same bytes.
        self._read_ledger = read_ledger
        self._attachment_store = attachment_store
        self._run_store = run_store
        self._scheduled_loop_store = scheduled_loop_store
        self._completion_verifier = completion_verifier or AuditOnlyVerifier()
        self._loops_registry = loops_registry if loops_registry is not None else LoopsToolRegistry()
        self._subagent_registry = dict(subagent_registry or {})
        self._subagent_supervisor = subagent_supervisor
        self._config = config
        if diagnostics is not None:
            self._diagnostics: DiagnosticsService | None = diagnostics
        else:
            coding_cfg = getattr(config, "coding", None)
            diag_cfg = getattr(coding_cfg, "diagnostics", None)
            if diag_cfg is not None and getattr(diag_cfg, "enabled", False):
                self._diagnostics = DiagnosticsService(
                    diag_cfg,
                    sandbox_enabled=SandboxConfig.from_env(config).enabled,
                )
            else:
                self._diagnostics = None
        self._terminal: TerminalExecutor | SandboxExecutor
        self._host_terminal: TerminalExecutor | None = None
        # Set when this turn's shell uses the session job table, host or sandbox.
        self._session_jobs: SessionJobs | None = None
        self._sandbox_session = sandbox_session
        if terminal is not None:
            cmds = tuple(terminal.allowed_commands)
            paths = tuple(terminal.allowed_path_prefixes)
        else:
            cmds = (
                tuple(run_command_allowed_commands)
                if run_command_allowed_commands is not None
                else tuple(ALLOWED_COMMANDS)
            )
            paths = (
                tuple(run_command_allowed_path_prefixes)
                if run_command_allowed_path_prefixes is not None
                else tuple(ALLOWED_PATHS)
            )
        # None preserves an injected TerminalExecutor's hidden_paths via
        # restricted(); only memory-off supplies an explicit override.
        hidden_paths: tuple[Path, ...] | None = None
        if self._memory is None:
            # Memory off is a capability decision, so it applies to whatever
            # executor ends up running commands, including an injected one.
            hidden_paths = memory_hidden_paths(self._workspace.repo_root)
            paths = tuple(
                path
                for path in paths
                if not self._under_hidden_path(
                    (self._workspace.repo_root / path).resolve(), hidden_paths
                )
            )
            cmds = tuple(cmd for cmd in cmds if cmd != "mempalace")
        if terminal is None:
            # Allow absolute argv paths under the resolved skills root (``skills/...``
            # argv is mapped onto it; scripts live outside the workspace cwd).
            skills = str(self._skills_path)
            extra = [skills, f"{skills}/"]
            if run_command_allowed_path_prefixes is None:
                # Built-in defaults only: the agent's own ``tests``/``src`` trees (relative
                # or absolute). ``_validate_paths`` still resolves them, so ``../memory``
                # and symlink escapes stay outside, and ``.env``/config stay unreachable.
                # A configured allowlist is the operator's call and is not widened.
                root = str(self._workspace.repo_root)
                extra += ["./tests/", "./src/", f"{root}/tests/", f"{root}/src/"]
            paths = tuple(dict.fromkeys((*paths, *extra)))
        self._run_cmd_allowed_commands = cmds
        self._run_cmd_allowed_paths = paths
        _job_cfg = SandboxConfig.from_env(self._config)
        self._await_default_wait = _job_cfg.await_default_wait_seconds
        self._await_max_wait = _job_cfg.await_max_wait_seconds
        self._max_job_seconds = _job_cfg.max_job_seconds
        if terminal is not None:
            self._terminal = (
                terminal.restricted(
                    allowed_commands=cmds,
                    allowed_path_prefixes=paths,
                    hidden_paths=hidden_paths,
                    workspace_root=self._workspace.repo_root,
                )
                if isinstance(terminal, TerminalExecutor)
                else terminal
            )
        else:
            _scfg = _job_cfg
            if _scfg.enabled:
                self._terminal = SandboxExecutor(
                    _scfg,
                    workspace_root,
                    skills_path=self._skills_path,
                    artifacts_path=self._artifacts_path,
                    allowed_commands=cmds,
                    allowed_path_prefixes=paths,
                    session=sandbox_session,
                    jobs=session_jobs,
                )
                if session_jobs is not None:
                    self._session_jobs = session_jobs
            else:
                self._terminal = TerminalExecutor(
                    allowed_commands=cmds,
                    allowed_path_prefixes=paths,
                    hidden_paths=hidden_paths,
                    workspace_root=self._workspace.repo_root,
                    max_background_jobs=_job_cfg.max_background_jobs,
                    max_job_seconds=_job_cfg.max_job_seconds,
                    jobs=session_jobs,
                )
                if session_jobs is not None:
                    self._session_jobs = session_jobs
        if isinstance(self._terminal, TerminalExecutor):
            self._terminal.configure_background_limits(
                max_jobs=_job_cfg.max_background_jobs,
                max_job_seconds=_job_cfg.max_job_seconds,
            )
        if isinstance(self._terminal, SandboxExecutor):
            # The palace is deliberately not mounted into the sandbox, so
            # authorized memory reads need a host terminal regardless of
            # whether the sandbox was auto-created or injected.
            self._host_terminal = TerminalExecutor(
                allowed_commands=cmds,
                allowed_path_prefixes=paths,
                hidden_paths=hidden_paths,
                workspace_root=self._workspace.repo_root,
                max_background_jobs=_job_cfg.max_background_jobs,
                max_job_seconds=_job_cfg.max_job_seconds,
            )
        self._grants_cache = GrantStoreCache(grants_path) if grants_path is not None else None
        self._extra_tools: dict[str, Any] = {ct.tool_def.name: ct for ct in (extra_tools or [])}

    @staticmethod
    def _under_hidden_path(candidate: Path, hidden_paths: Sequence[Path]) -> bool:
        return any(candidate == root or root in candidate.parents for root in hidden_paths)

    @property
    def mcp(self) -> MCPClientPort:
        """MCP client used for built-in MCP tools and ``server__tool`` dispatch."""
        return self._mcp

    @property
    def loops_advertised(self) -> bool:
        """Whether scheduled-loop lifecycle tools are advertised to the model."""
        return self._loops_registry.advertised

    @property
    def loops_registry(self) -> LoopsToolRegistry:
        """Shared progressive-loop advertisement registry (process-scoped when wired by gateway)."""
        return self._loops_registry

    def _run_command_security_envelope(self, exc: SecurityError) -> str:
        raw = str(exc)
        if raw.startswith("Command '") and "not allowed" in raw:
            return _built_in_tool_error(
                "policy",
                raw,
                "Pick a binary from the harness allowlist (run_command); do not retry the same command name.",
                {
                    "example_argv": ["git", "--version"],
                    "allowed_commands": list(self._run_cmd_allowed_commands),
                },
            )
        if raw.startswith("Path '") and "not allowed" in raw:
            return _built_in_tool_error(
                "policy",
                raw,
                "Arguments starting with ./ or / must use an allowed prefix (see harness Runtime paths / run_command); change the path, then retry.",
                {
                    "example_argv": ["grep", "pattern", "./skills/SKILL.md"],
                    "allowed_path_prefixes": list(self._run_cmd_allowed_paths),
                },
            )
        return _built_in_tool_error(
            "policy",
            raw,
            "Adjust the shell invocation to satisfy run_command policy (see harness), then retry once.",
            {},
        )

    def running_background_jobs(self) -> list[Any]:
        """Turn-owned jobs still running.

        A session job table outlives the turn, so those jobs are not listed.
        The turn-end nudge only exists to stop a finish that would kill a job
        this turn owns.
        """
        jobs: list[Any] = []
        for executor in (self._terminal, self._host_terminal):
            if getattr(executor, "jobs_survive_turn", False):
                continue
            running = getattr(executor, "running_jobs", None)
            if running is None:
                continue
            jobs.extend(running())
        return jobs

    def _job_scope_phrase(self, executor: object) -> str:
        if getattr(executor, "jobs_survive_turn", False):
            return "in this session"
        return "in this turn"

    def _mark_job_awaited(self, executor: object, job_id: str) -> None:
        mark = getattr(executor, "mark_job_awaited", None)
        if callable(mark):
            mark(job_id)

    def _executor_for_job(self, job_id: str) -> BackgroundCommandExecutor:
        for executor in (self._terminal, self._host_terminal):
            if executor is None:
                continue
            has_job = getattr(executor, "has_job", None)
            if has_job is not None and has_job(job_id):
                return executor
        return self._terminal

    async def aclose(self) -> list[Any]:
        """Release shell executors. Returns background jobs killed at turn end."""
        killed: list[Any] = []
        for executor in (self._terminal, self._host_terminal):
            if executor is None:
                continue
            result = await executor.aclose()
            if isinstance(result, list):
                killed.extend(result)
        if killed:
            logger.warning(
                "killed background jobs at turn end %s",
                kv(jobs=[getattr(job, "job_id", "") for job in killed]),
            )
        return killed

    def _ws(self) -> WorkspaceFileService:
        """Workspace for this call: the per-call snapshot on a worker, else the shared one."""
        current = _CALL_WORKSPACE.get()
        return self._workspace if current is None else current

    def _workspace_for_call(self, name: str, ctx: TurnContext) -> WorkspaceFileService:
        """Granted read roots for this call, without mutating the shared service.

        Read tools run concurrently, and each must keep the roots it started
        with. A later call that drops a grant builds its own copy; it does not
        clear the copy a scan is already walking. Tools that do not take path
        grants share the executor's service, which has no extra roots.
        """
        if name not in PATH_GRANT_TOOLS | WRITE_PATH_GRANT_TOOLS:
            return self._workspace
        read_roots: set[str] = set(ctx.turn_path_grants)
        write_roots: set[str] = set(ctx.turn_write_path_grants)
        if self._grants_cache is not None:
            for grant in self._grants_cache.get().paths:
                read_roots.add(grant.path)
                if grant.mode == "write":
                    write_roots.add(grant.path)
        read_roots |= write_roots
        return self._workspace.with_read_roots(read_roots, write_roots=write_roots)

    async def _off_loop(
        self,
        fn: Callable[..., Any],
        *args: Any,
        workspace: WorkspaceFileService,
        cancel: FsCancel,
        **kwargs: Any,
    ) -> Any:
        """Run ``fn`` on the file-tool pool, with ``workspace`` visible as :meth:`_ws`."""

        def _invoke() -> Any:
            token = _CALL_WORKSPACE.set(workspace)
            try:
                return fn(*args, **kwargs)
            finally:
                _CALL_WORKSPACE.reset(token)

        return await run_fs(_invoke, cancel=cancel)

    async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
        name = call.name
        args: dict[str, Any] = dict(call.args)
        workspace = self._workspace_for_call(name, ctx)
        cancel = FsCancel()
        egress_denial = await _scan_tool_args_for_egress(name, args, mcp=self._mcp, ctx=ctx)
        if egress_denial is not None:
            return egress_denial
        result_text: str | None = None
        err_text: str | None = None
        handler = _tool_handler_kind(name, mcp=self._mcp, extra_tools=self._extra_tools)
        logger.debug(
            "tool dispatch %s",
            kv(
                request_id=ctx.request_id,
                thread_id=ctx.thread_id,
                tool=name,
                call_id=call.call_id,
                handler=handler,
            ),
        )

        preimages = (
            await self._off_loop(
                capture_preimages,
                workspace,
                name,
                args,
                workspace=workspace,
                cancel=cancel,
            )
            if name in ("write_file", "replace_in_file", "apply_patch")
            else []
        )
        try:
            if name == "load_file":
                loaded = await self._off_loop(
                    self._tool_load_file, args, ctx, workspace=workspace, cancel=cancel
                )
                return cast(ToolExecutionResult, loaded)
            if name == "read_file":
                mcp_skill = _match_mcp_skill_path(_str_arg(args, "path", "file_path", "file"), ctx)
                if mcp_skill is not None:
                    return await self._tool_read_mcp_skill(mcp_skill, ctx)
                result_text, err_text = await self._off_loop(
                    self._tool_read_file, args, ctx, workspace=workspace, cancel=cancel
                )
            elif name == "write_file":
                result_text, err_text = await self._off_loop(
                    self._tool_write_file, args, workspace=workspace, cancel=cancel
                )
            elif name == "replace_in_file":
                result_text, err_text = await self._off_loop(
                    self._tool_replace_in_file, args, workspace=workspace, cancel=cancel
                )
            elif name == "glob":
                result_text, err_text = await self._off_loop(
                    self._tool_glob, args, workspace=workspace, cancel=cancel
                )
            elif name == "grep":
                result_text, err_text = await self._off_loop(
                    self._tool_grep, args, workspace=workspace, cancel=cancel
                )
            elif name == "list_dir":
                result_text, err_text = await self._off_loop(
                    self._tool_list_dir, args, workspace=workspace, cancel=cancel
                )
            elif name == "apply_patch":
                result_text, err_text = await self._off_loop(
                    self._tool_apply_patch, args, workspace=workspace, cancel=cancel
                )
            elif name == "list_skills":
                result_text, err_text = self._tool_list_skills(ctx)
            elif name == "task":
                result_text, err_text = await self._tool_task(call, ctx)
            elif name == "await_task":
                result_text, err_text = await self._tool_await_task(args, ctx)
            elif name == "kill_task":
                result_text, err_text = await self._tool_kill_task(args, ctx)
            elif name == "memory_search":
                result_text, err_text = await self._tool_memory_search(args, call=call, ctx=ctx)
            elif name == "run_command":
                result_text, err_text = await self._tool_run_command(args, call=call, ctx=ctx)
            elif name == "await_command":
                result_text, err_text = await self._tool_await_command(args)
            elif name == "kill_command":
                result_text, err_text = await self._tool_kill_command(args)
            elif name == "enable_mcp":
                result_text, err_text = await self._tool_enable_mcp(args, ctx)
            elif name == "disable_mcp":
                result_text, err_text = await self._tool_disable_mcp(args)
            elif name == "enable_loops":
                result_text, err_text = await self._tool_enable_loops()
            elif name == "disable_loops":
                result_text, err_text = await self._tool_disable_loops()
            elif name == "list_mcp_resources":
                result_text, err_text = await self._tool_list_mcp_resources(args, ctx)
            elif name == "read_mcp_resource":
                result_text, err_text = await self._tool_read_mcp_resource(args, ctx)
            elif name == "list_mcp_prompts":
                result_text, err_text = await self._tool_list_mcp_prompts(args, ctx)
            elif name == "get_mcp_prompt":
                result_text, err_text = await self._tool_get_mcp_prompt(args, ctx)
            elif name == "start_loop":
                result_text, err_text = await self._tool_start_loop(args, ctx)
            elif name == "loop_status":
                result_text, err_text = await self._tool_loop_status(args)
            elif name == "pause_loop":
                result_text, err_text = await self._tool_pause_loop(args)
            elif name == "resume_loop":
                result_text, err_text = await self._tool_resume_loop(args)
            elif name == "stop_loop":
                result_text, err_text = await self._tool_stop_loop(args)
            elif name == "create_goal":
                result_text, err_text = await self._tool_create_goal(args, ctx)
            elif name == "update_goal":
                result_text, err_text = await self._tool_update_goal(args, ctx)
            elif name == "ask_user":
                result_text, err_text = await self._tool_ask_user(args, call, ctx)
            elif name in self._extra_tools:
                try:
                    raw = await self._extra_tools[name].execute(args)
                    if isinstance(raw, ToolExecutionResult):
                        return raw
                    result_text = raw
                    err_text = None
                except Exception as exc:
                    logger.warning(
                        "tool handler failed %s",
                        kv(
                            request_id=ctx.request_id,
                            thread_id=ctx.thread_id,
                            tool=name,
                            call_id=call.call_id,
                            handler="extra",
                        ),
                        exc_info=True,
                    )
                    result_text, err_text = (
                        None,
                        _built_in_tool_error(
                            "runtime",
                            str(exc),
                            _RUNTIME_NO_IDENTICAL_RETRY_HINT,
                            {"tool": name},
                        ),
                    )
            else:
                mcp_pair = self._mcp.split_prefixed_tool(name)
                if mcp_pair is not None:
                    server_name, tool_name = mcp_pair
                    hidden = _hidden_mcp_server_error(ctx, server_name)
                    if hidden is not None:
                        result_text, err_text = None, hidden
                    else:
                        try:
                            text = await self._mcp.call_tool(
                                server_name, tool_name, args, meta=_mcp_call_meta(ctx)
                            )
                            result_text, err_text = text, None
                            _record_mcp_use(ctx, server_name)
                        except MCPServerNotConnectedError as exc:
                            result_text, err_text = None, str(exc)
                else:
                    result_text, err_text = (
                        None,
                        _built_in_tool_error(
                            "runtime",
                            f"unknown tool: {name}",
                            "Use a tool from the active tool list for this turn.",
                            {"tool": name},
                        ),
                    )
        except WorkspaceError as exc:
            result_text, err_text = None, _workspace_error_envelope(exc)
        except MCPDiagnosticError as exc:
            result_text, err_text = None, str(exc)
        except MCPConnectionError as exc:
            result_text, err_text = None, str(exc)
        except SecurityError as exc:
            result_text, err_text = None, self._run_command_security_envelope(exc)
        except TimeoutError as exc:
            result_text, err_text = (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    _TIMEOUT_NO_IDENTICAL_RETRY_HINT,
                    {"tool": name},
                ),
            )
        except (ValueError, TypeError, OSError) as exc:
            result_text, err_text = (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    _RUNTIME_NO_IDENTICAL_RETRY_HINT,
                    {"tool": name},
                ),
            )
        except Exception as exc:
            logger.exception("tool %s failed", name)
            result_text, err_text = (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    "If this persists, stop retrying the same tool call and report the error.",
                    {"tool": name},
                ),
            )

        if (
            err_text is None
            and result_text is not None
            and self._diagnostics is not None
            and self._diagnostics.enabled
            and name in ("write_file", "replace_in_file", "apply_patch")
        ):
            result_text = await self._attach_post_edit_diagnostics(
                name=name,
                args=args,
                result_text=result_text,
                workspace=workspace,
                cancel=cancel,
            )

        if err_text is None and result_text is not None:
            skip_sanitize = skip_tool_result_sanitize(name)
            budgets = spill_budgets_from_window(ctx.context_window_tokens)
            should_spill = (
                name not in _SPILL_SKIP_TOOLS and len(result_text) >= budgets.spill_threshold
            )
            if should_spill:
                result_text = await run_fs(
                    write_spill_with_inventory,
                    result_text,
                    self._workspace.repo_root,
                    ctx.session_id,
                    call.call_id,
                    cancel=cancel,
                    tool_name=name,
                    inline_budget=budgets.inline_budget,
                )
                if not skip_sanitize:
                    result_text = sanitize_tool_result_text(result_text)
            else:
                if not skip_sanitize:
                    result_text = sanitize_tool_result_text(result_text)
                # Floor at spill_threshold so sub-threshold results are never
                # truncated without a spill file; read_file floors at read budget.
                hard_cap = budgets.inline_hard_cap
                if name == "read_file":
                    hard_cap = max(hard_cap, budgets.spill_read_budget)
                result_text = cap_tool_result_text(result_text, max_chars=hard_cap)

        if err_text is not None:
            return ToolExecutionResult.err(err_text)
        result = ToolExecutionResult.ok_text(result_text or "")
        if preimages:
            records = await self._off_loop(
                commit_file_changes,
                workspace,
                preimages,
                workspace=workspace,
                cancel=cancel,
                session_id=ctx.session_id,
                request_id=ctx.request_id,
                call_id=call.call_id,
            )
            if records:
                result = replace(result, file_changes=records)
        return result

    async def _attach_post_edit_diagnostics(
        self,
        *,
        name: str,
        args: dict[str, Any],
        result_text: str,
        workspace: WorkspaceFileService,
        cancel: FsCancel,
    ) -> str:
        """Attach inline post-edit diagnostics to a successful write/edit/patch payload."""
        svc = self._diagnostics
        if svc is None or not svc.enabled:
            return result_text
        try:
            payload = json.loads(result_text)
        except ValueError:
            return result_text
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return result_text
        touched: list[str] = []
        if name in ("write_file", "replace_in_file"):
            p = payload.get("path") or _str_arg(args, "path", "file_path", "file")
            if isinstance(p, str) and p.strip():
                touched.append(p.strip())
        elif name == "apply_patch":
            files = payload.get("files")
            if isinstance(files, list):
                for entry in files:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get("action") == "delete":
                        continue
                    p = entry.get("path")
                    if isinstance(p, str) and p.strip():
                        touched.append(p.strip())
        if not touched:
            return result_text
        try:
            report = await svc.check_files(
                touched,
                workspace=workspace,
                cancel=cancel,
                sandbox_enabled=isinstance(self._terminal, SandboxExecutor),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("post-edit diagnostics attachment skipped", exc_info=True)
            return result_text
        if not report.items:
            return result_text
        payload["diagnostics"] = [item.to_dict() for item in report.items]
        payload["diagnostics_summary"] = report.summary()
        if report.truncated:
            payload["diagnostics_truncated"] = True
        return _j(payload)

    def _tool_load_file(self, args: dict[str, Any], ctx: TurnContext) -> ToolExecutionResult:
        attachment_id = _str_arg(args, "attachment_id", "id")
        path = _str_arg(args, "path", "file_path", "file")
        if attachment_id and path:
            return ToolExecutionResult.err(
                "load_file accepts either attachment_id or path, not both"
            )
        if attachment_id:
            return self._load_file_from_attachment(attachment_id, ctx)
        if path:
            return self._load_file_from_path(path, ctx)
        return ToolExecutionResult.err("load_file requires attachment_id or path")

    @staticmethod
    def _media_result(raw: bytes, mime: str, meta: dict[str, object]) -> ToolExecutionResult:
        if mime in IMAGE_MIME_TYPES:
            try:
                preview_bytes, preview_mime = make_provider_preview(raw, mime)
            except ImagePreviewError as exc:
                return ToolExecutionResult.err(f"Could not prepare image for the provider: {exc}")
            data_b64 = base64.b64encode(preview_bytes).decode("ascii")
            preview_meta = provider_preview_metadata(
                meta,
                original_mime=mime,
                preview_mime=preview_mime,
            )
            return ToolExecutionResult.ok_blocks(
                [Image(mime_type=preview_mime, data=data_b64, metadata=preview_meta)]
            )
        data_b64 = base64.b64encode(raw).decode("ascii")
        return ToolExecutionResult.ok_blocks([File(mime_type=mime, data=data_b64, metadata=meta)])

    def _load_file_from_attachment(
        self, attachment_id: str, ctx: TurnContext
    ) -> ToolExecutionResult:
        if self._attachment_store is None:
            return ToolExecutionResult.err("Attachments are not enabled for this session")
        if not self._attachment_store.exists(ctx.session_id, attachment_id):
            return ToolExecutionResult.err(f"Unknown attachment_id: {attachment_id}")
        try:
            raw, mime, filename = self._attachment_store.read(ctx.session_id, attachment_id)
        except FileNotFoundError:
            return ToolExecutionResult.err(
                f"Attachment {attachment_id} expired or removed; ask user to re-upload"
            )
        meta: dict[str, object] = {
            "attachment_id": attachment_id,
            "filename": filename,
            "path": attachment_workspace_path(ctx.session_id, attachment_id),
        }
        return self._media_result(raw, mime, meta)

    def _load_file_from_path(self, path: str, ctx: TurnContext) -> ToolExecutionResult:
        try:
            fp = self._ws().resolve_read_path(path, label="path")
        except WorkspaceError as exc:
            return ToolExecutionResult.err(_workspace_error_envelope(exc))
        if not fp.is_file():
            return ToolExecutionResult.err(f"Not a file: {path}")
        try:
            raw = fp.read_bytes()
        except OSError as exc:
            return ToolExecutionResult.err(f"Failed to read file at {path}: {exc}")

        mime = sniff_mime(raw[:512])
        if mime is None:
            ext_map = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".webp": "image/webp",
                ".pdf": "application/pdf",
            }
            mime = ext_map.get(fp.suffix.lower())
        if mime is None or mime == "text/plain" or mime not in ALLOWED_MIME_TYPES:
            return ToolExecutionResult.err(
                "load_file supports images (png/jpeg/gif/webp) and PDF only; "
                f"got {mime or 'unknown'}. For text files use read_file."
            )

        max_bytes = max_image_bytes() if mime in IMAGE_MIME_TYPES else max_pdf_bytes()
        if len(raw) > max_bytes:
            return ToolExecutionResult.err(
                f"File too large ({len(raw)} bytes); max for {mime} is {max_bytes}"
            )

        filename = fp.name
        meta: dict[str, object] = {"filename": filename, "path": path}
        if self._attachment_store is not None:
            try:
                stored = self._attachment_store.save(
                    ctx.session_id,
                    data=raw,
                    mime_type=mime,
                    filename=filename,
                )
                meta["attachment_id"] = stored.attachment_id
            except Exception:
                logger.warning(
                    "load_file attachment save failed %s",
                    kv(
                        request_id=ctx.request_id,
                        thread_id=ctx.thread_id,
                        path=path,
                    ),
                    exc_info=True,
                )

        return self._media_result(raw, mime, meta)

    def _tool_read_file(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        path = _str_arg(args, "path", "file_path", "file")
        if not path:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "read_file requires a path argument.",
                    'Pass a workspace-relative path, e.g. {"path": "README.md"}.',
                    {"field": "path", "example": {"path": "README.md"}},
                ),
            )
        offset = _coerce_int(args.get("offset"), 1) or 1
        limit = _coerce_int(args.get("limit"), None)
        budgets = spill_budgets_from_window(ctx.context_window_tokens)
        # Budget content before JSON encoding (~10% headroom for escaping/envelope).
        max_chars = max(1, int(budgets.spill_read_budget * 0.9))
        spill_path = _is_under_spill_path(self._ws().repo_root, path)
        try:
            payload = self._ws().read_file(
                path,
                offset=offset,
                limit=limit,
                max_chars=max_chars,
                apply_default_limit=not spill_path,
            )
            self._note_read(path)
            return (_j(payload), None)
        except WorkspaceError as exc:
            return (None, _workspace_error_envelope(exc))

    def _tool_write_file(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        path = _str_arg(args, "path", "file_path", "file")
        if not path:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "write_file requires a path argument.",
                    'Pass path and content, e.g. {"path": "README.md", "content": "..."}.',
                    {"field": "path", "example": {"path": "README.md", "content": ""}},
                ),
            )
        content = args.get("content")
        if content is None:
            content = args.get("body", "")
        if not isinstance(content, str):
            content = str(content)
        guard = self._edit_guard(path)
        if guard is not None:
            return (None, guard)
        try:
            payload = self._ws().write_file(path, content)
            self._note_write(path)
            return (_j(payload), None)
        except WorkspaceError as exc:
            return (None, _workspace_error_envelope(exc))

    def _tool_replace_in_file(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        path = _str_arg(args, "path", "file_path", "file")
        if not path:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "replace_in_file requires a path argument.",
                    'Pass path, old_string, and new_string, e.g. {"path": "README.md", "old_string": "a", "new_string": "b"}.',
                    {
                        "field": "path",
                        "example": {
                            "path": "README.md",
                            "old_string": "old",
                            "new_string": "new",
                        },
                    },
                ),
            )
        old_string = args.get("old_string")
        if old_string is None:
            old_string = args.get("old", "")
        if not isinstance(old_string, str):
            old_string = str(old_string)
        new_string = args.get("new_string")
        if new_string is None:
            new_string = args.get("new", "")
        if not isinstance(new_string, str):
            new_string = str(new_string)
        replace_all = args.get("replace_all", False)
        if not isinstance(replace_all, bool):
            replace_all = str(replace_all).strip().lower() in ("1", "true", "yes", "on")
        guard = self._edit_guard(path)
        if guard is not None:
            return (None, guard)
        try:
            payload = self._ws().replace_in_file(
                path, old_string, new_string, replace_all=replace_all
            )
            self._note_write(path)
            return (_j(payload), None)
        except WorkspaceError as exc:
            return (None, _workspace_error_envelope(exc))

    def _ledger_key(self, path: str) -> tuple[str, Path] | None:
        """Ledger key and physical path for a writable workspace path, or ``None`` if invalid."""
        try:
            fp = self._ws().require_writable_path(path)
            return self._ws().repo_rel(fp), fp
        except WorkspaceError:
            return None

    def _note_read(self, path: str) -> None:
        ledger = self._read_ledger
        if ledger is None:
            return
        try:
            fp = self._ws().resolve_read_path(path)
            key = self._ws().repo_rel(fp)
        except WorkspaceError:
            return
        ledger.record_read(key, stamp_of(fp))

    def _note_write(self, path: str) -> None:
        ledger = self._read_ledger
        keyed = self._ledger_key(path) if ledger is not None else None
        if ledger is not None and keyed is not None:
            ledger.record_write(keyed[0], stamp_of(keyed[1]))

    def _note_forgotten(self, path: str) -> None:
        keyed = self._ledger_key(path) if self._read_ledger is not None else None
        if self._read_ledger is not None and keyed is not None:
            self._read_ledger.forget(keyed[0])

    def _edit_guard(self, path: str) -> str | None:
        """Error envelope when an edit to existing ``path`` breaks the read-before-write rule."""
        ledger = self._read_ledger
        if ledger is None:
            return None
        keyed = self._ledger_key(path)
        if keyed is None or not keyed[1].is_file():
            return None  # invalid path or a new file: the tool reports / allows it itself
        key, fp = keyed
        problem = ledger.check_write(key, stamp_of(fp))
        return None if problem is None else _read_ledger_error(problem, key)

    def _tool_list_dir(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        path = _str_arg(args, "path", "root", "dir") or "."
        try:
            entries = self._ws().list_directory(path)
        except WorkspaceError as exc:
            return (None, _workspace_error_envelope(exc))
        shown = entries[:_LIST_DIR_MAX_ENTRIES]
        payload: dict[str, Any] = {
            "ok": True,
            "path": path,
            "dirs": [e["name"] for e in shown if e["kind"] == "dir"],
            "files": [e["name"] for e in shown if e["kind"] == "file"],
            "count": len(entries),
            "truncated": len(entries) > len(shown),
        }
        return (_j(payload), None)

    def _tool_glob(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        pattern = _str_arg(args, "pattern", "glob")
        if not pattern:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "glob requires a pattern argument.",
                    'Pass a glob pattern, e.g. {"pattern": "**/*.html"}.',
                    {"field": "pattern", "example": {"pattern": "**/*.md"}},
                ),
            )
        root = _str_arg(args, "root")
        files_only = _bool_arg(args.get("files_only"), default=True)
        try:
            payload = self._ws().glob_paths(pattern, root=root, files_only=files_only)
            return (_j(payload), None)
        except WorkspaceError as exc:
            if getattr(exc, "code", None) == "incomplete_scan":
                return (
                    None,
                    _incomplete_scan_envelope(
                        exc,
                        "This result cannot be used to conclude absence. Narrow `root` or "
                        "tighten `pattern`, then retry. Partial paths (if any) are in "
                        "details.partial_paths — inspect those before re-issuing.",
                        [
                            "narrow root to a subdirectory",
                            "use a tighter pattern (e.g. src/**/*.py instead of **/*)",
                            "search for a specific filename instead of listing everything",
                        ],
                    ),
                )
            return (None, _workspace_error_envelope(exc))

    def _tool_grep(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        pattern = _str_arg(args, "pattern", "regex", "query")
        if not pattern:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "grep requires a pattern argument.",
                    'Pass a regex pattern, e.g. {"pattern": "TODO", "file_glob": "*.py"}.',
                    {"field": "pattern", "example": {"pattern": "def main", "file_glob": "*.py"}},
                ),
            )
        root = _str_arg(args, "root", "path")
        ignore_case = args.get("ignore_case", False)
        if not isinstance(ignore_case, bool):
            ignore_case = str(ignore_case).strip().lower() in ("1", "true", "yes", "on")
        file_glob_raw = args.get("file_glob")
        if file_glob_raw is None:
            file_glob_raw = args.get("include")
        if file_glob_raw is None:
            file_glob_raw = args.get("glob")
        file_glob: str | list[str] | None
        if isinstance(file_glob_raw, list):
            file_glob = [str(x) for x in file_glob_raw]
        elif isinstance(file_glob_raw, str) and file_glob_raw.strip():
            file_glob = file_glob_raw.strip()
        else:
            file_glob = None
        max_matches = _coerce_int(args.get("max_matches"), None)
        offset = _coerce_int(args.get("offset"), None)
        context = _coerce_int(args.get("context"), 0) or 0
        files_only = _bool_arg(args.get("files_only"), default=False)
        respect_gitignore = _bool_arg(args.get("respect_gitignore"), default=True)
        try:
            payload = self._ws().grep(
                pattern,
                root=root,
                ignore_case=ignore_case,
                file_glob=file_glob,
                max_matches=max_matches,
                offset=offset,
                context=context,
                files_only=files_only,
                respect_gitignore=respect_gitignore,
            )
            return (_j(payload), None)
        except WorkspaceError as exc:
            if getattr(exc, "code", None) == "incomplete_scan":
                return (
                    None,
                    _incomplete_scan_envelope(
                        exc,
                        "This result cannot be used to conclude absence. Narrow `root` or "
                        'pass a `file_glob` (e.g. "*.py") so every candidate file can be '
                        "scanned, then retry.",
                        [
                            "narrow root to a subdirectory",
                            'pass file_glob such as "*.py" or "*.{ts,tsx}"',
                            "page matches with offset after a complete narrower scan",
                        ],
                    ),
                )
            return (None, _workspace_error_envelope(exc))

    def _tool_apply_patch(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        from monkeybot.core.tools.patch import (
            DeleteHunk,
            PatchError,
            UpdateHunk,
            parse_patch,
            plan_and_apply_patch,
        )

        patch_text = args.get("patch_text")
        if patch_text is None:
            patch_text = args.get("patch") or args.get("text") or ""
        if not isinstance(patch_text, str):
            patch_text = str(patch_text)
        if not patch_text.strip():
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "apply_patch requires non-empty patch_text.",
                    "Pass a Codex-style patch between *** Begin Patch and *** End Patch.",
                    {"field": "patch_text"},
                ),
            )
        try:
            hunks = parse_patch(patch_text)
            for hunk in hunks:
                if isinstance(hunk, (UpdateHunk, DeleteHunk)):
                    guard = self._edit_guard(hunk.path)
                    if guard is not None:
                        return (None, guard)
            payload = plan_and_apply_patch(self._ws(), hunks)
            self._note_patch_applied(payload)
            return (_j(payload), None)
        except PatchError as exc:
            code = getattr(exc, "code", "patch_error")
            details: dict[str, Any] = {"code": code}
            extra = getattr(exc, "details", None)
            if isinstance(extra, dict):
                details.update(extra)
            if code == "rollback_failed":
                return (
                    None,
                    _built_in_tool_error(
                        "runtime",
                        str(exc),
                        "Workspace may be partially modified. Re-read every dirty path "
                        "in details before any retry; do not re-apply the same patch_text.",
                        details,
                    ),
                )
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Fix the patch (markers, paths, or hunk context). Re-read target "
                    "files before retrying; do not retry identical patch_text.",
                    details,
                ),
            )
        except WorkspaceError as exc:
            return (None, _workspace_error_envelope(exc))

    def _note_patch_applied(self, payload: dict[str, object]) -> None:
        if self._read_ledger is None:
            return
        files = payload.get("files")
        for entry in files if isinstance(files, list) else []:
            if not isinstance(entry, dict):
                continue
            action, path = entry.get("action"), str(entry.get("path", ""))
            if action in ("add", "update", "move"):
                self._note_write(path)
            if action == "delete":
                self._note_forgotten(path)
            if action == "move" and entry.get("from"):
                self._note_forgotten(str(entry["from"]))

    def _tool_list_skills(self, ctx: TurnContext) -> tuple[str | None, str | None]:
        invoked_name = ctx.invoked_skill.name if ctx.invoked_skill is not None else None
        rows: list[dict[str, Any]] = []
        for s in ctx.skills:
            if s.disable_model_invocation and s.name != invoked_name:
                continue
            row: dict[str, Any] = {"name": s.name, "description": s.description}
            if s.mcp_server is not None:
                row["source"] = "mcp"
                row["server"] = s.mcp_server
                if s.mcp_uri is not None:
                    row["uri"] = s.mcp_uri
            rows.append(row)
        return (
            _j(
                {
                    "ok": True,
                    # The read-only ``skills/`` mount, not the host path: an absolute
                    # path outside the workspace would send file tools to the grant ask.
                    "skills_path": "skills",
                    "skills": rows,
                }
            ),
            None,
        )

    async def _tool_read_mcp_skill(self, skill: SkillRef, ctx: TurnContext) -> ToolExecutionResult:
        """Read an MCP-hosted skill via ``resources/read`` + digest check, and unhide its server."""
        server_name = skill.mcp_server
        if not server_name:
            return ToolExecutionResult.err(
                _built_in_tool_error(
                    "runtime",
                    f"Skill {skill.name!r} has no MCP server binding.",
                    "Call list_skills to inspect available skills.",
                )
            )
        if not self._mcp.is_connected(server_name):
            try:
                await self._mcp.connect_from_catalog(server_name)
            except (MCPDiagnosticError, MCPConnectionError) as exc:
                return ToolExecutionResult.err(
                    _built_in_tool_error(
                        "runtime",
                        str(exc),
                        f"Check that MCP server {server_name!r} is running and configured.",
                    )
                )
        read_skill_fn = getattr(self._mcp, "read_skill", None)
        if not callable(read_skill_fn):
            return ToolExecutionResult.err(
                _built_in_tool_error(
                    "runtime",
                    f"MCP client does not support reading skill {skill.name!r} from {server_name!r}.",
                    "Use read_mcp_resource or enable_mcp instead.",
                )
            )
        try:
            loaded = await read_skill_fn(server_name, skill.mcp_uri or skill.name)
        except (MCPDiagnosticError, MCPServerNotConnectedError) as exc:
            return ToolExecutionResult.err(
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    f"Verify MCP server {server_name!r} is connected and exposes this skill.",
                )
            )
        except Exception as exc:
            return ToolExecutionResult.err(
                _built_in_tool_error(
                    "runtime",
                    f"Failed to read MCP skill {skill.name!r}: {exc}",
                    f"Retry or inspect MCP server {server_name!r}.",
                )
            )
        vis = ctx.mcp_visibility
        was_hidden = vis is not None and vis.is_hidden(server_name)
        has_prefix = any(t.name.startswith(f"{server_name}__") for t in ctx.tools)
        _record_mcp_use(ctx, server_name)
        mutated = was_hidden or not has_prefix
        payload: dict[str, Any] = {
            "path": f"skills/{skill.name}/SKILL.md",
            "source": "mcp",
            "server": server_name,
            "uri": loaded.get("uri"),
            "content": loaded.get("text", ""),
        }
        if mutated:
            payload["note"] = (
                f"MCP server `{server_name}` tools are now active and available on the next model step."
            )
        res = ToolExecutionResult.ok_text(_j(payload))
        return replace(res, mcp_registry_mutated=mutated)

    def _skills_argv(self, argv: list[str]) -> list[str]:
        """Point ``skills/...`` arguments at the read-only skills root, as the file tools do.

        Raises ``WorkspaceError`` when one climbs out with ``..`` or links outside the root.
        """
        out: list[str] = []
        for arg in argv:
            rel = arg.replace("\\", "/").removeprefix("./")
            if rel != "skills" and not rel.startswith("skills/"):
                out.append(arg)
                continue
            # A shell follows a ``workspace/skills`` symlink before ``..``, so
            # ``skills/../.env`` would land beside the skills root, not in the workspace.
            if not self._workspace._is_skills_path(rel):
                raise WorkspaceError(
                    f"Invalid argv: {arg} climbs out of skills/", code="path_escape"
                )
            out.append(str(self._workspace.resolve_workspace_path(rel, label="argv")))
        return out

    def _ledger_subagent_context(self, ctx: TurnContext) -> str | None:
        ledger = ctx.goal_ledger
        if ledger is None:
            return None
        try:
            return ledger.subagent_context(ctx.thread_id)
        except Exception:
            logger.warning(
                "goal_ledger subagent context failed %s",
                kv(thread_id=ctx.thread_id, request_id=ctx.request_id),
                exc_info=True,
            )
            return None

    async def _tool_task(self, call: ToolCall, ctx: TurnContext) -> tuple[str | None, str | None]:
        args = dict(call.args)
        task = _str_arg(args, "task", "instructions", "prompt", "objective")
        if not task:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "task requires a non-empty string in the task (or instructions / prompt / objective) field.",
                    'Example: {"task": "Summarize the open issue and propose a fix."}.',
                    {"field": "task", "example": {"task": "Do the thing"}},
                ),
            )

        background, context_val = _task_background_and_context(args)
        ledger_ctx = self._ledger_subagent_context(ctx)
        if ledger_ctx:
            context_val = f"{context_val}\n\n{ledger_ctx}".strip() if context_val else ledger_ctx

        subagent_type = _str_arg(args, "subagent_type", "type", "persona")

        if ctx.restrict_subagents or ctx.tool_scope.mode == "read_only":
            if not subagent_type:
                return (
                    None,
                    _built_in_tool_error(
                        "policy",
                        "subagent_type is required in this mode.",
                        "Pass an allowed read-only subagent_type from the harness Subagent personas list.",
                        {"field": "subagent_type"},
                    ),
                )
            if subagent_type not in self._subagent_registry:
                return (
                    None,
                    _built_in_tool_error(
                        "policy",
                        f"subagent_type {subagent_type!r} is not allowed in this mode.",
                        "Use a subagent_type from the harness Subagent personas list.",
                        {"field": "subagent_type", "subagent_type": subagent_type},
                    ),
                )
            candidate = self._subagent_registry[subagent_type]
            if ctx.tool_scope.mode == "read_only" and candidate.tool_scope.mode != "read_only":
                return (
                    None,
                    _built_in_tool_error(
                        "policy",
                        f"subagent_type {subagent_type!r} is not read-only and cannot run in this mode.",
                        "Use a read-only subagent_type from the harness Subagent personas list.",
                        {"field": "subagent_type", "subagent_type": subagent_type},
                    ),
                )

        try:
            expect_files = _parse_expect_files(args)
            for rel in expect_files:
                self._workspace.resolve_workspace_path(rel, label="expect_files")
        except (ValueError, WorkspaceError) as exc:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Pass expect_files as workspace-relative paths the subagent should create.",
                    {"field": "expect_files", "expect_files": args.get("expect_files")},
                ),
            )

        agent_root = resolve_agent_project_root()
        try:
            agent_md_path = resolve_task_agent_md_path(
                subagent_type=subagent_type,
                registry=self._subagent_registry,
                agent_root=agent_root,
            )
        except ValueError as exc:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Use a subagent_type from the harness Subagent personas list, or omit it for the default.",
                    {"field": "subagent_type", "subagent_type": subagent_type},
                ),
            )

        memory_uri = self._memory.uri if self._memory is not None else ""

        script = resolve_subagent_script()
        if not script.is_file():
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    f"task: worker script missing at {script}",
                    "Set MONKEYBOT_SUBAGENT_SCRIPT to a valid subagent_worker.py path.",
                    {"path": str(script)},
                ),
            )

        persona = self._subagent_registry.get(subagent_type) if subagent_type else None
        parent_label = f"{ctx.request_id}:{call.call_id}"
        traceparent = _inject_subagent_traceparent()
        run_id = make_run_id()
        child_thread_id = f"subagent:{ctx.session_id}:{uuid.uuid4().hex[:10]}"
        envelope = SubagentEnvelope(
            task=task,
            context=context_val,
            memory_storage_uri=memory_uri,
            parent_run_id=parent_label,
            model=(persona.model if persona is not None else None) or ctx.model,
            traceparent=traceparent,
            agent_md=str(agent_md_path),
            subagent_type=subagent_type,
            parent_session_id=ctx.session_id,
            child_thread_id=child_thread_id,
            skills=tuple(
                skill.strip()
                for skill in (persona.skills if persona is not None else ())
                if isinstance(skill, str) and skill.strip()
            ),
            path_grants=tuple(sorted(ctx.turn_path_grants)),
            write_path_grants=tuple(sorted(ctx.turn_write_path_grants)),
            command_grants=tuple(sorted(ctx.turn_command_grants)),
            sandbox_id=(
                self._sandbox_session.sandbox_id if self._sandbox_session is not None else None
            ),
            tools=persona.tool_scope if persona is not None else ALL_TOOLS,
        )

        scratch = self._workspace.repo_root / ".monkeybot" / "subagent-runs" / uuid.uuid4().hex
        scratch.mkdir(parents=True, exist_ok=True)

        child_env = _task_child_env(
            repo_root=self._workspace.repo_root,
            agent_root=agent_root,
            memory_uri=memory_uri,
            skills_path=self._skills_path,
            artifacts_path=self._artifacts_path,
            config=self._config,
        )
        if persona is not None and persona.vertex_location:
            child_env["VERTEX_AI_LOCATION"] = persona.vertex_location

        if background:
            supervisor = self._subagent_supervisor
            if supervisor is None:
                return (
                    None,
                    _built_in_tool_error(
                        "background_unavailable",
                        "background task is unavailable in this session.",
                        "Omit background to run the subagent in this turn and wait for it.",
                        {"field": "background"},
                    ),
                )
            from monkeybot.core.subagents.supervisor import BackgroundCapError, SubagentSpawn

            def _artifacts() -> tuple[Any, list[Any]]:
                return _check_expected_artifacts(self._workspace, expect_files)

            try:
                await supervisor.spawn(
                    SubagentSpawn(
                        script=script,
                        envelope=envelope,
                        scratch=scratch,
                        child_env=child_env,
                        timeout=get_subagent_settings(config=self._config).timeout_sec,
                        ctx=ctx,
                        call=call,
                        run_id=run_id,
                        child_thread_id=child_thread_id,
                        subagent_type=subagent_type,
                        task=task,
                        session_id=ctx.session_id,
                        publisher=ctx.event_publisher,
                        artifact_check=_artifacts,
                    )
                )
            except BackgroundCapError as exc:
                return (
                    None,
                    _built_in_tool_error(
                        "policy",
                        str(exc),
                        "Wait with await_task or stop one with kill_task before starting another.",
                        {"max_background": exc.limit},
                    ),
                )
            return (
                _j(
                    {
                        "ok": True,
                        "status": "running",
                        "run_id": run_id,
                        "child_thread_id": child_thread_id,
                        "subagent_type": subagent_type,
                        "scratch_dir": str(scratch),
                    }
                ),
                None,
            )

        if self._run_store is not None:
            await self._run_store.record_started(
                run_id=run_id,
                parent_run_id=parent_label,
                script=str(script),
                envelope=envelope,
                scratch_dir=scratch,
            )
        payload = await _run_inline_subagent_with_progress(
            script=script,
            envelope=envelope,
            scratch=scratch,
            child_env=child_env,
            timeout=get_subagent_settings(config=self._config).timeout_sec,
            ctx=ctx,
            call=call,
            run_id=run_id,
            child_thread_id=child_thread_id,
            subagent_type=subagent_type,
            task=task,
        )

        artifact_exists, artifacts = _check_expected_artifacts(self._workspace, expect_files)
        payload["artifact_exists"] = artifact_exists
        payload["artifacts"] = artifacts

        if self._run_store is not None:
            result_json = _j(payload)
            errors = list(payload.get("errors") or [])
            if len(errors) == 0:
                await self._run_store.record_completed(run_id, result_json)
            else:
                await self._run_store.record_failed(run_id, "; ".join(str(e) for e in errors))
        return (_j(payload), None)

    def _resolve_run_command_cwd(self, args: dict[str, Any], ctx: TurnContext) -> Path:
        """Workspace-relative cwd, or a granted / temp directory outside it."""
        raw = args.get("cwd")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return self._workspace.repo_root
        if not isinstance(raw, str):
            raise WorkspaceError("cwd must be a string", code="invalid_cwd")
        stripped = raw.strip()
        if stripped.startswith("~") or stripped.startswith("/"):
            cwd = expand_user_path(stripped)
            if not self._command_cwd_allowed(cwd, ctx):
                raise WorkspaceError(
                    f"Invalid cwd: {stripped} is outside the workspace and not granted",
                    code="invalid_cwd",
                )
            if not self._in_workspace(cwd):
                from monkeybot.computer.safety import is_credential_path

                # A broad grant (``~/Library``) must not make a credential store a cwd.
                if is_credential_path(cwd):
                    raise WorkspaceError(
                        f"Invalid cwd: {stripped} is inside a protected directory",
                        code="credential_denied",
                    )
        else:
            try:
                cwd = self._workspace._resolve_root_dir(stripped)
            except WorkspaceError as exc:
                raise WorkspaceError(
                    f"Invalid cwd: {stripped} is outside the workspace",
                    code="invalid_cwd",
                ) from exc
        if not cwd.is_dir():
            raise WorkspaceError(
                f"cwd is not an existing directory: {stripped}",
                code="invalid_cwd",
            )
        return cwd

    def _in_workspace(self, path: Path) -> bool:
        root = self._workspace.repo_root
        return path == root or root in path.parents

    def _command_cwd_allowed(self, cwd: Path, ctx: TurnContext) -> bool:
        roots = [self._workspace.repo_root]
        if not isinstance(self._terminal, SandboxExecutor):
            # The container mounts only the workspace: a granted host folder
            # would be accepted here and then be missing inside it.
            roots.extend(self._workspace.linked_folder_roots())
            roots.extend(self._granted_command_paths(ctx))
        for extra in (Path(tempfile.gettempdir()), Path("/tmp"), Path("/private/tmp")):
            if extra.is_dir():
                with contextlib.suppress(OSError):
                    roots.append(extra.resolve())
        return any(cwd == root or root in cwd.parents for root in roots)

    def _jail_roots(self, ctx: TurnContext, cmd: str) -> JailRoots:
        """Deny-by-default filesystem policy for one `run_command` call.

        `deny` is the user's home directory — the only boundary that
        actually matters here (see `computer/safety.py::_allowed_roots`'s
        identical convention). Everything a command legitimately needs is
        named explicitly on top of that: the workspace and artifacts root
        (read+write), the per-workspace toolchain cache (read+write — uv,
        Playwright, and matplotlib must not write ``~/.cache``), the memory
        palace when memory is on (read+write, it's a sibling of the
        workspace, not under it), OS temp dirs (read+write, many toolchains
        stage there), skills and the interpreter's own install prefix
        (read-only — the interpreter can live under $HOME for a bundled
        desktop app), PATH ``bin`` directories that sit inside the denied home
        (read-only — onefile tools such as bundled ``yt-dlp`` have to read
        their own executable), an installed on-device Whisper model directory
        (read-only), Chroma's installed MiniLM model for ``mempalace``
        (read-only), and any folder the user has granted read access to,
        durably or for this turn (read-only).
        """
        read_write: list[Path] = [
            self._workspace.repo_root,
            toolchain_cache_directory(self._workspace.repo_root),
            *self._workspace.linked_folder_roots(),
        ]
        for linked_file in (
            link.root_path for link in self._workspace.links_store.links() if link.kind == "file"
        ):
            read_write.append(linked_file)
        if self._artifacts_path is not None:
            read_write.append(self._artifacts_path)
        if self._memory is not None:
            with contextlib.suppress(Exception):
                read_write.append(self._memory.palace_path)

        # OS temp dirs are `shared_write`, not `read_write`: generic
        # infrastructure nobody deliberately chose, so — unlike the roots
        # above — JailRoots keeps `deny` in force underneath them. A memory
        # palace deliberately relocated under /tmp (a real deployment shape;
        # see memory_hidden_paths) must stay hidden even though /tmp itself
        # is writable.
        shared_write: list[Path] = [Path(tempfile.gettempdir())]
        for extra_tmp in ("/tmp", "/private/tmp"):
            if os.path.isdir(extra_tmp):
                shared_write.append(Path(extra_tmp))

        read_only: list[Path] = [self._skills_path]
        for prefix in (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix):
            read_only.append(Path(prefix))
        read_only.append(Path(sys.executable).resolve().parent)
        # Grants are stored as the user typed them (``~/Desktop`` included). Expand
        # them once, here, with the same helper the inspector and file tools use:
        # the jail mounts exactly what those layers approved, and an entry that
        # cannot be expanded (``~bob``) is dropped rather than mounted.
        write_granted = _expanded_grants(ctx.turn_write_path_grants)
        read_granted = _expanded_grants(ctx.turn_path_grants)
        if self._grants_cache is not None:
            for path_grant in self._grants_cache.get().paths:
                target = write_granted if path_grant.mode == "write" else read_granted
                target.extend(_expanded_grants([path_grant.path]))
        read_write.extend(write_granted)
        for grant in read_granted:
            if any(grant == root or root in grant.parents for root in write_granted):
                continue
            read_only.append(grant)

        credential_scopes = [*write_granted, *read_granted]

        deny: list[Path] = []
        with contextlib.suppress(RuntimeError):
            deny.append(Path.home())
        read_only.extend(readable_bin_dirs_under_deny(deny))
        read_only.extend(local_whisper_model_dirs(deny=deny))
        if cmd == "mempalace":
            read_only.extend(chroma_onnx_model_dirs())

        resolved_read_write = tuple(dict.fromkeys(p.resolve() for p in read_write))
        resolved_read_only = tuple(dict.fromkeys(p.resolve() for p in read_only if p.exists()))
        return JailRoots(
            read_write=resolved_read_write,
            read_only=resolved_read_only,
            shared_write=tuple(dict.fromkeys(p.resolve() for p in shared_write)),
            deny=tuple(dict.fromkeys(p.resolve() for p in deny)),
            always_deny=tuple(
                self._credential_jail_denies(resolved_read_write, resolved_read_only)
            ),
            credential_scopes=tuple(dict.fromkeys(credential_scopes)),
        )

    def _credential_jail_denies(
        self, read_write: Sequence[Path], read_only: Sequence[Path]
    ) -> list[Path]:
        """Credential directories, unless hiding one would also hide a jail root.

        A write grant on ``~/Library`` must not reopen ``Library/Keychains``.
        The workspace often lives under ``~/.monkeybot``, which is itself a
        credential directory: denying that parent would hide the workspace.
        """
        from monkeybot.computer.safety import credential_directories, is_within

        keep = [path for path in (*read_write, *read_only) if path.exists()]
        denied: list[Path] = []
        for cred in credential_directories():
            if any(cred == root or is_within(root, cred) for root in keep):
                continue
            denied.append(cred)
        return denied

    def _granted_command_paths(self, ctx: TurnContext) -> list[Path]:
        folders = [Path(p) for p in ctx.turn_path_grants]
        folders.extend(Path(p) for p in ctx.turn_write_path_grants)
        if self._grants_cache is not None:
            folders.extend(Path(grant.path) for grant in self._grants_cache.get().paths)
        resolved: list[Path] = []
        for folder in folders:
            with contextlib.suppress(OSError, WorkspaceError):
                resolved.append(expand_user_path(str(folder)))
        return resolved

    async def _tool_memory_search(
        self,
        args: dict[str, Any],
        *,
        call: ToolCall,
        ctx: TurnContext,
    ) -> tuple[str | None, str | None]:
        if self._memory is None:
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    "Memory is unavailable; memory_search is disabled.",
                    "Do not attempt memory recall when no memory subsystem is active.",
                ),
            )
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "query must be a non-empty string",
                    "Pass query as the words to recall.",
                ),
            )
        argv = ["mempalace", "search", query.strip()]
        if args.get("results") is not None:
            count = _coerce_int(args.get("results"), None)
            if count is None or count < 1 or count > 20:
                return (
                    None,
                    _built_in_tool_error(
                        "validation",
                        "results must be an integer from 1 to 20",
                        "Omit results to use the default, or pass a count in that range.",
                    ),
                )
            argv.extend(["--results", str(count)])
        return await self._tool_run_command({"argv": argv}, call=call, ctx=ctx)

    async def _tool_run_command(
        self,
        args: dict[str, Any],
        *,
        call: ToolCall,
        ctx: TurnContext,
    ) -> tuple[str | None, str | None]:
        try:
            cmd, argv = parse_run_command(args)
        except ValueError as exc:
            return None, _run_command_parse_envelope(exc)
        try:
            cwd = self._resolve_run_command_cwd(args, ctx)
            argv = self._skills_argv(argv)
        except WorkspaceError as exc:
            return None, _workspace_error_envelope(exc)
        background = args.get("background", False)
        if not isinstance(background, bool):
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "background must be a boolean",
                    "Pass background as true or false (a JSON boolean, not a string).",
                    {"background": background},
                ),
            )
        if cmd == "mempalace" and self._memory is None:
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    "Memory is unavailable; mempalace commands are disabled.",
                    "Do not attempt memory recall when no memory subsystem is active.",
                ),
            )
        executor = self._terminal
        if cmd == "mempalace" and self._host_terminal is not None:
            executor = self._host_terminal
        requested = _coerce_int(args.get("timeout"), None)
        if requested is not None and requested > 0:
            timeout = requested
        elif background:
            timeout = int(getattr(executor, "max_job_seconds", self._max_job_seconds))
        else:
            timeout = 60
        extra_allowed_commands: set[str] = set(ctx.turn_command_grants)
        if self._grants_cache is not None:
            extra_allowed_commands = extra_allowed_commands | self._grants_cache.command_names()
        try:
            execute_kwargs: dict[str, Any] = {
                "timeout": timeout,
                "cwd": cwd,
                "extra_allowed_commands": extra_allowed_commands,
            }
            if isinstance(executor, TerminalExecutor):
                # jail_roots is a TerminalExecutor-only concept — SandboxExecutor
                # runs in a container that already isolates the host filesystem.
                jail_roots = self._jail_roots(ctx, cmd)
                execute_kwargs["jail_roots"] = jail_roots
                execute_kwargs["extra_allowed_paths"] = [
                    *self._workspace.linked_all_roots(),
                    *self._granted_command_paths(ctx),
                ]
                # Host processes only: a sandbox container has its own memory limit.
                guard_cfg = ctx.config.wsp.memory_guard if ctx.config is not None else None
                if guard_cfg is not None and guard_cfg.enabled:
                    execute_kwargs["memory_limit_bytes"] = guard_cfg.limit_mb * 1024 * 1024
                    execute_kwargs["memory_poll_seconds"] = guard_cfg.poll_seconds
                # Same boundary: default caches live under the denied home.
                # The container path keeps the host environment instead, and so
                # does a host where the jail fails open (~/.cache is reachable).
                # mempalace never needs the caches, and the tool-cache is
                # workspace-writable (by the container, in sandbox mode), so its
                # uv-bin must not take part in resolving the host mempalace.
                env_overrides: dict[str, str] = {}
                if cmd != "mempalace" and (await asyncio.to_thread(isolation_support)).available:
                    env_overrides = toolchain_cache_env(
                        self._workspace.repo_root,
                        jail_roots,
                        environ=build_skill_runtime_env(cwd=cwd),
                    )
                if cmd == "mempalace" and self._memory is not None:
                    env_overrides["MEMPALACE_PALACE_PATH"] = str(self._memory.palace_path)
                    env_overrides["MEMPALACE_BACKEND"] = self._memory.backend
                execute_kwargs["env_overrides"] = env_overrides
            if background:
                return await self._start_background_command(
                    executor,
                    cmd,
                    argv,
                    thread_id=ctx.session_id,
                    execute_kwargs=execute_kwargs,
                )
            result = await executor.execute(
                cmd,
                argv,
                **execute_kwargs,
            )
        except SecurityError as exc:
            return None, self._run_command_security_envelope(exc)
        except JobCapExceededError as exc:
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    "Await or kill a running background job, then start another.",
                    {"max_jobs": exc.max_jobs},
                ),
            )
        except CommandTimeoutError as exc:
            spill_path = write_run_command_timeout_spill(
                workspace_root=self._workspace.repo_root,
                thread_id=ctx.session_id,
                call_id=call.call_id,
                stdout=exc.stdout,
                stderr=exc.stderr,
            )
            details: dict[str, Any] = {
                "partial_output_path": spill_path,
                "stdout_chars": len(exc.stdout),
                "stderr_chars": len(exc.stderr),
            }
            tail = partial_output_tail(exc.stdout, exc.stderr)
            if tail:
                details["partial_output_tail"] = tail
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    "The process was killed mid-execution and may have left partial state "
                    "(half-created databases, lock files, partial writes, dirty caches) that "
                    "will affect subsequent runs. Do not re-run the same argv with a larger "
                    "timeout — that is not a valid recovery. Diagnose instead: read_file "
                    f"{spill_path} for what the process emitted before kill, narrow the "
                    "command scope, or find and fix why it is slow, cleaning up any leftover "
                    "state before retrying with a changed argv.",
                    details,
                ),
            )
        except OSError as exc:
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    _RUNTIME_NO_IDENTICAL_RETRY_HINT,
                    {"tool": "run_command", "command": cmd, "argv": list(argv)},
                ),
            )
        if self._read_ledger is not None:
            self._read_ledger.record_command(norm_run_command_line(args) or cmd, result.exit_code)
        ok = result.exit_code == 0
        payload = _j(
            {
                "ok": ok,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "exit_code": result.exit_code,
            }
        )
        budgets = spill_budgets_from_window(ctx.context_window_tokens)
        if len(payload) < budgets.spill_threshold:
            return payload, None
        spill_path = await asyncio.to_thread(
            write_run_command_output_spill,
            workspace_root=self._workspace.repo_root,
            thread_id=ctx.session_id,
            call_id=call.call_id,
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
        )
        note = "Output was large; stdout/stderr are shown as head/tail only. " + (
            f"read_file {spill_path} (offset/limit) for the full streams."
            if spill_path
            else "The full streams could not be saved."
        )
        # Excerpts are sized in raw chars, but JSON escapes (``\u001b``, ``\n``) can
        # grow them past the hard cap, which would cut the JSON; halve until it fits.
        unit_chars = max(1, budgets.inline_hard_cap // 12)
        collapsed = collapse_run_command_streams(result.stdout, result.stderr)
        base: dict[str, Any] = {"ok": ok, "exit_code": result.exit_code}
        if spill_path:
            base["output_path"] = spill_path
        while True:
            shaped = {
                **base,
                **slice_run_command_streams(
                    collapsed,
                    stdout_chars=len(result.stdout),
                    stderr_chars=len(result.stderr),
                    unit_chars=unit_chars,
                ),
                "note": note,
            }
            text = _j(shaped)
            if len(text) <= budgets.inline_hard_cap:
                return text, None
            if unit_chars == 1:
                break
            unit_chars = max(1, unit_chars // 2)
        # Even minimal excerpts exceed the cap: drop them rather than let the JSON be cut.
        bare = {
            **base,
            "stdout_chars": len(result.stdout),
            "stderr_chars": len(result.stderr),
            "note": note,
        }
        return _j(bare), None

    async def _start_background_command(
        self,
        executor: Any,
        cmd: str,
        argv: list[str],
        *,
        thread_id: str,
        execute_kwargs: dict[str, Any],
    ) -> tuple[str | None, str | None]:
        start = getattr(executor, "start_background", None)
        if start is None:
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    "Background commands are not supported by this shell executor.",
                    "Run the command in the foreground (omit background) with a suitable timeout.",
                    {"tool": "run_command", "command": cmd},
                ),
            )
        job = await start(
            cmd,
            argv,
            log_dir=self._background_log_dir(thread_id),
            **execute_kwargs,
        )
        return (
            _j(
                {
                    "ok": True,
                    "background": True,
                    "job_id": job.job_id,
                    "log_path": self._display_log_path(job.log_path),
                    "status": job.status.value,
                    "timeout_seconds": job.timeout_seconds,
                }
            ),
            None,
        )

    def _background_log_dir(self, thread_id: str) -> Path | None:
        from monkeybot.core.tools.spill_inventory import _spill_dir_for_thread

        found = _spill_dir_for_thread(self._workspace.repo_root, thread_id)
        if found is None:
            return None
        _rel, out_dir = found
        log_dir = out_dir / "jobs"
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir

    def _display_log_path(self, path: Path) -> str:
        root = self._workspace.repo_root.resolve()
        try:
            return path.resolve().relative_to(root).as_posix()
        except ValueError:
            return str(path)

    async def _tool_await_task(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        run_id = _str_arg(args, "run_id")
        if not run_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "await_task requires run_id",
                    "Pass the run_id returned by task with background true.",
                    {},
                ),
            )
        supervisor = self._subagent_supervisor
        if supervisor is None:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "await_task is unavailable in this session.",
                    "Background subagents run only in a gateway session.",
                    {"run_id": run_id},
                ),
            )
        requested = _coerce_int(args.get("wait_seconds"), self._await_default_wait)
        wait_seconds = self._await_default_wait if requested is None else requested
        if wait_seconds < 0:
            wait_seconds = 0
        wait_seconds = min(wait_seconds, self._await_max_wait)
        payload = await supervisor.await_run(
            run_id,
            session_id=ctx.session_id,
            wait_seconds=float(wait_seconds),
            turn_cancelled=ctx.cancelled,
        )
        if payload is None:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown background task {run_id!r}",
                    "Use a run_id returned by task with background true in this session.",
                    {"run_id": run_id},
                ),
            )
        return _j(payload), None

    async def _tool_kill_task(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        run_id = _str_arg(args, "run_id")
        if not run_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "kill_task requires run_id",
                    "Pass the run_id returned by task with background true.",
                    {},
                ),
            )
        supervisor = self._subagent_supervisor
        if supervisor is None:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "kill_task is unavailable in this session.",
                    "Background subagents run only in a gateway session.",
                    {"run_id": run_id},
                ),
            )
        payload = await supervisor.kill(run_id, session_id=ctx.session_id)
        if payload is None:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown background task {run_id!r}",
                    "Use a run_id returned by task with background true in this session.",
                    {"run_id": run_id},
                ),
            )
        return _j(payload), None

    async def _tool_await_command(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        job_id = _str_arg(args, "job_id")
        if not job_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "await_command requires job_id",
                    "Pass the job_id returned by run_command with background true.",
                    {},
                ),
            )
        requested = _coerce_int(args.get("wait_seconds"), self._await_default_wait)
        wait_seconds = self._await_default_wait if requested is None else requested
        if wait_seconds < 0:
            wait_seconds = 0
        wait_seconds = min(wait_seconds, self._await_max_wait)
        cursor = _coerce_int(args.get("cursor"), 0) or 0
        if cursor < 0:
            cursor = 0
        executor = self._executor_for_job(job_id)
        try:
            payload = await poll_background_job(
                executor,
                job_id,
                wait_seconds=wait_seconds,
                cursor=cursor,
            )
        except JobNotFoundError:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown background job {job_id!r}",
                    "Use a job_id returned by run_command with background true "
                    f"{self._job_scope_phrase(executor)}.",
                    {"job_id": job_id},
                ),
            )
        if payload.get("status") != "running":
            self._mark_job_awaited(executor, job_id)
        log_path = payload.get("log_path")
        if isinstance(log_path, str) and log_path:
            payload["log_path"] = self._display_log_path(Path(log_path))
        return _j(payload), None

    async def _tool_kill_command(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        job_id = _str_arg(args, "job_id")
        if not job_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "kill_command requires job_id",
                    "Pass the job_id returned by run_command with background true.",
                    {},
                ),
            )
        executor = self._executor_for_job(job_id)
        self._mark_job_awaited(executor, job_id)
        try:
            job = await executor.kill(job_id)
        except JobNotFoundError:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown background job {job_id!r}",
                    "Use a job_id returned by run_command with background true "
                    f"{self._job_scope_phrase(executor)}.",
                    {"job_id": job_id},
                ),
            )
        return (
            _j(
                {
                    "ok": job.status.value in {"killed", "exited"},
                    "job_id": job.job_id,
                    "status": job.status.value,
                    "exit_code": job.exit_code,
                    "log_path": self._display_log_path(job.log_path),
                    "error": job.error,
                }
            ),
            None,
        )

    async def _tool_enable_mcp(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        sname = _str_arg(args, "name")
        if not sname:
            return (None, "enable_mcp requires name")
        already = self._mcp.is_connected(sname)
        try:
            defs = await self._mcp.connect_from_catalog(sname)
        except MCPDiagnosticError as exc:
            logger.warning("enable_mcp failed %s", kv(server=sname, error=str(exc)))
            return (None, str(exc))
        except MCPConnectionError as exc:
            logger.warning("enable_mcp failed %s", kv(server=sname, error=str(exc)))
            return (None, str(exc))
        status_snap = self._mcp.status(sname)
        _record_mcp_use(ctx, sname)
        skills_rows: list[dict[str, Any]] = []
        list_skills_fn = getattr(self._mcp, "list_skills", None)
        if callable(list_skills_fn):
            try:
                skills_rows = [
                    {
                        "name": row.get("name"),
                        "description": row.get("description", ""),
                        "uri": row.get("uri"),
                        "path": f"skills/{row.get('name')}/SKILL.md",
                    }
                    for row in await list_skills_fn(sname)
                    if row.get("name")
                ]
            except Exception:
                logger.debug("enable_mcp list_skills skipped for %s", sname, exc_info=True)
        logger.info(
            "enable_mcp ok %s",
            kv(server=sname, already_connected=already, tools=len(defs), skills=len(skills_rows)),
        )
        response_body: dict[str, Any] = {
            "ok": True,
            "server": sname,
            "status": status_snap,
            "already_connected": already,
            "tools": [{"name": t.name, "description": t.description} for t in defs],
            "note": "New tools apply on the next model step this turn.",
        }
        if skills_rows:
            response_body["skills"] = skills_rows
        return (_j(response_body), None)

    async def _tool_disable_mcp(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        sname = _str_arg(args, "name")
        if not sname:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "disable_mcp requires name",
                    "Pass the server name from the harness MCP list.",
                ),
            )
        known = list(self._mcp.known_server_names())
        if sname not in known and not self._mcp.is_connected(sname):
            known_msg = ", ".join(known) if known else "(none)"
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"Unknown MCP server {sname!r}. Known servers: {known_msg}",
                    "Pass a name from that list, or enable_mcp the server first.",
                ),
            )
        await self._mcp.disconnect(sname)
        logger.info("disable_mcp ok %s", kv(server=sname, disconnected=True))
        return (
            _j(
                {
                    "ok": True,
                    "server": sname,
                    "disconnected": True,
                    "note": "Tools drop on the next model step this turn.",
                }
            ),
            None,
        )

    async def _tool_enable_loops(self) -> tuple[str | None, str | None]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return None, store_or_err[1]
        already = self._loops_registry.advertised
        self._loops_registry.advertised = True
        tools = [{"name": t.name, "description": t.description} for t in SCHEDULED_LOOP_TOOL_DEFS]
        logger.info(
            "enable_loops ok %s",
            kv(already_advertised=already, tools=len(tools)),
        )
        return (
            _j(
                {
                    "ok": True,
                    "already_advertised": already,
                    "tools": tools,
                    "note": "New tools apply on the next model step this turn.",
                }
            ),
            None,
        )

    async def _tool_disable_loops(self) -> tuple[str | None, str | None]:
        already = self._loops_registry.advertised
        self._loops_registry.advertised = False
        dropped = len(SCHEDULED_LOOP_TOOL_DEFS) if already else 0
        logger.info(
            "disable_loops ok %s",
            kv(was_advertised=already, tools=dropped),
        )
        return (
            _j(
                {
                    "ok": True,
                    "was_advertised": already,
                    "tools_dropped": dropped,
                    "disconnected": True,
                    "note": (
                        "Scheduled-loop tools drop on the next model step this turn. "
                        "Running loops keep their scheduler state."
                    ),
                }
            ),
            None,
        )

    async def _mcp_meta_call(
        self,
        tool_name: str,
        coro: Awaitable[Any],
        *,
        ok_payload: Callable[[Any], dict[str, Any]] | None = None,
    ) -> tuple[str | None, str | None]:
        """Run an MCP meta-tool coroutine; log and surface typed failures like enable_mcp."""
        try:
            result = await coro
        except MCPServerNotConnectedError as exc:
            logger.warning("%s failed %s", tool_name, kv(error=str(exc)))
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    "Call enable_mcp for that server, then retry.",
                ),
            )
        except MCPDiagnosticError as exc:
            logger.warning(
                "%s failed %s",
                tool_name,
                kv(server=exc.server_name, error=str(exc)),
            )
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    str(exc),
                    "Read the message and connect a server that supports this call.",
                ),
            )
        except Exception as exc:
            logger.warning("%s failed %s", tool_name, kv(error=str(exc)))
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    f"{tool_name} failed: {exc}",
                    "Retry after the server is connected.",
                ),
            )
        if ok_payload is None:
            return (_j({"ok": True, **result}), None)
        return (_j({"ok": True, **ok_payload(result)}), None)

    async def _tool_list_mcp_resources(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        sname = _str_arg(args, "server") or None
        hidden = _hidden_mcp_server_error(ctx, sname)
        if hidden is not None:
            return None, hidden

        def _payload(resources: list[Any]) -> dict[str, Any]:
            visible = resources if sname else _without_hidden_servers(ctx, list(resources))
            return {"resources": visible, "count": len(visible)}

        result_text, err_text = await self._mcp_meta_call(
            "list_mcp_resources",
            self._mcp.list_resources(sname),
            ok_payload=_payload,
        )
        if err_text is None and sname:
            _record_mcp_use(ctx, sname)
        return result_text, err_text

    async def _tool_read_mcp_resource(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        sname = _str_arg(args, "server")
        uri = _str_arg(args, "uri")
        if not sname:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "read_mcp_resource requires server",
                    "Pass the MCP server name.",
                ),
            )
        if not uri:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "read_mcp_resource requires uri",
                    "Pass the resource URI from list_mcp_resources.",
                ),
            )
        hidden = _hidden_mcp_server_error(ctx, sname)
        if hidden is not None:
            return None, hidden
        result_text, err_text = await self._mcp_meta_call(
            "read_mcp_resource",
            self._mcp.read_resource(sname, uri),
        )
        if err_text is None:
            _record_mcp_use(ctx, sname)
        return result_text, err_text

    async def _tool_list_mcp_prompts(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        sname = _str_arg(args, "server") or None
        hidden = _hidden_mcp_server_error(ctx, sname)
        if hidden is not None:
            return None, hidden

        def _payload(prompts: list[Any]) -> dict[str, Any]:
            visible = prompts if sname else _without_hidden_servers(ctx, list(prompts))
            return {"prompts": visible, "count": len(visible)}

        result_text, err_text = await self._mcp_meta_call(
            "list_mcp_prompts",
            self._mcp.list_prompts(sname),
            ok_payload=_payload,
        )
        if err_text is None and sname:
            _record_mcp_use(ctx, sname)
        return result_text, err_text

    async def _tool_get_mcp_prompt(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        sname = _str_arg(args, "server")
        prompt_name = _str_arg(args, "prompt")
        if not sname:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "get_mcp_prompt requires server",
                    "Pass the MCP server name.",
                ),
            )
        if not prompt_name:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "get_mcp_prompt requires prompt",
                    "Pass the prompt name from list_mcp_prompts.",
                ),
            )
        hidden = _hidden_mcp_server_error(ctx, sname)
        if hidden is not None:
            return None, hidden
        raw_args = args.get("arguments")
        prompt_args: dict[str, str] = {}
        if isinstance(raw_args, dict):
            prompt_args = {str(k): "" if v is None else str(v) for k, v in raw_args.items()}
        result_text, err_text = await self._mcp_meta_call(
            "get_mcp_prompt",
            self._mcp.get_prompt(sname, prompt_name, prompt_args or None),
        )
        if err_text is None:
            _record_mcp_use(ctx, sname)
        return result_text, err_text

    def _require_loop_store(self) -> ScheduledLoopStore | tuple[None, str]:
        if self._scheduled_loop_store is None:
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    "scheduled loops require durable storage (DB_URL: sqlite, postgresql, or firestore)",
                    "Configure paths.db_url in monkeybot.yaml and set scheduler.enabled: true on the gateway.",
                    {},
                ),
            )
        return self._scheduled_loop_store

    async def _tool_start_loop(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return None, store_or_err[1]
        store = store_or_err
        prompt = _str_arg(args, "prompt", "plan", "message")
        if not prompt:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "start_loop requires prompt with the agreed loop plan",
                    "Pass the agreed loop plan in prompt.",
                ),
            )
        interval_raw = args.get("interval")
        if interval_raw is None:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "start_loop requires interval (e.g. 20s, 5m, 1h)",
                    "Pass interval as a duration such as 20s, 5m, or 1h.",
                ),
            )
        try:
            interval_ms = parse_interval_ms(interval_raw)
            max_runtime_ms = parse_optional_duration_ms(args.get("max_runtime"))
        except ValueError as exc:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Use a duration such as 20s, 5m, or 1h.",
                ),
            )
        max_ticks_raw = args.get("max_ticks")
        max_ticks: int | None = None
        if max_ticks_raw is not None:
            max_ticks = _coerce_int(max_ticks_raw, 0)
            if max_ticks is None or max_ticks < 1:
                return (
                    None,
                    _built_in_tool_error(
                        "validation",
                        "max_ticks must be a positive integer when set",
                        "Omit max_ticks, or pass an integer of 1 or more.",
                    ),
                )
        session_id = _str_arg(args, "session_id") or ctx.session_id
        loop_id = _str_arg(args, "loop_id")
        skip_if_busy = args.get("skip_if_busy", True)
        if not isinstance(skip_if_busy, bool):
            skip_if_busy = True
        unbounded = args.get("unbounded", False)
        if not isinstance(unbounded, bool):
            unbounded = False
        spec = ScheduledLoopCreate(
            prompt=prompt,
            interval_ms=interval_ms,
            session_id=session_id,
            loop_id=loop_id,
            max_ticks=max_ticks,
            max_runtime_ms=max_runtime_ms,
            skip_if_busy=skip_if_busy,
            unbounded=unbounded,
            kind=KIND_LOOP,
        )
        try:
            row = await store.create(spec)
        except ValueError as exc:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Change the loop fields named in the message.",
                ),
            )
        return (
            _j(
                {
                    "ok": True,
                    "loop_id": row.loop_id,
                    "session_id": row.session_id,
                    "status": row.status,
                    "interval_ms": row.interval_ms,
                    "max_ticks": row.max_ticks,
                    "max_runtime_ms": row.max_runtime_ms,
                    "message": (
                        "Scheduled loop registered. The scheduler worker will fire the prompt "
                        "on each tick when scheduler.enabled is true or the standalone "
                        "scheduler worker is running."
                    ),
                }
            ),
            None,
        )

    async def _tool_loop_status(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return None, store_or_err[1]
        store = store_or_err
        loop_id = _str_arg(args, "loop_id", "id")
        if loop_id:
            row = await store.get(loop_id)
            if row is None or row.kind == KIND_GOAL:
                return (
                    None,
                    _built_in_tool_error(
                        "validation",
                        f"unknown loop: {loop_id}",
                        "Pass a loop_id from start_loop or loop_status.",
                    ),
                )
            return (_j({"ok": True, "loop": self._loop_row_json(row)}), None)
        rows = await store.list_kind(KIND_LOOP)
        return (_j({"ok": True, "loops": [self._loop_row_json(r) for r in rows]}), None)

    @staticmethod
    def _loop_row_json(row: object) -> dict[str, object]:
        from monkeybot.core.persistence.scheduled_loops import ScheduledLoopRow

        if not isinstance(row, ScheduledLoopRow):
            raise TypeError("expected ScheduledLoopRow")
        return {
            "loop_id": row.loop_id,
            "session_id": row.session_id,
            "status": row.status,
            "tick_index": row.tick_index,
            "interval_ms": row.interval_ms,
            "max_ticks": row.max_ticks,
            "max_runtime_ms": row.max_runtime_ms,
            "next_tick_at_ms": row.next_tick_at_ms,
            "last_tick_at_ms": row.last_tick_at_ms,
            "last_error": row.last_error,
            "stop_reason": row.stop_reason,
            "tick_in_flight": row.tick_in_flight,
            "kind": row.kind,
        }

    async def _tool_pause_loop(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return None, store_or_err[1]
        loop_id = _str_arg(args, "loop_id", "id")
        if not loop_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "pause_loop requires loop_id",
                    "Pass the loop_id to pause.",
                ),
            )
        row = await store_or_err.get(loop_id)
        if row is None or row.kind == KIND_GOAL:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown loop: {loop_id}",
                    "Pass a loop_id from start_loop or loop_status.",
                ),
            )
        ok = await store_or_err.pause(loop_id)
        if not ok:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown loop: {loop_id}",
                    "Pass a loop_id from start_loop or loop_status.",
                ),
            )
        return (_j({"ok": True, "loop_id": loop_id, "status": "paused"}), None)

    async def _tool_resume_loop(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return None, store_or_err[1]
        loop_id = _str_arg(args, "loop_id", "id")
        if not loop_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "resume_loop requires loop_id",
                    "Pass the loop_id of a paused loop.",
                ),
            )
        row = await store_or_err.get(loop_id)
        if row is None or row.kind == KIND_GOAL:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"paused loop not found: {loop_id}",
                    "Pass a loop_id that loop_status shows as paused.",
                ),
            )
        ok = await store_or_err.resume(loop_id)
        if not ok:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"paused loop not found: {loop_id}",
                    "Pass a loop_id that loop_status shows as paused.",
                ),
            )
        return (_j({"ok": True, "loop_id": loop_id, "status": "active"}), None)

    async def _tool_stop_loop(self, args: dict[str, Any]) -> tuple[str | None, str | None]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return None, store_or_err[1]
        loop_id = _str_arg(args, "loop_id", "id")
        if not loop_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "stop_loop requires loop_id",
                    "Pass the loop_id to stop.",
                ),
            )
        row = await store_or_err.get(loop_id)
        if row is None or row.kind == KIND_GOAL:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown loop: {loop_id}",
                    "Pass a loop_id from start_loop or loop_status.",
                ),
            )
        ok = await store_or_err.stop(loop_id)
        if not ok:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"unknown loop: {loop_id}",
                    "Pass a loop_id from start_loop or loop_status.",
                ),
            )
        return (_j({"ok": True, "loop_id": loop_id, "status": "completed"}), None)

    def _goal_service(self) -> DurableGoalService | tuple[None, str]:
        store_or_err = self._require_loop_store()
        if isinstance(store_or_err, tuple):
            return store_or_err
        return DurableGoalService(store_or_err)

    async def _tool_create_goal(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        service_or_err = self._goal_service()
        if isinstance(service_or_err, tuple):
            return None, service_or_err[1]
        invoked = ctx.invoked_skill
        if invoked is None or invoked.name.lower() != "goal":
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    "create_goal is only available when the user invoked /goal",
                    "The user has to start this turn with /goal.",
                ),
            )
        objective = _str_arg(args, "objective")
        if not objective:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "create_goal requires a non-empty objective",
                    "Pass a non-empty objective.",
                ),
            )
        try:
            row, created = await service_or_err.create(
                objective=objective,
                session_id=ctx.session_id,
            )
        except GoalConflictError as exc:
            logger.warning(
                "create_goal conflict %s",
                kv(session_id=ctx.session_id, error=str(exc)),
            )
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    str(exc),
                    "Update the open goal instead of creating another.",
                ),
            )
        except ValueError as exc:
            logger.warning(
                "create_goal rejected %s",
                kv(session_id=ctx.session_id, error=str(exc)),
            )
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Fix the objective and try again.",
                ),
            )
        logger.info(
            "create_goal %s",
            kv(session_id=ctx.session_id, goal_id=row.loop_id, created=created, status=row.status),
        )
        return (
            _j(
                {
                    "ok": True,
                    "created": created,
                    "goal": goal_to_json(row),
                    "message": (
                        "Goal armed. Do the first concrete unit of work now. "
                        "Call update_goal complete only when evidence proves the objective."
                        if created
                        else "This goal is already armed; continue the existing work."
                    ),
                }
            ),
            None,
        )

    async def _tool_update_goal(
        self, args: dict[str, Any], ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        service_or_err = self._goal_service()
        if isinstance(service_or_err, tuple):
            return None, service_or_err[1]
        status = _str_arg(args, "status")
        if not status:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "update_goal requires status",
                    "Pass status as active, waiting, or complete.",
                ),
            )
        goal_id = _str_arg(args, "goal_id", "id")
        if not goal_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    "update_goal requires goal_id",
                    "Pass the goal_id from create_goal.",
                ),
            )
        evidence_json: str | None = None
        wake_at_ms: int | None = None
        reason = _str_arg(args, "reason")
        if status == "waiting":
            recheck = _str_arg(args, "recheck_after")
            if recheck:
                try:
                    from monkeybot.scheduler.interval import parse_interval_ms

                    wake_at_ms = int(time.time() * 1000) + parse_interval_ms(recheck)
                except ValueError as exc:
                    return (
                        None,
                        _built_in_tool_error(
                            "validation",
                            f"recheck_after is invalid: {exc}",
                            "Pass a duration such as 30m or 2h, or omit it.",
                        ),
                    )
        if status == "complete":
            evidence_json, gate_error = await self._gate_goal_completion(
                service_or_err,
                args,
                ctx,
                goal_id=goal_id,
            )
            if gate_error is not None:
                return None, gate_error
        try:
            row = await service_or_err.update(
                goal_id=goal_id,
                session_id=ctx.session_id,
                status=status,
                reason=reason or None,
                wake_at_ms=wake_at_ms,
                completion_evidence=evidence_json,
            )
        except GoalNotFoundError as exc:
            logger.warning(
                "update_goal missed %s",
                kv(session_id=ctx.session_id, status=status, error=str(exc)),
            )
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Pass a goal_id that is open in this session.",
                ),
            )
        except ValueError as exc:
            logger.warning(
                "update_goal rejected %s",
                kv(session_id=ctx.session_id, status=status, error=str(exc)),
            )
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    str(exc),
                    "Use status active, waiting, or complete.",
                ),
            )
        logger.info(
            "update_goal %s",
            kv(session_id=ctx.session_id, goal_id=row.loop_id, status=row.status),
        )
        return (
            _j(
                {
                    "ok": True,
                    "goal": goal_to_json(row),
                    "status": row.status,
                }
            ),
            None,
        )

    async def _gate_goal_completion(
        self,
        service: DurableGoalService,
        args: dict[str, Any],
        ctx: TurnContext,
        *,
        goal_id: str,
    ) -> tuple[str | None, str | None]:
        """Return completion evidence JSON, or a tool error string."""
        existing = await service.get(goal_id)
        if existing is None or existing.session_id != ctx.session_id:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    f"no goal {goal_id} in this session",
                    "Pass a goal_id that is open in this session.",
                ),
            )
        parsed = parse_audit(args.get("audit"))
        if isinstance(parsed, str):
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    parsed,
                    "Pass an audit with one proved item per requirement. The goal stays active.",
                ),
            )
        blocked = audit_blocks_completion(parsed)
        if blocked is not None:
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    blocked,
                    "Leave the goal active until every requirement is proved.",
                ),
            )
        view = ctx.transcript_view
        transcript = transcript_excerpt(view()) if view is not None else ""
        verdict = await self._completion_verifier.verify(
            existing.objective or existing.prompt,
            parsed,
            transcript,
            thread_id=ctx.thread_id,
            request_id=ctx.request_id,
        )
        if not verdict.passed:
            detail = "; ".join(verdict.reasons) or "completion judge rejected the audit"
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    f"completion is unproven; the goal stays active. {detail}",
                    "Gather evidence for the remaining requirements, then audit again.",
                ),
            )
        return completion_evidence_json(parsed, verdict), None

    async def _tool_ask_user(
        self, args: dict[str, Any], call: ToolCall, ctx: TurnContext
    ) -> tuple[str | None, str | None]:
        parsed = parse_ask_user_args(args)
        if isinstance(parsed, str):
            return (
                None,
                _built_in_tool_error(
                    "validation",
                    parsed,
                    "Pass a non-empty question. Choices, when set, are 2 to 6 unique short strings.",
                ),
            )
        question, choices = parsed
        bus = ctx.sse_bus
        if bus is None:
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    "ask_user is only available in an interactive chat",
                    "ask_user only works in a live chat that can show the question.",
                ),
            )
        answer = await await_ask_user_answer(
            bus,
            call_id=call.call_id,
            request_id=ctx.request_id,
            question=question,
            choices=choices,
        )
        if answer is None:
            return (
                None,
                _built_in_tool_error(
                    "policy",
                    "ask_user is only available in an interactive chat",
                    "ask_user only works in a live chat that can show the question.",
                ),
            )
        if not answer:
            return (
                None,
                _built_in_tool_error(
                    "runtime",
                    "ask_user received an empty answer",
                    "The host returned no text. Ask again with a clear question.",
                ),
            )
        return (_j({"answer": answer}), None)
