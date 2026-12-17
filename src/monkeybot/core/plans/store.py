"""Durable markdown checklist plan parser and workspace store."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from monkeybot.core.path_safety import path_contained_under

_CHECKBOX_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class PlanItem:
    """Single checkbox task parsed from a markdown plan file."""

    index: int
    checked: bool
    text: str
    line_no: int


@dataclass(frozen=True)
class PlanSummary:
    """Summary of one workspace markdown plan file."""

    path: str
    title: str
    total: int
    done: int
    next_item: PlanItem | None
    updated_at_ms: int
    items: tuple[PlanItem, ...] = ()


def parse_plan_markdown(text: str) -> list[PlanItem]:
    """Parse GFM task list items (`- [ ]` / `- [x]`), ignoring fenced code blocks."""
    items: list[PlanItem] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line_no, line in enumerate(text.splitlines(), start=1):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            token = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = token[0]
                fence_len = len(token)
            elif token[0] == fence_char and len(token) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        if in_fence:
            continue
        match = _CHECKBOX_RE.match(line)
        if match:
            items.append(
                PlanItem(
                    index=len(items) + 1,
                    checked=match.group(1).lower() == "x",
                    text=match.group(2).strip(),
                    line_no=line_no,
                )
            )
    return items


def _extract_title(text: str, fallback: str) -> str:
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING_RE.match(line)
        if m:
            return m.group(1).strip()
    return fallback


def _normalize_relative(raw: str) -> str | None:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if (
        not norm
        or norm.startswith("/")
        or norm.startswith("~")
        or _WINDOWS_DRIVE_RE.match(norm)
        or Path(raw).is_absolute()
        or ".." in PurePosixPath(norm).parts
    ):
        return None
    return norm


class PlanStore:
    """Reads durable markdown plans under ``workspace_root/<plans_dir>``."""

    def __init__(self, workspace_root: Path, plans_dir: str = ".monkeybot/plans") -> None:
        self._ws_root = workspace_root.resolve()
        norm_dir = _normalize_relative(plans_dir)
        if norm_dir is None:
            raise ValueError(f"plans directory must be workspace-relative: {plans_dir!r}")
        candidate = self._ws_root / norm_dir
        if path_contained_under(self._ws_root, candidate) is None:
            raise ValueError(f"plans directory escapes workspace_root: {plans_dir!r}")
        self._plans_dir_rel = norm_dir
        self._plans_root = candidate

    @property
    def plans_root(self) -> Path:
        return self._plans_root

    @property
    def directory(self) -> str:
        return self._plans_dir_rel

    def _summarize_file(self, file_path: Path) -> PlanSummary | None:
        resolved_root = self._plans_root.resolve()
        if path_contained_under(resolved_root, file_path) is None:
            return None
        resolved = file_path.resolve()
        if not resolved.is_file():
            return None
        try:
            text = resolved.read_text(encoding="utf-8")
            stat = resolved.stat()
        except OSError:
            return None
        items = tuple(parse_plan_markdown(text))
        done = sum(1 for item in items if item.checked)
        next_item = next((item for item in items if not item.checked), None)
        rel_path = resolved.relative_to(self._ws_root).as_posix()
        title = _extract_title(text, resolved.stem)
        updated_at_ms = int(stat.st_mtime_ns // 1_000_000)
        return PlanSummary(
            path=rel_path,
            title=title,
            total=len(items),
            done=done,
            next_item=next_item,
            updated_at_ms=updated_at_ms,
            items=items,
        )

    def list_plans(self) -> list[PlanSummary]:
        """Return all valid markdown plans under ``plans_root``, newest first."""
        if not self._plans_root.is_dir():
            return []
        summaries: list[PlanSummary] = []
        for path in self._plans_root.rglob("*.md"):
            summary = self._summarize_file(path)
            if summary is not None:
                summaries.append(summary)
        summaries.sort(key=lambda s: (-s.updated_at_ms, s.path))
        return summaries

    def get_plan(self, rel_path: str) -> PlanSummary | None:
        """Resolve one plan file safely under ``plans_root`` and return its summary."""
        norm = _normalize_relative(rel_path)
        if norm is None:
            return None
        candidate = self._ws_root / norm
        if not candidate.is_file() and not norm.startswith(f"{self._plans_dir_rel}/"):
            alt = self._plans_root / norm
            if alt.is_file():
                candidate = alt
        return self._summarize_file(candidate)

    def get_active_plan(self, explicit_path: str | None = None) -> PlanSummary | None:
        """Return explicitly selected plan, else most recently modified plan with unchecked items."""
        if explicit_path:
            return self.get_plan(explicit_path)
        for plan in self.list_plans():
            if plan.next_item is not None:
                return plan
        return None

    @staticmethod
    def format_prompt_summary(plan: PlanSummary, *, max_chars: int = 600) -> str:
        """Format a bounded single-note summary for the volatile prompt tail."""
        header = f"Active plan: `{plan.path}` ({plan.done}/{plan.total} done)."
        if plan.next_item is not None:
            body = (
                f"{header} Next unchecked (#{plan.next_item.index}, L{plan.next_item.line_no}): "
                f"{plan.next_item.text}"
            )
        elif plan.total > 0:
            body = f"{header} All tasks checked off."
        else:
            body = f"Active plan: `{plan.path}` (no checklist items yet)."
        if len(body) <= max_chars:
            return body
        if max_chars <= 1:
            return body[:max_chars]
        return body[: max_chars - 1].rstrip() + "…"
