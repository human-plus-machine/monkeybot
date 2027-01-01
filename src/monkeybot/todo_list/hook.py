from __future__ import annotations

import logging
from collections import OrderedDict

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
        self._counts: OrderedDict[tuple[str, int], int] = OrderedDict()

    def register(self, manager: HookManager) -> None:
        manager.register(HookEvent.PRE_TOOL, self.on_pre_tool)

    async def on_pre_tool(self, payload: HookPayload) -> None:
        store = payload.ctx.todo_store
        if store is None:
            return
        key = _count_key(payload.thread_id, store)
        if payload.tool_name == "todo_list":
            self._counts.pop(key, None)
            return
        if not _has_open_items(store):
            self._counts.pop(key, None)
            return
        count = self._bump(key)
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

    def _bump(self, key: tuple[str, int]) -> int:
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        self._counts.move_to_end(key)
        while len(self._counts) > self._thread_cap:
            self._counts.popitem(last=False)
        return count


def _count_key(thread_id: str, store: TodoListStore) -> tuple[str, int]:
    return (thread_id, store.instance_id)


def _has_open_items(store: TodoListStore) -> bool:
    return any(item.status != "done" for item in store.items)


__all__ = ["TodoListReminder"]
