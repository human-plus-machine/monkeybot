from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, unquote, urlparse

if TYPE_CHECKING:
    from pathlib import Path

    from monkeybot.core.llm.provider import Message
    from monkeybot.core.llm.usage import Usage, UsageBreakdown, UsageGranularity, UsageSummary
    from monkeybot.core.persistence.branches import BranchStore
    from monkeybot.core.persistence.durable_runs import SubagentEnvelope, SubagentRunRow
    from monkeybot.core.persistence.goal_ledger import GoalLedgerStore
    from monkeybot.core.persistence.scheduled_loops import (
        ScheduledLoopCreate,
        ScheduledLoopRow,
    )
    from monkeybot.core.persistence.thread_summary import ChatThreadSummary


@dataclass(frozen=True, slots=True)
class ArchivedRow:
    message: Message
    created_at: int
    turn_id: str | None
    message_id: str | None
    archive_id: str
    summary_row_id: str | None
    reason: str
    position: int
    archived_at: int


@runtime_checkable
class HistoryStore(Protocol):
    async def load(self, thread_id: str, limit: int | None = None) -> list[Message]: ...

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
    ) -> None: ...

    async def reset(self, thread_id: str, messages: list[Message]) -> None: ...

    async def reset_archiving(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        reason: str,
        summary_row_id: str | None,
    ) -> int: ...

    async def load_archive(self, thread_id: str) -> list[ArchivedRow]: ...

    async def delete_archive(self, thread_id: str) -> int: ...

    async def delete_rows(self, thread_id: str, row_ids: Collection[str]) -> int: ...

    async def last_row(self, thread_id: str) -> tuple[int, str] | None: ...

    async def list_threads(self, limit: int = 50) -> list[ChatThreadSummary]: ...


class _ThreadMutationTracker:
    __slots__ = ("_thread_versions", "_thread_locks")

    def __init__(self) -> None:
        self._thread_versions: dict[str, int] = {}
        self._thread_locks: dict[str, asyncio.Lock] = {}

    def thread_version(self, thread_id: str) -> int:
        return self._thread_versions.get(thread_id, 0)

    def _bump_thread_version(self, thread_id: str) -> None:
        self._thread_versions[thread_id] = self._thread_versions.get(thread_id, 0) + 1

    def thread_write_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._thread_locks.get(thread_id)
        if lock is None:
            lock = asyncio.Lock()
            self._thread_locks[thread_id] = lock
        return lock


@runtime_checkable
class UsageStore(Protocol):
    async def record(
        self,
        thread_id: str,
        model: str,
        usage: Usage,
        run_id: str | None = None,
        *,
        provider: str = "",
    ) -> None: ...

    async def summary(
        self,
        thread_id: str | None = None,
        since_ms: int | None = None,
    ) -> UsageSummary: ...

    async def breakdown(
        self,
        since_ms: int | None = None,
        *,
        bucket: UsageGranularity = "day",
    ) -> UsageBreakdown: ...


@runtime_checkable
class RunStore(Protocol):
    async def record_started(
        self,
        run_id: str,
        parent_run_id: str | None,
        script: str,
        envelope: SubagentEnvelope,
        scratch_dir: Path,
        *,
        owner_id: str | None = None,
    ) -> None: ...

    async def renew_claim(self, run_id: str, worker_id: str) -> bool: ...

    async def list_stale_claims(
        self, stale_after_ms: int, now_ms: int | None = None
    ) -> list[SubagentRunRow]: ...

    async def record_completed(
        self,
        run_id: str,
        result_json: str,
        *,
        worker_id: str | None = None,
    ) -> bool: ...

    async def record_failed(
        self,
        run_id: str,
        error: str,
        *,
        worker_id: str | None = None,
        result_json: str | None = None,
    ) -> bool: ...

    async def list_running(self) -> list[SubagentRunRow]: ...

    async def get_run(self, run_id: str) -> SubagentRunRow | None: ...


