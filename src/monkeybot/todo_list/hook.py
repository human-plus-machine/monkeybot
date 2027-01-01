from __future__ import annotations

import logging
from collections import OrderedDict
from weakref import WeakKeyDictionary

from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.logging_utils import kv
from monkeybot.todo_list.store import TodoListStore

logger = logging.getLogger(__name__)

_DEFAULT_STALE_AFTER = 8
_THREAD_STATE_CAP = 256
_NOTE = "Todo list unchanged for {count} tool calls: mark finished items done and `start` the next."


class TodoListReminder:
    def __init__(
        self,
        *,
        stale_after: int = _DEFAULT_STALE_AFTER,
        thread_cap: int = _THREAD_STATE_CAP,
    ) -> None:
        self._stale_after = max(1, stale_after)
        self._thread_cap = max(1, thread_cap)
        self._counts: WeakKeyDictionary[TodoListStore, OrderedDict[str, int]] = WeakKeyDictionary()

    def register(self, manager: HookManager, *, priority: int = 0) -> None:
        manager.register(HookEvent.PRE_TOOL, self.on_pre_tool, priority=priority)

    async def on_pre_tool(self, payload: HookPayload) -> None:
        store = payload.ctx.todo_store
        if store is None:
            return
        if payload.tool_name == "todo_list":
            self._clear_count(store, payload.thread_id)
            return
        if not _has_open_items(store):
            self._clear_count(store, payload.thread_id)
            return
        count = self._bump(store, payload.thread_id)
        if count != self._stale_after:
            return
        notice = _NOTE.format(count=count)
        logger.info(
            "todo reminder injected %s",
            kv(thread_id=payload.thread_id, session_id=store.session_id, count=count),
        )
        if payload.inject_text:
            payload.inject_text = f"{payload.inject_text.rstrip()}\n\n{notice}"
        else:
            payload.inject_text = notice

    def _clear_count(self, store: TodoListStore, thread_id: str) -> None:
        store_counts = self._counts.get(store)
        if store_counts is not None:
            store_counts.pop(thread_id, None)

    def _bump(self, store: TodoListStore, thread_id: str) -> int:
        store_counts = self._counts.get(store)
        if store_counts is None:
            store_counts = OrderedDict()
            self._counts[store] = store_counts
        count = store_counts.get(thread_id, 0) + 1
        store_counts[thread_id] = count
        store_counts.move_to_end(thread_id)
        while len(store_counts) > self._thread_cap:
            store_counts.popitem(last=False)
        return count


def _has_open_items(store: TodoListStore) -> bool:
    return any(item.status != "done" for item in store.items)


__all__ = ["TodoListReminder"]
