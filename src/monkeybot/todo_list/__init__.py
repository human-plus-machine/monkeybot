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
    return resolve_todo_list_enabled(get_config_store().current_or_none())


def todo_list_mirror_to_disk_from_env() -> bool:
    return resolve_todo_list_mirror_to_disk(get_config_store().current_or_none())
