from __future__ import annotations

from pathlib import Path
from typing import Any

import aiosqlite

from monkeybot.core.persistence.branches import SQLiteBranchStore
from monkeybot.core.persistence.durable_runs import SQLiteRunStore
from monkeybot.core.persistence.goal_ledger import SQLiteGoalLedgerStore
from monkeybot.core.persistence.history import SQLiteHistoryStore
from monkeybot.core.persistence.scheduled_loops import SQLiteScheduledLoopStore
from monkeybot.core.persistence.session_turn_locks import SQLiteSessionTurnLockStore
import time
from monkeybot.core.persistence.sqlite import (
    TaskReentrantLock,
    apply_schema,
    backfill_legacy_agent_scope,
    db_owned_by_agent_root,
    open_connection,
    warn_if_legacy_unscoped_history,
)
from monkeybot.core.persistence.usage import SQLiteUsageStore
from monkeybot.core.swarm.store import SQLiteSwarmStore


class SQLiteSessionFlagsStore:
    def __init__(self, conn: aiosqlite.Connection, *, lock: TaskReentrantLock) -> None:
        self._conn = conn
        self._lock = lock

    async def get_flag(self, session_id: str, key: str) -> bool:
        async with self._lock:
            cursor = await self._conn.execute(
                "SELECT flag_value FROM session_tool_flags WHERE session_id = ? AND flag_key = ?",
                (session_id, key),
            )
            row = await cursor.fetchone()
            await cursor.close()
        return bool(row[0]) if row is not None else False

    async def set_flag(self, session_id: str, key: str, value: bool) -> None:
        now_ms = int(time.time() * 1000)
        async with self._lock:
            await self._conn.execute(
                """INSERT INTO session_tool_flags (session_id, flag_key, flag_value, updated_at_ms)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (session_id, flag_key)
                DO UPDATE SET flag_value = excluded.flag_value, updated_at_ms = excluded.updated_at_ms""",
                (session_id, key, 1 if value else 0, now_ms),
            )
            await self._conn.commit()

    async def delete_session(self, session_id: str) -> None:
        async with self._lock:
            await self._conn.execute(
                "DELETE FROM session_tool_flags WHERE session_id = ?",
                (session_id,),
            )
            await self._conn.commit()


class SQLiteStorageBackend:
    shares_outbox = False

    def __init__(self, db_url: str, agent_scope: str = "", agent_root: Path | None = None) -> None:
        self._db_url = db_url
        self._agent_scope = agent_scope
        self._agent_root = agent_root
        self._conn: aiosqlite.Connection | None = None
        self._tx_lock = TaskReentrantLock()
        self._history_store: SQLiteHistoryStore | None = None
        self._usage_store: SQLiteUsageStore | None = None
        self._runs_store: SQLiteRunStore | None = None
        self._scheduled_loops_store: SQLiteScheduledLoopStore | None = None
        self._goal_ledger_store: SQLiteGoalLedgerStore | None = None
        self._session_turn_lock_store: SQLiteSessionTurnLockStore | None = None
        self._session_flags_store: SQLiteSessionFlagsStore | None = None
        self._branch_store: SQLiteBranchStore | None = None
        self._outbox_store: Any | None = None
        self._swarm_store: SQLiteSwarmStore | None = None

    async def open(self, *, run_schema: bool = True) -> None:
        self._conn = await open_connection(self._db_url)
        if run_schema:
            await apply_schema(self._conn)
            if self._agent_scope:
                if db_owned_by_agent_root(self._db_url, self._agent_root):
                    await backfill_legacy_agent_scope(self._conn, self._agent_scope)
                else:
                    await warn_if_legacy_unscoped_history(self._conn)
        self._history_store = SQLiteHistoryStore(
            self._conn, agent_scope=self._agent_scope, lock=self._tx_lock
        )
        self._usage_store = SQLiteUsageStore(self._conn, lock=self._tx_lock)
        self._runs_store = SQLiteRunStore(self._conn, lock=self._tx_lock)
        self._scheduled_loops_store = SQLiteScheduledLoopStore(self._conn, lock=self._tx_lock)
        self._goal_ledger_store = SQLiteGoalLedgerStore(self._conn, lock=self._tx_lock)
        self._session_turn_lock_store = SQLiteSessionTurnLockStore(self._conn, lock=self._tx_lock)
        self._session_flags_store = SQLiteSessionFlagsStore(self._conn, lock=self._tx_lock)
        self._branch_store = SQLiteBranchStore(
            self._conn, agent_scope=self._agent_scope, lock=self._tx_lock
        )
        from monkeybot.core.memory.outbox import SqliteOutboxStore

        self._outbox_store = SqliteOutboxStore(
            self._conn, owns_connection=False, lock=self._tx_lock
        )
        self._swarm_store = SQLiteSwarmStore(self._conn, lock=self._tx_lock)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
            self._history_store = None
            self._usage_store = None
            self._runs_store = None
            self._scheduled_loops_store = None
            self._goal_ledger_store = None
            self._session_turn_lock_store = None
            self._session_flags_store = None
            self._branch_store = None
            self._outbox_store = None
            self._swarm_store = None

    def history(self) -> SQLiteHistoryStore:
        if self._history_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._history_store

    def usage(self) -> SQLiteUsageStore:
        if self._usage_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._usage_store

    def runs(self) -> SQLiteRunStore:
        if self._runs_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._runs_store

    def scheduled_loops(self) -> SQLiteScheduledLoopStore:
        if self._scheduled_loops_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._scheduled_loops_store

    def goal_ledger(self) -> SQLiteGoalLedgerStore:
        if self._goal_ledger_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._goal_ledger_store

    def swarms(self) -> SQLiteSwarmStore:
        if self._swarm_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._swarm_store

    def session_turns(self) -> SQLiteSessionTurnLockStore:
        if self._session_turn_lock_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._session_turn_lock_store

    def session_flags(self) -> SQLiteSessionFlagsStore:
        if self._session_flags_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._session_flags_store

    def branches(self) -> SQLiteBranchStore:
        if self._branch_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._branch_store

    def outbox(self) -> Any:
        if self._outbox_store is None:
            raise RuntimeError("SQLiteStorageBackend.open() has not been called")
        return self._outbox_store
