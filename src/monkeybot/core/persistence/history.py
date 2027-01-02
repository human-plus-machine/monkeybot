from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Collection
from typing import Any, cast

import aiosqlite

from monkeybot.core.llm.provider import Message, Role
from monkeybot.core.logging_utils import kv
from monkeybot.core.loop_yield import LoopYield
from monkeybot.core.persistence.archive import archived_row, kept_row_ids, unmatched_indexes
from monkeybot.core.persistence.backends import ArchivedRow, _ThreadMutationTracker
from monkeybot.core.persistence.row_ids import (
    ensure_unique_row_ids,
    loaded_row_id,
    new_row_id,
    row_id_for_insert,
    split_row_ids,
)
from monkeybot.core.persistence.row_meta import (
    RowMeta,
    carry_created_at,
    match_stored,
    stored_text,
)
from monkeybot.core.persistence.sqlite import ConnLock, with_conn_lock
from monkeybot.core.persistence.thread_summary import (
    BRANCH_THREAD_ID_PREFIX,
    SUBAGENT_THREAD_ID_PREFIX,
    ChatThreadSummary,
    preview_from_content_blob,
)
from monkeybot.core.types.content_blocks import ContentBlock

logger = logging.getLogger("monkeybot.core.persistence.history")

_VALID_ROLES: tuple[str, ...] = ("user", "assistant", "system")
_DELETE_CHUNK = 500
_ARCHIVE_CHUNK = 200


def _validate_message(message: Message) -> None:
    role = message.role
    if role not in _VALID_ROLES:
        raise ValueError(f"invalid role: {role!r}")


