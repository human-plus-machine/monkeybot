from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from monkeybot.core.attachments.catalog import SessionAttachmentCatalog
from monkeybot.core.config.snapshot import current_env
from monkeybot.core.logging_utils import kv
from monkeybot.core.mcp.session_visibility import MCPSessionVisibility
from monkeybot.core.persistence.transcript import TranscriptWriter
from monkeybot.core.runtime.input_admission import InputAdmission
from monkeybot.core.tools.permission import SessionApprovals
from monkeybot.core.tools.read_ledger import FileReadLedger
from monkeybot.gateway.pending_response_bus import TERMINATED_PENDING_KEYS_MAXLEN
from monkeybot.todo_list.store import TodoListStore

from .sse import format_data_event

logger = logging.getLogger(__name__)

_QUIESCE_TURN_TIMEOUT_SEC: float = float(os.environ.get("MONKEYBOT_QUIESCE_TURN_TIMEOUT_SEC", "30"))
_QUIESCE_HARD_CANCEL_TIMEOUT_SEC: float = 5.0

ReplayLane = Literal["primary", "nested"]


@dataclass(frozen=True)
class RemoveResult:
    deleted: bool
    transcript_dir: str | None = None


def _replay_maxlen_from_env() -> int:
    raw = current_env("SSE_REPLAY_MAX", "256")
    try:
        n = int(raw)
        return max(1, n)
    except ValueError:
        return 256


def _nested_replay_maxlen_from_env() -> int:
    raw = current_env("SSE_NESTED_REPLAY_MAX", "").strip()
    if not raw:
        return _replay_maxlen_from_env()
    try:
        return max(1, int(raw))
    except ValueError:
        return _replay_maxlen_from_env()


