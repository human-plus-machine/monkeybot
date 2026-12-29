"""PostgreSQL storage backend (requires ``pip install 'monkeybot[postgres]'``)."""

from __future__ import annotations

import builtins
import json
import logging
import os
import time
import uuid
from collections.abc import Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import asyncpg

from monkeybot.core.llm.provider import Message, Role
from monkeybot.core.llm.usage import (
    Usage,
    UsageBreakdown,
    UsageBucket,
    UsageGranularity,
    UsageSeriesPoint,
    UsageSummary,
)
from monkeybot.core.loop_yield import LoopYield
from monkeybot.core.memory.ids import outbox_id, utc_now_iso
from monkeybot.core.memory.outbox import (
    STATUS_COMMITTED,
    STATUS_DEAD,
    STATUS_PENDING,
    OutboxRow,
    backoff_iso,
    is_permanent_error,
)
from monkeybot.core.persistence.archive import archived_row, kept_row_ids, unmatched_indexes
from monkeybot.core.persistence.backends import ArchivedRow
from monkeybot.core.persistence.branches import (
    BRANCH_COLUMNS,
    ROOT_BRANCH_ID,
    BranchRecord,
    implicit_root,
    record_from_mapping,
)
from monkeybot.core.persistence.durable_runs import (
    _SUBAGENT_COLUMNS,
    SubagentEnvelope,
    SubagentRunRow,
    _tuple_to_run_row,
)
from monkeybot.core.persistence.errors import AmbiguousCommitError
from monkeybot.core.persistence.row_ids import loaded_row_id, row_id_for_insert, split_row_ids
from monkeybot.core.persistence.row_meta import (
    RowMeta,
    carry_created_at,
    match_stored,
    stored_text,
)
from monkeybot.core.persistence.scheduled_loops import (
    _SCHEDULED_LOOP_COLUMNS,
    GOAL_MAX_CONSECUTIVE_ERRORS,
    OpenGoalExistsError,
    ScheduledLoopCreate,
    ScheduledLoopRow,
    _map_loop_tuples,
    _try_row_from_tuple,
    planned_create,
    resolve_complete_tick,
    resolve_now_ms,
)
from monkeybot.core.persistence.thread_summary import (
    BRANCH_THREAD_ID_PREFIX,
    SUBAGENT_THREAD_ID_PREFIX,
    ChatThreadSummary,
    preview_from_content_blob,
)
from monkeybot.core.persistence.usage_buckets import postgres_bucket_sql
from monkeybot.core.types.content_blocks import ContentBlock

logger = logging.getLogger(__name__)

_VALID_ROLES: tuple[str, ...] = ("user", "assistant", "system")

_SCHEMA_DDLS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS conversation_history (
    id BIGSERIAL PRIMARY KEY,
    thread_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    agent_scope TEXT NOT NULL DEFAULT ''
)""",
    """CREATE TABLE IF NOT EXISTS subagent_runs (
    run_id TEXT PRIMARY KEY,
    parent_run_id TEXT,
    script TEXT NOT NULL,
    envelope_json TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    error_json TEXT,
    started_at BIGINT,
    finished_at BIGINT,
    scratch_dir TEXT,
    worker_id TEXT,
    claimed_at BIGINT
)""",
    """CREATE TABLE IF NOT EXISTS turn_usage (
    id BIGSERIAL PRIMARY KEY,
    thread_id TEXT NOT NULL,
    run_id TEXT,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cached_tokens INTEGER NOT NULL,
    cost_usd DOUBLE PRECISION NOT NULL,
    duration_ms INTEGER NOT NULL,
    created_at BIGINT NOT NULL,
    context_json TEXT,
    estimated_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    provider TEXT NOT NULL DEFAULT ''
)""",
    "CREATE INDEX IF NOT EXISTS idx_history_thread ON conversation_history(thread_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_runs_parent ON subagent_runs(parent_run_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_status ON subagent_runs(status) WHERE status IN ('pending','running')",
    "CREATE INDEX IF NOT EXISTS idx_usage_thread ON turn_usage(thread_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_usage_cost ON turn_usage(created_at)",
    "ALTER TABLE turn_usage ADD COLUMN IF NOT EXISTS cache_read_tokens INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE turn_usage ADD COLUMN IF NOT EXISTS cache_creation_tokens INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE turn_usage ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE subagent_runs ADD COLUMN IF NOT EXISTS worker_id TEXT",
    "ALTER TABLE subagent_runs ADD COLUMN IF NOT EXISTS claimed_at BIGINT",
    # IF NOT EXISTS (not a separate check-then-add) so concurrent startups from
    # multiple agents against a freshly-upgraded, shared DB_URL can't race each
    # other into a duplicate-column error.
    "ALTER TABLE conversation_history ADD COLUMN IF NOT EXISTS agent_scope TEXT NOT NULL DEFAULT ''",
    """CREATE INDEX IF NOT EXISTS idx_history_scope_thread
    ON conversation_history(agent_scope, thread_id, created_at DESC, id DESC)""",
    """CREATE TABLE IF NOT EXISTS conversation_history_archive (
    id BIGSERIAL PRIMARY KEY,
    agent_scope TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at BIGINT NOT NULL,
    turn_id TEXT,
    message_id TEXT,
    archive_id TEXT NOT NULL,
    summary_row_id TEXT,
    reason TEXT NOT NULL,
    position INTEGER NOT NULL,
    archived_at BIGINT NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_history_archive_thread
    ON conversation_history_archive(agent_scope, thread_id, archived_at, position)""",
    """CREATE TABLE IF NOT EXISTS scheduled_loops (
    loop_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt TEXT NOT NULL,
    interval_ms BIGINT NOT NULL,
    max_ticks INTEGER,
    max_runtime_ms BIGINT,
    skip_if_busy INTEGER NOT NULL DEFAULT 1,
    tick_index INTEGER NOT NULL DEFAULT 0,
    next_tick_at_ms BIGINT NOT NULL,
    started_at_ms BIGINT NOT NULL,
    last_tick_at_ms BIGINT,
    last_error TEXT,
    stop_reason TEXT,
    tick_in_flight INTEGER NOT NULL DEFAULT 0,
    worker_id TEXT,
    claimed_at_ms BIGINT,
    kind TEXT NOT NULL DEFAULT 'loop',
    objective TEXT,
    consecutive_error_count INTEGER NOT NULL DEFAULT 0,
    budget_tick_start INTEGER NOT NULL DEFAULT 0,
    budget_started_at_ms BIGINT,
    wait_reason TEXT,
    wake_at_ms BIGINT,
    wake_reason TEXT,
    wake_source TEXT,
    wake_requested_at_ms BIGINT,
    completion_evidence TEXT
)""",
    """CREATE INDEX IF NOT EXISTS idx_scheduled_loops_due
    ON scheduled_loops(status, tick_in_flight, next_tick_at_ms)
    WHERE status = 'active'""",
    """CREATE TABLE IF NOT EXISTS session_turn_locks (
    session_id TEXT PRIMARY KEY,
    request_id TEXT,
    claimed_at_ms BIGINT
)""",
    """CREATE TABLE IF NOT EXISTS session_branches (
    agent_scope TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    parent_branch_id TEXT,
    fork_row_id TEXT,
    op TEXT,
    created_at BIGINT NOT NULL,
    last_active_at BIGINT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (agent_scope, session_id, branch_id)
)""",
    """CREATE TABLE IF NOT EXISTS memory_outbox (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    workspace_id TEXT,
    wing TEXT NOT NULL,
    room TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    traceparent TEXT,
    lease_owner TEXT,
    lease_expires_at TEXT,
    palace_id TEXT NOT NULL DEFAULT ''
)""",
    "CREATE INDEX IF NOT EXISTS idx_memory_outbox_pending ON memory_outbox(agent_id, palace_id, status, created_at)",
)


async def _upgrade_legacy_session_branches(conn: Any) -> None:
    """Reshape a pre-row-id ``session_branches`` table in place.

    The first branch schema stored ``fork_row_index`` / ``fork_fingerprint``,
    an INTEGER ``is_active`` and ``PRIMARY KEY (session_id, branch_id)``.
    Branches forked at a known position lose their parent link, since that
    position is not a row id. The advisory lock and re-check keep two
    gateways from reshaping the same table.
    """
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('session_branches_upgrade'))")
        legacy = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'session_branches' "
            "AND column_name = 'fork_row_index')"
        )
        if not legacy:
            return
        logger.info(
            "upgrading session_branches from the pre-row-id schema; "
            "fork_row_index and fork_fingerprint are dropped"
        )
        await conn.execute(
            "UPDATE session_branches SET parent_branch_id = NULL WHERE fork_row_index IS NOT NULL"
        )
        await conn.execute("DROP INDEX IF EXISTS idx_session_branches_one_active")
        await conn.execute(
            """ALTER TABLE session_branches
            DROP CONSTRAINT IF EXISTS session_branches_pkey,
            DROP COLUMN fork_row_index,
            DROP COLUMN fork_fingerprint,
            ADD COLUMN IF NOT EXISTS agent_scope TEXT NOT NULL DEFAULT '',
            ADD COLUMN IF NOT EXISTS fork_row_id TEXT,
            ALTER COLUMN is_active DROP DEFAULT,
            ALTER COLUMN is_active TYPE BOOLEAN USING is_active <> 0,
            ALTER COLUMN is_active SET DEFAULT FALSE,
            ADD PRIMARY KEY (agent_scope, session_id, branch_id)"""
        )


async def _apply_schema(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        for ddl in _SCHEMA_DDLS:
            await conn.execute(ddl)
        await _upgrade_legacy_session_branches(conn)
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_session_branches_active "
            "ON session_branches(agent_scope, session_id) WHERE is_active"
        )
        await conn.execute(
            "ALTER TABLE memory_outbox ADD COLUMN IF NOT EXISTS agent_id TEXT NOT NULL DEFAULT ''"
        )
        await conn.execute(
            "ALTER TABLE memory_outbox ADD COLUMN IF NOT EXISTS palace_id TEXT NOT NULL DEFAULT ''"
        )
        await conn.execute("ALTER TABLE conversation_history ADD COLUMN IF NOT EXISTS turn_id TEXT")
        await conn.execute(
            "ALTER TABLE conversation_history ADD COLUMN IF NOT EXISTS message_id TEXT"
        )
        await conn.execute("ALTER TABLE conversation_history ADD COLUMN IF NOT EXISTS row_id TEXT")
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_history_message_id "
            "ON conversation_history(message_id) "
            "WHERE message_id IS NOT NULL AND message_id != ''"
        )
        await conn.execute(
            "ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'loop'"
        )
        await conn.execute("ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS objective TEXT")
        await conn.execute(
            "ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS "
            "consecutive_error_count INTEGER NOT NULL DEFAULT 0"
        )
        await conn.execute(
            "ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS "
            "budget_tick_start INTEGER NOT NULL DEFAULT 0"
        )
        await conn.execute(
            "ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS budget_started_at_ms BIGINT"
        )
        await conn.execute("ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS wait_reason TEXT")
        await conn.execute("ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS wake_at_ms BIGINT")
        await conn.execute("ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS wake_reason TEXT")
        await conn.execute("ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS wake_source TEXT")
        await conn.execute(
            "ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS wake_requested_at_ms BIGINT"
        )
        await conn.execute(
            "ALTER TABLE scheduled_loops ADD COLUMN IF NOT EXISTS completion_evidence TEXT"
        )
        await conn.execute(
            """
            WITH ranked AS (
                SELECT loop_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY session_id
                           ORDER BY started_at_ms DESC, loop_id DESC
                       ) AS open_rank
                FROM scheduled_loops
                WHERE kind = 'goal' AND status IN ('active', 'paused', 'waiting')
            )
            UPDATE scheduled_loops AS loops
            SET status = 'completed',
                stop_reason = COALESCE(loops.stop_reason, 'superseded_migration'),
                tick_in_flight = 0,
                worker_id = NULL,
                claimed_at_ms = NULL
            FROM ranked
            WHERE loops.loop_id = ranked.loop_id AND ranked.open_rank > 1
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_loops_kind_session "
            "ON scheduled_loops(kind, session_id, status)"
        )
        await conn.execute("DROP INDEX IF EXISTS idx_scheduled_loops_one_open_goal")
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_scheduled_loops_one_open_goal_v2 "
            "ON scheduled_loops(session_id) "
            "WHERE kind = 'goal' AND status IN ('active', 'paused', 'waiting')"
        )


