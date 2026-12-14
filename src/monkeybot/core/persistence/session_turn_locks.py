"""SQLite durable per-session turn locks for multi-replica gateway deployments."""

from __future__ import annotations

import asyncio
import os
import time

import aiosqlite

from monkeybot.core.persistence.scheduled_loops import resolve_now_ms
from monkeybot.core.persistence.sqlite import TaskReentrantLock, with_conn_lock

_DEFAULT_STALE_MS = 600_000


def session_turn_stale_ms() -> int:
    raw = os.environ.get("MONKEYBOT_SESSION_TURN_STALE_MS", "").strip()
    if not raw:
        return _DEFAULT_STALE_MS
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_STALE_MS


class SQLiteSessionTurnLockStore:
    """SQLite-backed exclusive turn lock per session."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        lock: asyncio.Lock | TaskReentrantLock | None = None,
    ) -> None:
        self._conn = conn
        self._lock = lock or TaskReentrantLock()

    @with_conn_lock
    async def release_stale_claims(self, stale_after_ms: int, now_ms: int | None = None) -> int:
        cutoff = resolve_now_ms(now_ms) - stale_after_ms
        cursor = await self._conn.execute(
            """
            UPDATE session_turn_locks
            SET request_id = NULL, claimed_at_ms = NULL
            WHERE request_id IS NOT NULL
              AND claimed_at_ms IS NOT NULL
              AND claimed_at_ms < ?
            """,
            (cutoff,),
        )
        await self._conn.commit()
        return int(cursor.rowcount)

    @with_conn_lock
    async def release_all_claims(self) -> int:
        """Clear every held claim and return how many were held.

        Call once at gateway startup, before any turn can start. A SQLite
        database belongs to one gateway process, so a claim still held when a
        new process opens it was left by a process that was killed mid-turn and
        never ran ``release``. Without this, that session answers every reply
        with ``SESSION_BUSY`` until the claim goes stale.
        """
        cursor = await self._conn.execute(
            """
            UPDATE session_turn_locks
            SET request_id = NULL, claimed_at_ms = NULL
            WHERE request_id IS NOT NULL
            """
        )
        await self._conn.commit()
        return int(cursor.rowcount)

    @with_conn_lock
    async def try_acquire(self, session_id: str, request_id: str) -> bool:
        await self.release_stale_claims(session_turn_stale_ms())
        now_ms = int(time.time() * 1000)
        cursor = await self._conn.execute(
            """
            UPDATE session_turn_locks
            SET request_id = ?, claimed_at_ms = ?
            WHERE session_id = ? AND request_id IS NULL
            """,
            (request_id, now_ms, session_id),
        )
        if cursor.rowcount == 1:
            await self._conn.commit()
            return True
        try:
            await self._conn.execute(
                """
                INSERT INTO session_turn_locks (session_id, request_id, claimed_at_ms)
                VALUES (?, ?, ?)
                """,
                (session_id, request_id, now_ms),
            )
            await self._conn.commit()
            return True
        except aiosqlite.IntegrityError:
            await self._conn.rollback()
            return False

    @with_conn_lock
    async def release(self, session_id: str, request_id: str) -> None:
        await self._conn.execute(
            """
            UPDATE session_turn_locks
            SET request_id = NULL, claimed_at_ms = NULL
            WHERE session_id = ? AND request_id = ?
            """,
            (session_id, request_id),
        )
        await self._conn.commit()

    @with_conn_lock
    async def is_busy(self, session_id: str) -> bool:
        cursor = await self._conn.execute(
            """
            SELECT 1 FROM session_turn_locks
            WHERE session_id = ? AND request_id IS NOT NULL
            LIMIT 1
            """,
            (session_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return row is not None