def _turn_complete_request_id(data_json: str) -> str | None:
    if "TurnComplete" not in data_json:
        return None
    try:
        payload = json.loads(data_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("type") != "TurnComplete":
        return None
    rid = payload.get("request_id")
    if isinstance(rid, str) and rid:
        return rid
    return None


class SessionAlreadyExistsError(Exception): ...


@runtime_checkable
class SessionEventBroker(Protocol):
    async def publish_data(self, data_json: str, *, lane: ReplayLane = "primary") -> int: ...

    async def publish_comment(self, comment_line: str) -> None: ...

    async def subscribe(
        self, last_event_id: int | None
    ) -> tuple[list[str], asyncio.Queue[str]]: ...

    async def unsubscribe(self, queue: asyncio.Queue[str]) -> None: ...


class InMemoryEventBroker:
    def __init__(self, *, primary_maxlen: int, nested_maxlen: int) -> None:
        self._seq = 0
        self._replay_primary: deque[tuple[int, str]] = deque(maxlen=primary_maxlen)
        self._replay_nested: deque[tuple[int, str]] = deque(maxlen=nested_maxlen)
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._lock = asyncio.Lock()
        self._completed_turn_ids: deque[str] = deque(maxlen=256)

    def _replay_lane(self, lane: ReplayLane) -> deque[tuple[int, str]]:
        return self._replay_nested if lane == "nested" else self._replay_primary

    def _merged_replay(self) -> list[tuple[int, str]]:
        return sorted(
            (*self._replay_primary, *self._replay_nested),
            key=lambda item: item[0],
        )

    async def publish_data(self, data_json: str, *, lane: ReplayLane = "primary") -> int:
        completed_rid = _turn_complete_request_id(data_json) if lane == "primary" else None
        async with self._lock:
            if completed_rid is not None and completed_rid in self._completed_turn_ids:
                logger.warning(
                    "suppressing duplicate TurnComplete for request_id=%s",
                    completed_rid,
                )
                return self._seq
            if completed_rid is not None:
                self._completed_turn_ids.append(completed_rid)
            self._seq += 1
            seq = self._seq
            frame = format_data_event(seq, data_json)
            self._replay_lane(lane).append((seq, frame))
            subscribers = list(self._subscribers)
        for q in subscribers:
            await q.put(frame)
        return seq

    async def publish_comment(self, comment_line: str) -> None:
        async with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            await q.put(comment_line)

    async def subscribe(self, last_event_id: int | None) -> tuple[list[str], asyncio.Queue[str]]:
        async with self._lock:
            q: asyncio.Queue[str] = asyncio.Queue()
            self._subscribers.add(q)
            cutoff = last_event_id if last_event_id is not None else 0
            replay_frames = [frame for seq, frame in self._merged_replay() if seq > cutoff]
        return replay_frames, q

    async def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        async with self._lock:
            self._subscribers.discard(queue)


EventBrokerFactory = Callable[[str], SessionEventBroker]
AdmissionBackendFactory = Callable[[str], InputAdmission]


class SessionBus:
    def __init__(
        self,
        *,
        created_at_ms: int,
        agent_md: str | None,
        replay_maxlen: int | None = None,
        nested_replay_maxlen: int | None = None,
        provider: Any | None = None,
        model_name: str | None = None,
        active_mode: str | None = None,
        workspace_root: Path | None = None,
        swarm_id: str | None = None,
        swarm_member: str | None = None,
        swarm_role: str | None = None,
        event_broker: SessionEventBroker | None = None,
        admission: InputAdmission | None = None,
    ) -> None:
        self.created_at_ms = created_at_ms
        self.agent_md = agent_md
        self.provider = provider
        self.model_name = model_name
        self.active_mode: str | None = active_mode
        self.workspace_root: Path | None = workspace_root
        self.swarm_id: str | None = swarm_id
        self.swarm_member: str | None = swarm_member
        self.swarm_role: str | None = swarm_role
        self.pending_swarm_allowed_agents: tuple[str, ...] | None = None
        self.active_plan_path: str | None = None
        self.current_request_id: str | None = None
        self._cancel_requested_for: str | None = None
        self.turn_cancel_event: asyncio.Event | None = None
        primary_maxlen = replay_maxlen if replay_maxlen is not None else _replay_maxlen_from_env()
        nested_maxlen = (
            nested_replay_maxlen
            if nested_replay_maxlen is not None
            else _nested_replay_maxlen_from_env()
        )
        self._default_broker = (
            event_broker
            if isinstance(event_broker, InMemoryEventBroker)
            else InMemoryEventBroker(primary_maxlen=primary_maxlen, nested_maxlen=nested_maxlen)
        )
        self._broker: SessionEventBroker = (
            event_broker if event_broker is not None else self._default_broker
        )
        self.pending_responses: dict[str, asyncio.Future[Any]] = {}
        self.terminated_pending_keys: deque[str] = deque(maxlen=TERMINATED_PENDING_KEYS_MAXLEN)
        self.attachment_catalog: SessionAttachmentCatalog | None = None
        self.todo_store: TodoListStore | None = None
        """Process-local session todo list (not shared across gateway replicas)."""
        self.read_ledger: FileReadLedger | None = None
        """Coding-mode read/write ledger; per session because ``CoreToolExecutor`` is per request."""
        self.mcp_visibility = MCPSessionVisibility()
        """Idle hiding for MCP servers in this chat. The connection stays process-wide."""
        self.mcp_app_contexts: dict[str, str] = {}
        self.transcript_writer: TranscriptWriter | None = None
        """Lazily-created ``TranscriptWriter`` (internal debugging only); None when disabled."""
        self.admission = admission if admission is not None else InputAdmission()
        """Process-local steer + follow-up queues (not shared across gateway replicas)."""
        self.session_approvals = SessionApprovals()
        """Process-local 'always allow' rememberies (not shared across gateway replicas)."""
        self.path_grants: set[str] = set()
        """Folders the user approved for reading this session, including Allow once."""
        self.write_path_grants: set[str] = set()
        """Folders the user approved for writing this session, including Allow once."""
        self.command_grants: set[str] = set()
        """Commands the user approved this session, including Allow once."""
        self.follow_up_retry_task: asyncio.Task[None] | None = None
        """Scheduled drain retry after a failed durable turn-lock acquire."""
        self.subagent_supervisor: Any | None = None
        """Background subagents for this session. Outlives individual turns."""
        self.session_jobs: Any | None = None
        """Local and sandbox background commands for this session. Outlives turns."""
        self.sandbox_session: Any | None = None
        """OpenSandbox container for this chat. Outlives individual turns."""
        self.wake_budget: Any | None = None
        """Shared cap on harness wakes from subagents and background commands."""
        self.background_jobs_survive_turn: bool | None = None
        """Fixed for the session: background commands outlive the turn."""
        self.active_turn_task: asyncio.Task[None] | None = None
        """Background turn task scheduled by ``_schedule_turn``; awaited on DELETE."""

    @property
    def cancel_requested_for(self) -> str | None:
        return self._cancel_requested_for

    @cancel_requested_for.setter
    def cancel_requested_for(self, value: str | None) -> None:
        self._cancel_requested_for = value
        if value is not None and value == self.current_request_id:
            event = self.turn_cancel_event
            if event is not None:
                event.set()

    def request_cancel(self, request_id: str) -> None:
        self._cancel_requested_for = request_id
        event = self.turn_cancel_event
        if event is not None and request_id == self.current_request_id:
            event.set()

    def cancel_follow_up_retry(self) -> None:
        task = self.follow_up_retry_task
        self.follow_up_retry_task = None
        if task is not None and not task.done():
            task.cancel()

    def register_pending(self, pending_key: str) -> asyncio.Future[Any]:
        fut = asyncio.get_running_loop().create_future()
        self.pending_responses[pending_key] = fut
        return fut

    def resolve_pending(self, pending_key: str, payload: Any) -> bool:
        fut = self.pending_responses.get(pending_key)
        if fut is None or fut.done():
            return False
        fut.set_result(payload)
        self.pending_responses.pop(pending_key, None)
        self.terminated_pending_keys.append(pending_key)
        return True

    def abandon_pending_timeout(self, pending_key: str) -> None:
        fut = self.pending_responses.pop(pending_key, None)
        if fut is None:
            return
        if not fut.done():
            fut.cancel()
        self.terminated_pending_keys.append(pending_key)

    def abandon_pending_cancel_all(self) -> None:
        for pending_key in list(self.pending_responses.keys()):
            fut = self.pending_responses.pop(pending_key, None)
            if fut is not None and not fut.done():
                fut.cancel()
            self.terminated_pending_keys.append(pending_key)

    def is_pending_or_terminal(
        self, pending_key: str
    ) -> Literal["pending", "terminated", "unknown"]:
        if pending_key in self.pending_responses:
            return "pending"
        if pending_key in self.terminated_pending_keys:
            return "terminated"
        return "unknown"

    @property
    def _seq(self) -> int:
        return self._default_broker._seq

    @_seq.setter
    def _seq(self, value: int) -> None:
        self._default_broker._seq = value

    @property
    def _replay_primary(self) -> deque[tuple[int, str]]:
        return self._default_broker._replay_primary

    @property
    def _replay_nested(self) -> deque[tuple[int, str]]:
        return self._default_broker._replay_nested

    @property
    def _subscribers(self) -> set[asyncio.Queue[str]]:
        return self._default_broker._subscribers

    @property
    def _lock(self) -> asyncio.Lock:
        return self._default_broker._lock

    def _replay_lane(self, lane: ReplayLane) -> deque[tuple[int, str]]:
        return self._default_broker._replay_lane(lane)

    def _merged_replay(self) -> list[tuple[int, str]]:
        return self._default_broker._merged_replay()

    async def publish_data(self, data_json: str, *, lane: ReplayLane = "primary") -> int:
        return await self._broker.publish_data(data_json, lane=lane)

    async def publish_comment(self, comment_line: str) -> None:
        await self._broker.publish_comment(comment_line)

    async def subscribe(self, last_event_id: int | None) -> tuple[list[str], asyncio.Queue[str]]:
        return await self._broker.subscribe(last_event_id)

    async def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        await self._broker.unsubscribe(queue)

    async def quiesce_active_turn(
        self,
        *,
        timeout_sec: float | None = None,
    ) -> None:
        rid = self.current_request_id
        if rid is not None:
            self.cancel_requested_for = rid
        task = self.active_turn_task
        wait_sec = _QUIESCE_TURN_TIMEOUT_SEC if timeout_sec is None else timeout_sec
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_sec)
            except TimeoutError:
                logger.warning("active turn did not finish before quiesce timeout; hard-cancelling")
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                    await asyncio.wait_for(task, timeout=_QUIESCE_HARD_CANCEL_TIMEOUT_SEC)
            except asyncio.CancelledError:
                pass
        writer = self.transcript_writer
        if writer is not None:
            await writer.drain()


