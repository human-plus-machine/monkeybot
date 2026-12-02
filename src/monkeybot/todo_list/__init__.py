"""Session-scoped todo list custom tool for the monkeybot harness.

Always on for parent agents unless opted out via ``todo_list.enabled: false``.
Not exposed to subagents. Live list state is injected into the volatile
system-prompt tail; ``todos.json`` is mirrored under the session artifact
directory for debugging unless ``todo_list.mirror_to_disk: false``.
``MONKEYBOT_TODO_LIST_ENABLED`` and ``MONKEYBOT_TODO_LIST_MIRROR_TO_DISK`` are ignored.
"""

from __future__ import annotations

from monkeybot.core.config.snapshot import (
    get_config_store,
    resolve_todo_list_enabled,
    resolve_todo_list_mirror_to_disk,
)
from monkeybot.todo_list.hook import TodoListReminder
from monkeybot.todo_list.store import TodoItem, TodoListStore
from monkeybot.todo_list.tool import TodoListTool

__all__ = [
    "TodoItem",
    "TodoListReminder",
    "TodoListStore",
    "TodoListTool",
    "todo_list_enabled_from_env",
    "todo_list_mirror_to_disk_from_env",
]


def todo_list_enabled_from_env() -> bool:
    """True unless explicitly opted out (default on).

    Reads the process snapshot (``todo_list.enabled`` in monkeybot.yaml).
    ``MONKEYBOT_TODO_LIST_ENABLED`` is ignored. Recognized off values:
    ``0``, ``false``, ``no``, ``off``.
    """
    return resolve_todo_list_enabled(get_config_store().current_or_none())


def todo_list_mirror_to_disk_from_env() -> bool:
    """True unless explicitly opted out (default on).

    Reads the process snapshot (``todo_list.mirror_to_disk`` in monkeybot.yaml).
    When false, the tool still works in memory but never writes ``todos.json``.
    ``MONKEYBOT_TODO_LIST_MIRROR_TO_DISK`` is ignored. Recognized off values:
    ``0``, ``false``, ``no``, ``off``.
    """
    return resolve_todo_list_mirror_to_disk(get_config_store().current_or_none())
