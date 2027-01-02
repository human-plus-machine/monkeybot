from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from monkeybot.core.config.realtime_config import RealtimeConfig
from monkeybot.core.logging_utils import kv
from monkeybot.todo_list import TodoListStore

from .session import RealtimeConnectionState

logger = logging.getLogger("monkeybot.gateway.realtime.manager")


@runtime_checkable
class RealtimeSessionCoordinator(Protocol):
    async def acquire_slot(self, session_id: str) -> bool: ...

    def release_slot(self, session_id: str) -> None: ...

    def claim(self, session_id: str) -> bool: ...

    def unclaim(self, session_id: str) -> None: ...

    def begin_rewrite(self, session_id: str, *, active: bool) -> bool: ...

    def end_rewrite(self, session_id: str) -> None: ...


class InMemoryRealtimeCoordinator:
    def __init__(self, max_concurrent_sessions: int) -> None:
        self._max_concurrent = max_concurrent_sessions
        self._sem = asyncio.Semaphore(max_concurrent_sessions)
        self._claimed: set[str] = set()
        self._rewriting: set[str] = set()

    async def acquire_slot(self, session_id: str) -> bool:
        if self._sem.locked():
            logger.warning(
                "realtime concurrency limit reached %s",
                kv(
                    session_id=session_id,
                    max_concurrent=self._max_concurrent,
                ),
            )
            return False
        await self._sem.acquire()
        return True

    def release_slot(self, session_id: str) -> None:
        self._sem.release()
        logger.debug(
            "realtime concurrency slot released %s",
            kv(session_id=session_id),
        )

    def claim(self, session_id: str) -> bool:
        if session_id in self._rewriting or session_id in self._claimed:
            return False
        self._claimed.add(session_id)
        return True

    def unclaim(self, session_id: str) -> None:
        self._claimed.discard(session_id)

    def begin_rewrite(self, session_id: str, *, active: bool) -> bool:
        if session_id in self._rewriting or session_id in self._claimed or active:
            return False
        self._rewriting.add(session_id)
        return True

    def end_rewrite(self, session_id: str) -> None:
        self._rewriting.discard(session_id)


@dataclass
class RealtimeSessionManager:
    config: RealtimeConfig
    coordinator: RealtimeSessionCoordinator | None = None
    _sessions: dict[str, RealtimeConnectionState] = field(default_factory=dict)
    _todo_stores: dict[str, TodoListStore] = field(default_factory=dict)
    _coordinator: RealtimeSessionCoordinator = field(init=False)

    def __post_init__(self) -> None:
        self._coordinator = (
            self.coordinator
            if self.coordinator is not None
            else InMemoryRealtimeCoordinator(self.config.session.max_concurrent_sessions)
        )

    async def acquire_slot(self, session_id: str) -> bool:
        return await self._coordinator.acquire_slot(session_id)

    def release_slot(self, session_id: str) -> None:
        self._coordinator.release_slot(session_id)

    def claim(self, session_id: str) -> bool:
        return self._coordinator.claim(session_id)

    def unclaim(self, session_id: str) -> None:
        self._coordinator.unclaim(session_id)

    def begin_rewrite(self, session_id: str) -> bool:
        return self._coordinator.begin_rewrite(session_id, active=session_id in self._sessions)

    def end_rewrite(self, session_id: str) -> None:
        self._coordinator.end_rewrite(session_id)

    def register(self, session_id: str, state: RealtimeConnectionState) -> None:
        if session_id in self._sessions:
            raise ValueError(f"Realtime session already active: {session_id}")
        self._sessions[session_id] = state

    def get(self, session_id: str) -> RealtimeConnectionState | None:
        return self._sessions.get(session_id)

    def remove(self, session_id: str, state: RealtimeConnectionState | None = None) -> None:
        current = self._sessions.get(session_id)
        if current is None:
            return
        if state is not None and current is not state:
            return
        self._sessions.pop(session_id, None)
        self._todo_stores.pop(session_id, None)

    def snapshot_metrics(self) -> dict[str, Any]:
        return {
            "active_sessions": len(self._sessions),
            "max_concurrent_sessions": self.config.session.max_concurrent_sessions,
        }

    async def get_or_create_todo_store(
        self, session_id: str, *, workspace_root: Path
    ) -> TodoListStore:
        store = self._todo_stores.get(session_id)
        if store is None:
            store = TodoListStore(session_id, workspace_root=workspace_root)
            await store.hydrate_from_disk()
            self._todo_stores[session_id] = store
        return store

    async def clear_todo_store(self, session_id: str) -> None:
        store = self._todo_stores.get(session_id)
        if store is None:
            return
        await store.clear()
