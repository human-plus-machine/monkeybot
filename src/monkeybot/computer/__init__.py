from __future__ import annotations

import sys
from pathlib import Path

from monkeybot.computer.approvals import Scope as AlwaysScope
from monkeybot.computer.tools import (
    ComputerClipboardReadTool,
    ComputerClipboardWriteTool,
    ComputerFindTool,
    ComputerListDirTool,
    ComputerMoveTool,
    ComputerOpenAppTool,
    ComputerOpenTool,
    ComputerOpenURLTool,
    ComputerTrashTool,
)
from monkeybot.core.config.snapshot import RuntimeConfig, get_config_store
from monkeybot.core.context import CustomTool

__all__ = [
    "ALWAYS_SCOPE",
    "COMPUTER_TOOL_NAMES",
    "AlwaysScope",
    "build_computer_tools",
    "computer_tools_enabled_from_env",
    "is_computer_tool_name",
    "should_enable_computer_tools",
]

COMPUTER_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "computer_open",
        "computer_open_url",
        "computer_open_app",
        "computer_clipboard_read",
        "computer_clipboard_write",
        "computer_list_dir",
        "computer_find",
        "computer_move",
        "computer_trash",
    }
)

ALWAYS_SCOPE: dict[str, AlwaysScope] = {
    "computer_open": "resource",
    "computer_open_url": "resource",
    "computer_clipboard_read": "tool",
    "computer_clipboard_write": "tool",
    "computer_list_dir": "resource",
    "computer_find": "resource",
}


def is_computer_tool_name(name: str) -> bool:
    return name in COMPUTER_TOOL_NAMES


def computer_tools_enabled_from_env(cfg: RuntimeConfig | None = None) -> bool:
    if cfg is None:
        cfg = get_config_store().current_or_none()
    if cfg is None:
        return False
    raw = cfg.tools.computer_enabled
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def should_enable_computer_tools(cfg: RuntimeConfig | None = None) -> bool:
    return computer_tools_enabled_from_env(cfg) and sys.platform == "darwin"


def build_computer_tools(*, home_root: Path | None = None) -> list[CustomTool]:
    return [
        ComputerOpenTool(),
        ComputerOpenURLTool(),
        ComputerOpenAppTool(),
        ComputerClipboardReadTool(),
        ComputerClipboardWriteTool(),
        ComputerListDirTool(),
        ComputerFindTool(),
        ComputerMoveTool(),
        ComputerTrashTool(home_root=home_root),
    ]