async def _warn_if_legacy_unscoped_history(pool: asyncpg.Pool) -> None:
    """Log once if pre-migration (``agent_scope = ''``) rows remain.

    Unreachable via ``list_threads``/``load``/``reset`` until an operator
    runs, per thread_id (see ``docs/migrations/agent-scope-namespacing.md``
    for why there's no automatic backfill)::

        UPDATE conversation_history SET agent_scope = '<agent-id>'
        WHERE thread_id = '<thread-id>' AND agent_scope = '';
    """
    async with pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM conversation_history WHERE agent_scope = '')"
        )
    if exists:
        logger.warning(
            "conversation_history has rows with agent_scope='' that this agent "
            "did not write — they are not reachable via list_threads, load, or "
            "reset until an operator backfills agent_scope for each legacy "
            "thread_id by hand (see _warn_if_legacy_unscoped_history docstring "
            "for the exact UPDATE statement)."
        )


class PostgresHistoryStore:
    """asyncpg-backed conversation history store, scoped to ``agent_scope``.

    ``agent_scope`` isolates threads when one DB_URL is shared across gateways
    for different agent roots — without it, ``list_threads`` would surface
    another agent's newest transcript. Defaults to ``''`` (unscoped) for
    in-process/test callers; production gateways pass the resolved agent root.
    """

    def __init__(self, pool: asyncpg.Pool, agent_scope: str = "") -> None:
        self._pool = pool
        self._agent_scope = agent_scope

    async def _insert_message(
        self,
        conn: asyncpg.Connection,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
        created_at: int | None = None,
        strict: bool = False,
    ) -> None:
        role = message.role
        if role not in _VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")
        # A rewrite re-inserts ids it just deleted. Skipping the dedupe check
        # lets a unique collision abort the transaction instead of dropping the row.
        if message_id and not strict:
            existing = await conn.fetchval(
                "SELECT 1 FROM conversation_history WHERE message_id = $1 LIMIT 1",
                message_id,
            )
            if existing is not None:
                return
        payload = json.dumps(
            [b.to_dict() for b in message.content],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        if created_at is None:
            created_at = int(time.time() * 1000)
        await conn.execute(
            """
            INSERT INTO conversation_history(
                thread_id, role, content, created_at, agent_scope, turn_id, message_id, row_id
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            thread_id,
            message.role,
            payload,
            created_at,
            self._agent_scope,
            turn_id,
            message_id,
            row_id_for_insert(message),
        )

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        async with self._pool.acquire() as conn:
            await self._insert_message(
                conn, thread_id, message, turn_id=turn_id, message_id=message_id
            )

    async def append_with_outbox(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str,
        message_id: str,
        outbox: dict[str, Any],
    ) -> None:
        """Insert history and a pending memory outbox row in one transaction."""
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                await self._insert_message(
                    conn, thread_id, message, turn_id=turn_id, message_id=message_id
                )
                await _insert_outbox_pending(conn, **outbox)
        except (TimeoutError, OSError, ConnectionError, asyncpg.InterfaceError) as extra:
            raise AmbiguousCommitError(str(extra)) from extra

    async def load(self, thread_id: str, limit: int | None = None) -> list[Message]:
        async with self._pool.acquire() as conn:
            if limit is None:
                rows = await conn.fetch(
                    """
                    SELECT id, role, content, row_id
                    FROM conversation_history
                    WHERE thread_id = $1 AND agent_scope = $2
                    ORDER BY created_at ASC, id ASC
                    """,
                    thread_id,
                    self._agent_scope,
                )
                rows_chrono = list(rows)
            else:
                rows = await conn.fetch(
                    """
                    SELECT id, role, content, row_id
                    FROM conversation_history
                    WHERE thread_id = $1 AND agent_scope = $2
                    ORDER BY created_at DESC, id DESC
                    LIMIT $3
                    """,
                    thread_id,
                    self._agent_scope,
                    limit,
                )
                rows_chrono = list(reversed(rows))
        # Decoding holds the GIL. Yield between rows so a long thread does not
        # stall every other session for the whole load.
        pace = LoopYield()
        out: list[Message] = []
        for row in rows_chrono:
            db_id = int(row["id"])
            role = row["role"]
            content_blob = row["content"]
            try:
                raw = json.loads(content_blob)
                if not isinstance(raw, list):
                    raise ValueError("stored content must be a JSON array")
                blocks = [ContentBlock.from_dict(b) for b in raw]
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                logger.error(
                    "Unparseable history row id=%s thread_id=%s",
                    db_id,
                    thread_id,
                    exc_info=True,
                )
                raise ValueError(f"history row {db_id} unparseable: {exc}") from exc
            if role not in _VALID_ROLES:
                raise ValueError(f"history row {db_id} has invalid role: {role!r}")
            out.append(
                Message(
                    role=cast(Role, role),
                    content=blocks,
                    row_id=loaded_row_id(row["row_id"], db_id),
                )
            )
            await pace.tick()
        return out

    async def clear(self, thread_id: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM conversation_history WHERE thread_id = $1 AND agent_scope = $2",
                thread_id,
                self._agent_scope,
            )

    async def reset(self, thread_id: str, messages: list[Message]) -> None:
        """Replace thread history atomically (single transaction).

        A row whose ``row_id`` is already stored keeps that row's ``created_at``,
        ``turn_id``, and ``message_id``.
        """
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn, conn.transaction():
            deleted = await conn.fetch(
                """
                DELETE FROM conversation_history
                WHERE thread_id = $1 AND agent_scope = $2
                RETURNING id, row_id, created_at, turn_id, message_id
                """,
                thread_id,
                self._agent_scope,
            )
            deleted = sorted(deleted, key=lambda row: (int(row["created_at"]), int(row["id"])))
            stored: list[tuple[str, RowMeta]] = [
                (
                    loaded_row_id(row["row_id"], row["id"]),
                    RowMeta(
                        created_at=int(row["created_at"]),
                        turn_id=stored_text(row["turn_id"]),
                        message_id=stored_text(row["message_id"]),
                    ),
                )
                for row in deleted
            ]
            matched = match_stored(messages, stored)
            stamps = carry_created_at(
                [stored[index][1].created_at if index is not None else None for index in matched],
                now_ms=now_ms,
                step=0,
            )
            for message, index, created_at in zip(messages, matched, stamps, strict=True):
                meta = stored[index][1] if index is not None else None
                await self._insert_message(
                    conn,
                    thread_id,
                    message,
                    turn_id=meta.turn_id if meta is not None else None,
                    message_id=meta.message_id if meta is not None else None,
                    created_at=created_at,
                    strict=True,
                )

    async def reset_archiving(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        reason: str,
        summary_row_id: str | None,
    ) -> int:
        """Replace the thread and keep every dropped row in the archive.

        The copy and the rewrite commit together. A failure leaves both tables
        as they were.
        """
        archive_id = uuid.uuid4().hex
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                """
                SELECT id, row_id, created_at, turn_id, message_id
                FROM conversation_history
                WHERE thread_id = $1 AND agent_scope = $2
                ORDER BY created_at ASC, id ASC
                """,
                thread_id,
                self._agent_scope,
            )
            stored: list[tuple[str, RowMeta]] = [
                (
                    loaded_row_id(row["row_id"], row["id"]),
                    RowMeta(
                        created_at=int(row["created_at"]),
                        turn_id=stored_text(row["turn_id"]),
                        message_id=stored_text(row["message_id"]),
                    ),
                )
                for row in rows
            ]
            dropped = unmatched_indexes(
                [row_id for row_id, _meta in stored], kept_row_ids(messages)
            )
            if dropped:
                await conn.execute(
                    """
                    INSERT INTO conversation_history_archive (
                        agent_scope, thread_id, row_id, role, content, created_at,
                        turn_id, message_id, archive_id, summary_row_id, reason,
                        position, archived_at
                    )
                    SELECT h.agent_scope, h.thread_id,
                           CASE
                               WHEN COALESCE(h.row_id, '') = '' THEN 'legacy:' || h.id::text
                               ELSE h.row_id
                           END,
                           h.role, h.content, h.created_at, h.turn_id, h.message_id,
                           $3, $4, $5, v.position, $6
                    FROM conversation_history h
                    JOIN unnest($1::bigint[], $2::integer[]) AS v(id, position)
                      ON h.id = v.id
                    WHERE h.thread_id = $7 AND h.agent_scope = $8
                    """,
                    [int(rows[index]["id"]) for index in dropped],
                    dropped,
                    archive_id,
                    summary_row_id,
                    reason,
                    now_ms,
                    thread_id,
                    self._agent_scope,
                )
            matched = match_stored(messages, stored)
            stamps = carry_created_at(
                [stored[index][1].created_at if index is not None else None for index in matched],
                now_ms=now_ms,
                step=0,
            )
            await conn.execute(
                "DELETE FROM conversation_history WHERE thread_id = $1 AND agent_scope = $2",
                thread_id,
                self._agent_scope,
            )
            for message, index, created_at in zip(messages, matched, stamps, strict=True):
                meta = stored[index][1] if index is not None else None
                await self._insert_message(
                    conn,
                    thread_id,
                    message,
                    turn_id=meta.turn_id if meta is not None else None,
                    message_id=meta.message_id if meta is not None else None,
                    created_at=created_at,
                    strict=True,
                )
        return len(dropped)

    async def load_archive(self, thread_id: str) -> list[ArchivedRow]:
        """Archived rows for this scope and thread, oldest rewrite first."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT role, content, created_at, turn_id, message_id, row_id,
                       archive_id, summary_row_id, reason, position, archived_at
                FROM conversation_history_archive
                WHERE thread_id = $1 AND agent_scope = $2
                ORDER BY archived_at ASC, archive_id ASC, position ASC, id ASC
                """,
                thread_id,
                self._agent_scope,
            )
        out: list[ArchivedRow] = []
        for row in rows:
            try:
                out.append(
                    archived_row(
                        role=str(row["role"]),
                        content_blob=str(row["content"]),
                        row_id=str(row["row_id"]),
                        created_at=int(row["created_at"]),
                        turn_id=None if row["turn_id"] is None else str(row["turn_id"]),
                        message_id=None if row["message_id"] is None else str(row["message_id"]),
                        archive_id=str(row["archive_id"]),
                        summary_row_id=(
                            None if row["summary_row_id"] is None else str(row["summary_row_id"])
                        ),
                        reason=str(row["reason"]),
                        position=int(row["position"]),
                        archived_at=int(row["archived_at"]),
                    )
                )
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                raise ValueError(f"archive row unparseable: {exc}") from exc
        return out

    async def delete_archive(self, thread_id: str) -> int:
        """Delete this scope's archived rows for ``thread_id``."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                DELETE FROM conversation_history_archive
                WHERE thread_id = $1 AND agent_scope = $2
                RETURNING id
                """,
                thread_id,
                self._agent_scope,
            )
        return len(rows)

    async def delete_rows(self, thread_id: str, row_ids: Collection[str]) -> int:
        """Delete the rows whose loaded ``row_id`` is in ``row_ids`` in one statement."""
        stored, legacy_keys = split_row_ids(row_ids)
        legacy_ids = [int(key) for key in legacy_keys if key.isdigit()]
        if not stored and not legacy_ids:
            return 0
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                DELETE FROM conversation_history
                WHERE thread_id = $1 AND agent_scope = $2
                  AND (
                    row_id = ANY($3::text[])
                    OR (COALESCE(row_id, '') = '' AND id = ANY($4::bigint[]))
                  )
                RETURNING id
                """,
                thread_id,
                self._agent_scope,
                stored,
                legacy_ids,
            )
        return len(rows)

    async def last_row(self, thread_id: str) -> tuple[int, str] | None:
        """Message count and the newest row's content JSON, without loading the thread."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    COUNT(*)::int AS message_count,
                    (
                        SELECT h2.content
                        FROM conversation_history h2
                        WHERE h2.thread_id = $1 AND h2.agent_scope = $2
                        ORDER BY h2.created_at DESC, h2.id DESC
                        LIMIT 1
                    ) AS last_content
                FROM conversation_history h
                WHERE h.thread_id = $1 AND h.agent_scope = $2
                """,
                thread_id,
                self._agent_scope,
            )
        if row is None or not row["message_count"]:
            return None
        return int(row["message_count"]), str(row["last_content"] or "")

    async def list_threads(self, limit: int = 50) -> list[ChatThreadSummary]:
        """Return recent threads, newest first, excluding hidden threads.

        A subagent transcript (``SUBAGENT_THREAD_ID_PREFIX``) or conversation
        branch (``BRANCH_THREAD_ID_PREFIX``) that finishes after its parent's
        last turn would otherwise outrank the parent as "newest," making
        ``--continue`` resume the wrong transcript.
        """
        cap = max(1, min(limit, 200))
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    h.thread_id,
                    MAX(h.created_at) AS last_message_at,
                    COUNT(*)::int AS message_count,
                    (
                        SELECT h2.content
                        FROM conversation_history h2
                        WHERE h2.thread_id = h.thread_id AND h2.agent_scope = $1
                        ORDER BY h2.created_at DESC, h2.id DESC
                        LIMIT 1
                    ) AS last_content
                FROM conversation_history h
                WHERE h.agent_scope = $1
                  AND h.thread_id NOT LIKE $3
                  AND h.thread_id NOT LIKE $4
                GROUP BY h.thread_id
                ORDER BY last_message_at DESC
                LIMIT $2
                """,
                self._agent_scope,
                cap,
                f"{SUBAGENT_THREAD_ID_PREFIX}%",
                f"{BRANCH_THREAD_ID_PREFIX}%",
            )
        out: list[ChatThreadSummary] = []
        for row in rows:
            preview = preview_from_content_blob(str(row["last_content"] or ""))
            out.append(
                ChatThreadSummary(
                    thread_id=str(row["thread_id"]),
                    last_message_at=int(row["last_message_at"]),
                    message_count=int(row["message_count"]),
                    preview=preview or "(empty)",
                )
            )
        return out


class PostgresUsageStore:
    """asyncpg-backed usage store."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def record(
        self,
        thread_id: str,
        model: str,
        usage: Usage,
        run_id: str | None = None,
        *,
        context_json: str | None = None,
        provider: str = "",
    ) -> None:
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO turn_usage(
                    thread_id, run_id, model,
                    input_tokens, output_tokens, cached_tokens,
                    cost_usd, duration_ms, created_at, context_json,
                    estimated_prompt_tokens, cache_read_tokens, cache_creation_tokens,
                    provider
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
                """,
                thread_id,
                run_id,
                model,
                usage.input_tokens,
                usage.output_tokens,
                usage.cached_tokens,
                usage.cost_usd,
                usage.duration_ms,
                now_ms,
                context_json,
                usage.estimated_prompt_tokens,
                usage.cache_read_tokens,
                usage.cache_creation_tokens,
                provider,
            )

    async def summary(
        self,
        thread_id: str | None = None,
        since_ms: int | None = None,
    ) -> UsageSummary:
        clauses: list[str] = []
        params: list[object] = []
        idx = 1
        if thread_id is not None:
            clauses.append(f"thread_id = ${idx}")
            params.append(thread_id)
            idx += 1
        if since_ms is not None:
            clauses.append(f"created_at >= ${idx}")
            params.append(since_ms)
            idx += 1
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        sql = f"""
            SELECT
                COUNT(*) AS turns,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                MIN(created_at) AS period_start_ms,
                MAX(created_at) AS period_end_ms,
                COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens
            FROM turn_usage
            {where_sql}
        """

        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(sql, *params)

        if row is None:
            raise RuntimeError("usage summary query returned no row")

        turns = int(row["turns"])
        if turns == 0:
            return UsageSummary(
                turns=0,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
                cost_usd=0.0,
                period_start_ms=None,
                period_end_ms=None,
                last_prompt_tokens=0,
                last_estimated_prompt_tokens=0,
                cache_read_tokens=0,
                cache_creation_tokens=0,
            )

        last_pt = 0
        last_est = 0
        if thread_id is not None:
            lp_clauses: list[str] = ["thread_id = $1"]
            lp_params: list[object] = [thread_id]
            if since_ms is not None:
                lp_clauses.append("created_at >= $2")
                lp_params.append(since_ms)
            lp_where = "WHERE " + " AND ".join(lp_clauses)
            async with self._pool.acquire() as conn:
                row2 = await conn.fetchrow(
                    f"""
                    SELECT input_tokens, estimated_prompt_tokens FROM turn_usage
                    {lp_where}
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    *lp_params,
                )
            if row2 is not None:
                last_pt = int(row2["input_tokens"])
                last_est = int(row2["estimated_prompt_tokens"])

        return UsageSummary(
            turns=turns,
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            cached_tokens=int(row["cached_tokens"]),
            cost_usd=float(row["cost_usd"]),
            period_start_ms=int(row["period_start_ms"])
            if row["period_start_ms"] is not None
            else None,
            period_end_ms=int(row["period_end_ms"]) if row["period_end_ms"] is not None else None,
            last_prompt_tokens=last_pt,
            last_estimated_prompt_tokens=last_est,
            cache_read_tokens=int(row["cache_read_tokens"]),
            cache_creation_tokens=int(row["cache_creation_tokens"]),
        )

    async def breakdown(
        self,
        since_ms: int | None = None,
        *,
        bucket: UsageGranularity = "day",
    ) -> UsageBreakdown:
        """Aggregate usage by model, UTC day, and (time bucket × model)."""
        clauses: list[str] = []
        params: list[object] = []
        if since_ms is not None:
            clauses.append("created_at >= $1")
            params.append(since_ms)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        agg = """
                COUNT(*) AS turns,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                COALESCE(SUM(cost_usd), 0.0) AS cost_usd
        """
        model_sql = f"""
            SELECT model, {agg}
            FROM turn_usage
            {where_sql}
            GROUP BY model
            ORDER BY cost_usd DESC, model ASC
        """
        day_sql = f"""
            SELECT
                to_char(
                    to_timestamp(created_at / 1000.0) AT TIME ZONE 'UTC',
                    'YYYY-MM-DD'
                ) AS day,
                {agg}
            FROM turn_usage
            {where_sql}
            GROUP BY day
            ORDER BY day ASC
        """
        series_sql = f"""
            SELECT
                {postgres_bucket_sql(bucket)} AS bucket,
                model,
                {agg}
            FROM turn_usage
            {where_sql}
            GROUP BY bucket, model
            ORDER BY bucket ASC, cost_usd DESC, model ASC
        """

        async with self._pool.acquire() as conn:
            model_rows = await conn.fetch(model_sql, *params)
            day_rows = await conn.fetch(day_sql, *params)
            series_rows = await conn.fetch(series_sql, *params)

        return UsageBreakdown(
            by_model=[_pg_usage_bucket(row, "model") for row in model_rows],
            by_day=[_pg_usage_bucket(row, "day") for row in day_rows],
            by_bucket_model=[_pg_usage_series(row) for row in series_rows],
        )


