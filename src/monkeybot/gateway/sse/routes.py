"""
FastAPI routes and app factory for the v2 SSE gateway.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, FastAPI, File, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from monkeybot.core.attachments.config import (
    ALLOWED_MIME_TYPES,
    attachments_enabled_from_env,
    normalize_upload_mime,
)
from monkeybot.core.attachments.store import (
    AttachmentSessionLimitError,
    AttachmentStore,
    AttachmentTooLargeError,
    UnsupportedAttachmentTypeError,
)
from monkeybot.core.config.settings import CommandsConfig, ModesConfig, PlansConfig
from monkeybot.core.config.snapshot import context_window_tokens, get_config_store
from monkeybot.core.llm.usage import UsageGranularity
from monkeybot.core.logging_utils import kv
from monkeybot.core.path_safety import path_contained_under
from monkeybot.core.persistence.usage_buckets import coerce_granularity, validate_hour_bucket_window
from monkeybot.core.plans import PlanStore, PlanSummary
from monkeybot.core.runtime.context_budget import SUMMARY_TRIGGER_RATIO
from monkeybot.core.runtime.events import (
    QueuedInputAccepted,
    SessionModeChanged,
    event_to_json,
)
from monkeybot.core.runtime.input_admission import (
    AdmissionQueueFullError,
    FollowUpItem,
    FollowUpNotFoundError,
)
from monkeybot.core.tools.change_recorder import ChangeRevertError, ChangeStore
from monkeybot.core.tools.fs_worker import run_fs
from monkeybot.core.tools.workspace_service import WorkspaceError, WorkspaceFileService
from monkeybot.core.types.content_blocks import ContentBlock, Text
from monkeybot.core.verifier.rewrite_effects import VerifierRewriteEffects
from monkeybot.todo_list.store import TodoListStore

from .goal_routes import build_goals_router
from .loop_port import LoopPort, UsagePort
from .models import (
    AdmissionAcceptedResponse,
    AgentUsageResponse,
    APIError,
    AskUserPOST,
    AttachmentUploadResponse,
    CancelRequest,
    ChatTitleRequest,
    CommandDefinitionResponse,
    CommandsListResponse,
    CreateSessionRequest,
    CreateSessionResponse,
    DeleteSessionResponse,
    ElicitationPOST,
    FrontendToolResultPOST,
    HealthResponse,
    InvokeCommandRequest,
    ModeDefinitionResponse,
    PlanItemResponse,
    PlanSummaryResponse,
    QueueRequest,
    ReplyBodyFields,
    ReplyRequest,
    ReplyResponse,
    RevertChangesRequest,
    SessionModeResponse,
    SessionPlansResponse,
    SessionUsageResponse,
    SetActivePlanRequest,
    SetSessionModeRequest,
    SteerRequest,
    ToolConfirmationPOST,
    WarmPrefixRequest,
    WarmPrefixResponse,
    error_payload_dict,
)
from .reload import build_admin_router
from .reply_body import ReplyBodyError, normalize_reply_to_user_content
from .scheduler_routes import build_scheduler_router
from .session_bus import SessionAlreadyExistsError, SessionBus, SessionRegistry
from .sse import format_active_requests, format_ping
from .swarm_routes import SwitchModelRequest, build_swarms_router
from .workspace_layout import resolve_agent_workspace_root

logger = logging.getLogger(__name__)


def get_registry(request: Request) -> SessionRegistry:
    """FastAPI dependency returning the process-local session registry."""
    return cast(SessionRegistry, request.app.state.registry)


def _attachment_store(request: Request) -> AttachmentStore | None:
    return getattr(request.app.state, "attachment_store", None)


def _rewrite_effects() -> VerifierRewriteEffects:
    """Goal ledger and progress tracker of the live gateway runtime."""
    from monkeybot.gateway.sse.app import gateway_runtime

    return VerifierRewriteEffects(
        ledger=gateway_runtime.goal_ledger, tracker=gateway_runtime.progress_tracker
    )


def _default_loop_port(registry: SessionRegistry) -> LoopPort:
    """Fallback loop that only clears busy state (no events); wire a real LoopPort in production."""

    class _DefaultLoop:
        async def start_turn(
            self,
            session_id: str,
            request_id: str,
            user_content: list[ContentBlock],
            *,
            provenance: str = "human",
        ) -> None:
            _ = (request_id, user_content, provenance)
            bus = registry.get(session_id)
            if bus is not None:
                bus.current_request_id = None

    return _DefaultLoop()


def _require_bus(reg: SessionRegistry, session_id: str) -> SessionBus:
    bus = reg.get(session_id)
    if bus is None:
        raise APIError(
            404,
            "SESSION_NOT_FOUND",
            "Unknown session",
            uuid.uuid4().hex,
        )
    return bus


async def clear_session_todo_list(
    *,
    session_id: str,
    bus: SessionBus | None,
    workspace_root: Path,
    realtime: Any | None,
) -> None:
    """Empty the session todo list in memory and on the debug mirror.

    A live chat store is cleared in place so its id counter survives. When the
    chat has no store yet, the list is rebuilt from ``todos.json`` and then
    cleared, and attached to the bus so the next turn keeps that counter.
    A voice store for the same session is cleared too.
    """
    if realtime is not None:
        await realtime.clear_todo_store(session_id)
    store = bus.todo_store if bus is not None else None
    if store is None:
        store = TodoListStore(session_id, workspace_root=workspace_root)
        await store.hydrate_from_disk()
        if bus is not None:
            bus.todo_store = store
    await store.clear()


def _parse_user_content(
    *,
    body: ReplyBodyFields,
    session_id: str,
    request: Request,
) -> list[ContentBlock]:
    try:
        return normalize_reply_to_user_content(
            message=body.message,
            content=body.content,
            session_id=session_id,
            attachment_store=_attachment_store(request),
        )
    except ReplyBodyError as exc:
        status = 404 if exc.code == "ATTACHMENT_NOT_FOUND" else 400
        raise APIError(status, exc.code, str(exc), uuid.uuid4().hex) from exc


async def _try_acquire_turn(
    *,
    bus: SessionBus,
    storage: Any,
    session_id: str,
    request_id: str,
    busy_is_error: bool,
) -> bool:
    """Acquire the session turn lock. Return True if acquired.

    When ``busy_is_error`` is True, raise ``SESSION_BUSY`` instead of returning False.
    """
    if storage is None:
        if bus.current_request_id is not None:
            if busy_is_error:
                raise APIError(
                    409,
                    "SESSION_BUSY",
                    "Session already processing a request",
                    uuid.uuid4().hex,
                )
            return False
        return True
    acquired = await storage.session_turns().try_acquire(session_id, request_id)
    if acquired:
        return True
    if busy_is_error:
        raise APIError(
            409,
            "SESSION_BUSY",
            "Session already processing a request",
            uuid.uuid4().hex,
        )
    return False


def _block_voice_calls(request: Request, session_id: str) -> None:
    """Refuse new voice calls until :func:`_unblock_voice_calls`.

    409 ``SESSION_BUSY`` when a call is connecting or live, or another history
    change is running: a call writes history without the turn lock and keeps
    the thread it resolved at connect.
    """
    realtime = getattr(request.app.state, "realtime_manager", None)
    if realtime is not None and not realtime.begin_rewrite(session_id):
        raise APIError(
            409,
            "SESSION_BUSY",
            "Wait for the voice call or chat history change to finish",
            uuid.uuid4().hex,
        )


def _unblock_voice_calls(request: Request, session_id: str) -> None:
    realtime = getattr(request.app.state, "realtime_manager", None)
    if realtime is not None:
        realtime.end_rewrite(session_id)


def _current_modes_config() -> ModesConfig:
    cfg = get_config_store().current_or_none()
    return cfg.modes if cfg is not None else ModesConfig()


def _current_plans_config() -> PlansConfig:
    cfg = get_config_store().current_or_none()
    return cfg.plans if cfg is not None else PlansConfig()


def _current_commands_config() -> CommandsConfig:
    cfg = get_config_store().current_or_none()
    return cfg.commands if cfg is not None else CommandsConfig()


_COMMAND_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def render_command_prompt(
    template: str,
    *,
    args: str = "",
    active_plan: PlanSummary | None = None,
    active_plan_path: str | None = None,
    mode: str | None = None,
) -> str:
    """Single-pass literal placeholder expansion for declarative command prompts."""
    values = {
        "args": args,
        "active_plan_path": (
            active_plan.path if active_plan is not None else (active_plan_path or "")
        ),
        "active_plan_title": active_plan.title if active_plan is not None else "",
        "active_plan_next_step": (
            active_plan.next_item.text
            if active_plan is not None and active_plan.next_item is not None
            else ""
        ),
        "active_plan_summary": (
            PlanStore.format_prompt_summary(active_plan) if active_plan is not None else ""
        ),
        "mode": mode or "",
    }
    return _COMMAND_PLACEHOLDER_RE.sub(
        lambda m: values[m.group(1)] if m.group(1) in values else m.group(0),
        template,
    )


def _plan_response(plan: PlanSummary) -> PlanSummaryResponse:
    return PlanSummaryResponse(
        path=plan.path,
        title=plan.title,
        updated_at=plan.updated_at_ms / 1000.0,
        total_items=plan.total,
        completed_items=plan.done,
        items=[
            PlanItemResponse(text=item.text, completed=item.checked, line=item.line_no)
            for item in plan.items
        ],
    )


def _plans_response(
    bus: SessionBus,
    plans_cfg: PlansConfig,
    ws_root: Path,
) -> SessionPlansResponse:
    if not plans_cfg.enabled:
        return SessionPlansResponse(
            enabled=False,
            plans_dir=plans_cfg.directory,
            active_plan_path=bus.active_plan_path,
            plans=[],
        )
    try:
        store = PlanStore(ws_root, plans_cfg.directory)
    except ValueError:
        return SessionPlansResponse(
            enabled=plans_cfg.enabled,
            plans_dir=plans_cfg.directory,
            active_plan_path=bus.active_plan_path,
            plans=[],
        )
    listed = store.list_plans()
    active = store.get_active_plan(bus.active_plan_path)
    return SessionPlansResponse(
        enabled=True,
        plans_dir=plans_cfg.directory,
        active_plan_path=active.path if active is not None else bus.active_plan_path,
        plans=[_plan_response(p) for p in listed],
    )


def _resolve_plan_selection(
    store: PlanStore,
    ws_root: Path,
    raw_path: str,
) -> PlanSummary:
    norm = raw_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if (
        not norm
        or "\x00" in norm
        or norm.startswith("/")
        or norm.startswith("~")
        or (len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":")
        or Path(raw_path).is_absolute()
        or ".." in PurePosixPath(norm).parts
    ):
        raise APIError(
            400,
            "INVALID_PLAN_PATH",
            f"Invalid workspace-relative plan path {raw_path!r}",
            uuid.uuid4().hex,
        )
    candidate = (
        ws_root / norm
        if (norm == store.directory or norm.startswith(f"{store.directory}/"))
        else (store.plans_root / norm)
    )
    if path_contained_under(store.plans_root, candidate) is None:
        raise APIError(
            400,
            "INVALID_PLAN_PATH",
            f"Plan path {raw_path!r} must stay inside {store.directory}",
            uuid.uuid4().hex,
        )
    summary = store.get_plan(norm)
    if summary is None:
        raise APIError(
            404,
            "PLAN_NOT_FOUND",
            f"Plan file {raw_path!r} was not found under {store.directory}",
            uuid.uuid4().hex,
        )
    return summary


def _validate_mode_name(modes_cfg: ModesConfig, mode: str) -> str:
    target = mode.strip()
    if not modes_cfg.is_active:
        raise APIError(
            400,
            "INVALID_MODE",
            "No session modes are configured in monkeybot.yaml.",
            uuid.uuid4().hex,
        )
    if modes_cfg.get(target) is None:
        available = ", ".join(modes_cfg.names())
        raise APIError(
            400,
            "INVALID_MODE",
            f"Unknown mode {target!r}; available modes: {available}",
            uuid.uuid4().hex,
        )
    return target


def _mode_response(bus: SessionBus, modes_cfg: ModesConfig) -> SessionModeResponse:
    available = [
        ModeDefinitionResponse(
            name=defn.name,
            description=defn.description,
            tools=defn.tool_scope.to_json_value(),
            writable_paths=list(defn.tool_scope.writable_paths),
            allow_task=defn.allow_task,
        )
        for defn in modes_cfg.definitions
    ]
    return SessionModeResponse(mode=bus.active_mode, available_modes=available)


def _schedule_turn(
    *,
    bus: SessionBus,
    loop_ref: LoopPort,
    storage: Any,
    session_id: str,
    request_id: str,
    user_content: list[ContentBlock],
    provenance: str = "human",
) -> None:
    """Background a turn and drain follow-up queue when it finishes."""

    async def _turn() -> None:
        try:
            await loop_ref.start_turn(session_id, request_id, user_content, provenance=provenance)
        except Exception:
            logger.exception(
                "scheduled turn failed %s",
                kv(session_id=session_id, request_id=request_id),
            )
        finally:
            if storage is not None:
                await storage.session_turns().release(session_id, request_id)
            if bus.current_request_id == request_id:
                bus.current_request_id = None
            supervisor = getattr(bus, "subagent_supervisor", None)
            if supervisor is not None:
                await supervisor.wake_if_idle()
            session_jobs = getattr(bus, "session_jobs", None)
            if session_jobs is not None:
                await session_jobs.wake_if_idle()
            # Steers drain only at the top of each inner turn. A promote during
            # the final inner turn would otherwise sit in `_steer` until a later
            # turn (or vanish on cancel). Put those items back on the follow-up
            # FIFO so they still start their own turn.
            bus.admission.restore_promoted_steers()
            await _drain_follow_up(
                bus=bus,
                loop_ref=loop_ref,
                storage=storage,
                session_id=session_id,
            )

    task = asyncio.create_task(_turn())
    bus.active_turn_task = task

    def _clear(done: asyncio.Task[None]) -> None:
        if bus.active_turn_task is done:
            bus.active_turn_task = None

    task.add_done_callback(_clear)


def _harness_wake_still_needed(item: FollowUpItem, supervisor: Any, session_jobs: Any) -> bool:
    """True when a harness follow-up still has a run or a job the model has not awaited.

    An empty id list on one side does not count. A job-only wake used to be
    dropped because an empty run list looks like "nothing left to report".
    """
    runs = item.harness_run_ids
    jobs = item.harness_job_ids
    if not runs and not jobs:
        from monkeybot.core.context.slash_skills import SWARM_WAKE_PREFIX

        if any(
            isinstance(block, Text) and block.text.startswith(SWARM_WAKE_PREFIX)
            for block in item.content
        ):
            return True
        if supervisor is None:
            return True
        return bool(supervisor.runs_still_need_wake(runs))
    run_needed = False
    if runs:
        run_needed = supervisor is None or bool(supervisor.runs_still_need_wake(runs))
    job_needed = False
    if jobs:
        job_needed = session_jobs is None or bool(session_jobs.jobs_still_need_wake(jobs))
    return run_needed or job_needed


async def _drain_follow_up(
    *,
    bus: SessionBus,
    loop_ref: LoopPort,
    storage: Any,
    session_id: str,
) -> None:
    """Start the next queued follow-up if the session is idle.

    Queues are process-local (same as ``SessionBus``); multi-replica gateways
    do not share steer/follow-up state across instances.

    When the durable turn lock cannot be acquired (e.g. held by another replica
    or a crashed claim that has not yet gone stale), the item is requeued and a
    delayed retry is scheduled. After waiting longer than the session-turn stale
    window the item is dropped so the queue cannot wedge permanently.
    """
    if bus.current_request_id is not None:
        return
    item = bus.admission.pop_follow_up()
    if item is None:
        return
    # Between pop and the lock acquire below, DELETE can mark this id dropped.
    # finish_follow_up_drain / requeue_follow_up_front honor that so we do not
    # start a turn after returning 204.
    if storage is not None:
        acquired = await storage.session_turns().try_acquire(session_id, item.request_id)
        if not acquired:
            now_ms = int(time.time() * 1000)
            first_fail = item.first_lock_fail_at_ms or now_ms
            waited_ms = now_ms - first_fail
            give_up_ms = _follow_up_lock_wait_ms()
            if waited_ms >= give_up_ms:
                logger.error(
                    "follow-up dropped; turn lock held past wait budget %s",
                    kv(
                        session_id=session_id,
                        request_id=item.request_id,
                        waited_ms=waited_ms,
                        give_up_ms=give_up_ms,
                    ),
                )
                bus.admission.finish_follow_up_drain(item.request_id)
                # Continue with the next queued item (if any).
                await _drain_follow_up(
                    bus=bus,
                    loop_ref=loop_ref,
                    storage=storage,
                    session_id=session_id,
                )
                return
            logger.warning(
                "follow-up requeued; lock held elsewhere %s",
                kv(
                    session_id=session_id,
                    request_id=item.request_id,
                    waited_ms=waited_ms,
                    retry_s=_follow_up_lock_retry_s(),
                ),
            )
            requeued = bus.admission.requeue_follow_up_front(
                FollowUpItem(
                    request_id=item.request_id,
                    content=item.content,
                    first_lock_fail_at_ms=first_fail,
                    provenance=item.provenance,
                    harness_run_ids=item.harness_run_ids,
                    harness_job_ids=item.harness_job_ids,
                )
            )
            if not requeued:
                await _drain_follow_up(
                    bus=bus,
                    loop_ref=loop_ref,
                    storage=storage,
                    session_id=session_id,
                )
                return
            _schedule_follow_up_retry(
                bus=bus,
                loop_ref=loop_ref,
                storage=storage,
                session_id=session_id,
            )
            return
    if not bus.admission.finish_follow_up_drain(item.request_id):
        if storage is not None:
            await storage.session_turns().release(session_id, item.request_id)
        await _drain_follow_up(
            bus=bus,
            loop_ref=loop_ref,
            storage=storage,
            session_id=session_id,
        )
        return
    supervisor = getattr(bus, "subagent_supervisor", None)
    session_jobs = getattr(bus, "session_jobs", None)
    if item.provenance == "harness" and not _harness_wake_still_needed(
        item, supervisor, session_jobs
    ):
        if storage is not None:
            await storage.session_turns().release(session_id, item.request_id)
        await _drain_follow_up(
            bus=bus,
            loop_ref=loop_ref,
            storage=storage,
            session_id=session_id,
        )
        return
    bus.cancel_follow_up_retry()
    bus.current_request_id = item.request_id
    logger.info(
        "follow-up promoted %s",
        kv(session_id=session_id, request_id=item.request_id, provenance=item.provenance),
    )
    _schedule_turn(
        bus=bus,
        loop_ref=loop_ref,
        storage=storage,
        session_id=session_id,
        request_id=item.request_id,
        user_content=item.content,
        provenance=item.provenance,
    )


def _follow_up_lock_retry_s() -> float:
    """Delay between follow-up drain retries when the turn lock is held."""
    raw = os.environ.get("MONKEYBOT_FOLLOW_UP_LOCK_RETRY_S", "").strip()
    if not raw:
        return 1.0
    try:
        return max(0.05, float(raw))
    except ValueError:
        return 1.0


def _follow_up_lock_wait_ms() -> int:
    """Max time to retry a follow-up blocked on the durable turn lock.

    Defaults to the session-turn stale window so a crashed claim can expire and
    be released on the next ``try_acquire`` before we give up.
    """
    raw = os.environ.get("MONKEYBOT_FOLLOW_UP_LOCK_WAIT_MS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    try:
        from monkeybot.core.persistence.session_turn_locks import session_turn_stale_ms

        return session_turn_stale_ms()
    except Exception:
        return 600_000


def _schedule_follow_up_retry(
    *,
    bus: SessionBus,
    loop_ref: LoopPort,
    storage: Any,
    session_id: str,
) -> None:
    """Schedule a single delayed ``_drain_follow_up`` (deduped per bus).

    When called from inside the active retry task (lock still held after a drain
    attempt), replace that task so another delay is scheduled after we return.
    """
    existing = bus.follow_up_retry_task
    current = asyncio.current_task()
    if existing is not None and not existing.done() and existing is not current:
        return

    async def _retry() -> None:
        try:
            await asyncio.sleep(_follow_up_lock_retry_s())
            await _drain_follow_up(
                bus=bus,
                loop_ref=loop_ref,
                storage=storage,
                session_id=session_id,
            )
        except asyncio.CancelledError:
            raise
        finally:
            if bus.follow_up_retry_task is asyncio.current_task():
                bus.follow_up_retry_task = None

    bus.follow_up_retry_task = asyncio.create_task(_retry())


async def _publish_admission_accepted(
    bus: SessionBus,
    *,
    request_id: str,
    queue: Literal["steer", "follow_up"],
    position: int,
) -> AdmissionAcceptedResponse:
    await bus.publish_data(
        event_to_json(
            QueuedInputAccepted(
                request_id=request_id,
                queue=queue,
                position=position,
            )
        )
    )
    logger.info(
        "admission accepted %s",
        kv(request_id=request_id, queue=queue, position=position),
    )
    return AdmissionAcceptedResponse(request_id=request_id, queue=queue, position=position)


class _StaticUsagePort:
    """UsagePort that returns zeroed aggregates (Story 7 placeholder)."""

    async def session_usage(
        self,
        session_id: str,
        *,
        since: str | None,
    ) -> dict[str, Any]:
        _ = since
        cw = context_window_tokens()
        st = max(1, int(cw * SUMMARY_TRIGGER_RATIO))
        return {
            "session_id": session_id,
            "turns": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cost_usd": 0.0,
            "period_start": 0,
            "period_end": 0,
            "last_prompt_tokens": 0,
            "estimated_prompt_tokens": 0,
            "summarization_threshold_tokens": st,
            "context_window_tokens": cw,
        }

    async def agent_usage(
        self, *, since: str | None, bucket: UsageGranularity | None = None
    ) -> dict[str, Any]:
        _ = since, bucket
        return AgentUsageResponse().model_dump()


async def _ping_loop(bus: SessionBus) -> None:
    """Emit `: ping N` heartbeats every 0.5s until cancelled."""
    n = 0
    try:
        while True:
            await asyncio.sleep(0.5)
            n += 1
            await bus.publish_comment(format_ping(n))
    except asyncio.CancelledError:
        raise


def _validate_since(since: str | None, request_id: str) -> None:
    """Reject a malformed ``since`` query param instead of silently ignoring it.

    ``since`` is expected to be a unix-ms timestamp; anything else (e.g. a
    negative number, empty string, or non-numeric text) would otherwise be
    swallowed by the downstream ``str.isdigit()`` check and cause the filter
    to be silently dropped rather than surfacing the caller's mistake.
    """
    if since is not None and not since.isdigit():
        raise APIError(
            400,
            "BAD_REQUEST",
            "`since` must be a non-negative integer (unix ms)",
            request_id,
        )


def _validate_bucket(bucket: str | None, request_id: str) -> UsageGranularity:
    """Reject an unknown ``bucket`` query param instead of silently defaulting."""
    try:
        return coerce_granularity(bucket)
    except ValueError as exc:
        raise APIError(400, "BAD_REQUEST", str(exc), request_id) from exc


def _validate_hour_bucket_window(
    since: str | None,
    granularity: UsageGranularity,
    request_id: str,
) -> None:
    """Reject hour-bucket requests without ``since`` or with an oversized window."""
    since_ms = int(since) if since is not None and since.isdigit() else None
    try:
        validate_hour_bucket_window(since_ms, granularity)
    except ValueError as exc:
        raise APIError(400, "BAD_REQUEST", str(exc), request_id) from exc


def _parse_last_event_id(request: Request) -> int | None:
    raw = request.headers.get("last-event-id")
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _workspace_api_enabled() -> bool:
    """Opt out with ``MONKEYBOT_WORKSPACE_API=0`` (or ``false`` / ``no`` / ``off``)."""
    v = os.environ.get("MONKEYBOT_WORKSPACE_API", "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _api_workspace_root() -> Path:
    """Workspace root for listing/reads from ``paths.workspace_root`` in monkeybot.yaml."""
    return resolve_agent_workspace_root()


def _workspace_exc_to_api(exc: WorkspaceError) -> APIError:
    rid = uuid.uuid4().hex
    if exc.code == "not_found":
        return APIError(404, "NOT_FOUND", str(exc), rid)
    return APIError(400, "BAD_REQUEST", str(exc), rid)


def _chat_history_api_enabled() -> bool:
    """Opt out with ``MONKEYBOT_CHAT_HISTORY_API=0``."""
    v = os.environ.get("MONKEYBOT_CHAT_HISTORY_API", "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _chat_title_provider(request: Request) -> Any:
    """Chat provider for a title call.

    Startup stores the runtime on the serving app. Tests can set the same
    attribute. When it is missing, use the process runtime the gateway built.
    """
    runtime = getattr(request.app.state, "gateway_runtime", None)
    if runtime is None:
        from monkeybot.gateway.sse.app import gateway_runtime as runtime

    return getattr(runtime, "provider", None)


def _storage_backend(request: Request) -> Any:
    backend = getattr(request.app.state, "storage", None)
    if backend is None:
        raise APIError(
            503,
            "STORAGE_UNAVAILABLE",
            "Storage backend is not initialized",
            uuid.uuid4().hex,
        )
    return backend


Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def create_app(
    *,
    loop_port: LoopPort | None = None,
    usage_port: UsagePort | None = None,
    registry: SessionRegistry | None = None,
    lifespan: Lifespan | None = None,
) -> FastAPI:
    """
    Build a FastAPI app with v2 SSE routes.

    For tests, pass FakeLoopPort / custom UsagePort. Story 8 wires the real loop.
    """
    reg = registry or SessionRegistry(workspace_root=resolve_agent_workspace_root())
    loop = loop_port or _default_loop_port(reg)
    usage = usage_port or _StaticUsagePort()

    app = FastAPI(
        title="monkeybot v2 Gateway",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.registry = reg
    app.state.loop = loop
    app.state.usage = usage
    if not hasattr(app.state, "attachment_store"):
        app.state.attachment_store = None

    @app.exception_handler(APIError)
    async def api_error_handler(_request: Request, exc: APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload_dict(exc.code, exc.message, exc.request_id),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        rid = uuid.uuid4().hex
        errors = exc.errors()
        message = "; ".join(str(e.get("msg", "")) for e in errors) or "Validation error"
        return JSONResponse(
            status_code=400,
            content=error_payload_dict("BAD_REQUEST", message, rid),
        )

    api = APIRouter()

    @api.post("/sessions", status_code=201, response_model=CreateSessionResponse)
    async def create_session(
        body: CreateSessionRequest,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> CreateSessionResponse:
        """Create a session and its event bus."""
        created_at_ms = int(time.time() * 1000)
        sid = body.session_id or str(uuid.uuid4())
        if body.session_id:
            from monkeybot.core.persistence.thread_summary import reserved_thread_id_error

            error_message = reserved_thread_id_error(sid)
            if error_message is not None:
                raise APIError(400, "BAD_REQUEST", error_message, uuid.uuid4().hex)
        modes_cfg = _current_modes_config()
        initial_mode = (
            _validate_mode_name(modes_cfg, body.mode)
            if body.mode is not None
            else modes_cfg.default
        )
        session_provider = None
        session_model = None
        if body.model_provider or body.model_name:
            from monkeybot.core.config.settings import get_provider_config

            try:
                provider_cfg = get_provider_config(
                    provider=body.model_provider,
                    model_name=body.model_name,
                    config=get_config_store().current_or_none(),
                )
                session_provider = provider_cfg.provider
                session_model = provider_cfg.model
            except Exception as exc:
                raise APIError(
                    400,
                    "MODEL_UNAVAILABLE",
                    f"Model provider '{body.model_provider}' unavailable: {exc}",
                    uuid.uuid4().hex,
                ) from exc
            from monkeybot.providers._openai_compat import (  # noqa: PLC0415
                warm_provider_connection,
            )

            await warm_provider_connection(session_provider)
        session_workspace_root: Path | None = None
        if body.workspace_root:
            candidate_root = Path(body.workspace_root).expanduser().resolve()
            if not candidate_root.is_dir():
                raise APIError(
                    400,
                    "BAD_REQUEST",
                    f"workspace_root is not a directory: {body.workspace_root}",
                    uuid.uuid4().hex,
                )
            session_workspace_root = candidate_root
        try:
            reg_dep.create(
                sid,
                agent_md=body.agent_md,
                created_at_ms=created_at_ms,
                provider=session_provider,
                model_name=session_model,
                active_mode=initial_mode,
                workspace_root=session_workspace_root,
            )
        except SessionAlreadyExistsError:
            raise APIError(
                409,
                "SESSION_ALREADY_EXISTS",
                f"Session {sid} already exists",
                uuid.uuid4().hex,
            ) from None
        from monkeybot.gateway.sse.app import gateway_runtime

        gateway_runtime.schedule_prefix_warm(
            provider=session_provider or gateway_runtime.provider,
            model_name=session_model,
            agent_md_path=Path(body.agent_md) if body.agent_md else None,
            active_mode=initial_mode,
        )
        return CreateSessionResponse(session_id=sid, created_at=created_at_ms)

    @api.post("/api/warm-prefix", status_code=202, response_model=WarmPrefixResponse)
    async def warm_prefix(
        body: WarmPrefixRequest | None = None,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> WarmPrefixResponse:
        """Schedule a background local-Ollama KV prefix pre-warm."""
        from monkeybot.gateway.sse.app import gateway_runtime

        bus = reg_dep.get(body.session_id) if body and body.session_id else None
        scheduled = gateway_runtime.schedule_prefix_warm(
            provider=bus.provider if bus is not None and bus.provider is not None else None,
            model_name=bus.model_name if bus is not None else None,
            agent_md_path=Path(bus.agent_md) if bus is not None and bus.agent_md else None,
            active_mode=bus.active_mode if bus is not None else None,
        )
        return WarmPrefixResponse(scheduled=scheduled)

    @api.delete("/sessions/{session_id}", response_model=DeleteSessionResponse)
    async def delete_session(
        session_id: str,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> DeleteSessionResponse:
        """End a session: cancel pending work and free its in-process state.

        Idempotent — deleting an unknown or already-deleted session_id returns
        ``deleted=false`` rather than a 404, since the end state (no session) is
        identical. When transcripts were enabled for the session, returns
        ``transcript_dir`` (the folder containing ``transcript.ndjson``).
        """
        result = await reg_dep.remove_async(session_id)
        ChangeStore(_api_workspace_root()).delete_session(session_id)
        return DeleteSessionResponse(
            deleted=result.deleted,
            transcript_dir=result.transcript_dir,
        )

    @api.delete("/sessions/{session_id}/todos")
    async def clear_session_todos(
        session_id: str,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, bool]:
        """Drop the session todo list. Idempotent when it is already empty."""
        await clear_session_todo_list(
            session_id=session_id,
            bus=reg_dep.get(session_id),
            workspace_root=_api_workspace_root(),
            realtime=getattr(request.app.state, "realtime_manager", None),
        )
        return {"ok": True}

    @api.get("/sessions/{session_id}/mode", response_model=SessionModeResponse)
    async def get_session_mode(
        session_id: str,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> SessionModeResponse:
        """Return the active mode and available configured modes for a session."""
        bus = _require_bus(reg_dep, session_id)
        return _mode_response(bus, _current_modes_config())

    @api.put("/sessions/{session_id}/mode", response_model=SessionModeResponse)
    async def put_session_mode(
        session_id: str,
        body: SetSessionModeRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> SessionModeResponse:
        """Switch a session's active operating mode while idle."""
        bus = _require_bus(reg_dep, session_id)
        modes_cfg = _current_modes_config()
        target = _validate_mode_name(modes_cfg, body.mode)
        storage = getattr(request.app.state, "storage", None)
        lock_id = f"mode:{uuid.uuid4().hex}"
        _block_voice_calls(request, session_id)
        try:
            await _try_acquire_turn(
                bus=bus,
                storage=storage,
                session_id=session_id,
                request_id=lock_id,
                busy_is_error=True,
            )
            try:
                if bus.current_request_id is not None:
                    raise APIError(
                        409,
                        "SESSION_BUSY",
                        "Session already processing a request",
                        uuid.uuid4().hex,
                    )
                prev = bus.active_mode
                bus.active_mode = target
                if prev != target:
                    await bus.publish_data(
                        event_to_json(
                            SessionModeChanged(
                                request_id="",
                                session_id=session_id,
                                previous_mode=prev,
                                mode=target,
                                reason=body.reason,
                            )
                        )
                    )
                return _mode_response(bus, modes_cfg)
            finally:
                if storage is not None:
                    await storage.session_turns().release(session_id, lock_id)
        finally:
            _unblock_voice_calls(request, session_id)

    @api.put("/sessions/{session_id}/model")
    async def put_session_model(
        session_id: str,
        body: SwitchModelRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, Any]:
        bus = _require_bus(reg_dep, session_id)
        from monkeybot.core.config.settings import get_provider_config

        try:
            provider_cfg = get_provider_config(
                provider=body.provider,
                model_name=body.model_name,
                config=get_config_store().current_or_none(),
            )
        except Exception as exc:
            raise APIError(
                400,
                "MODEL_UNAVAILABLE",
                f"Model '{body.model_name}' unavailable: {exc}",
                uuid.uuid4().hex,
            ) from exc
        storage = getattr(request.app.state, "storage", None)
        lock_id = f"model:{uuid.uuid4().hex}"
        _block_voice_calls(request, session_id)
        try:
            await _try_acquire_turn(
                bus=bus,
                storage=storage,
                session_id=session_id,
                request_id=lock_id,
                busy_is_error=True,
            )
            try:
                if bus.current_request_id is not None:
                    raise APIError(
                        409,
                        "SESSION_BUSY",
                        "Session already processing a request",
                        uuid.uuid4().hex,
                    )
                bus.provider = provider_cfg.provider
                bus.model_name = provider_cfg.model
                provider_name = getattr(provider_cfg.provider, "name", None) or body.provider or ""
                return {"provider": str(provider_name), "model_name": bus.model_name}
            finally:
                if storage is not None:
                    await storage.session_turns().release(session_id, lock_id)
        finally:
            _unblock_voice_calls(request, session_id)

    @api.get("/commands", response_model=CommandsListResponse)
    async def list_commands() -> CommandsListResponse:
        """Return configured declarative slash commands from monkeybot.yaml."""
        cmds_cfg = _current_commands_config()
        return CommandsListResponse(
            commands=[
                CommandDefinitionResponse(
                    name=cmd.name,
                    description=cmd.description,
                    mode=cmd.mode,
                    requires_active_plan=cmd.requires_active_plan,
                )
                for cmd in cmds_cfg.definitions
            ]
        )

    @api.get("/sessions/{session_id}/plans", response_model=SessionPlansResponse)
    async def get_session_plans(
        session_id: str,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> SessionPlansResponse:
        """List workspace markdown plans and the session's active plan selection."""
        bus = _require_bus(reg_dep, session_id)
        ws_root = bus.workspace_root or _api_workspace_root()
        return _plans_response(bus, _current_plans_config(), ws_root)

    @api.put("/sessions/{session_id}/plans/active", response_model=SessionPlansResponse)
    async def put_session_active_plan(
        session_id: str,
        body: SetActivePlanRequest,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> SessionPlansResponse:
        """Pin or clear the active workspace plan file for a session."""
        bus = _require_bus(reg_dep, session_id)
        plans_cfg = _current_plans_config()
        ws_root = bus.workspace_root or _api_workspace_root()
        if body.path is None or not body.path.strip():
            bus.active_plan_path = None
            return _plans_response(bus, plans_cfg, ws_root)
        try:
            store = PlanStore(ws_root, plans_cfg.directory)
        except ValueError as exc:
            raise APIError(
                400,
                "INVALID_PLAN_PATH",
                str(exc),
                uuid.uuid4().hex,
            ) from None
        summary = _resolve_plan_selection(store, ws_root, body.path)
        bus.active_plan_path = summary.path
        return _plans_response(bus, plans_cfg, ws_root)

    @api.post("/sessions/{session_id}/commands/{name}", response_model=ReplyResponse)
    async def invoke_session_command(
        session_id: str,
        name: str,
        body: InvokeCommandRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> ReplyResponse:
        """Expand a declarative slash command and schedule a turn."""
        bus = _require_bus(reg_dep, session_id)
        cmd_cfg = _current_commands_config().get(name)
        if cmd_cfg is None:
            raise APIError(
                404,
                "COMMAND_NOT_FOUND",
                f"Unknown command {name!r}",
                uuid.uuid4().hex,
            )
        plans_cfg = _current_plans_config()
        ws_root = bus.workspace_root or _api_workspace_root()
        active_plan: PlanSummary | None = None
        if plans_cfg.enabled:
            try:
                active_plan = PlanStore(ws_root, plans_cfg.directory).get_active_plan(
                    bus.active_plan_path
                )
            except ValueError:
                active_plan = None
        if cmd_cfg.requires_active_plan and active_plan is None:
            raise APIError(
                409,
                "NO_ACTIVE_PLAN",
                f"Command '/{cmd_cfg.name}' requires an active plan, but none is active.",
                uuid.uuid4().hex,
            )
        modes_cfg = _current_modes_config()
        target_mode = (
            _validate_mode_name(modes_cfg, cmd_cfg.mode) if cmd_cfg.mode is not None else None
        )
        effective_mode = target_mode if target_mode is not None else bus.active_mode
        prompt_text = render_command_prompt(
            cmd_cfg.prompt,
            args=body.args,
            active_plan=active_plan,
            active_plan_path=active_plan.path if active_plan is not None else bus.active_plan_path,
            mode=effective_mode,
        )
        request_id = body.request_id or uuid.uuid4().hex
        storage = getattr(request.app.state, "storage", None)
        await _try_acquire_turn(
            bus=bus,
            storage=storage,
            session_id=session_id,
            request_id=request_id,
            busy_is_error=True,
        )
        if bus.current_request_id is not None:
            if storage is not None:
                await storage.session_turns().release(session_id, request_id)
            raise APIError(
                409,
                "SESSION_BUSY",
                "Session already processing a request",
                uuid.uuid4().hex,
            )
        bus.current_request_id = request_id
        if target_mode is not None and bus.active_mode != target_mode:
            prev_mode = bus.active_mode
            bus.active_mode = target_mode
            await bus.publish_data(
                event_to_json(
                    SessionModeChanged(
                        request_id=request_id,
                        session_id=session_id,
                        previous_mode=prev_mode,
                        mode=target_mode,
                        reason=f"command:{cmd_cfg.name}",
                    )
                )
            )
        _schedule_turn(
            bus=bus,
            loop_ref=request.app.state.loop,
            storage=storage,
            session_id=session_id,
            request_id=request_id,
            user_content=[Text(text=prompt_text)],
        )
        return ReplyResponse(request_id=request_id)

    @api.post("/sessions/{session_id}/reply", response_model=ReplyResponse)
    async def post_reply(
        session_id: str,
        body: ReplyRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> ReplyResponse:
        """Accept a user message and schedule the agent loop in the background."""
        bus = _require_bus(reg_dep, session_id)
        modes_cfg = _current_modes_config()
        target_mode = _validate_mode_name(modes_cfg, body.mode) if body.mode is not None else None
        storage = getattr(request.app.state, "storage", None)
        await _try_acquire_turn(
            bus=bus,
            storage=storage,
            session_id=session_id,
            request_id=body.request_id,
            busy_is_error=True,
        )
        user_content = _parse_user_content(body=body, session_id=session_id, request=request)
        if body.swarm_allowed_agents is not None:
            bus.pending_swarm_allowed_agents = tuple(
                item.strip()
                for item in body.swarm_allowed_agents
                if isinstance(item, str) and item.strip()
            )
        bus.current_request_id = body.request_id
        if target_mode is not None and bus.active_mode != target_mode:
            prev_mode = bus.active_mode
            bus.active_mode = target_mode
            await bus.publish_data(
                event_to_json(
                    SessionModeChanged(
                        request_id=body.request_id,
                        session_id=session_id,
                        previous_mode=prev_mode,
                        mode=target_mode,
                        reason="reply",
                    )
                )
            )
        _schedule_turn(
            bus=bus,
            loop_ref=request.app.state.loop,
            storage=storage,
            session_id=session_id,
            request_id=body.request_id,
            user_content=user_content,
        )
        return ReplyResponse(request_id=body.request_id)

    @api.post(
        "/sessions/{session_id}/steer",
        response_model=AdmissionAcceptedResponse,
        status_code=202,
    )
    async def post_steer(
        session_id: str,
        body: SteerRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> AdmissionAcceptedResponse:
        """Enqueue mid-turn user text; injected after the current tool batch."""
        bus = _require_bus(reg_dep, session_id)
        # Capture once: subsequent awaits (parsing, enqueue) may cross a turn
        # boundary if the in-flight turn completes concurrently, so the id
        # reported back to the caller must reflect the turn that was busy at
        # acceptance time, not whatever is current when we respond.
        current_request_id = bus.current_request_id
        if current_request_id is None:
            raise APIError(
                409,
                "SESSION_IDLE",
                "Session is idle; use POST /reply instead of /steer",
                uuid.uuid4().hex,
            )
        user_content = _parse_user_content(body=body, session_id=session_id, request=request)
        try:
            position = bus.admission.enqueue_steer(user_content)
        except AdmissionQueueFullError as exc:
            logger.warning(
                "steer queue full %s",
                kv(session_id=session_id, max_size=exc.max_size),
            )
            raise APIError(
                429,
                "STEER_QUEUE_FULL",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        return await _publish_admission_accepted(
            bus,
            request_id=current_request_id,
            queue="steer",
            position=position,
        )

    @api.post(
        "/sessions/{session_id}/queue",
        response_model=AdmissionAcceptedResponse,
        status_code=202,
    )
    async def post_queue(
        session_id: str,
        body: QueueRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> AdmissionAcceptedResponse:
        """Enqueue a follow-up, or start immediately when the session is idle."""
        bus = _require_bus(reg_dep, session_id)
        user_content = _parse_user_content(body=body, session_id=session_id, request=request)
        storage = getattr(request.app.state, "storage", None)
        acquired = await _try_acquire_turn(
            bus=bus,
            storage=storage,
            session_id=session_id,
            request_id=body.request_id,
            busy_is_error=False,
        )
        if acquired:
            bus.current_request_id = body.request_id
            _schedule_turn(
                bus=bus,
                loop_ref=request.app.state.loop,
                storage=storage,
                session_id=session_id,
                request_id=body.request_id,
                user_content=user_content,
            )
            return await _publish_admission_accepted(
                bus,
                request_id=body.request_id,
                queue="follow_up",
                position=0,
            )
        try:
            position = bus.admission.enqueue_follow_up(body.request_id, user_content)
        except AdmissionQueueFullError as exc:
            logger.warning(
                "follow-up queue full %s",
                kv(session_id=session_id, max_size=exc.max_size),
            )
            raise APIError(
                429,
                "FOLLOW_UP_QUEUE_FULL",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        # Idle locally but durable lock held elsewhere: schedule retries so the
        # queue cannot sit forever waiting for a turn-complete that never comes
        # on this replica.
        _schedule_follow_up_retry(
            bus=bus,
            loop_ref=request.app.state.loop,
            storage=storage,
            session_id=session_id,
        )
        return await _publish_admission_accepted(
            bus,
            request_id=body.request_id,
            queue="follow_up",
            position=position,
        )

    @api.post(
        "/sessions/{session_id}/queue/{request_id}/steer",
        response_model=AdmissionAcceptedResponse,
        status_code=202,
    )
    async def post_promote_queue_to_steer(
        session_id: str,
        request_id: str,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> AdmissionAcceptedResponse:
        """Promote a queued follow-up into the in-flight turn's steer queue.

        Only meaningful while a turn is live. Idle sessions drain follow-ups
        automatically; promoting then returns 409 ``SESSION_IDLE``.
        """
        bus = _require_bus(reg_dep, session_id)
        current_request_id = bus.current_request_id
        if current_request_id is None:
            raise APIError(
                409,
                "SESSION_IDLE",
                "Session is idle; queued follow-ups drain automatically",
                uuid.uuid4().hex,
            )
        try:
            position = bus.admission.promote_follow_up(request_id)
        except FollowUpNotFoundError as exc:
            raise APIError(
                409,
                "FOLLOW_UP_NOT_FOUND",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        except AdmissionQueueFullError as exc:
            logger.warning(
                "steer queue full on promote %s",
                kv(session_id=session_id, request_id=request_id, max_size=exc.max_size),
            )
            raise APIError(
                429,
                "STEER_QUEUE_FULL",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        except ValueError as exc:
            raise APIError(
                400,
                "BAD_REQUEST",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        logger.info(
            "follow-up promoted %s",
            kv(
                session_id=session_id,
                request_id=request_id,
                current_request_id=current_request_id,
                position=position,
            ),
        )
        return await _publish_admission_accepted(
            bus,
            request_id=current_request_id,
            queue="steer",
            position=position,
        )

    @api.delete(
        "/sessions/{session_id}/queue/{request_id}",
        status_code=204,
    )
    async def delete_queued_follow_up(
        session_id: str,
        request_id: str,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> Response:
        """Drop a queued follow-up so it will not drain or promote."""
        bus = _require_bus(reg_dep, session_id)
        try:
            bus.admission.drop_follow_up(request_id)
        except FollowUpNotFoundError as exc:
            raise APIError(
                409,
                "FOLLOW_UP_NOT_FOUND",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        except ValueError as exc:
            raise APIError(
                400,
                "BAD_REQUEST",
                str(exc),
                uuid.uuid4().hex,
            ) from exc
        logger.info(
            "follow-up dropped %s",
            kv(session_id=session_id, request_id=request_id),
        )
        return Response(status_code=204)

    @api.post(
        "/sessions/{session_id}/attachments",
        status_code=201,
        response_model=AttachmentUploadResponse,
    )
    async def post_attachment(
        session_id: str,
        request: Request,
        file: UploadFile = File(...),
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> AttachmentUploadResponse:
        if not attachments_enabled_from_env():
            raise APIError(404, "NOT_FOUND", "Attachments are disabled", uuid.uuid4().hex)
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(404, "SESSION_NOT_FOUND", "Unknown session", uuid.uuid4().hex)
        store = _attachment_store(request)
        if store is None:
            raise APIError(404, "NOT_FOUND", "Attachments are disabled", uuid.uuid4().hex)
        filename = (file.filename or "upload").strip() or "upload"
        mime_type = normalize_upload_mime(file.content_type, filename)
        if mime_type not in ALLOWED_MIME_TYPES:
            raise APIError(
                415,
                "UNSUPPORTED_MEDIA_TYPE",
                f"Unsupported mime type: {mime_type}",
                uuid.uuid4().hex,
            )
        data = await file.read()
        try:
            stored = store.save(
                session_id,
                data=data,
                mime_type=mime_type,
                filename=filename,
            )
        except AttachmentTooLargeError as exc:
            raise APIError(413, "PAYLOAD_TOO_LARGE", str(exc), uuid.uuid4().hex) from exc
        except UnsupportedAttachmentTypeError as exc:
            raise APIError(415, "UNSUPPORTED_MEDIA_TYPE", str(exc), uuid.uuid4().hex) from exc
        except AttachmentSessionLimitError as exc:
            raise APIError(400, "BAD_REQUEST", str(exc), uuid.uuid4().hex) from exc
        return AttachmentUploadResponse(
            attachment_id=stored.attachment_id,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
            filename=stored.filename,
            created_at=stored.created_at_ms,
        )

    @api.get("/sessions/{session_id}/events")
    async def stream_events(
        session_id: str,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> StreamingResponse:
        """SSE stream with replay, ActiveRequests snapshot, and ping heartbeats."""
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(
                404,
                "SESSION_NOT_FOUND",
                "Unknown session",
                uuid.uuid4().hex,
            )
        last_id = _parse_last_event_id(request)

        async def gen() -> AsyncIterator[bytes]:
            replay, q = await bus.subscribe(last_id)
            ping_task = asyncio.create_task(_ping_loop(bus))
            try:
                for frame in replay:
                    yield frame.encode("utf-8")
                active_ids = [bus.current_request_id] if bus.current_request_id else []
                yield format_active_requests(active_ids).encode("utf-8")
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(q.get(), timeout=1.0)
                    except TimeoutError:
                        continue
                    yield frame.encode("utf-8")
            except asyncio.CancelledError:
                raise
            finally:
                ping_task.cancel()
                try:
                    await ping_task
                except asyncio.CancelledError:
                    pass
                await bus.unsubscribe(q)

        headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    @api.post("/sessions/{session_id}/cancel", status_code=200)
    async def post_cancel(
        session_id: str,
        body: CancelRequest,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> Response:
        """Record cancel intent for the agent loop (integration in a later story)."""
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(
                404,
                "SESSION_NOT_FOUND",
                "Unknown session",
                uuid.uuid4().hex,
            )
        bus.request_cancel(body.request_id)
        bus.admission.clear_steer()
        for fut in list(bus.pending_responses.values()):
            if not fut.done():
                fut.cancel()
        bus.abandon_pending_cancel_all()
        return Response(status_code=200)

    @api.post(
        "/sessions/{session_id}/tool-confirmations/{tool_call_id}",
        status_code=202,
    )
    async def post_tool_confirmation(
        session_id: str,
        tool_call_id: str,
        body: ToolConfirmationPOST,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, bool]:
        rid = uuid.uuid4().hex
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(404, "SESSION_NOT_FOUND", "Unknown session", rid)
        state = bus.is_pending_or_terminal(tool_call_id)
        if state == "unknown":
            raise APIError(
                404,
                "PENDING_UNKNOWN",
                "Pending response id is not registered for this session",
                rid,
            )
        if state == "terminated":
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        payload: dict[str, Any] = {"approved": body.approved}
        if body.reason is not None:
            payload["reason"] = body.reason
        if body.always:
            payload["always"] = True
        if not bus.resolve_pending(tool_call_id, payload):
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        return {"ok": True}

    @api.post("/sessions/{session_id}/ask-user/{tool_call_id}", status_code=202)
    async def post_ask_user(
        session_id: str,
        tool_call_id: str,
        body: AskUserPOST,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, bool]:
        rid = uuid.uuid4().hex
        answer = body.answer.strip()
        if not answer:
            raise APIError(400, "EMPTY_ANSWER", "ask_user requires a non-empty answer", rid)
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(404, "SESSION_NOT_FOUND", "Unknown session", rid)
        state = bus.is_pending_or_terminal(tool_call_id)
        if state == "unknown":
            raise APIError(
                404,
                "PENDING_UNKNOWN",
                "Pending response id is not registered for this session",
                rid,
            )
        if state == "terminated":
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        if not bus.resolve_pending(tool_call_id, {"answer": answer}):
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        return {"ok": True}

    @api.post("/sessions/{session_id}/elicitations/{elicitation_id}", status_code=202)
    async def post_elicitation(
        session_id: str,
        elicitation_id: str,
        body: ElicitationPOST,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, bool]:
        rid = uuid.uuid4().hex
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(404, "SESSION_NOT_FOUND", "Unknown session", rid)
        state = bus.is_pending_or_terminal(elicitation_id)
        if state == "unknown":
            raise APIError(
                404,
                "PENDING_UNKNOWN",
                "Pending response id is not registered for this session",
                rid,
            )
        if state == "terminated":
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        payload = {"user_data": body.user_data}
        if not bus.resolve_pending(elicitation_id, payload):
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        return {"ok": True}

    @api.post(
        "/sessions/{session_id}/frontend-tool-results/{tool_call_id}",
        status_code=202,
    )
    async def post_frontend_tool_result(
        session_id: str,
        tool_call_id: str,
        body: FrontendToolResultPOST,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, bool]:
        rid = uuid.uuid4().hex
        bus = reg_dep.get(session_id)
        if bus is None:
            raise APIError(404, "SESSION_NOT_FOUND", "Unknown session", rid)
        state = bus.is_pending_or_terminal(tool_call_id)
        if state == "unknown":
            raise APIError(
                404,
                "PENDING_UNKNOWN",
                "Pending response id is not registered for this session",
                rid,
            )
        if state == "terminated":
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        parsed: list[ContentBlock] = []
        for item in body.result:
            try:
                parsed.append(ContentBlock.from_dict(item))
            except ValueError as exc:
                raise APIError(400, "BAD_REQUEST", str(exc), rid) from exc
        payload = {
            "result": [b.to_dict() for b in parsed],
            "is_error": body.is_error,
        }
        if not bus.resolve_pending(tool_call_id, payload):
            raise APIError(
                409,
                "STALE_PENDING_RESPONSE",
                "This pending response was already resolved, cancelled, or timed out",
                rid,
            )
        return {"ok": True}

    @api.get("/sessions/{session_id}/changes")
    async def list_changes(session_id: str) -> dict[str, Any]:
        """Recorded workspace writes for this session, oldest first."""
        try:
            changes = ChangeStore(_api_workspace_root()).list_changes(session_id)
        except ValueError as exc:
            raise APIError(400, "BAD_REQUEST", str(exc), uuid.uuid4().hex) from exc
        return {"changes": changes}

    @api.get("/sessions/{session_id}/changes/{change_id}/content")
    async def change_content(session_id: str, change_id: str) -> dict[str, Any]:
        """Before/after text for one change. Binary and oversized files omit bodies."""
        try:
            payload = ChangeStore(_api_workspace_root()).content(session_id, change_id)
        except ValueError as exc:
            raise APIError(400, "BAD_REQUEST", str(exc), uuid.uuid4().hex) from exc
        if payload is None:
            raise APIError(404, "NOT_FOUND", "Unknown change", uuid.uuid4().hex)
        return payload

    @api.post("/sessions/{session_id}/changes/revert")
    async def revert_changes(
        session_id: str,
        body: RevertChangesRequest,
        request: Request,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> dict[str, Any]:
        """Restore files to their pre-image. 409 when the file changed since the edit."""
        rid = uuid.uuid4().hex
        if not body.change_ids and not body.request_id:
            raise APIError(
                400,
                "BAD_REQUEST",
                "Pass change_ids or request_id",
                rid,
            )
        bus = reg_dep.get(session_id)
        storage = getattr(request.app.state, "storage", None)
        held = False
        if bus is not None:
            await _try_acquire_turn(
                bus=bus,
                storage=storage,
                session_id=session_id,
                request_id=rid,
                busy_is_error=True,
            )
            held = storage is not None
        try:
            try:
                paths = ChangeStore(_api_workspace_root()).revert(
                    session_id,
                    change_ids=body.change_ids,
                    request_id=body.request_id,
                    force=body.force,
                )
            except ValueError as exc:
                raise APIError(400, "BAD_REQUEST", str(exc), rid) from exc
            except ChangeRevertError as exc:
                names = ", ".join(exc.paths)
                if exc.code == "too_large":
                    raise APIError(
                        409, "CHANGE_TOO_LARGE", f"too large to undo: {names}", rid
                    ) from exc
                raise APIError(
                    409, "CHANGE_CONFLICT", f"changed since the edit: {names}", rid
                ) from exc
        finally:
            if held and storage is not None:
                await storage.session_turns().release(session_id, rid)
        return {"ok": True, "paths": paths}

    @api.get("/sessions/{session_id}/usage", response_model=SessionUsageResponse)
    async def get_usage(
        session_id: str,
        request: Request,
        since: str | None = None,
        reg_dep: SessionRegistry = Depends(get_registry),
    ) -> SessionUsageResponse:
        """Return token/cost aggregates for the session (UsagePort backend)."""
        _validate_since(since, uuid.uuid4().hex)
        if reg_dep.get(session_id) is None:
            raise APIError(
                404,
                "SESSION_NOT_FOUND",
                "Unknown session",
                uuid.uuid4().hex,
            )
        usage_ref: UsagePort = request.app.state.usage
        raw = await usage_ref.session_usage(session_id, since=since)
        return SessionUsageResponse.model_validate(raw)

    @api.get("/usage", response_model=AgentUsageResponse)
    async def get_agent_usage(
        request: Request,
        since: str | None = None,
        bucket: str | None = None,
    ) -> AgentUsageResponse:
        """Return agent-wide totals and spend split by model / time bucket."""
        rid = uuid.uuid4().hex
        _validate_since(since, rid)
        granularity = _validate_bucket(bucket, rid)
        _validate_hour_bucket_window(since, granularity, rid)
        usage_ref: UsagePort = request.app.state.usage
        raw = await usage_ref.agent_usage(since=since, bucket=granularity)
        return AgentUsageResponse.model_validate(raw)

    @api.get("/api/workspace/tree")
    async def workspace_tree(
        path: str | None = None,
    ) -> dict[str, Any]:
        """List one directory under the gateway workspace (repo-relative ``path``)."""
        if not _workspace_api_enabled():
            raise APIError(
                404,
                "NOT_FOUND",
                "Workspace API is disabled",
                uuid.uuid4().hex,
            )
        rel = path.strip() if path and path.strip() else None
        ws = WorkspaceFileService(_api_workspace_root())
        try:
            entries = await run_fs(ws.list_directory, rel)
        except WorkspaceError as exc:
            raise _workspace_exc_to_api(exc) from exc
        display = rel if rel else "."
        return {"path": display, "entries": entries}

    @api.get("/api/workspace/file")
    async def workspace_file(
        path: str,
        offset: int = 1,
        limit: int | None = 200,
    ) -> dict[str, Any]:
        """Read a text slice from a file under the gateway workspace (numbered lines)."""
        if not _workspace_api_enabled():
            raise APIError(
                404,
                "NOT_FOUND",
                "Workspace API is disabled",
                uuid.uuid4().hex,
            )
        if not path or not str(path).strip():
            raise APIError(
                400,
                "BAD_REQUEST",
                "path query parameter is required",
                uuid.uuid4().hex,
            )
        ws = WorkspaceFileService(_api_workspace_root())
        try:
            result = await run_fs(ws.read_file, path.strip(), offset=offset, limit=limit)
        except WorkspaceError as exc:
            raise _workspace_exc_to_api(exc) from exc
        return {
            "path": result["path"],
            "content": result["content"],
            "start_line": result["start_line"],
            "end_line": result["end_line"],
            "total_lines": result["total_lines"],
            "truncated": result["truncated"],
        }

    @api.get("/api/chat-history")
    async def chat_history_list(
        request: Request,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List recent persisted chat threads."""
        if not _chat_history_api_enabled():
            raise APIError(
                404,
                "NOT_FOUND",
                "Chat history API is disabled",
                uuid.uuid4().hex,
            )
        from monkeybot.core.persistence.thread_summary import ChatThreadSummary
        from monkeybot.core.runtime.history_rewrite import overlay_active_previews

        backend = _storage_backend(request)
        cap = max(1, min(limit, 200))
        listed: list[ChatThreadSummary] = await backend.history().list_threads(cap)
        rows = await overlay_active_previews(backend.history(), backend.branches(), listed)
        return {
            "threads": [
                {
                    "session_id": row.thread_id,
                    "last_message_at": row.last_message_at,
                    "message_count": row.message_count,
                    "preview": row.preview,
                }
                for row in rows
            ]
        }

    @api.get("/api/chat-history/{session_id}")
    async def chat_history_detail(
        session_id: str,
        request: Request,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return the active branch's persisted turns plus its branch navigator points."""
        if not _chat_history_api_enabled():
            raise APIError(
                404,
                "NOT_FOUND",
                "Chat history API is disabled",
                uuid.uuid4().hex,
            )
        from monkeybot.core.persistence.thread_summary import messages_to_wire
        from monkeybot.core.runtime.history_rewrite import load_active_history

        backend = _storage_backend(request)
        cap = max(1, min(limit, 500))
        key = session_id.strip()
        view = await load_active_history(backend.history(), backend.branches(), key, limit=cap)
        return {
            "session_id": session_id,
            "branch_id": view.branch_id,
            "branch_points": view.branch_points,
            "messages": messages_to_wire(view.messages, thread_id=key, include_anchors=True),
        }

    @api.post("/api/chat-title")
    async def chat_title(body: ChatTitleRequest, request: Request) -> dict[str, Any]:
        """Name a chat from its first user message and the first assistant reply.

        ``title`` is null when the reply has not landed yet, or the model call
        fails. Callers retry. A failure here must not surface as a 500.
        """
        if not _chat_history_api_enabled():
            raise APIError(
                404,
                "NOT_FOUND",
                "Chat history API is disabled",
                uuid.uuid4().hex,
            )
        from monkeybot.core.runtime.chat_title import (
            CHAT_TITLE_TIMEOUT_SECONDS,
            generate_chat_title,
            opening_turn_texts,
            title_model_id,
        )
        from monkeybot.core.runtime.history_rewrite import load_active_history

        backend = _storage_backend(request)
        key = body.session_id.strip()
        try:
            view = await load_active_history(backend.history(), backend.branches(), key, limit=None)
        except Exception:
            logger.warning("chat title history load failed %s", kv(session_id=key), exc_info=True)
            return {"title": None}
        user_text, assistant_text = opening_turn_texts(view.messages)
        if not assistant_text.strip():
            return {"title": None}
        provider = _chat_title_provider(request)
        if provider is None:
            logger.warning("chat title skipped; no provider %s", kv(session_id=key))
            return {"title": None}
        model = title_model_id()
        logger.info("chat title model call %s", kv(session_id=key, model=model))
        try:
            title = await asyncio.wait_for(
                generate_chat_title(provider, model, user_text, assistant_text),
                timeout=CHAT_TITLE_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning("chat title generation failed %s", kv(session_id=key), exc_info=True)
            return {"title": None}
        return {"title": title}

    @api.delete("/api/chat-history/{session_id}")
    async def chat_history_delete(
        session_id: str,
        request: Request,
    ) -> dict[str, bool]:
        """Clear one transcript, its branches, and any backend-specific thread summary.

        The ``deleted`` response is an idempotent wipe acknowledgment, not an
        indication that a persisted thread previously existed. 409 while a turn
        or voice call is running, since either could write after the wipe.
        """
        if not _chat_history_api_enabled():
            raise APIError(
                404,
                "NOT_FOUND",
                "Chat history API is disabled",
                uuid.uuid4().hex,
            )
        from monkeybot.core.runtime.history_rewrite import purge_session_branches

        backend = _storage_backend(request)
        thread_id = session_id.strip()
        request_id = uuid.uuid4().hex
        turns = backend.session_turns()
        _block_voice_calls(request, thread_id)
        try:
            if not await turns.try_acquire(thread_id, request_id):
                raise APIError(
                    409,
                    "SESSION_BUSY",
                    "Wait for the current turn to finish before deleting this chat",
                    uuid.uuid4().hex,
                )
            try:
                await purge_session_branches(
                    backend.history(), backend.branches(), thread_id, effects=_rewrite_effects()
                )
                ChangeStore(_api_workspace_root()).delete_session(thread_id)
            except Exception:
                logger.exception(
                    "chat history delete failed %s",
                    kv(session_id=thread_id),
                )
                raise
            finally:
                await turns.release(thread_id, request_id)
        finally:
            _unblock_voice_calls(request, thread_id)
        logger.info("chat history deleted %s", kv(session_id=thread_id))
        return {"deleted": True}

    from .history_routes import register_history_rewrite_routes

    register_history_rewrite_routes(api)
    app.include_router(api)
    app.include_router(build_scheduler_router(loop_port=loop, registry=reg))
    app.include_router(build_goals_router())
    app.include_router(build_swarms_router())
    app.include_router(build_admin_router())

    @app.get("/health", response_model=HealthResponse)
    async def health(request: Request) -> HealthResponse:
        """Liveness probe without authentication."""
        raw = getattr(request.app.state, "memory_status", "unknown")
        memory = cast(
            Literal["enabled", "disabled", "unavailable", "unknown"],
            raw if raw in ("enabled", "disabled", "unavailable", "unknown") else "unknown",
        )
        detail = getattr(request.app.state, "memory_detail", None)
        return HealthResponse(
            status="ok",
            version="2.0.0",
            memory=memory,
            memory_detail=detail if isinstance(detail, str) else None,
        )

    return app