@runtime_checkable
class ScheduledLoopStore(Protocol):
    async def create(self, spec: ScheduledLoopCreate) -> ScheduledLoopRow: ...

    async def get(self, loop_id: str) -> ScheduledLoopRow | None: ...

    async def list_all(self) -> list[ScheduledLoopRow]: ...

    async def list_kind(self, kind: str) -> list[ScheduledLoopRow]: ...

    async def find_open(
        self,
        *,
        session_id: str,
        kind: str,
        statuses: Collection[str],
    ) -> ScheduledLoopRow | None: ...

    async def list_due(self, now_ms: int) -> list[ScheduledLoopRow]: ...

    async def claim_tick(
        self, loop_id: str, worker_id: str, now_ms: int | None = None
    ) -> ScheduledLoopRow | None: ...

    async def release_stale_claims(self, stale_after_ms: int, now_ms: int | None = None) -> int: ...

    async def complete_tick(
        self,
        loop_id: str,
        *,
        worker_id: str,
        error: str | None = None,
        now_ms: int | None = None,
    ) -> ScheduledLoopRow | None: ...

    async def defer_tick(
        self,
        loop_id: str,
        *,
        worker_id: str,
        reason: str,
        now_ms: int | None = None,
    ) -> bool: ...

    async def renew_tick_claim(
        self, loop_id: str, worker_id: str, now_ms: int | None = None
    ) -> bool: ...

    async def pause(self, loop_id: str) -> bool: ...

    async def resume(self, loop_id: str) -> bool: ...

    async def stop(
        self,
        loop_id: str,
        *,
        stop_reason: str = "manual",
        completion_evidence: str | None = None,
    ) -> bool: ...

    async def set_waiting(
        self,
        loop_id: str,
        *,
        reason: str,
        wake_at_ms: int | None,
    ) -> bool: ...

    async def wake(
        self,
        loop_id: str,
        *,
        reason: str,
        source: str,
        now_ms: int | None = None,
    ) -> bool: ...

    async def release_due_waits(self, now_ms: int | None = None) -> int: ...


@runtime_checkable
class SessionTurnLockStore(Protocol):
    async def try_acquire(self, session_id: str, request_id: str) -> bool: ...

    async def release(self, session_id: str, request_id: str) -> None: ...

    async def is_busy(self, session_id: str) -> bool: ...

    async def release_stale_claims(self, stale_after_ms: int, now_ms: int | None = None) -> int: ...


@runtime_checkable
class SessionFlagsStore(Protocol):
    async def get_flag(self, session_id: str, key: str) -> bool: ...

    async def set_flag(self, session_id: str, key: str, value: bool) -> None: ...

    async def delete_session(self, session_id: str) -> None: ...


@runtime_checkable
class StorageBackend(Protocol):
    async def open(self, *, run_schema: bool = True) -> None: ...

    async def close(self) -> None: ...

    def history(self) -> HistoryStore: ...

    def usage(self) -> UsageStore: ...

    def runs(self) -> RunStore: ...

    def scheduled_loops(self) -> ScheduledLoopStore: ...

    def goal_ledger(self) -> GoalLedgerStore | None: ...

    def swarms(self) -> Any | None: ...

    def session_turns(self) -> SessionTurnLockStore: ...

    def session_flags(self) -> SessionFlagsStore: ...

    def branches(self) -> BranchStore: ...

    def outbox(self) -> Any: ...

    shares_outbox: bool


@dataclass(frozen=True)
class FirestoreConfig:
    project: str
    database: str
    prefix: str = ""


def _normalize_postgres_db_url(db_url: str) -> str | None:
    stripped = db_url.strip()
    if stripped.startswith("postgresql://"):
        return stripped
    if stripped.startswith("postgres://"):
        return "postgresql://" + stripped[len("postgres://") :]
    return None


def _parse_firestore_config(db_url: str) -> FirestoreConfig | None:
    stripped = db_url.strip()
    if not stripped.startswith("firestore://"):
        return None
    parsed = urlparse(stripped)
    project = unquote(parsed.hostname or "")
    if not project:
        raise ValueError(f"Firestore URL missing project id: {db_url!r}")
    database = unquote(parsed.path.lstrip("/")) or "(default)"
    prefix = parse_qs(parsed.query).get("prefix", [""])[0]
    return FirestoreConfig(project=project, database=database, prefix=prefix)


def create_storage_backend(
    db_url: str, *, agent_scope: str = "", agent_root: Path | None = None
) -> StorageBackend:
    if db_url.startswith("sqlite://"):
        from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend

        return SQLiteStorageBackend(db_url, agent_scope, agent_root)
    pg_url = _normalize_postgres_db_url(db_url)
    if pg_url is not None:
        try:
            from monkeybot.core.persistence.postgres import PostgresStorageBackend
        except ImportError as exc:
            raise RuntimeError(
                "asyncpg is not installed. Run: pip install 'monkeybot[postgres]'"
            ) from exc
        return PostgresStorageBackend(pg_url, agent_scope)
    fs_config = _parse_firestore_config(db_url)
    if fs_config is not None:
        try:
            from monkeybot.core.persistence.firestore import FirestoreStorageBackend
        except ImportError as exc:
            raise RuntimeError(
                "google-cloud-firestore is not installed. Run: pip install 'monkeybot[firestore]'"
            ) from exc
        return FirestoreStorageBackend(fs_config, agent_scope)
    raise ValueError(f"Unsupported DB URL scheme: {db_url!r}")
