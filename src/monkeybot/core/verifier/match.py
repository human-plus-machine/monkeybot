"""Typed constraint matching against tool names and arguments."""

from __future__ import annotations

import logging
import re
from fnmatch import fnmatch
from typing import Any

from monkeybot.core.logging_utils import kv
from monkeybot.core.persistence.goal_ledger import Constraint, ConstraintKind

logger = logging.getLogger(__name__)

_PATH_KEYS = ("path", "file_path", "file", "filename", "dest", "destination", "target")
_PATH_LIST_KEYS = ("paths", "files")
_COMMAND_KEYS = ("command", "cmd", "script", "argv")
WRITE_TOOLS = frozenset({"write_file", "edit_file", "replace_in_file", "apply_patch"})
READ_TOOLS = frozenset({"read_file"})
LEDGER_SIGNALS = frozenset({"constraint_touch", "repeat_correction", "done_unmet"})


def is_research_tool(tool_name: str) -> bool:
    """True for web-search and browser-navigation calls tracked for ``research_spin``."""
    return (
        tool_name == "web_search"
        or tool_name == "browser_goto"
        or tool_name.endswith("__browser_goto")
    )


def verdict_status(signals: tuple[str, ...] | list[str]) -> tuple[str, float]:
    """Stuck/drifting plus confidence shared by the tracker and SignalJudge."""
    ledger_hit = any(signal in LEDGER_SIGNALS for signal in signals)
    stuck = any(signal in {"error_streak", "done_unmet"} for signal in signals)
    return ("stuck" if stuck else "drifting", 0.9 if ledger_hit else 0.6)


def path_args(args: dict[str, Any] | None) -> tuple[str, ...]:
    if not args:
        return ()
    found: list[str] = []
    for key in _PATH_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            found.append(value.strip())
    for key in _PATH_LIST_KEYS:
        value = args.get(key)
        if isinstance(value, list):
            found.extend(str(item).strip() for item in value if str(item).strip())
    return tuple(found)


def command_text(args: dict[str, Any] | None) -> str:
    if not args:
        return ""
    parts: list[str] = []
    for key in _COMMAND_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
        elif isinstance(value, list):
            parts.extend(str(item) for item in value if str(item).strip())
    return " ".join(parts)


def glob_match(path: str, pattern: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("./")
    pat = pattern.replace("\\", "/")
    if fnmatch(normalized, pat):
        return True
    if pat.endswith("/**"):
        prefix = pat[:-3]
        return normalized == prefix or normalized.startswith(prefix + "/")
    return False


def constraint_matches(
    constraint: Constraint,
    *,
    tool_name: str,
    args: dict[str, Any] | None,
) -> bool:
    if constraint.kind == ConstraintKind.FREE_TEXT:
        return False
    if constraint.kind == ConstraintKind.TOOL_NAME:
        return tool_name == constraint.pattern
    if constraint.kind == ConstraintKind.PATH_GLOB:
        return any(glob_match(path, constraint.pattern) for path in path_args(args))
    if constraint.kind == ConstraintKind.COMMAND_REGEX:
        text = command_text(args)
        if not text:
            return False
        try:
            return re.search(constraint.pattern, text) is not None
        except re.error:
            logger.warning(
                "constraint regex invalid %s",
                kv(pattern=constraint.pattern),
                exc_info=True,
            )
            return False
    return False