def _pg_usage_metrics(row: asyncpg.Record) -> tuple[int, int, int, float]:
    return (
        int(row["turns"]),
        int(row["input_tokens"]),
        int(row["output_tokens"]),
        float(row["cost_usd"]),
    )


def _pg_usage_bucket(row: asyncpg.Record, key_field: str) -> UsageBucket:
    turns, input_tokens, output_tokens, cost_usd = _pg_usage_metrics(row)
    return UsageBucket(
        key=str(row[key_field]),
        turns=turns,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
    )


def _pg_usage_series(row: asyncpg.Record) -> UsageSeriesPoint:
    turns, input_tokens, output_tokens, cost_usd = _pg_usage_metrics(row)
    return UsageSeriesPoint(
        bucket=str(row["bucket"]),
        model=str(row["model"]),
        turns=turns,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
    )


class PostgresRunStore:
    """asyncpg-backed subagent run lifecycle store."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def record_started(
        self,
        run_id: str,
        parent_run_id: str | None,
        script: str,
        envelope: SubagentEnvelope,
        scratch_dir: object,
        *,
        owner_id: str | None = None,
    ) -> None:
        await self._record_run(
            "running", run_id, parent_run_id, script, envelope, scratch_dir, owner_id=owner_id
        )

    async def _record_run(
        self,
        status: str,
        run_id: str,
        parent_run_id: str | None,
        script: str,
        envelope: SubagentEnvelope,
        scratch_dir: object,
        *,
        owner_id: str | None = None,
    ) -> None:
        now_ms = int(time.time() * 1000)
        claimed_at = now_ms if owner_id else None
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO subagent_runs(
                    run_id, parent_run_id, script, envelope_json,
                    status, result_json, error_json, started_at, finished_at, scratch_dir,
                    worker_id, claimed_at
                )
                VALUES ($1, $2, $3, $4, $5, NULL, NULL, $6, NULL, $7, $8, $9)
                """,
                run_id,
                parent_run_id,
                script,
                envelope.to_json(),
                status,
                now_ms,
                str(scratch_dir),
                owner_id,
                claimed_at,
            )

    async def renew_claim(self, run_id: str, worker_id: str) -> bool:
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE subagent_runs
                SET claimed_at = $1
                WHERE run_id = $2
                  AND status = 'running'
                  AND worker_id = $3
                """,
                now_ms,
                run_id,
                worker_id,
            )
        try:
            return int(result.split()[-1]) == 1
        except (ValueError, IndexError):
            return False

    async def list_stale_claims(
        self, stale_after_ms: int, now_ms: int | None = None
    ) -> list[SubagentRunRow]:
        cutoff = resolve_now_ms(now_ms) - stale_after_ms
        columns = ", ".join(_SUBAGENT_COLUMNS)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {columns} FROM subagent_runs
                WHERE status = 'running'
                  AND claimed_at IS NOT NULL
                  AND claimed_at < $1
                """,
                cutoff,
            )
        return [_tuple_to_run_row(tuple(r)) for r in rows]

    async def record_completed(
        self,
        run_id: str,
        result_json: str,
        *,
        worker_id: str | None = None,
    ) -> bool:
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn:
            if worker_id is None:
                result = await conn.execute(
                    """
                    UPDATE subagent_runs
                    SET status = 'completed',
                        result_json = $1,
                        finished_at = $2,
                        error_json = NULL
                    WHERE run_id = $3
                    """,
                    result_json,
                    now_ms,
                    run_id,
                )
            else:
                result = await conn.execute(
                    """
                    UPDATE subagent_runs
                    SET status = 'completed',
                        result_json = $1,
                        finished_at = $2,
                        error_json = NULL
                    WHERE run_id = $3
                      AND status = 'running'
                      AND worker_id = $4
                    """,
                    result_json,
                    now_ms,
                    run_id,
                    worker_id,
                )
        try:
            return int(result.split()[-1]) == 1
        except (ValueError, IndexError):
            return False

    async def record_failed(
        self,
        run_id: str,
        error: str,
        *,
        worker_id: str | None = None,
        result_json: str | None = None,
    ) -> bool:
        now_ms = int(time.time() * 1000)
        err_payload = json.dumps({"message": error})
        async with self._pool.acquire() as conn:
            if worker_id is None:
                result = await conn.execute(
                    """
                    UPDATE subagent_runs
                    SET status = 'failed',
                        error_json = $1,
                        result_json = COALESCE($2, result_json),
                        finished_at = $3
                    WHERE run_id = $4
                    """,
                    err_payload,
                    result_json,
                    now_ms,
                    run_id,
                )
            else:
                result = await conn.execute(
                    """
                    UPDATE subagent_runs
                    SET status = 'failed',
                        error_json = $1,
                        result_json = COALESCE($2, result_json),
                        finished_at = $3
                    WHERE run_id = $4
                      AND status = 'running'
                      AND worker_id = $5
                    """,
                    err_payload,
                    result_json,
                    now_ms,
                    run_id,
                    worker_id,
                )
        try:
            return int(result.split()[-1]) == 1
        except (ValueError, IndexError):
            return False

    async def list_running(self) -> list[SubagentRunRow]:
        columns = ", ".join(_SUBAGENT_COLUMNS)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {columns} FROM subagent_runs
                WHERE status = 'running'
                ORDER BY started_at ASC
                """
            )
        return [_tuple_to_run_row(tuple(row)) for row in rows]

    async def get_run(self, run_id: str) -> SubagentRunRow | None:
        columns = ", ".join(_SUBAGENT_COLUMNS)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {columns} FROM subagent_runs WHERE run_id = $1",
                run_id,
            )
        if row is None:
            return None
        return _tuple_to_run_row(tuple(row))


def _asyncpg_affected_rows(status: object) -> int:
    """Parse affected-row count from an asyncpg command tag (``UPDATE 1``)."""
    try:
        return int(str(status).split()[-1])
    except (IndexError, ValueError):
        return 0


class PostgresScheduledLoopStore:
    """Postgres persistence for scheduled agent loops."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create(self, spec: ScheduledLoopCreate) -> ScheduledLoopRow:
        now_ms = int(time.time() * 1000)
        values = planned_create(spec, now_ms=now_ms)
        loop_id = values.loop_id
        try:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO scheduled_loops(
                        loop_id, session_id, status, prompt, interval_ms,
                        max_ticks, max_runtime_ms, skip_if_busy, tick_index,
                        next_tick_at_ms, started_at_ms, last_tick_at_ms,
                        last_error, stop_reason, tick_in_flight, worker_id, claimed_at_ms,
                        kind, objective, consecutive_error_count,
                        budget_tick_start, budget_started_at_ms
                    ) VALUES (
                        $1, $2, 'active', $3, $4, $5, $6, $7, 0, $8, $9,
                        NULL, NULL, NULL, 0, NULL, NULL, $10, $11, 0, $12, $13
                    )
                    """,
                    loop_id,
                    values.session_id,
                    values.prompt,
                    values.interval_ms,
                    values.max_ticks,
                    values.max_runtime_ms,
                    1 if values.skip_if_busy else 0,
                    values.next_tick_at_ms,
                    values.started_at_ms,
                    values.kind,
                    values.objective,
                    values.budget_tick_start,
                    values.budget_started_at_ms,
                )
        except asyncpg.UniqueViolationError as exc:
            if await self.get(loop_id) is not None:
                raise ValueError(f"scheduled loop already exists: {loop_id}") from exc
            if values.kind == "goal":
                raise OpenGoalExistsError(
                    f"an open goal already exists for session: {values.session_id}"
                ) from exc
            raise
        row = await self.get(loop_id)
        if row is None:
            raise RuntimeError("failed to read scheduled loop after insert")
        return row

    async def get(self, loop_id: str) -> ScheduledLoopRow | None:
        columns = ", ".join(_SCHEDULED_LOOP_COLUMNS)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {columns} FROM scheduled_loops WHERE loop_id = $1",
                loop_id,
            )
        if row is None:
            return None
        return _try_row_from_tuple(tuple(row))

    async def list_all(self) -> list[ScheduledLoopRow]:
        columns = ", ".join(_SCHEDULED_LOOP_COLUMNS)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {columns} FROM scheduled_loops ORDER BY started_at_ms DESC"
            )
        return _map_loop_tuples(rows)

    async def list_kind(self, kind: str) -> list[ScheduledLoopRow]:
        columns = ", ".join(_SCHEDULED_LOOP_COLUMNS)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {columns} FROM scheduled_loops
                WHERE kind = $1
                ORDER BY started_at_ms DESC
                """,
                kind,
            )
        return _map_loop_tuples(rows)

    async def find_open(
        self,
        *,
        session_id: str,
        kind: str,
        statuses: Collection[str],
    ) -> ScheduledLoopRow | None:
        wanted = list(statuses)
        if not wanted:
            return None
        columns = ", ".join(_SCHEDULED_LOOP_COLUMNS)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {columns} FROM scheduled_loops
                WHERE kind = $1 AND session_id = $2 AND status = ANY($3::text[])
                ORDER BY started_at_ms DESC
                LIMIT 1
                """,
                kind,
                session_id,
                wanted,
            )
        if row is None:
            return None
        return _try_row_from_tuple(tuple(row))

    async def list_due(self, now_ms: int) -> list[ScheduledLoopRow]:
        columns = ", ".join(_SCHEDULED_LOOP_COLUMNS)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {columns} FROM scheduled_loops
                WHERE status = 'active'
                  AND tick_in_flight = 0
                  AND next_tick_at_ms <= $1
                ORDER BY next_tick_at_ms ASC
                """,
                now_ms,
            )
        return _map_loop_tuples(rows)

    async def claim_tick(
        self, loop_id: str, worker_id: str, now_ms: int | None = None
    ) -> ScheduledLoopRow | None:
        now_ms = resolve_now_ms(now_ms)
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET tick_in_flight = 1, worker_id = $1, claimed_at_ms = $2
                WHERE loop_id = $3
                  AND status = 'active'
                  AND tick_in_flight = 0
                  AND next_tick_at_ms <= $2
                """,
                worker_id,
                now_ms,
                loop_id,
            )
        if _asyncpg_affected_rows(status) != 1:
            return None
        return await self.get(loop_id)

    async def release_stale_claims(self, stale_after_ms: int, now_ms: int | None = None) -> int:
        cutoff = resolve_now_ms(now_ms) - stale_after_ms
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET tick_in_flight = 0, worker_id = NULL, claimed_at_ms = NULL,
                    status = CASE
                        WHEN kind = 'goal' AND consecutive_error_count + 1 >= $2 THEN 'failed'
                        ELSE status
                    END,
                    stop_reason = CASE
                        WHEN kind = 'goal' AND consecutive_error_count + 1 >= $2
                            THEN 'consecutive_tick_errors'
                        ELSE stop_reason
                    END,
                    last_error = CASE
                        WHEN kind = 'goal' THEN 'stale tick claim released'
                        ELSE COALESCE(last_error, 'stale tick claim released')
                    END,
                    consecutive_error_count = CASE
                        WHEN kind = 'goal' THEN consecutive_error_count + 1
                        ELSE consecutive_error_count
                    END
                WHERE tick_in_flight = 1
                  AND claimed_at_ms IS NOT NULL
                  AND claimed_at_ms < $1
                """,
                cutoff,
                GOAL_MAX_CONSECUTIVE_ERRORS,
            )
        return _asyncpg_affected_rows(status)

    async def complete_tick(
        self,
        loop_id: str,
        *,
        worker_id: str,
        error: str | None = None,
        now_ms: int | None = None,
    ) -> ScheduledLoopRow | None:
        row = await self.get(loop_id)
        if row is None or not row.tick_in_flight or row.worker_id != worker_id:
            return None
        now_ms = resolve_now_ms(now_ms)
        result = resolve_complete_tick(row, error=error, now_ms=now_ms)
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_loops
                SET tick_index = $1, last_tick_at_ms = $2, last_error = $3,
                    status = $4, stop_reason = $5, next_tick_at_ms = $6,
                    tick_in_flight = 0, worker_id = NULL, claimed_at_ms = NULL,
                    consecutive_error_count = $7,
                    wake_reason = CASE WHEN $8 THEN NULL ELSE wake_reason END,
                    wake_source = CASE WHEN $8 THEN NULL ELSE wake_source END,
                    wake_requested_at_ms = CASE WHEN $8 THEN NULL ELSE wake_requested_at_ms END,
                    wait_reason = CASE WHEN $9 THEN NULL ELSE wait_reason END,
                    wake_at_ms = CASE WHEN $9 THEN NULL ELSE wake_at_ms END
                WHERE loop_id = $10 AND worker_id = $11 AND tick_in_flight = 1
                """,
                result.tick_index,
                now_ms,
                result.last_error,
                result.status,
                result.stop_reason,
                result.next_tick_at_ms,
                result.consecutive_error_count,
                result.clear_wake,
                result.clear_wait,
                loop_id,
                worker_id,
            )
        return await self.get(loop_id)

    async def defer_tick(
        self,
        loop_id: str,
        *,
        worker_id: str,
        reason: str,
        now_ms: int | None = None,
    ) -> bool:
        row = await self.get(loop_id)
        if row is None or row.worker_id != worker_id or not row.tick_in_flight:
            return False
        now_ms = resolve_now_ms(now_ms)
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET tick_in_flight = 0, worker_id = NULL, claimed_at_ms = NULL,
                    next_tick_at_ms = $1,
                    last_error = CASE WHEN kind = 'goal' THEN last_error ELSE $2 END
                WHERE loop_id = $3 AND worker_id = $4 AND tick_in_flight = 1
                """,
                now_ms + row.interval_ms,
                reason,
                loop_id,
                worker_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def renew_tick_claim(
        self, loop_id: str, worker_id: str, now_ms: int | None = None
    ) -> bool:
        now_ms = resolve_now_ms(now_ms)
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET claimed_at_ms = $1
                WHERE loop_id = $2
                  AND worker_id = $3
                  AND tick_in_flight = 1
                """,
                now_ms,
                loop_id,
                worker_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def pause(self, loop_id: str) -> bool:
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET status = 'paused', tick_in_flight = 0, worker_id = NULL, claimed_at_ms = NULL
                WHERE loop_id = $1
                """,
                loop_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def resume(self, loop_id: str) -> bool:
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET status = 'active', stop_reason = NULL, next_tick_at_ms = $1,
                    tick_in_flight = 0, worker_id = NULL, claimed_at_ms = NULL,
                    budget_tick_start = CASE
                        WHEN kind = 'goal' THEN tick_index ELSE budget_tick_start
                    END,
                    budget_started_at_ms = CASE
                        WHEN kind = 'goal' THEN $1 ELSE budget_started_at_ms
                    END
                WHERE loop_id = $2 AND status = 'paused'
                """,
                now_ms,
                loop_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def stop(
        self,
        loop_id: str,
        *,
        stop_reason: str = "manual",
        completion_evidence: str | None = None,
    ) -> bool:
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET status = 'completed', stop_reason = $1,
                    tick_in_flight = 0, worker_id = NULL, claimed_at_ms = NULL,
                    completion_evidence = COALESCE($2, completion_evidence)
                WHERE loop_id = $3
                """,
                stop_reason,
                completion_evidence,
                loop_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def set_waiting(
        self,
        loop_id: str,
        *,
        reason: str,
        wake_at_ms: int | None,
    ) -> bool:
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET status = 'waiting', wait_reason = $1, wake_at_ms = $2, stop_reason = NULL
                WHERE loop_id = $3 AND kind = 'goal' AND status IN ('active', 'waiting')
                """,
                reason,
                wake_at_ms,
                loop_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def wake(
        self,
        loop_id: str,
        *,
        reason: str,
        source: str,
        now_ms: int | None = None,
    ) -> bool:
        now_ms = resolve_now_ms(now_ms)
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET status = 'active', next_tick_at_ms = $1, wake_reason = $2, wake_source = $3,
                    wake_requested_at_ms = $1, wait_reason = NULL, wake_at_ms = NULL
                WHERE loop_id = $4 AND kind = 'goal' AND status IN ('active', 'waiting')
                """,
                now_ms,
                reason,
                source,
                loop_id,
            )
        return _asyncpg_affected_rows(status) == 1

    async def release_due_waits(self, now_ms: int | None = None) -> int:
        now_ms = resolve_now_ms(now_ms)
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE scheduled_loops
                SET status = 'active', next_tick_at_ms = $1, wake_reason = $2,
                    wake_source = 'timer', wake_requested_at_ms = $1,
                    wait_reason = NULL, wake_at_ms = NULL
                WHERE kind = 'goal' AND status = 'waiting'
                  AND wake_at_ms IS NOT NULL AND wake_at_ms <= $1
                """,
                now_ms,
                "recheck timer",
            )
        return _asyncpg_affected_rows(status)


class PostgresSessionTurnLockStore:
    """Postgres-backed exclusive turn lock per session."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def release_stale_claims(self, stale_after_ms: int, now_ms: int | None = None) -> int:
        cutoff = resolve_now_ms(now_ms) - stale_after_ms
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                """
                UPDATE session_turn_locks
                SET request_id = NULL, claimed_at_ms = NULL
                WHERE request_id IS NOT NULL
                  AND claimed_at_ms IS NOT NULL
                  AND claimed_at_ms < $1
                """,
                cutoff,
            )
        return int(status.split()[-1])

    async def try_acquire(self, session_id: str, request_id: str) -> bool:
        from monkeybot.core.persistence.session_turn_locks import session_turn_stale_ms

        await self.release_stale_claims(session_turn_stale_ms())
        now_ms = int(time.time() * 1000)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE session_turn_locks
                SET request_id = $2, claimed_at_ms = $3
                WHERE session_id = $1 AND request_id IS NULL
                RETURNING session_id
                """,
                session_id,
                request_id,
                now_ms,
            )
            if row is not None:
                return True
            try:
                await conn.execute(
                    """
                    INSERT INTO session_turn_locks (session_id, request_id, claimed_at_ms)
                    VALUES ($1, $2, $3)
                    """,
                    session_id,
                    request_id,
                    now_ms,
                )
                return True
            except asyncpg.UniqueViolationError:
                return False

    async def release(self, session_id: str, request_id: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE session_turn_locks
                SET request_id = NULL, claimed_at_ms = NULL
                WHERE session_id = $1 AND request_id = $2
                """,
                session_id,
                request_id,
            )

    async def is_busy(self, session_id: str) -> bool:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT 1 FROM session_turn_locks
                WHERE session_id = $1 AND request_id IS NOT NULL
                LIMIT 1
                """,
                session_id,
            )
        return row is not None


async def _insert_outbox_pending(
    conn: asyncpg.Connection,
    *,
    agent_id: str,
    thread_id: str,
    turn_id: str,
    message_id: str,
    role: str,
    content: str,
    workspace_id: str | None,
    wing: str,
    room: str,
    created_at: str | None = None,
    traceparent: str | None = None,
    palace_id: str = "",
) -> str | None:
    row_id = outbox_id(agent_id=agent_id, thread_id=thread_id, message_id=message_id, role=role)
    existing = await conn.fetchval("SELECT status FROM memory_outbox WHERE id = $1", row_id)
    if existing is not None:
        return None if str(existing) == STATUS_COMMITTED else row_id
    await conn.execute(
        """
        INSERT INTO memory_outbox (
          id, agent_id, thread_id, turn_id, message_id, role, content,
          workspace_id, wing, room, created_at, status, attempts, traceparent,
          palace_id
        ) VALUES (
          $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, 'pending', 0, $12, $13
        )
        """,
        row_id,
        agent_id,
        thread_id,
        turn_id,
        message_id,
        role,
        content,
        workspace_id,
        wing,
        room,
        created_at or utc_now_iso(),
        traceparent,
        palace_id,
    )
    return row_id


class PostgresOutboxStore:
    """Postgres-backed memory outbox (same table shape as SQLite)."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def insert_pending(
        self,
        *,
        agent_id: str,
        thread_id: str,
        turn_id: str,
        message_id: str,
        role: str,
        content: str,
        workspace_id: str | None,
        wing: str,
        room: str,
        created_at: str | None = None,
        traceparent: str | None = None,
        palace_id: str = "",
        commit: bool = True,
    ) -> str | None:
        del commit
        async with self._pool.acquire() as conn:
            return await _insert_outbox_pending(
                conn,
                agent_id=agent_id,
                thread_id=thread_id,
                turn_id=turn_id,
                message_id=message_id,
                role=role,
                content=content,
                workspace_id=workspace_id,
                wing=wing,
                room=room,
                created_at=created_at,
                traceparent=traceparent,
                palace_id=palace_id,
            )

    async def claim_batch(
        self,
        *,
        agent_id: str,
        lease_owner: str,
        limit: int = 16,
        lease_seconds: int = 30,
        palace_id: str = "",
    ) -> list[Any]:
        now = datetime.now(UTC)
        now_iso = now.isoformat(timespec="seconds")
        expires = (now + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                    UPDATE memory_outbox
                    SET status = 'pending', lease_owner = NULL, lease_expires_at = NULL
                    WHERE status = 'processing'
                      AND lease_expires_at IS NOT NULL AND lease_expires_at < $1
                      AND agent_id = $2
                    """,
                now_iso,
                agent_id,
            )
            rows = await conn.fetch(
                """
                    SELECT id, thread_id, turn_id, message_id, role, content, workspace_id,
                           wing, room, created_at, status, attempts, next_attempt_at,
                           last_error, traceparent, lease_owner, lease_expires_at, agent_id,
                           palace_id
                    FROM memory_outbox
                    WHERE status = 'pending'
                      AND agent_id = $1
                      AND (palace_id = $2 OR palace_id = '' OR palace_id IS NULL)
                      AND (next_attempt_at IS NULL OR next_attempt_at <= $3)
                    ORDER BY created_at ASC
                    LIMIT $4
                    FOR UPDATE SKIP LOCKED
                    """,
                agent_id,
                palace_id,
                now_iso,
                limit,
            )
            claimed: list[OutboxRow] = []
            for raw in rows:
                await conn.execute(
                    """
                        UPDATE memory_outbox
                        SET status = 'processing', lease_owner = $1, lease_expires_at = $2,
                            attempts = attempts + 1,
                            palace_id = CASE
                                WHEN palace_id IS NULL OR palace_id = '' THEN $3
                                ELSE palace_id
                            END
                        WHERE id = $4
                        """,
                    lease_owner,
                    expires,
                    palace_id,
                    raw["id"],
                )
                claimed.append(
                    OutboxRow(
                        id=str(raw["id"]),
                        thread_id=str(raw["thread_id"]),
                        turn_id=str(raw["turn_id"]),
                        message_id=str(raw["message_id"]),
                        role=str(raw["role"]),
                        content=raw["content"],
                        workspace_id=raw["workspace_id"],
                        wing=str(raw["wing"]),
                        room=str(raw["room"]),
                        created_at=str(raw["created_at"]),
                        status=str(raw["status"]),
                        attempts=int(raw["attempts"] or 0),
                        next_attempt_at=raw["next_attempt_at"],
                        last_error=raw["last_error"],
                        traceparent=raw["traceparent"],
                        lease_owner=raw["lease_owner"],
                        lease_expires_at=raw["lease_expires_at"],
                        agent_id=str(raw["agent_id"] or ""),
                        palace_id=str(raw["palace_id"] or ""),
                    )
                )
        return claimed

    async def mark_committed(self, row_ids: list[str], *, lease_owner: str | None = None) -> int:
        if not row_ids:
            return 0
        async with self._pool.acquire() as conn:
            if lease_owner:
                result = await conn.execute(
                    """
                    UPDATE memory_outbox
                    SET status = 'committed', lease_owner = NULL, lease_expires_at = NULL,
                        last_error = NULL, next_attempt_at = NULL
                    WHERE id = ANY($1::text[]) AND lease_owner = $2
                    """,
                    row_ids,
                    lease_owner,
                )
            else:
                result = await conn.execute(
                    """
                    UPDATE memory_outbox
                    SET status = 'committed', lease_owner = NULL, lease_expires_at = NULL,
                        last_error = NULL, next_attempt_at = NULL
                    WHERE id = ANY($1::text[])
                    """,
                    row_ids,
                )
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    async def mark_retry(
        self,
        row_id: str,
        *,
        error_class: str,
        attempts: int,
        permanent: bool | None = None,
        lease_owner: str | None = None,
    ) -> int:
        dead = bool(permanent) if permanent is not None else is_permanent_error(error_class)
        status = STATUS_DEAD if dead else STATUS_PENDING
        next_at = None if status == STATUS_DEAD else backoff_iso(attempts)
        async with self._pool.acquire() as conn:
            if lease_owner:
                result = await conn.execute(
                    """
                    UPDATE memory_outbox
                    SET status = $1, last_error = $2, next_attempt_at = $3,
                        lease_owner = NULL, lease_expires_at = NULL
                    WHERE id = $4 AND lease_owner = $5
                    """,
                    status,
                    error_class,
                    next_at,
                    row_id,
                    lease_owner,
                )
            else:
                result = await conn.execute(
                    """
                    UPDATE memory_outbox
                    SET status = $1, last_error = $2, next_attempt_at = $3,
                        lease_owner = NULL, lease_expires_at = NULL
                    WHERE id = $4
                    """,
                    status,
                    error_class,
                    next_at,
                    row_id,
                )
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    async def release_processing(self, *, lease_owner: str) -> int:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE memory_outbox
                SET status = 'pending', lease_owner = NULL, lease_expires_at = NULL
                WHERE status = 'processing' AND lease_owner = $1
                """,
                lease_owner,
            )
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    async def gc_committed(self, *, days: int = 7) -> int:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM memory_outbox
                WHERE status = 'committed' AND created_at < $1
                """,
                cutoff,
            )
        # asyncpg returns "UPDATE N"
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0

    async def pending_depth(self, *, agent_id: str | None = None) -> tuple[int, float]:
        async with self._pool.acquire() as conn:
            if agent_id:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*), MIN(created_at)
                    FROM memory_outbox
                    WHERE status IN ('pending', 'processing') AND agent_id = $1
                    """,
                    agent_id,
                )
            else:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*), MIN(created_at)
                    FROM memory_outbox
                    WHERE status IN ('pending', 'processing')
                    """
                )
        count = int(row[0] or 0) if row else 0
        oldest = row[1] if row else None
        age = 0.0
        if oldest:
            try:
                created = datetime.fromisoformat(str(oldest))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=UTC)
                age = max(0.0, (datetime.now(UTC) - created).total_seconds())
            except ValueError:
                age = 0.0
        return count, age

    async def dead_depth(self, *, agent_id: str | None = None) -> int:
        async with self._pool.acquire() as conn:
            if agent_id:
                val = await conn.fetchval(
                    "SELECT COUNT(*) FROM memory_outbox WHERE status = 'dead' AND agent_id = $1",
                    agent_id,
                )
            else:
                val = await conn.fetchval(
                    "SELECT COUNT(*) FROM memory_outbox WHERE status = 'dead'"
                )
        return int(val or 0)

    async def close(self) -> None:
        return


_BRANCH_SELECT = f"SELECT {', '.join(BRANCH_COLUMNS)} FROM session_branches"


class PostgresBranchStore:
    """Postgres-backed branch lineage."""

    def __init__(self, pool: asyncpg.Pool, agent_scope: str = "") -> None:
        self._pool = pool
        self._agent_scope = agent_scope

    async def _lock_session(self, conn: asyncpg.Connection, session_id: str) -> None:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"session_branches:{self._agent_scope}:{session_id}",
        )

    async def _insert(self, conn: asyncpg.Connection, record: BranchRecord) -> None:
        await conn.execute(
            f"INSERT INTO session_branches(agent_scope, {', '.join(BRANCH_COLUMNS)}) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
            self._agent_scope,
            record.branch_id,
            record.session_id,
            record.thread_id,
            record.parent_branch_id,
            record.fork_row_id,
            record.op,
            record.created_at,
            record.last_active_at,
            record.is_active,
        )

    async def list(self, session_id: str) -> builtins.list[BranchRecord]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"{_BRANCH_SELECT} WHERE agent_scope = $1 AND session_id = $2 "
                "ORDER BY created_at ASC, branch_id ASC",
                self._agent_scope,
                session_id,
            )
        return [record_from_mapping(row) for row in rows]

    async def get_active(self, session_id: str) -> BranchRecord | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"{_BRANCH_SELECT} WHERE agent_scope = $1 AND session_id = $2 AND is_active",
                self._agent_scope,
                session_id,
            )
        return record_from_mapping(row) if row is not None else None

    async def create(self, record: BranchRecord) -> BranchRecord:
        stored = replace(record, is_active=True)
        async with self._pool.acquire() as conn, conn.transaction():
            await self._lock_session(conn, record.session_id)
            has_root = await conn.fetchval(
                "SELECT 1 FROM session_branches "
                "WHERE agent_scope = $1 AND session_id = $2 AND branch_id = $3",
                self._agent_scope,
                record.session_id,
                ROOT_BRANCH_ID,
            )
            await conn.execute(
                "UPDATE session_branches SET is_active = FALSE "
                "WHERE agent_scope = $1 AND session_id = $2 AND is_active",
                self._agent_scope,
                record.session_id,
            )
            if not has_root:
                await self._insert(conn, implicit_root(record))
            await self._insert(conn, stored)
        return stored

    async def set_active(self, session_id: str, branch_id: str) -> BranchRecord | None:
        now = int(time.time() * 1000)
        async with self._pool.acquire() as conn, conn.transaction():
            await self._lock_session(conn, session_id)
            exists = await conn.fetchval(
                "SELECT 1 FROM session_branches "
                "WHERE agent_scope = $1 AND session_id = $2 AND branch_id = $3",
                self._agent_scope,
                session_id,
                branch_id,
            )
            if not exists:
                return None
            await conn.execute(
                "UPDATE session_branches SET is_active = FALSE "
                "WHERE agent_scope = $1 AND session_id = $2 AND is_active",
                self._agent_scope,
                session_id,
            )
            row = await conn.fetchrow(
                "UPDATE session_branches SET is_active = TRUE, last_active_at = $4 "
                "WHERE agent_scope = $1 AND session_id = $2 AND branch_id = $3 "
                f"RETURNING {', '.join(BRANCH_COLUMNS)}",
                self._agent_scope,
                session_id,
                branch_id,
                now,
            )
        return record_from_mapping(row) if row is not None else None

    async def touch(self, session_id: str, branch_id: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE session_branches SET last_active_at = $4 "
                "WHERE agent_scope = $1 AND session_id = $2 AND branch_id = $3",
                self._agent_scope,
                session_id,
                branch_id,
                int(time.time() * 1000),
            )

    async def active_non_root(self, session_ids: Sequence[str]) -> dict[str, BranchRecord]:
        ids = list(dict.fromkeys(session_ids))
        if not ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"{_BRANCH_SELECT} WHERE agent_scope = $1 AND is_active "
                "AND branch_id <> $2 AND session_id = ANY($3::text[])",
                self._agent_scope,
                ROOT_BRANCH_ID,
                ids,
            )
        return {record.session_id: record for record in map(record_from_mapping, rows)}

    async def delete_session(self, session_id: str) -> builtins.list[BranchRecord]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "DELETE FROM session_branches WHERE agent_scope = $1 AND session_id = $2 "
                f"RETURNING {', '.join(BRANCH_COLUMNS)}",
                self._agent_scope,
                session_id,
            )
        return [record_from_mapping(row) for row in rows]


class PostgresStorageBackend:
    """Postgres-backed storage backend using an asyncpg connection pool."""

    shares_outbox = True

    def __init__(self, db_url: str, agent_scope: str = "") -> None:
        self._db_url = db_url
        self._agent_scope = agent_scope
        self._pool: asyncpg.Pool | None = None
        self._history_store: PostgresHistoryStore | None = None
        self._usage_store: PostgresUsageStore | None = None
        self._runs_store: PostgresRunStore | None = None
        self._scheduled_loops_store: PostgresScheduledLoopStore | None = None
        self._session_turn_lock_store: PostgresSessionTurnLockStore | None = None
        self._branch_store: PostgresBranchStore | None = None
        self._outbox_store: PostgresOutboxStore | None = None

    async def open(self, *, run_schema: bool = True) -> None:
        min_size = int(os.environ.get("POSTGRES_POOL_MIN", "1"))
        max_size = int(os.environ.get("POSTGRES_POOL_MAX", "5"))
        self._pool = await asyncpg.create_pool(self._db_url, min_size=min_size, max_size=max_size)
        if run_schema:
            await _apply_schema(self._pool)
            if self._agent_scope:
                await _warn_if_legacy_unscoped_history(self._pool)
        self._history_store = PostgresHistoryStore(self._pool, self._agent_scope)
        self._usage_store = PostgresUsageStore(self._pool)
        self._runs_store = PostgresRunStore(self._pool)
        self._scheduled_loops_store = PostgresScheduledLoopStore(self._pool)
        self._session_turn_lock_store = PostgresSessionTurnLockStore(self._pool)
        self._branch_store = PostgresBranchStore(self._pool, self._agent_scope)
        self._outbox_store = PostgresOutboxStore(self._pool)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            self._history_store = None
            self._usage_store = None
            self._runs_store = None
            self._scheduled_loops_store = None
            self._session_turn_lock_store = None
            self._branch_store = None
            self._outbox_store = None

    def history(self) -> PostgresHistoryStore:
        if self._history_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._history_store

    def usage(self) -> PostgresUsageStore:
        if self._usage_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._usage_store

    def runs(self) -> PostgresRunStore:
        if self._runs_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._runs_store

    def scheduled_loops(self) -> PostgresScheduledLoopStore:
        if self._scheduled_loops_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._scheduled_loops_store

    def goal_ledger(self) -> None:
        return None

    def swarms(self) -> None:
        return None

    def session_turns(self) -> PostgresSessionTurnLockStore:
        if self._session_turn_lock_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._session_turn_lock_store

    def branches(self) -> PostgresBranchStore:
        if self._branch_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._branch_store

    def outbox(self) -> PostgresOutboxStore:
        if self._outbox_store is None:
            raise RuntimeError("PostgresStorageBackend.open() has not been called")
        return self._outbox_store
