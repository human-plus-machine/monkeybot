"""Declarative per-persona / per-mode tool scoping."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import PurePosixPath
import re
from typing import Any, Literal

from monkeybot.core.types.types_tools import ToolDef

ScopeMode = Literal["all", "read_only", "allowlist"]
WRITABLE_CARVE_OUT_TOOLS: frozenset[str] = frozenset({"write_file", "replace_in_file"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class ToolScope:
    """Restricts which tools a turn exposes and allows at dispatch time.

    - ``mode == "all"``: unrestricted (default when ``tools`` is omitted).
    - ``mode == "read_only"``: only tools with ``ToolDef.read_only == True`` (plus
      ``write_file`` / ``replace_in_file`` when ``writable_paths`` is non-empty).
    - ``mode == "allowlist"``: only tools matching ``fnmatchcase`` patterns in ``allowlist``.
    """

    mode: ScopeMode = "all"
    allowlist: tuple[str, ...] = ()
    writable_paths: tuple[str, ...] = ()

    @property
    def is_unrestricted(self) -> bool:
        """True when no tool or writable-path filtering is active."""
        return self.mode == "all" and not self.writable_paths

    def to_json_value(self) -> str | list[str] | None:
        """Serialize to compact JSON-compatible config value (``None`` for ``all``)."""
        if self.mode == "all":
            return None
        if self.mode == "read_only":
            return "read_only"
        return list(self.allowlist)

    @classmethod
    def from_json_value(
        cls,
        raw: Any,
        *,
        field_path: str = "tools",
        forbid_tools: Collection[str] = (),
        error_cls: type[Exception] = ValueError,
    ) -> ToolScope:
        """Parse from JSON/YAML representation."""
        return parse_tool_scope(
            raw,
            field_path=field_path,
            forbid_tools=forbid_tools,
            error_cls=error_cls,
        )


ALL_TOOLS = ToolScope()
READ_ONLY_TOOLS = ToolScope(mode="read_only")


def parse_tool_scope(
    raw: Any,
    *,
    field_path: str = "tools",
    forbid_tools: Collection[str] = (),
    error_cls: type[Exception] = ValueError,
) -> ToolScope:
    """Parse YAML/JSON ``tools`` spec into a :class:`ToolScope`.

    Accepts ``None`` (unrestricted), ``"read_only"``, or a non-empty list of
    non-empty tool names / ``fnmatch`` patterns.
    """
    if raw is None:
        return ALL_TOOLS

    if isinstance(raw, str):
        normalized = raw.strip().lower()
        if normalized == "read_only":
            return READ_ONLY_TOOLS
        raise error_cls(
            f"{field_path} must be 'read_only' or a non-empty list of tool names, got {raw!r}"
        )

    if isinstance(raw, (list, tuple)):
        if not raw:
            raise error_cls(f"{field_path} must not be empty; omit it to allow all default tools")
        cleaned: list[str] = []
        seen: set[str] = set()
        for idx, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip():
                raise error_cls(
                    f"{field_path}[{idx}] must be a non-empty tool name string, got {item!r}"
                )
            name = item.strip()
            if name not in seen:
                seen.add(name)
                cleaned.append(name)
        for forbidden in forbid_tools:
            if forbidden in seen:
                raise error_cls(f"{field_path} must not include forbidden tool {forbidden!r}")
        return ToolScope(mode="allowlist", allowlist=tuple(cleaned))

    raise error_cls(
        f"{field_path} must be 'read_only' or a non-empty list of tool names, got {raw!r}"
    )


def validate_writable_paths(
    raw: Any,
    *,
    field_path: str = "writable_paths",
    error_cls: type[Exception] = ValueError,
) -> tuple[str, ...]:
    """Parse and validate workspace-relative write-path glob patterns."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise error_cls(f"{field_path} must be a list of relative glob patterns, got {raw!r}")
    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise error_cls(
                f"{field_path}[{idx}] must be a non-empty relative path pattern, got {item!r}"
            )
        norm = item.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if (
            not norm
            or norm.startswith("/")
            or norm.startswith("~")
            or _WINDOWS_DRIVE_RE.match(norm)
        ):
            raise error_cls(
                f"{field_path}[{idx}] must be workspace-relative (no leading '/', '~', or drive): {item!r}"
            )
        if ".." in PurePosixPath(norm).parts:
            raise error_cls(f"{field_path}[{idx}] must not contain '..' segments: {item!r}")
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return tuple(cleaned)


@lru_cache(maxsize=256)
def _compile_glob_pattern(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX path glob (supporting ``*``, ``?``, and ``**``) into an anchored regex."""
    norm = pattern.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    out: list[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
            continue
        if norm.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        ch = norm[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def matches_writable_path(rel_posix_path: str, patterns: Sequence[str]) -> bool:
    """Return True when normalized workspace-relative ``rel_posix_path`` matches any glob in ``patterns``."""
    clean = rel_posix_path.replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    if not clean or clean.startswith("/"):
        return False
    return any(_compile_glob_pattern(pat).match(clean) is not None for pat in patterns)


def filter_tools(
    tools: Sequence[ToolDef],
    scope: ToolScope,
    *,
    preserve_names: Collection[str] = (),
) -> list[ToolDef]:
    """Filter ``tools`` according to ``scope``, preserving input order.

    ``preserve_names`` keeps explicit tools during ``read_only`` mode (e.g. ``task``
    delegation to read-only subagents). When ``writable_paths`` is non-empty on a
    ``read_only`` scope, ``write_file`` and ``replace_in_file`` are also kept so
    ``WritablePathsInspector`` can permit scoped writes while ``run_command`` and
    ``apply_patch`` remain excluded.
    """
    if scope.mode == "all":
        return list(tools)
    if scope.mode == "read_only":
        preserved = frozenset(preserve_names)
        if scope.writable_paths:
            preserved = preserved | WRITABLE_CARVE_OUT_TOOLS
        return [tool for tool in tools if tool.read_only or tool.name in preserved]
    return [
        tool
        for tool in tools
        if any(fnmatchcase(tool.name, pattern) for pattern in scope.allowlist)
    ]


def is_scope_read_only(scope: ToolScope, tools: Sequence[ToolDef] | None = None) -> bool:
    """Return True when ``scope`` guarantees only read-only tools are exposed."""
    if scope.writable_paths:
        return False
    if scope.mode == "read_only":
        return True
    if scope.mode == "allowlist" and tools is not None:
        matched = filter_tools(tools, scope)
        return bool(matched) and all(tool.read_only for tool in matched)
    return False
