"""Live loader for project/personal linked folders & files (`links.json`).

Electron writes ``links.json`` next to a workspace (e.g.
``workspaces/<id>/links.json`` or ``personal/links.json``) and passes its path
via ``MONKEYBOT_LINKS_FILE``. Each entry is also symlinked directly into
``workspace/<displayName>`` so the Files tab, Terminal, and Agent all share the
exact same root view.

This store caches the parsed links by ``(mtime_ns, size)`` so adding or
removing a linked folder in the UI takes effect on the very next tool call
without restarting the gateway.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

_RESERVED_NAMES = frozenset({".", "..", ".monkeybot", "skills", "artifacts"})


@dataclass(frozen=True)
class MountedLink:
    display_name: str
    root_path: Path
    kind: Literal["folder", "file"]
    excludes: tuple[str, ...] = ()


def default_links_file() -> Path | None:
    """Return the configured ``MONKEYBOT_LINKS_FILE`` path, or ``None``."""
    raw = os.environ.get("MONKEYBOT_LINKS_FILE", "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        logger.warning("Ignoring relative MONKEYBOT_LINKS_FILE=%r (must be absolute)", raw)
        return None
    return p


def _safe_display_name(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if not name or name in _RESERVED_NAMES:
        return None
    if "\x00" in name or "/" in name or "\\" in name:
        return None
    return name


def _normalize_excludes(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        parts = [part for part in item.replace("\\", "/").split("/") if part and part != "."]
        if not parts or ".." in parts:
            continue
        joined = "/".join(parts)
        if joined not in out:
            out.append(joined)
    return tuple(out)


def is_excluded(link: MountedLink, rel_posix: str) -> bool:
    """True when ``rel_posix`` matches an exclude entry of ``link`` or sits under one."""
    if not rel_posix:
        return False
    return any(rel_posix == exc or rel_posix.startswith(f"{exc}/") for exc in link.excludes)


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _parse_links_file(path: Path) -> tuple[MountedLink, ...]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return ()
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        logger.warning("links file %s is unreadable JSON; ignoring", path)
        return ()
    if not isinstance(parsed, list):
        return ()

    from monkeybot.computer.safety import is_credential_path

    out: list[MountedLink] = []
    seen_names: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = _safe_display_name(item.get("displayName"))
        if name is None or name in seen_names:
            continue
        raw_root = item.get("rootPath")
        if not isinstance(raw_root, str) or not raw_root.strip():
            continue
        candidate = Path(raw_root).expanduser()
        if not candidate.is_absolute():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.parent == resolved:
            continue
        if is_credential_path(resolved):
            logger.warning("Ignoring linked root inside protected path: %s", resolved)
            continue
        kind: Literal["folder", "file"] = "file" if item.get("kind") == "file" else "folder"
        seen_names.add(name)
        out.append(
            MountedLink(
                display_name=name,
                root_path=resolved,
                kind=kind,
                excludes=_normalize_excludes(item.get("excludes")),
            )
        )
    return tuple(out)


class LinkedRootsStore:
    """mtime/size-cached view of ``links.json`` for one workspace."""

    def __init__(self, path: Path | None) -> None:
        self._path: Path | None = path
        self._stamp: tuple[int, int] | None = None
        self._links: tuple[MountedLink, ...] = ()

    @property
    def path(self) -> Path | None:
        return self._path

    def links(self) -> tuple[MountedLink, ...]:
        if self._path is None:
            return ()
        try:
            st = self._path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._stamp = None
            self._links = ()
            return ()
        if stamp != self._stamp:
            self._links = _parse_links_file(self._path)
            self._stamp = stamp
        return self._links

    def by_name(self) -> dict[str, MountedLink]:
        return {link.display_name: link for link in self.links()}

    def folder_roots(self) -> list[Path]:
        return [link.root_path for link in self.links() if link.kind == "folder"]

    def all_roots(self) -> list[Path]:
        return [link.root_path for link in self.links()]

    def match_absolute(self, resolved: Path) -> tuple[MountedLink, str] | None:
        """Return ``(link, rel_posix)`` if ``resolved`` lies in an active linked root."""
        for link in self.links():
            if link.kind == "file":
                if resolved == link.root_path:
                    return (link, "")
            elif resolved == link.root_path or _is_under(resolved, link.root_path):
                rel = resolved.relative_to(link.root_path).as_posix()
                rel_posix = "" if rel == "." else rel
                if rel_posix and is_excluded(link, rel_posix):
                    continue
                return (link, rel_posix)
        return None

    def resolve_rel(self, segments: tuple[str, ...]) -> tuple[MountedLink, Path] | None:
        """Return ``(link, candidate)`` if ``segments`` starts with a linked display name."""
        if not segments:
            return None
        link = self.by_name().get(segments[0])
        if link is None:
            return None
        if link.kind == "file":
            if len(segments) > 1:
                return (link, link.root_path.joinpath(*segments[1:]))
            return (link, link.root_path)
        candidate = link.root_path.joinpath(*segments[1:]) if len(segments) > 1 else link.root_path
        return (link, candidate)

    def as_rel(self, resolved: Path) -> str | None:
        """Map an absolute resolved path to ``<displayName>`` or ``<displayName>/<rel>``."""
        hit = self.match_absolute(resolved)
        if hit is None:
            return None
        link, rel_posix = hit
        return link.display_name if not rel_posix else f"{link.display_name}/{rel_posix}"

    def contains_path(self, resolved: Path) -> bool:
        """True when ``resolved`` lies under any registered non-excluded linked root."""
        return self.match_absolute(resolved) is not None