class SQLiteHistoryStore(_ThreadMutationTracker):
    def __init__(
        self,
        conn: aiosqlite.Connection,
        agent_scope: str = "",
        *,
        lock: ConnLock | None = None,
    ) -> None:
        super().__init__()
        self._conn = conn
        self._agent_scope = agent_scope
        self._lock = lock or asyncio.Lock()
        self._column_names: frozenset[str] | None = None

    async def _columns(self) -> frozenset[str]:
        if self._column_names is None:
            cur = await self._conn.execute("PRAGMA table_info(conversation_history)")
            rows = await cur.fetchall()
            await cur.close()
            self._column_names = frozenset(str(r[1]) for r in rows)
        return self._column_names

    async def _has_memory_columns(self) -> bool:
        columns = await self._columns()
        return "turn_id" in columns and "message_id" in columns

    async def _insert_history_row(
        self,
        thread_id: str,
        role: str,
        payload: str,
        created_at: int,
        *,
        row_id: str,
        turn_id: str | None,
        message_id: str | None,
        strict: bool = False,
    ) -> bool:
        names = ["thread_id", "role", "content", "created_at", "agent_scope"]
        values: list[object] = [thread_id, role, payload, created_at, self._agent_scope]
        if "row_id" in await self._columns():
            names.append("row_id")
            values.append(row_id)
        memory = await self._has_memory_columns()
        if memory:
            if message_id and not strict:
                cur = await self._conn.execute(
                    """
                    SELECT 1 FROM conversation_history
                    WHERE message_id = ? LIMIT 1
                    """,
                    (message_id,),
                )
                exists = await cur.fetchone()
                await cur.close()
                if exists is not None:
                    return False
            names.extend(("turn_id", "message_id"))
            values.extend((turn_id, message_id))
        placeholders = ", ".join("?" for _ in names)
        try:
            await self._conn.execute(
                f"INSERT INTO conversation_history({', '.join(names)}) VALUES ({placeholders})",
                tuple(values),
            )
            return True
        except aiosqlite.IntegrityError:
            if strict or not memory:
                raise
            return False

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        async with self._lock:
            inserted = await self._insert_message(
                thread_id,
                message,
                turn_id=turn_id,
                message_id=message_id,
            )
            await self._conn.commit()
            if inserted:
                self._bump_thread_version(thread_id)

    async def _unique_row_id(self, thread_id: str, message: Message) -> str:
        if not message.row_id:
            return new_row_id()
        if "row_id" not in await self._columns():
            return message.row_id
        cursor = await self._conn.execute(
            """
            SELECT 1 FROM conversation_history
            WHERE thread_id = ? AND agent_scope = ? AND row_id = ?
            LIMIT 1
            """,
            (thread_id, self._agent_scope, message.row_id),
        )
        taken = await cursor.fetchone()
        await cursor.close()
        return new_row_id() if taken is not None else message.row_id

    async def _insert_message(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
        created_at: int | None = None,
        strict: bool = False,
    ) -> bool:
        _validate_message(message)
        payload = json.dumps(
            [b.to_dict() for b in message.content],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        if created_at is None:
            created_at = int(time.time() * 1000)
        row_id = (
            row_id_for_insert(message) if strict else await self._unique_row_id(thread_id, message)
        )
        return await self._insert_history_row(
            thread_id,
            message.role,
            payload,
            created_at,
            row_id=row_id,
            turn_id=turn_id,
            message_id=message_id,
            strict=strict,
        )

    async def _stored_rows(self, thread_id: str) -> list[tuple[str, RowMeta]]:
        columns = await self._columns()
        row_id_sql = "row_id" if "row_id" in columns else "NULL"
        turn_sql = "turn_id" if "turn_id" in columns else "NULL"
        message_sql = "message_id" if "message_id" in columns else "NULL"
        cursor = await self._conn.execute(
            f"""
            SELECT id, {row_id_sql}, created_at, {turn_sql}, {message_sql}
            FROM conversation_history
            WHERE thread_id = ? AND agent_scope = ?
            ORDER BY created_at ASC, id ASC
            """,
            (thread_id, self._agent_scope),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [
            (
                loaded_row_id(row[1], row[0]),
                RowMeta(
                    created_at=int(row[2]),
                    turn_id=stored_text(row[3]),
                    message_id=stored_text(row[4]),
                ),
            )
            for row in rows
        ]

    async def append_with_outbox(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str,
        message_id: str,
        outbox: dict[str, Any],
    ) -> None:
        from monkeybot.core.memory.outbox import insert_pending

        _validate_message(message)
        payload = json.dumps(
            [b.to_dict() for b in message.content],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        created_at = int(time.time() * 1000)
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not await self._has_memory_columns():
                    raise RuntimeError(
                        "conversation_history is missing turn_id/message_id. "
                        "Apply docs/migrations/memory-outbox.sql or set paths.auto_schema: true"
                    )
                inserted = await self._insert_history_row(
                    thread_id,
                    message.role,
                    payload,
                    created_at,
                    row_id=await self._unique_row_id(thread_id, message),
                    turn_id=turn_id,
                    message_id=message_id,
                )
                await insert_pending(self._conn, commit=False, **outbox)
                await self._conn.commit()
                if inserted:
                    self._bump_thread_version(thread_id)
            except Exception as exc:
                await self._conn.rollback()
                if isinstance(
                    exc, (TimeoutError, OSError, ConnectionError, aiosqlite.OperationalError)
                ):
                    from monkeybot.core.persistence.errors import AmbiguousCommitError

                    raise AmbiguousCommitError(str(exc)) from exc
                raise

    @with_conn_lock
    async def load(self, thread_id: str, limit: int | None = None) -> list[Message]:
        row_id_column = "row_id" if "row_id" in await self._columns() else "NULL"
        if limit is None:
            cursor = await self._conn.execute(
                f"""
                SELECT id, role, content, created_at, {row_id_column}
                FROM conversation_history
                WHERE thread_id = ? AND agent_scope = ?
                ORDER BY created_at ASC, id ASC
                """,
                (thread_id, self._agent_scope),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            rows_chrono = list(rows)
        else:
            cursor = await self._conn.execute(
                f"""
                SELECT id, role, content, created_at, {row_id_column}
                FROM conversation_history
                WHERE thread_id = ? AND agent_scope = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (thread_id, self._agent_scope, limit),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            rows_chrono = list(reversed(list(rows)))
        pace = LoopYield()
        out: list[Message] = []
        for row in rows_chrono:
            db_id = int(row[0])
            role = row[1]
            content_blob = row[2]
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
                    row_id=loaded_row_id(row[4], db_id),
                )
            )
            await pace.tick()
        return out

    @with_conn_lock
    async def last_row(self, thread_id: str) -> tuple[int, str] | None:
        cursor = await self._conn.execute(
            """
            SELECT
                COUNT(*),
                (
                    SELECT h2.content
                    FROM conversation_history h2
                    WHERE h2.thread_id = ? AND h2.agent_scope = ?
                    ORDER BY h2.created_at DESC, h2.id DESC
                    LIMIT 1
                )
            FROM conversation_history h
            WHERE h.thread_id = ? AND h.agent_scope = ?
            """,
            (thread_id, self._agent_scope, thread_id, self._agent_scope),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None or not row[0]:
            return None
        return int(row[0]), str(row[1] or "")

    async def clear(self, thread_id: str) -> None:
        async with self._lock:
            await self._conn.execute(
                "DELETE FROM conversation_history WHERE thread_id = ? AND agent_scope = ?",
                (thread_id, self._agent_scope),
            )
            await self._conn.commit()
            self._bump_thread_version(thread_id)

    @with_conn_lock
    async def delete_rows(self, thread_id: str, row_ids: Collection[str]) -> int:
        stored, legacy_keys = split_row_ids(row_ids)
        legacy_ids = [int(key) for key in legacy_keys if key.isdigit()]
        has_row_id = "row_id" in await self._columns()
        scope = "thread_id = ? AND agent_scope = ?"
        deleted = 0
        await self._conn.execute("BEGIN IMMEDIATE")
        try:
            if has_row_id:
                for start in range(0, len(stored), _DELETE_CHUNK):
                    chunk = stored[start : start + _DELETE_CHUNK]
                    cursor = await self._conn.execute(
                        f"DELETE FROM conversation_history WHERE {scope} "
                        f"AND row_id IN ({','.join('?' * len(chunk))})",
                        (thread_id, self._agent_scope, *chunk),
                    )
                    deleted += cursor.rowcount
            unstored = "(row_id IS NULL OR row_id = '')" if has_row_id else "1"
            for start in range(0, len(legacy_ids), _DELETE_CHUNK):
                id_chunk = legacy_ids[start : start + _DELETE_CHUNK]
                cursor = await self._conn.execute(
                    f"DELETE FROM conversation_history WHERE {scope} AND {unstored} "
                    f"AND id IN ({','.join('?' * len(id_chunk))})",
                    (thread_id, self._agent_scope, *id_chunk),
                )
                deleted += cursor.rowcount
            await self._conn.commit()
            if deleted:
                self._bump_thread_version(thread_id)
        except BaseException:
            await self._conn.rollback()
            raise
        return deleted

    async def reset(self, thread_id: str, messages: list[Message]) -> None:
        now_ms = int(time.time() * 1000)
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                stored = await self._stored_rows(thread_id)
                matched = match_stored(messages, stored)
                unique_messages = ensure_unique_row_ids(messages)
                stamps = carry_created_at(
                    [
                        stored[index][1].created_at if index is not None else None
                        for index in matched
                    ],
                    now_ms=now_ms,
                    step=0,
                )
                await self._conn.execute(
                    "DELETE FROM conversation_history WHERE thread_id = ? AND agent_scope = ?",
                    (thread_id, self._agent_scope),
                )
                for message, index, created_at in zip(
                    unique_messages, matched, stamps, strict=True
                ):
                    meta = stored[index][1] if index is not None else None
                    await self._insert_message(
                        thread_id,
                        message,
                        turn_id=meta.turn_id if meta is not None else None,
                        message_id=meta.message_id if meta is not None else None,
                        created_at=created_at,
                        strict=True,
                    )
                await self._conn.commit()
                self._bump_thread_version(thread_id)
            except Exception as exc:
                await self._conn.rollback()
                logger.warning(
                    "history reset rolled back %s",
                    kv(thread_id=thread_id),
                    exc_info=True,
                )
                if isinstance(
                    exc,
                    (TimeoutError, OSError, ConnectionError, aiosqlite.OperationalError),
                ):
                    from monkeybot.core.persistence.errors import AmbiguousCommitError

                    raise AmbiguousCommitError(str(exc)) from exc
                raise

    async def reset_archiving(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        reason: str,
        summary_row_id: str | None,
    ) -> int:
        archive_id = uuid.uuid4().hex
        now_ms = int(time.time() * 1000)
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                stored = await self._stored_rows(thread_id)
                archived = await self._copy_unmatched_to_archive(
                    thread_id,
                    messages,
                    archive_id=archive_id,
                    summary_row_id=summary_row_id,
                    reason=reason,
                    archived_at=now_ms,
                )
                matched = match_stored(messages, stored)
                unique_messages = ensure_unique_row_ids(messages)
                stamps = carry_created_at(
                    [
                        stored[index][1].created_at if index is not None else None
                        for index in matched
                    ],
                    now_ms=now_ms,
                    step=0,
                )
                await self._conn.execute(
                    "DELETE FROM conversation_history WHERE thread_id = ? AND agent_scope = ?",
                    (thread_id, self._agent_scope),
                )
                for message, index, created_at in zip(
                    unique_messages, matched, stamps, strict=True
                ):
                    meta = stored[index][1] if index is not None else None
                    await self._insert_message(
                        thread_id,
                        message,
                        turn_id=meta.turn_id if meta is not None else None,
                        message_id=meta.message_id if meta is not None else None,
                        created_at=created_at,
                        strict=True,
                    )
                await self._conn.commit()
                self._bump_thread_version(thread_id)
            except Exception as exc:
                await self._conn.rollback()
                logger.warning(
                    "history reset rolled back %s",
                    kv(thread_id=thread_id),
                    exc_info=True,
                )
                if isinstance(
                    exc,
                    (TimeoutError, OSError, ConnectionError, aiosqlite.OperationalError),
                ):
                    from monkeybot.core.persistence.errors import AmbiguousCommitError

                    raise AmbiguousCommitError(str(exc)) from exc
                raise
        return archived

    async def _copy_unmatched_to_archive(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        archive_id: str,
        summary_row_id: str | None,
        reason: str,
        archived_at: int,
    ) -> int:
        columns = await self._columns()
        row_id_sql = "row_id" if "row_id" in columns else "NULL"
        cursor = await self._conn.execute(
            f"""
            SELECT id, {row_id_sql}
            FROM conversation_history
            WHERE thread_id = ? AND agent_scope = ?
            ORDER BY created_at ASC, id ASC
            """,
            (thread_id, self._agent_scope),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        stored_ids = [loaded_row_id(row[1], row[0]) for row in rows]
        dropped = unmatched_indexes(stored_ids, kept_row_ids(messages))
        if not dropped:
            return 0
        pairs = [(int(rows[index][0]), index) for index in dropped]
        row_expr = (
            "CASE WHEN row_id IS NULL OR row_id = '' THEN 'legacy:' || id ELSE row_id END"
            if "row_id" in columns
            else "'legacy:' || id"
        )
        turn_expr = "turn_id" if "turn_id" in columns else "NULL"
        message_expr = "message_id" if "message_id" in columns else "NULL"
        for start in range(0, len(pairs), _ARCHIVE_CHUNK):
            chunk = pairs[start : start + _ARCHIVE_CHUNK]
            when = " ".join("WHEN ? THEN ?" for _ in chunk)
            id_slots = ", ".join("?" for _ in chunk)
            params: list[object] = [archive_id, summary_row_id, reason]
            params.extend(value for pair in chunk for value in pair)
            params.append(archived_at)
            params.extend((thread_id, self._agent_scope))
            params.extend(row_id for row_id, _position in chunk)
            await self._conn.execute(
                f"""
                INSERT INTO conversation_history_archive (
                    agent_scope, thread_id, row_id, role, content, created_at,
                    turn_id, message_id, archive_id, summary_row_id, reason,
                    position, archived_at
                )
                SELECT agent_scope, thread_id, {row_expr}, role, content, created_at,
                       {turn_expr}, {message_expr}, ?, ?, ?, CASE id {when} END, ?
                FROM conversation_history
                WHERE thread_id = ? AND agent_scope = ? AND id IN ({id_slots})
                """,
                tuple(params),
            )
        return len(pairs)

    @with_conn_lock
    async def load_archive(self, thread_id: str) -> list[ArchivedRow]:
        cursor = await self._conn.execute(
            """
            SELECT role, content, created_at, turn_id, message_id, row_id,
                   archive_id, summary_row_id, reason, position, archived_at
            FROM conversation_history_archive
            WHERE thread_id = ? AND agent_scope = ?
            ORDER BY archived_at ASC, archive_id ASC, position ASC, id ASC
            """,
            (thread_id, self._agent_scope),
        )
        rows = list(await cursor.fetchall())
        await cursor.close()
        out: list[ArchivedRow] = []
        for row in rows:
            try:
                out.append(
                    archived_row(
                        role=str(row[0]),
                        content_blob=str(row[1]),
                        row_id=str(row[5]),
                        created_at=int(row[2]),
                        turn_id=None if row[3] is None else str(row[3]),
                        message_id=None if row[4] is None else str(row[4]),
                        archive_id=str(row[6]),
                        summary_row_id=None if row[7] is None else str(row[7]),
                        reason=str(row[8]),
                        position=int(row[9]),
                        archived_at=int(row[10]),
                    )
                )
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                raise ValueError(f"archive row unparseable: {exc}") from exc
        return out

    @with_conn_lock
    async def delete_archive(self, thread_id: str) -> int:
        cursor = await self._conn.execute(
            """
            DELETE FROM conversation_history_archive
            WHERE thread_id = ? AND agent_scope = ?
            """,
            (thread_id, self._agent_scope),
        )
        deleted = cursor.rowcount
        await self._conn.commit()
        return int(deleted)

    @with_conn_lock
    async def list_threads(self, limit: int = 50) -> list[ChatThreadSummary]:
        cap = max(1, min(limit, 200))
        cursor = await self._conn.execute(
            """
            SELECT
                h.thread_id,
                MAX(h.created_at) AS last_message_at,
                COUNT(*) AS message_count,
                (
                    SELECT h2.content
                    FROM conversation_history h2
                    WHERE h2.thread_id = h.thread_id AND h2.agent_scope = h.agent_scope
                    ORDER BY h2.created_at DESC, h2.id DESC
                    LIMIT 1
                ) AS last_content
            FROM conversation_history h
            WHERE h.agent_scope = ?
              AND h.thread_id NOT GLOB ? || '*'
              AND h.thread_id NOT GLOB ? || '*'
            GROUP BY h.thread_id
            ORDER BY last_message_at DESC
            LIMIT ?
            """,
            (self._agent_scope, SUBAGENT_THREAD_ID_PREFIX, BRANCH_THREAD_ID_PREFIX, cap),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        out: list[ChatThreadSummary] = []
        for row in rows:
            thread_id = str(row[0])
            last_at = int(row[1])
            count = int(row[2])
            preview = preview_from_content_blob(str(row[3] or ""))
            out.append(
                ChatThreadSummary(
                    thread_id=thread_id,
                    last_message_at=last_at,
                    message_count=count,
                    preview=preview or "(empty)",
                )
            )
        return out