async def _await_user_response(
    bus: SessionBus,
    *,
    pending_key: str,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    from monkeybot.core.runtime.tool_batch import _await_user_response_any

    fut = bus.pending_responses[pending_key]
    return await _await_user_response_any(bus, fut, pending_key, timeout_sec=timeout_sec)


class SessionRegistry:
    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        event_broker_factory: EventBrokerFactory | None = None,
        admission_backend_factory: AdmissionBackendFactory | None = None,
    ) -> None:
        self._sessions: dict[str, SessionBus] = {}
        self._workspace_root = workspace_root
        self._event_broker_factory = event_broker_factory
        self._admission_backend_factory = admission_backend_factory

    def get(self, session_id: str) -> SessionBus | None:
        return self._sessions.get(session_id)

    def create(
        self,
        session_id: str,
        *,
        agent_md: str | None,
        created_at_ms: int,
        provider: Any | None = None,
        model_name: str | None = None,
        active_mode: str | None = None,
        workspace_root: Path | None = None,
        swarm_id: str | None = None,
        swarm_member: str | None = None,
        swarm_role: str | None = None,
    ) -> SessionBus:
        if session_id in self._sessions:
            raise SessionAlreadyExistsError(session_id)
        broker = (
            self._event_broker_factory(session_id)
            if self._event_broker_factory is not None
            else None
        )
        admission = (
            self._admission_backend_factory(session_id)
            if self._admission_backend_factory is not None
            else None
        )
        bus = SessionBus(
            created_at_ms=created_at_ms,
            agent_md=agent_md,
            provider=provider,
            model_name=model_name,
            active_mode=active_mode,
            workspace_root=workspace_root,
            swarm_id=swarm_id,
            swarm_member=swarm_member,
            swarm_role=swarm_role,
            event_broker=broker,
            admission=admission,
        )
        bus.attachment_catalog = SessionAttachmentCatalog(session_id=session_id)
        self._sessions[session_id] = bus
        return bus

    def iter_buses(self) -> list[SessionBus]:
        return list(self._sessions.values())

    def _workspace_for_spill(self) -> Path:
        if self._workspace_root is not None:
            return Path(self._workspace_root).resolve()
        from monkeybot.core.workspace_layout import resolve_agent_workspace_root

        return resolve_agent_workspace_root()

    def _detach(self, session_id: str) -> SessionBus | None:
        bus = self._sessions.pop(session_id, None)
        if bus is None:
            return None
        bus.abandon_pending_cancel_all()
        bus.cancel_follow_up_retry()
        bus.admission.clear_all()
        return bus

    async def _cleanup_spill(self, session_id: str) -> None:
        from monkeybot.core.tools.spill_inventory import cleanup_session_spill_files

        try:
            await cleanup_session_spill_files(self._workspace_for_spill(), session_id)
        except Exception:
            logger.warning(
                "spill cleanup failed %s",
                kv(session_id=session_id),
                exc_info=True,
            )

    def remove(self, session_id: str) -> RemoveResult:
        bus = self._detach(session_id)
        if bus is None:
            return RemoveResult(deleted=False)
        return RemoveResult(deleted=True)

    async def remove_async(self, session_id: str) -> RemoveResult:
        bus = self._detach(session_id)
        if bus is None:
            return RemoveResult(deleted=False)
        supervisor = getattr(bus, "subagent_supervisor", None)
        if supervisor is not None:
            try:
                await supervisor.aclose("session closed")
            except Exception:
                logger.warning(
                    "subagent supervisor close failed %s",
                    kv(session_id=session_id),
                    exc_info=True,
                )
        try:
            await bus.quiesce_active_turn()
        finally:
            session_jobs = getattr(bus, "session_jobs", None)
            if session_jobs is not None:
                try:
                    await session_jobs.aclose("session closed")
                except Exception:
                    logger.warning(
                        "session jobs close failed %s",
                        kv(session_id=session_id),
                        exc_info=True,
                    )
            sandbox_session = getattr(bus, "sandbox_session", None)
            if sandbox_session is not None:
                try:
                    await sandbox_session.aclose()
                except Exception:
                    logger.warning(
                        "sandbox session close failed %s",
                        kv(session_id=session_id),
                        exc_info=True,
                    )
            await self._cleanup_spill(session_id)
        writer = bus.transcript_writer
        if writer is None:
            return RemoveResult(deleted=True)
        return RemoveResult(deleted=True, transcript_dir=str(writer.session_dir))

    async def remove_all_async(self) -> None:
        results = await asyncio.gather(
            *(self.remove_async(sid) for sid in list(self._sessions)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.warning("session remove on shutdown failed", exc_info=result)
