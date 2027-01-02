from __future__ import annotations

import re
from pathlib import Path
from typing import Final

GLOB_METACHARACTERS: Final[str] = "*?[]"
_GLOB_CHAR_CLASS = "".join("\\" + ch if ch in r"[]\\" else ch for ch in GLOB_METACHARACTERS)
_INVALID_PATH_COMPONENT_RE = re.compile(rf"[\\/]|\.{{2,}}|[{_GLOB_CHAR_CLASS}]")
_RESERVED_PATH_COMPONENTS: Final[frozenset[str]] = frozenset({"", ".", ".."})

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def sanitize_path_component(name: str) -> str:
    sanitized = _INVALID_PATH_COMPONENT_RE.sub("_", name)
    if sanitized in _RESERVED_PATH_COMPONENTS:
        return "_"
    return sanitized


def path_contained_under(root: Path, candidate: Path) -> Path | None:
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def resolve_sanitized_dir(parent: Path, name: str) -> Path:
    root = parent.resolve()
    safe = sanitize_path_component(name)
    sanitized = root / safe
    contained = path_contained_under(root, sanitized)
    if contained is not None:
        return contained
    fallback = root / "_"
    contained_fallback = path_contained_under(root, fallback)
    return contained_fallback if contained_fallback is not None else sanitized


def migrate_legacy_session_dirs(agent_root: Path) -> int:
    migrated = 0
    for rel in (
        Path(".monkeybot") / "attachments",
        Path(".monkeybot") / "spill",
        Path("data") / "transcripts",
        Path("transcripts"),
    ):
        base = agent_root / rel
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            name = entry.name
            safe = sanitize_path_component(name)
            if safe == name:
                continue
            if not any(ch in name for ch in GLOB_METACHARACTERS):
                continue
            target = base / safe
            if target.exists() or path_contained_under(base, target) is None:
                continue
            entry.rename(target)
            migrated += 1
    return migrated


def validate_session_id_component(value: str) -> str:
    if value in _RESERVED_PATH_COMPONENTS or not SESSION_ID_RE.match(value):
        raise ValueError(
            "session_id must be 1-128 alphanumeric chars, dots, underscores, colons, or hyphens"
        )
    return value


__all__ = [
    "GLOB_METACHARACTERS",
    "SESSION_ID_RE",
    "migrate_legacy_session_dirs",
    "path_contained_under",
    "resolve_sanitized_dir",
    "sanitize_path_component",
    "validate_session_id_component",
]
