from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from monkeybot.computer.safety import PathPolicySnapshot

from monkeybot.core.logging_utils import kv
from monkeybot.core.tools.fs_worker import FsCancelledError, current_cancel
from monkeybot.core.tools.gitignore import GitignoreRules
from monkeybot.core.tools.linked_roots import (
    LinkedRootsStore,
    MountedLink,
    default_links_file,
    is_excluded,
)
from monkeybot.core.tools.text_normalize import normalize_unicode_punctuation

logger = logging.getLogger(__name__)

_GREP_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        ".next",
        ".monkeybot",
        ".terraform",
        "target",
        "vendor",
    }
)

_GLOB_MAGIC_RE = re.compile(r"[*?\[]")


class _GlobTimeout(Exception): ...


_GREP_MAX_CONTEXT = 3
_GREP_SKIPPED_PATHS_CAP = 20

_RG_TIMEOUT_SEC = 120


def _raise_if_cancelled() -> None:
    cancel = current_cancel()
    if cancel is not None and cancel.cancelled():
        raise FsCancelledError()


def _spawn_rg(
    cmd: list[str],
    *,
    cwd: str,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
    )
    cancel = current_cancel()
    try:
        if cancel is not None:
            cancel.attach(proc)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            if cancel is not None and cancel.cancelled():
                raise FsCancelledError() from None
            raise
        if cancel is not None and cancel.cancelled():
            raise FsCancelledError()
    finally:
        if cancel is not None:
            cancel.detach(proc)
    return subprocess.CompletedProcess(
        cmd,
        proc.returncode if proc.returncode is not None else 1,
        stdout,
        stderr,
    )


_BRACE_GLOB_RE = re.compile(r"\{([^{}]+)\}")
_RG_UNSUPPORTED_RE = re.compile(r"\(\?[=!<]|\\[1-9]|\(\?P=|\\g<")


_LINE_SLICED_MARKER = " …[line cut at char budget]"


class ReadFileResult(TypedDict):
    ok: bool
    path: str
    content: str
    start_line: int
    end_line: int
    total_lines: int
    truncated: bool
    next_offset: NotRequired[int]
    char_offset: NotRequired[int]
    next_char_offset: NotRequired[int]


class WriteFileResult(TypedDict):
    ok: bool
    path: str
    bytes: int
    created: bool


class ReplaceResult(TypedDict):
    ok: bool
    path: str
    replacements: int
    bytes: int
    match_mode: str
    line: NotRequired[int]
    snippet: NotRequired[str]
    snippet_note: NotRequired[str]


class DeleteResult(TypedDict):
    ok: bool
    path: str


class GrepMatch(TypedDict):
    path: str
    line: int
    text: str
    before: NotRequired[list[str]]
    after: NotRequired[list[str]]


class GlobResult(TypedDict):
    ok: bool
    root: str
    pattern: str
    paths: list[str]
    count: int
    duration_ms: int
    skipped_dirs: NotRequired[list[str]]


class GrepIncomplete(TypedDict):
    stop_reason: str
    files_skipped_oversized: int
    files_skipped_unreadable: int
    skipped_paths: list[str]
    skipped_paths_omitted: int
    hint: str


class GrepResult(TypedDict):
    ok: bool
    root: str
    pattern: str
    matches: list[GrepMatch]
    match_count: int
    total_match_count: int
    files_scanned: int
    scan_complete: bool
    duration_ms: int
    next_offset: NotRequired[int]
    files: NotRequired[list[str]]
    incomplete: NotRequired[GrepIncomplete]


@dataclass
class WorkspaceSettings:
    WORKSPACE_READ_MAX_LINES: int = 50_000
    WORKSPACE_READ_DEFAULT_LINES: int = 20_000
    WORKSPACE_WRITE_MAX_BYTES: int = 8_000_000
    WORKSPACE_GLOB_MAX_PATHS: int = 2000
    WORKSPACE_GLOB_TIMEOUT_SEC: float = 20.0
    WORKSPACE_GREP_MAX_MATCHES: int = 500
    WORKSPACE_GREP_MAX_FILES: int = 5000
    WORKSPACE_GREP_MAX_FILE_BYTES: int = 512_000
    WORKSPACE_WRITE_SCOPE_REL: str | None = None


AGENT_READ_DEFAULT_LINES = 2000


def expand_user_path(raw: str) -> Path:
    from monkeybot.computer.safety import expand_user_tilde

    try:
        return expand_user_tilde(raw).resolve()
    except (ValueError, RuntimeError) as exc:
        raise WorkspaceError(
            "Invalid path: unsupported home-directory form", code="invalid_path"
        ) from exc


def _grant_roots(roots: Iterable[Path | str]) -> tuple[Path, ...]:
    out: list[Path] = []
    for raw in roots:
        try:
            out.append(expand_user_path(str(raw)))
        except (WorkspaceError, OSError):
            continue
    return tuple(dict.fromkeys(out))


class WorkspaceError(Exception):
    def __init__(
        self,
        message: str,
        code: str = "workspace_error",
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


def _coerce_workspace_settings(settings: object | None) -> WorkspaceSettings:
    if settings is None:
        return WorkspaceSettings()
    if isinstance(settings, WorkspaceSettings):
        return settings
    out = WorkspaceSettings()
    for field in (
        "WORKSPACE_READ_MAX_LINES",
        "WORKSPACE_READ_DEFAULT_LINES",
        "WORKSPACE_WRITE_MAX_BYTES",
        "WORKSPACE_GLOB_MAX_PATHS",
        "WORKSPACE_GLOB_TIMEOUT_SEC",
        "WORKSPACE_GREP_MAX_MATCHES",
        "WORKSPACE_GREP_MAX_FILES",
        "WORKSPACE_GREP_MAX_FILE_BYTES",
        "WORKSPACE_WRITE_SCOPE_REL",
    ):
        val = getattr(settings, field, None)
        if val is not None:
            setattr(out, field, val)
    return out


def _expand_file_glob(pattern: str) -> list[str]:
    if pattern.count("{") != pattern.count("}"):
        raise WorkspaceError(
            f"Unbalanced braces in file_glob: {pattern!r}",
            code="invalid_file_glob",
        )
    if "{" not in pattern:
        if "}" in pattern:
            raise WorkspaceError(
                f"Unbalanced braces in file_glob: {pattern!r}",
                code="invalid_file_glob",
            )
        return [pattern]
    m = _BRACE_GLOB_RE.search(pattern)
    if m is None:
        raise WorkspaceError(
            f"Unparseable file_glob: {pattern!r}",
            code="invalid_file_glob",
        )
    inner = m.group(1)
    alternatives = inner.split(",")
    if not alternatives or any(not alt.strip() for alt in alternatives):
        raise WorkspaceError(
            f"Empty alternative in file_glob braces: {pattern!r}",
            code="invalid_file_glob",
        )
    prefix = pattern[: m.start()]
    suffix = pattern[m.end() :]
    expanded: list[str] = []
    for alt in alternatives:
        expanded.extend(_expand_file_glob(f"{prefix}{alt}{suffix}"))
    return expanded


def _normalize_file_globs(file_glob: str | list[str] | None) -> list[str] | None:
    if file_glob is None:
        return None
    if isinstance(file_glob, str):
        raw_items: list[str] = [file_glob]
    elif isinstance(file_glob, list):
        raw_items = [str(x) for x in file_glob]
    else:
        raise WorkspaceError(
            "file_glob must be a string or list of strings",
            code="invalid_file_glob",
        )
    if not raw_items:
        raise WorkspaceError("file_glob must not be empty", code="invalid_file_glob")
    out: list[str] = []
    for item in raw_items:
        s = item.strip()
        if not s:
            raise WorkspaceError(
                "file_glob entries must be non-empty strings",
                code="invalid_file_glob",
            )
        out.extend(_expand_file_glob(s))
    if not out:
        raise WorkspaceError(
            f"file_glob matched no patterns: {file_glob!r}",
            code="invalid_file_glob",
        )
    return out


def _compile_path_glob(pattern: str) -> re.Pattern[str]:
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile(f"^{''.join(parts)}$")


def _path_matches_globs(rel_path: str, globs: list[str] | None) -> bool:
    if globs is None:
        return True
    path = rel_path.replace("\\", "/").removeprefix("./")
    name = path.rsplit("/", 1)[-1]
    for raw in globs:
        g = raw.replace("\\", "/").removeprefix("./")
        if "/" not in g.rstrip("/"):
            if fnmatch.fnmatch(name, g):
                return True
        elif _compile_path_glob(g).fullmatch(path) is not None:
            return True
    return False


def _grep_incomplete(
    *,
    hit_max_files: bool,
    max_files: int,
    oversized: list[str],
    unreadable: list[str],
    max_file_bytes: int,
) -> GrepIncomplete | None:
    if not hit_max_files and not oversized and not unreadable:
        return None
    skipped = sorted([*oversized, *unreadable])
    shown = skipped[:_GREP_SKIPPED_PATHS_CAP]
    if hit_max_files:
        stop_reason = "max_files"
        hint = (
            f"Stopped after {max_files} files. Matches above are real, but an empty "
            "or short list does not prove absence. Narrow `root` or pass `file_glob` "
            "to search the rest."
        )
    else:
        stop_reason = "skipped_files"
        hint = (
            "Files in skipped_paths were not searched "
            f"(over {max_file_bytes} bytes or unreadable). Everything else was. "
            "read_file a skipped path if it could hold the match."
        )
    return {
        "stop_reason": stop_reason,
        "files_skipped_oversized": len(oversized),
        "files_skipped_unreadable": len(unreadable),
        "skipped_paths": shown,
        "skipped_paths_omitted": len(skipped) - len(shown),
        "hint": hint,
    }


def _grep_classify(fp: Path, max_file_bytes: int) -> tuple[str, bytes | None]:
    try:
        st = fp.stat()
    except OSError:
        return "unreadable", None
    if st.st_size > max_file_bytes:
        return "oversized", None
    try:
        data = fp.read_bytes()
    except OSError:
        return "unreadable", None
    if b"\x00" in data[:8192]:
        return "binary", None
    return "ok", data


def _utf8_byte_offsets_to_char_offsets(
    text: str,
    byte_start: int,
    byte_end: int | None = None,
) -> tuple[int, int | None]:
    encoded = text.encode("utf-8")

    def _clamp_boundary(pos: int) -> int:
        pos = max(0, min(pos, len(encoded)))
        if pos >= len(encoded):
            return len(encoded)
        while pos > 0 and (encoded[pos] & 0xC0) == 0x80:
            pos -= 1
        return pos

    start = _clamp_boundary(byte_start)
    char_start = len(encoded[:start].decode("utf-8"))
    if byte_end is None:
        return char_start, None
    end = _clamp_boundary(max(byte_start, byte_end))
    if end < start:
        end = start
    char_end = len(encoded[:end].decode("utf-8"))
    return char_start, char_end


_SNIPPET_CONTEXT_LINES = 3
_SNIPPET_MAX_LINES = 40


def snippet_around(
    text: str,
    first_line: int,
    last_line: int,
    *,
    context: int = _SNIPPET_CONTEXT_LINES,
    max_lines: int = _SNIPPET_MAX_LINES,
) -> str:
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return ""
    start = max(1, first_line - context)
    end = min(total, max(last_line, first_line) + context)
    clipped = end - start + 1 > max_lines
    if clipped:
        end = start + max_lines - 1
    width = max(6, len(str(total)))
    out = [f"{n:{width}d}|{lines[n - 1]}" for n in range(start, end + 1)]
    if clipped:
        out.append(f"{'…':>{width}}|(+{min(total, last_line + context) - end} more lines)")
    return "\n".join(out)


def changed_line_range(old: str, new: str) -> tuple[int, int]:
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    if old_lines == new_lines:
        last_line = max(1, len(new_lines))
        return last_line, last_line
    prefix = 0
    limit = min(len(old_lines), len(new_lines))
    while prefix < limit and old_lines[prefix] == new_lines[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < limit - prefix
        and old_lines[len(old_lines) - 1 - suffix] == new_lines[len(new_lines) - 1 - suffix]
    ):
        suffix += 1
    first = min(prefix + 1, max(1, len(new_lines)))
    last = max(first, len(new_lines) - suffix)
    return first, last


def _attach_grep_context(
    match: GrepMatch,
    line_at: Callable[[int], str | None],
    context: int,
) -> None:
    line_no = match["line"]
    before = [line_at(n) for n in range(max(1, line_no - context), line_no)]
    after = [line_at(n) for n in range(line_no + 1, line_no + context + 1)]
    kept_before = [_clip_grep_match_line(t, None) for t in before if t is not None]
    kept_after = [_clip_grep_match_line(t, None) for t in after if t is not None]
    if kept_before:
        match["before"] = kept_before
    if kept_after:
        match["after"] = kept_after


def _clip_grep_match_line(
    line: str,
    match_start: int | None,
    match_end: int | None = None,
    *,
    max_chars: int = 2000,
) -> str:
    if max_chars <= 0:
        return ""
    if len(line) <= max_chars:
        return line
    if match_start is None:
        return line[:max_chars]

    start = max(0, min(match_start, len(line)))
    end = start if match_end is None else max(start, min(match_end, len(line)))
    ellipsis = "…"
    match_len = end - start

    def _assemble(win_start: int, win_end: int) -> str:
        parts: list[str] = []
        if win_start > 0:
            parts.append(ellipsis)
        parts.append(line[win_start:win_end])
        if win_end < len(line):
            parts.append(ellipsis)
        return "".join(parts)

    if match_len >= max_chars:
        need_lead = start > 0
        budget = max_chars - (1 if need_lead else 0)
        chunk_end = start + budget
        need_trail = chunk_end < len(line)
        if need_trail:
            budget = max_chars - (1 if need_lead else 0) - 1
            chunk_end = start + max(0, budget)
        return _assemble(start, chunk_end)

    need_lead = start > 0
    need_trail = end < len(line)
    win_start = start
    win_end = end
    for _ in range(3):
        content_budget = max_chars - (1 if need_lead else 0) - (1 if need_trail else 0)
        if content_budget < match_len:
            content_budget = match_len
        extra = content_budget - match_len
        before = extra // 2
        after = extra - before
        win_start = start - before
        win_end = end + after
        if win_start < 0:
            win_end = min(len(line), win_end - win_start)
            win_start = 0
        if win_end > len(line):
            win_start = max(0, win_start - (win_end - len(line)))
            win_end = len(line)
        if win_start > start:
            win_start = start
        if win_end < end:
            win_end = min(len(line), end)
            if win_end - win_start > content_budget:
                win_end = win_start + content_budget
        new_need_lead = win_start > 0
        new_need_trail = win_end < len(line)
        if new_need_lead == need_lead and new_need_trail == need_trail:
            break
        need_lead, need_trail = new_need_lead, new_need_trail

    result = _assemble(win_start, win_end)
    if len(result) > max_chars:
        return result[:max_chars]
    return result


def _regex_needs_python_engine(pattern: str) -> bool:
    return _RG_UNSUPPORTED_RE.search(pattern) is not None


def _is_disproportionate_match(search: str, old_string: str) -> bool:
    old_lines = old_string.split("\n")
    search_lines = search.split("\n")
    old_n = len(old_lines)
    search_n = len(search_lines)
    if search_n >= max(old_n + 3, old_n * 2):
        return True
    if old_n == 1:
        return False
    return len(search.strip()) > max(len(old_string.strip()) + 500, len(old_string.strip()) * 4)


def _collect_exact_spans(text: str, needle: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx == -1:
            break
        spans.append((idx, idx + len(needle)))
        start = idx + max(len(needle), 1)
    return spans


def _line_trimmed_spans(content: str, find: str) -> list[tuple[int, int]]:
    original_lines = content.split("\n")
    search_lines = find.split("\n")
    if search_lines and search_lines[-1] == "":
        search_lines = search_lines[:-1]
    if not search_lines:
        return []
    spans: list[tuple[int, int]] = []
    for i in range(0, len(original_lines) - len(search_lines) + 1):
        if all(
            original_lines[i + j].strip() == search_lines[j].strip()
            for j in range(len(search_lines))
        ):
            start = sum(len(original_lines[k]) + 1 for k in range(i))
            end = start + sum(len(original_lines[i + j]) for j in range(len(search_lines)))
            if len(search_lines) > 1:
                end += len(search_lines) - 1
            spans.append((start, end))
    return spans


def _whitespace_normalized_spans(content: str, find: str) -> list[tuple[int, int]]:
    def norm(s: str) -> str:
        return re.sub(r"\s+", " ", s).strip()

    normalized_find = norm(find)
    spans: list[tuple[int, int]] = []
    lines = content.split("\n")
    for i, line in enumerate(lines):
        if norm(line) == normalized_find:
            start = sum(len(lines[k]) + 1 for k in range(i))
            spans.append((start, start + len(line)))
    find_lines = find.split("\n")
    if len(find_lines) > 1:
        for i in range(0, len(lines) - len(find_lines) + 1):
            block = "\n".join(lines[i : i + len(find_lines)])
            if norm(block) == normalized_find:
                start = sum(len(lines[k]) + 1 for k in range(i))
                spans.append((start, start + len(block)))
    return spans


def _indentation_flexible_spans(content: str, find: str) -> list[tuple[int, int]]:
    def deindent(text: str) -> str:
        lines = text.split("\n")
        nonempty = [ln for ln in lines if ln.strip()]
        if not nonempty:
            return text
        min_indent = min(len(ln) - len(ln.lstrip()) for ln in nonempty)
        return "\n".join(ln if not ln.strip() else ln[min_indent:] for ln in lines)

    normalized_find = deindent(find)
    content_lines = content.split("\n")
    find_lines = find.split("\n")
    spans: list[tuple[int, int]] = []
    for i in range(0, len(content_lines) - len(find_lines) + 1):
        block = "\n".join(content_lines[i : i + len(find_lines)])
        if deindent(block) == normalized_find:
            start = sum(len(content_lines[k]) + 1 for k in range(i))
            spans.append((start, start + len(block)))
    return spans


def _unicode_normalized_spans(content: str, find: str) -> list[tuple[int, int]]:
    original_lines = content.split("\n")
    search_lines = find.split("\n")
    if search_lines and search_lines[-1] == "":
        search_lines = search_lines[:-1]
    if not search_lines:
        return []
    spans: list[tuple[int, int]] = []
    for i in range(0, len(original_lines) - len(search_lines) + 1):
        if all(
            normalize_unicode_punctuation(original_lines[i + j].strip())
            == normalize_unicode_punctuation(search_lines[j].strip())
            for j in range(len(search_lines))
        ):
            start = sum(len(original_lines[k]) + 1 for k in range(i))
            end = start + sum(len(original_lines[i + j]) for j in range(len(search_lines)))
            if len(search_lines) > 1:
                end += len(search_lines) - 1
            spans.append((start, end))
    return spans


def _find_replace_span(
    text: str,
    old_string: str,
    *,
    replace_all: bool,
) -> tuple[list[tuple[int, int]], str]:
    exact = _collect_exact_spans(text, old_string)
    if exact:
        if len(exact) > 1 and not replace_all:
            raise WorkspaceError(
                "old_string is not unique; widen the snippet or set replace_all=true",
                code="ambiguous_replace",
            )
        return (exact if replace_all else exact[:1]), "exact"

    for mode, finder in (
        ("line_trimmed", _line_trimmed_spans),
        ("whitespace_normalized", _whitespace_normalized_spans),
        ("indentation_flexible", _indentation_flexible_spans),
        ("unicode_normalized", _unicode_normalized_spans),
    ):
        spans = finder(text, old_string)
        if not spans:
            continue
        kept: list[tuple[int, int]] = []
        for start, end in spans:
            matched = text[start:end]
            if _is_disproportionate_match(matched, old_string):
                continue
            kept.append((start, end))
        if not kept:
            continue
        if len(kept) > 1 and not replace_all:
            raise WorkspaceError(
                "old_string is not unique; widen the snippet or set replace_all=true",
                code="ambiguous_replace",
            )
        return (kept if replace_all else kept[:1]), mode

    raise WorkspaceError("old_string not found in file", code="not_found_replace")


def _apply_replace_spans(
    text: str,
    spans: list[tuple[int, int]],
    new_string: str,
) -> str:
    out = text
    for start, end in sorted(spans, key=lambda s: s[0], reverse=True):
        out = out[:start] + new_string + out[end:]
    return out


class WorkspaceFileService:
    def __init__(
        self,
        repo_root: Path,
        settings: object | None = None,
        *,
        skills_root: Path | None = None,
        artifacts_root: Path | None = None,
        extra_read_roots: Sequence[Path] | None = None,
        extra_write_roots: Sequence[Path] | None = None,
        allow_home_reads: bool = False,
        links_file: Path | None = None,
        links_store: LinkedRootsStore | None = None,
        use_env_links: bool = True,
    ) -> None:
        self._root = Path(repo_root).resolve()
        self._skills_root = Path(skills_root).resolve() if skills_root is not None else None
        self._artifacts_root = (
            Path(artifacts_root).resolve() if artifacts_root is not None else None
        )
        self._allow_home_reads = allow_home_reads
        if links_store is not None:
            self._links_store = links_store
        elif links_file is not None:
            self._links_store = LinkedRootsStore(links_file)
        elif use_env_links:
            self._links_store = LinkedRootsStore(default_links_file())
        else:
            self._links_store = LinkedRootsStore(None)
        self._extra_read_roots: tuple[Path, ...] = _grant_roots(extra_read_roots or ())
        self._extra_write_roots: tuple[Path, ...] = _grant_roots(extra_write_roots or ())
        self._settings = _coerce_workspace_settings(settings)

    def sync_extra_read_roots(self, roots: Iterable[Path | str]) -> None:
        self._extra_read_roots = _grant_roots(roots)

    def sync_extra_write_roots(self, roots: Iterable[Path | str]) -> None:
        self._extra_write_roots = _grant_roots(roots)

    def with_read_roots(
        self,
        roots: Iterable[Path | str],
        *,
        write_roots: Iterable[Path | str] | None = None,
    ) -> WorkspaceFileService:
        clone = copy(self)
        clone.sync_extra_read_roots(roots)
        clone.sync_extra_write_roots(write_roots or ())
        return clone

    @property
    def repo_root(self) -> Path:
        return self._root

    @property
    def skills_root(self) -> Path | None:
        return self._skills_root

    @property
    def artifacts_root(self) -> Path | None:
        return self._artifacts_root

    @property
    def links_store(self) -> LinkedRootsStore:
        return self._links_store

    def linked_folder_roots(self) -> list[Path]:
        return self._links_store.folder_roots()

    def linked_all_roots(self) -> list[Path]:
        return self._links_store.all_roots()

    @staticmethod
    def _normalize_rel_segments(rel: str, *, label: str) -> tuple[str, ...]:
        stack: list[str] = []
        for part in rel.replace("\\", "/").split("/"):
            if not part or part == ".":
                continue
            if part == "..":
                if not stack:
                    raise WorkspaceError(
                        f"Invalid {label}: path escapes workspace root",
                        code="invalid_path",
                    )
                stack.pop()
            else:
                stack.append(part)
        return tuple(stack)

    def _path_root_and_segments(self, segments: tuple[str, ...]) -> tuple[Path, tuple[str, ...]]:
        if segments[:1] == ("skills",) and self._skills_root is not None:
            return self._skills_root, segments[1:]
        if segments[:1] == ("artifacts",) and self._artifacts_root is not None:
            return self._artifacts_root, segments[1:]
        if segments:
            link = self._links_store.by_name().get(segments[0])
            if link is not None:
                if link.kind == "file":
                    if len(segments) > 1:
                        raise WorkspaceError(
                            f"Not a directory (path is a file): {'/'.join(segments)}",
                            code="not_a_directory",
                        )
                    return link.root_path, ()
                child_segs = segments[1:]
                if child_segs and is_excluded(link, "/".join(child_segs)):
                    raise WorkspaceError(
                        f"Path is excluded from this project: {'/'.join(segments)}",
                        code="not_found",
                    )
                return link.root_path, child_segs
        return self._root, segments

    def _linked_match_for_segments(self, segments: tuple[str, ...]) -> MountedLink | None:
        if not segments:
            return None
        return self._links_store.by_name().get(segments[0])

    @staticmethod
    def _assert_realpath_under(path: Path, root: Path, *, label: str) -> Path:
        resolved = path.resolve()
        try:
            resolved.relative_to(root.resolve())
        except ValueError as exc:
            raise WorkspaceError(
                f"Invalid {label}: path escapes its root", code="path_escape"
            ) from exc
        return path

    def _join_under_root(self, segments: tuple[str, ...], *, label: str) -> Path:
        link = self._linked_match_for_segments(segments)
        root, child_segments = self._path_root_and_segments(segments)
        candidate = root.joinpath(*child_segments) if child_segments else root
        checked = self._assert_realpath_under(candidate, root, label=label)
        if link is not None:
            self._reject_credential(checked.resolve(), label=label)
        return checked

    def _is_skills_path(self, rel: str) -> bool:
        return bool(self._normalize_rel_segments(rel, label="path")[:1] == ("skills",))

    def _require_writable_path(self, rel: str) -> None:
        if self._is_skills_path(rel):
            raise WorkspaceError("skills are read-only", code="skills_read_only")

    def _final_symlink(self, s: str) -> Path | None:
        from monkeybot.computer.safety import expand_user_tilde

        lexical = expand_user_tilde(s)
        if lexical.name in ("", ".", ".."):
            return None
        link = lexical.parent.resolve() / lexical.name
        return link if link.is_symlink() else None

    def _resolve_write_path(
        self, rel: str, *, label: str = "path", keep_final_symlink: bool = False
    ) -> Path:
        if rel is None or not str(rel).strip():
            raise WorkspaceError(f"{label} is required", code="missing_path")
        s = str(rel).strip().replace("\\", "/")
        if s.startswith("~") or s.startswith("/"):
            candidate = expand_user_path(s)
            link = self._final_symlink(s) if keep_final_symlink else None
            if link is not None:
                self._resolve_write_path(str(candidate), label=label)
                parent = link.parent
                if not (
                    parent == self._root
                    or self._is_under(parent, self._root)
                    or self._granted_write_path(parent) is not None
                ):
                    raise WorkspaceError(
                        f"Invalid {label}: outside the workspace and not granted for writing",
                        code="path_needs_grant",
                    )
                if not (parent == self._root or self._is_under(parent, self._root)):
                    self._reject_credential(link, label=label)
                return link
            if self._skills_root is not None and (
                candidate == self._skills_root or self._is_under(candidate, self._skills_root)
            ):
                raise WorkspaceError("skills are read-only", code="skills_read_only")
            if candidate == self._root or self._is_under(candidate, self._root):
                return candidate
            if self._links_store.contains_path(candidate):
                self._reject_credential(candidate, label=label)
                return candidate
            granted = self._granted_write_path(candidate)
            if granted is None:
                raise WorkspaceError(
                    f"Invalid {label}: outside the workspace and not granted for writing",
                    code="path_needs_grant",
                )
            self._reject_credential(granted, label=label)
            return granted
        return self._resolve_under_root(s, label=label)

    def require_writable_path(self, rel: str, *, keep_final_symlink: bool = False) -> Path:
        self._require_writable_path(rel)
        fp = self._resolve_write_path(rel, keep_final_symlink=keep_final_symlink)
        if fp == self._root or self._is_under(fp, self._root):
            self._require_under_write_scope(fp)
        return fp

    def _resolve_under_root(self, rel: str, *, label: str = "path") -> Path:
        if rel is None or not str(rel).strip():
            raise WorkspaceError(f"{label} is required", code="missing_path")
        s = str(rel).strip().replace("\\", "/")
        if s.startswith("~") or s.startswith("/"):
            raise WorkspaceError(
                f"Invalid {label}: absolute or home not allowed", code="invalid_path"
            )
        segs = self._normalize_rel_segments(s.lstrip("/"), label=label)
        return self._join_under_root(segs, label=label)

    def resolve_workspace_path(self, rel: str, *, label: str = "path") -> Path:
        return self._resolve_under_root(rel, label=label)

    @staticmethod
    def _is_under(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
        except ValueError:
            return False
        return True

    def _mounted_read_root(self, path: Path) -> Path | None:
        for root in (self._root, self._skills_root, self._artifacts_root):
            if root is not None and (path == root or self._is_under(path, root)):
                return root
        return None

    def _home(self) -> Path | None:
        try:
            return Path.home().resolve()
        except RuntimeError:
            return None

    def _under_home(self, path: Path) -> bool:
        home = self._home()
        return home is not None and (path == home or self._is_under(path, home))

    def _reject_credential(self, path: Path, *, label: str) -> None:
        from monkeybot.computer.safety import is_credential_path

        if is_credential_path(path):
            raise WorkspaceError(
                f"Invalid {label}: inside a protected directory "
                "(credentials, keychains, browser profiles, or "
                "app-internal state) and always denied",
                code="credential_denied",
            )

    def _granted_write_path(self, candidate: Path) -> Path | None:
        for root in self._extra_write_roots:
            if candidate == root or root in candidate.parents:
                return candidate
        return None

    def _granted_read_path(self, candidate: Path) -> Path | None:
        for root in self._extra_read_roots:
            if candidate == root or root in candidate.parents:
                return candidate
        return None

    def _is_denied_extra_root_result(
        self, fp: Path, *, policy: PathPolicySnapshot | None = None
    ) -> bool:
        has_links = bool(self._links_store.links())
        if not (
            self._allow_home_reads or self._extra_read_roots or self._extra_write_roots or has_links
        ):
            return False
        resolved = fp.resolve()
        if self._mounted_read_root(resolved) is not None:
            return False
        if policy is not None:
            return policy.is_credential_path(resolved)
        from monkeybot.computer.safety import is_credential_path

        return is_credential_path(resolved)

    def _resolve_read_path(self, rel: str, *, label: str = "path") -> Path:
        if rel is None or not str(rel).strip():
            raise WorkspaceError(f"{label} is required", code="missing_path")
        s = str(rel).strip().replace("\\", "/")
        if s.startswith("~") or s.startswith("/"):
            candidate = expand_user_path(s)
            mounted = self._mounted_read_root(candidate)
            if mounted is not None:
                return self._assert_realpath_under(candidate, mounted, label=label)
            if self._links_store.contains_path(candidate):
                self._reject_credential(candidate, label=label)
                return candidate
            if self._allow_home_reads and self._under_home(candidate):
                self._reject_credential(candidate, label=label)
                return candidate
            granted = self._granted_read_path(candidate)
            if granted is not None:
                self._reject_credential(granted, label=label)
                return granted
            raise WorkspaceError(
                f"Invalid {label}: outside the workspace and not granted",
                code="path_needs_grant",
            )
        segs = self._normalize_rel_segments(s.lstrip("/"), label=label)
        return self._join_under_root(segs, label=label)

    def resolve_read_path(self, rel: str, *, label: str = "path") -> Path:
        return self._resolve_read_path(rel, label=label)

    def _resolve_read_root(self, rel: str | None, *, allow_file: bool = False) -> Path:
        if rel is None or not str(rel).strip() or str(rel).strip() in (".", "./"):
            return self._root
        s = str(rel).strip().replace("\\", "/")
        if s.startswith("~") or s.startswith("/"):
            candidate = expand_user_path(s)
            mounted = self._mounted_read_root(candidate)
            if mounted is None:
                allowed = (
                    self._links_store.contains_path(candidate)
                    or (self._allow_home_reads and self._under_home(candidate))
                    or self._granted_read_path(candidate) is not None
                )
                if not allowed:
                    raise WorkspaceError(
                        "Invalid root: outside the workspace and not granted",
                        code="path_needs_grant",
                    )
                self._reject_credential(candidate, label="root")
        else:
            segs = self._normalize_rel_segments(s.lstrip("/"), label="root")
            candidate = self._join_under_root(segs, label="root")

        if allow_file:
            if candidate.is_dir() or candidate.is_file():
                return candidate
            raise WorkspaceError(f"Not found: {rel}", code="not_found")
        if candidate.is_dir():
            return candidate
        if candidate.is_file():
            raise WorkspaceError(f"Not a directory (path is a file): {rel}", code="not_a_directory")
        raise WorkspaceError(f"Not a directory: {rel}", code="not_found")

    def _resolve_read_root_dir(self, rel: str | None) -> Path:
        return self._resolve_read_root(rel, allow_file=False)

    def _resolve_root_dir(self, rel: str | None) -> Path:
        if rel is None or not str(rel).strip() or str(rel).strip() in (".", "./"):
            return self._root
        s = str(rel).strip().replace("\\", "/")
        if s.startswith("~") or s.startswith("/"):
            raise WorkspaceError("Invalid root: absolute or home not allowed", code="invalid_path")
        segs = self._normalize_rel_segments(s.lstrip("/"), label="root")
        return self._join_under_root(segs, label="root")

    def _write_scope_root(self) -> Path | None:
        rel = self._settings.WORKSPACE_WRITE_SCOPE_REL
        if rel is None:
            return None
        raw = str(rel).strip().replace("\\", "/")
        s = raw.lstrip("/")
        if not s or ".." in s or raw.startswith("~") or raw.startswith("/"):
            raise WorkspaceError(
                f"Invalid WORKSPACE_WRITE_SCOPE_REL: {rel!r} "
                "(must be a non-empty repo-relative path without '..')",
                code="invalid_write_scope",
            )
        return (self._root / s).resolve()

    def _require_under_write_scope(self, fp: Path) -> None:
        scope_root = self._write_scope_root()
        if scope_root is None:
            return
        monkeybot_root = (self._root / ".monkeybot").resolve()
        try:
            fp.resolve().relative_to(monkeybot_root)
            return
        except ValueError:
            pass
        try:
            fp.resolve().relative_to(scope_root)
        except ValueError:
            raise WorkspaceError(
                f"Writes are limited to {self._settings.WORKSPACE_WRITE_SCOPE_REL!r} (repo-relative)",
                code="write_outside_scope",
            ) from None

    def list_directory(self, path: str | None) -> list[dict[str, str]]:
        base = self._resolve_read_root_dir(path)
        if not base.is_dir():
            raise WorkspaceError(f"Not a directory: {path or '.'}", code="not_found")
        try:
            children = list(base.iterdir())
        except OSError as e:
            raise WorkspaceError(f"List failed: {e}", code="list_failed") from e

        def sort_key(p: Path) -> tuple[int, str]:
            return (0 if p.is_dir() else 1, p.name.lower())

        out: list[dict[str, str]] = []
        at_root = base.resolve() == self._root.resolve()
        links_by_name = self._links_store.by_name() if at_root else {}
        seen_names: set[str] = set()
        for ch in sorted(children, key=sort_key):
            if ch.name in (".", ".."):
                continue
            if at_root and ch.name == ".monkeybot":
                continue
            full = base / ch.name
            if self._is_denied_extra_root_result(full):
                continue
            if at_root and ch.name in links_by_name:
                link = links_by_name[ch.name]
                if not link.root_path.exists():
                    continue
                kind = "dir" if link.kind == "folder" else "file"
                out.append({"name": ch.name, "path": ch.name, "kind": kind})
                seen_names.add(ch.name)
                continue
            try:
                rel_p = self._as_repo_rel(full)
            except WorkspaceError:
                continue
            try:
                kind = "dir" if full.is_dir() else "file"
            except OSError:
                continue
            out.append({"name": ch.name, "path": rel_p, "kind": kind})
            seen_names.add(ch.name)
        if at_root:
            for name, link in sorted(links_by_name.items()):
                if name in seen_names or not link.root_path.exists():
                    continue
                out.append(
                    {
                        "name": name,
                        "path": name,
                        "kind": "dir" if link.kind == "folder" else "file",
                    }
                )
            out.sort(key=lambda item: (0 if item["kind"] == "dir" else 1, item["name"].lower()))
        return out

    def read_file(
        self,
        path: str,
        *,
        offset: int = 1,
        limit: int | None = None,
        max_chars: int | None = None,
        char_offset: int = 0,
        apply_default_limit: bool = True,
    ) -> ReadFileResult:
        if offset < 1:
            raise WorkspaceError("offset must be >= 1", code="invalid_offset")
        if char_offset < 0:
            raise WorkspaceError("char_offset must be >= 0", code="invalid_char_offset")
        max_lines = self._settings.WORKSPACE_READ_MAX_LINES
        if limit is None:
            if apply_default_limit:
                limit = min(self._settings.WORKSPACE_READ_DEFAULT_LINES, max_lines)
        elif limit < 1:
            raise WorkspaceError(
                f"limit must be between 1 and {max_lines}",
                code="invalid_limit",
            )
        elif limit > max_lines:
            limit = max_lines
        fp = self._resolve_read_path(path)
        if not fp.is_file():
            raise WorkspaceError(f"Not a file: {path}", code="not_found")
        start_idx = offset - 1
        try:
            file_size = fp.stat().st_size
        except OSError:
            file_size = 0
        if file_size > 512 * 1024:
            chunk_size = 256 * 1024
            slice_lines: list[str] = []
            limit_end = None if limit is None else start_idx + limit
            with fp.open("rb") as fh:
                skipped = 0
                last_byte = b""
                hit_eof = False
                if start_idx > 0:
                    while True:
                        chunk_start = fh.tell()
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            hit_eof = True
                            break
                        nl = chunk.count(b"\n")
                        if skipped + nl < start_idx:
                            skipped += nl
                            last_byte = chunk[-1:]
                            continue
                        need = start_idx - skipped
                        pos = -1
                        for _ in range(need):
                            pos = chunk.find(b"\n", pos + 1)
                        fh.seek(chunk_start + pos + 1)
                        break

                if hit_eof:
                    total = skipped + (1 if last_byte and last_byte != b"\n" else 0)
                    return {
                        "ok": True,
                        "path": self._as_repo_rel(fp),
                        "content": "",
                        "start_line": offset,
                        "end_line": offset - 1,
                        "total_lines": total,
                        "truncated": False,
                    }

                idx = start_idx
                while limit_end is None or idx < limit_end:
                    raw = fh.readline()
                    if not raw:
                        hit_eof = True
                        break
                    idx += 1
                    if raw.endswith(b"\n"):
                        raw = raw[:-1]
                        if raw.endswith(b"\r"):
                            raw = raw[:-1]
                    slice_lines.append(raw.decode("utf-8", errors="replace"))

                total = idx
                if not hit_eof:
                    tail_any = False
                    tail_last = b""
                    while True:
                        chunk = fh.read(chunk_size)
                        if not chunk:
                            break
                        tail_any = True
                        total += chunk.count(b"\n")
                        tail_last = chunk[-1:]
                    if tail_any and tail_last != b"\n":
                        total += 1

            if start_idx > total:
                return {
                    "ok": True,
                    "path": self._as_repo_rel(fp),
                    "content": "",
                    "start_line": offset,
                    "end_line": offset - 1,
                    "total_lines": total,
                    "truncated": False,
                }
            end_cap = total if limit is None else min(start_idx + limit, total)
            return self._format_read_slice(
                fp,
                slice_lines,
                start_idx=start_idx,
                end_cap=end_cap,
                total=total,
                max_chars=max_chars,
                char_offset=char_offset,
            )

        text = fp.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        if start_idx > total:
            return {
                "ok": True,
                "path": self._as_repo_rel(fp),
                "content": "",
                "start_line": offset,
                "end_line": offset - 1,
                "total_lines": total,
                "truncated": False,
            }
        end_cap = total if limit is None else min(start_idx + limit, total)
        return self._format_read_slice(
            fp,
            lines[start_idx:end_cap],
            start_idx=start_idx,
            end_cap=end_cap,
            total=total,
            max_chars=max_chars,
            char_offset=char_offset,
        )

    def _format_read_slice(
        self,
        fp: Path,
        chunk: list[str],
        *,
        start_idx: int,
        end_cap: int,
        total: int,
        max_chars: int | None,
        char_offset: int = 0,
    ) -> ReadFileResult:
        width = max(6, len(str(max(total, 1))))
        if max_chars is None:
            end_idx = end_cap
            numbered = "\n".join(
                f"{start_idx + 1 + i:{width}d}|{chunk[i][char_offset:] if i == 0 else chunk[i]}"
                for i in range(len(chunk))
            )
            truncated = end_idx < total
            result: ReadFileResult = {
                "ok": True,
                "path": self._as_repo_rel(fp),
                "content": numbered,
                "start_line": start_idx + 1,
                "end_line": end_idx,
                "total_lines": total,
                "truncated": truncated,
            }
            if char_offset > 0:
                result["char_offset"] = char_offset
            if truncated:
                result["next_offset"] = end_idx + 1
            return result

        selected: list[str] = []
        used = 0
        end_idx = start_idx
        sliced = False
        next_char_offset: int | None = None
        for i, line in enumerate(chunk):
            prefix = f"{start_idx + i + 1:{width}d}|"
            body = line[char_offset:] if i == 0 else line
            numbered_line = f"{prefix}{body}"
            add = len(numbered_line) + (1 if selected else 0)
            if selected and used + add > max_chars:
                break
            if not selected and add > max_chars:
                content_budget = max(1, max_chars - len(prefix))
                piece = body[:content_budget]
                selected.append(f"{prefix}{piece}{_LINE_SLICED_MARKER}")
                end_idx = start_idx + i + 1
                sliced = True
                if i == 0 and char_offset + len(piece) < len(line):
                    next_char_offset = char_offset + len(piece)
                break
            selected.append(numbered_line)
            used += add
            end_idx = start_idx + i + 1

        more_lines = end_idx < total
        out: ReadFileResult = {
            "ok": True,
            "path": self._as_repo_rel(fp),
            "content": "\n".join(selected),
            "start_line": start_idx + 1,
            "end_line": end_idx,
            "total_lines": total,
            "truncated": more_lines or sliced,
        }
        if char_offset > 0:
            out["char_offset"] = char_offset
        if next_char_offset is not None:
            out["next_char_offset"] = next_char_offset
        if more_lines:
            out["next_offset"] = end_idx + 1
        return out

    def write_file(self, path: str, content: str) -> WriteFileResult:
        if content is None:
            content = ""
        raw = content.encode("utf-8")
        if len(raw) > self._settings.WORKSPACE_WRITE_MAX_BYTES:
            raise WorkspaceError(
                f"Content exceeds WORKSPACE_WRITE_MAX_BYTES ({self._settings.WORKSPACE_WRITE_MAX_BYTES})",
                code="payload_too_large",
            )
        fp = self.require_writable_path(path)
        created = not fp.exists()
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_suffix(fp.suffix + ".workspace_tmp")
        try:
            tmp.write_bytes(raw)
            tmp.replace(fp)
        except OSError as e:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise WorkspaceError(f"Write failed: {e}", code="write_failed") from e
        return {
            "ok": True,
            "path": self._as_repo_rel(fp),
            "bytes": len(raw),
            "created": created,
        }

    def delete_file(self, path: str) -> DeleteResult:
        raw = str(path or "").strip().replace("\\", "/")
        if raw and not raw.startswith(("/", "~")):
            segs = self._normalize_rel_segments(raw.lstrip("/"), label="path")
            if len(segs) == 1 and segs[0] in self._links_store.by_name():
                raise WorkspaceError(
                    "Cannot delete a linked folder or file from the project; remove it in the Files panel.",
                    code="link_protected",
                )
        fp = self.require_writable_path(path, keep_final_symlink=True)
        if not fp.exists():
            raise WorkspaceError(f"Not a file: {path}", code="not_found")
        if fp.is_dir():
            raise WorkspaceError(f"Path is a directory, not a file: {path}", code="is_directory")
        if not fp.is_file():
            raise WorkspaceError(f"Not a file: {path}", code="not_found")
        shown = self._as_repo_rel(fp)
        if fp.is_symlink():
            parent_rel = self._as_repo_rel(fp.parent)
            shown = fp.name if parent_rel == "." else f"{parent_rel.rstrip('/')}/{fp.name}"
        try:
            fp.unlink()
        except OSError as e:
            raise WorkspaceError(f"Delete failed: {e}", code="delete_failed") from e
        return {"ok": True, "path": shown}

    def replace_in_file(
        self,
        path: str,
        old_string: str,
        new_string: str,
        *,
        replace_all: bool = False,
    ) -> ReplaceResult:
        if old_string is None:
            old_string = ""
        if new_string is None:
            new_string = ""
        if old_string == new_string:
            raise WorkspaceError(
                "No changes to apply: old_string and new_string are identical.",
                code="no_change",
            )
        if old_string == "":
            raise WorkspaceError(
                "old_string cannot be empty when editing an existing file. "
                "Provide the exact text to replace, or use write_file for a full rewrite.",
                code="empty_old_string",
            )
        fp = self.require_writable_path(path)
        if not fp.is_file():
            raise WorkspaceError(f"Not a file: {path}", code="not_found")
        text = fp.read_text(encoding="utf-8", errors="replace")
        spans, match_mode = _find_replace_span(text, old_string, replace_all=replace_all)
        new_text = _apply_replace_spans(text, spans, new_string)
        raw = new_text.encode("utf-8")
        if len(raw) > self._settings.WORKSPACE_WRITE_MAX_BYTES:
            raise WorkspaceError(
                f"Result exceeds WORKSPACE_WRITE_MAX_BYTES ({self._settings.WORKSPACE_WRITE_MAX_BYTES})",
                code="payload_too_large",
            )
        tmp = fp.with_suffix(fp.suffix + ".workspace_tmp")
        try:
            tmp.write_bytes(raw)
            tmp.replace(fp)
        except OSError as e:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise WorkspaceError(f"Write failed: {e}", code="write_failed") from e
        first_line = text.count("\n", 0, spans[0][0]) + 1
        replaced_lines = max(1, len(new_string.splitlines()))
        result: ReplaceResult = {
            "ok": True,
            "path": self._as_repo_rel(fp),
            "replacements": len(spans),
            "bytes": len(raw),
            "match_mode": match_mode,
            "line": first_line,
            "snippet": snippet_around(new_text, first_line, first_line + replaced_lines - 1),
        }
        if len(spans) > 1:
            result["snippet_note"] = f"snippet shows the first of {len(spans)} replacements"
        return result

    def _iter_glob(
        self,
        base: Path,
        pattern: str,
        deadline: float,
        skipped: set[str] | None = None,
        policy: PathPolicySnapshot | None = None,
    ) -> Iterator[Path]:
        segments = [seg for seg in pattern.split("/") if seg and seg != "."]
        explicit = {seg for seg in segments if not _GLOB_MAGIC_RE.search(seg)}

        def children(directory: Path) -> list[os.DirEntry[str]]:
            _raise_if_cancelled()
            if time.monotonic() > deadline:
                raise _GlobTimeout
            try:
                with os.scandir(directory) as it:
                    return sorted(it, key=lambda e: e.name)
            except OSError:
                return []

        def note_skipped(name: str) -> None:
            if skipped is not None:
                skipped.add(name)

        def denied(path: Path) -> bool:
            return self._is_denied_extra_root_result(path, policy=policy)

        def _excluded_under_link(path: Path) -> bool:
            resolved = path.resolve()
            for link in self._links_store.links():
                if link.kind != "folder":
                    continue
                if resolved == link.root_path:
                    return False
                try:
                    rel_l = resolved.relative_to(link.root_path).as_posix()
                except ValueError:
                    continue
                return is_excluded(link, rel_l)
            return False

        def descendable(entry: os.DirEntry[str], parent_dir: Path) -> bool:
            if (
                parent_dir == self._root
                and entry.name in self._links_store.by_name()
                and self._links_store.by_name()[entry.name].kind == "folder"
            ):
                link = self._links_store.by_name()[entry.name]
                if not link.root_path.is_dir():
                    return False
                return not denied(link.root_path)
            if not entry.is_dir(follow_symlinks=False):
                return False
            if entry.name in _GREP_IGNORE_DIRS and entry.name not in explicit:
                note_skipped(entry.name)
                return False
            p = Path(entry.path)
            if _excluded_under_link(p):
                return False
            return not denied(p)

        def descendants(directory: Path) -> Iterator[Path]:
            for entry in children(directory):
                p = Path(entry.path)
                if _excluded_under_link(p):
                    continue
                yield p
                if descendable(entry, directory):
                    target = p
                    if directory == self._root:
                        link = self._links_store.by_name().get(entry.name)
                        if link is not None and link.kind == "folder":
                            target = link.root_path
                    yield from descendants(target)

        def walk(directory: Path, segs: list[str]) -> Iterator[Path]:
            if not segs:
                yield directory
                return
            seg, rest = segs[0], segs[1:]
            links_at_root = self._links_store.by_name() if directory == self._root else {}
            if seg == "**":
                if not rest:
                    yield directory
                    yield from descendants(directory)
                    return
                yield from walk(directory, rest)
                for entry in children(directory):
                    if descendable(entry, directory):
                        yield from walk(Path(entry.path), segs)
                return
            if not _GLOB_MAGIC_RE.search(seg):
                child = directory / seg
                if seg in links_at_root:
                    link = links_at_root[seg]
                    if link.kind == "folder" and rest:
                        if link.root_path.is_dir() and not denied(link.root_path):
                            yield from walk(link.root_path, rest)
                    elif not rest and link.root_path.exists():
                        yield link.root_path
                    return
                if rest:
                    if child.is_dir() and not denied(child):
                        yield from walk(child, rest)
                elif child.exists():
                    yield child
                return
            for entry in children(directory):
                if not fnmatch.fnmatchcase(entry.name, seg):
                    continue
                if entry.name in links_at_root:
                    link = links_at_root[entry.name]
                    if not link.root_path.exists():
                        continue
                    if rest:
                        if (
                            link.kind == "folder"
                            and link.root_path.is_dir()
                            and not denied(link.root_path)
                        ):
                            yield from walk(link.root_path, rest)
                    else:
                        yield link.root_path
                    continue
                if entry.name in _GREP_IGNORE_DIRS and entry.name not in explicit:
                    note_skipped(entry.name)
                    continue
                if rest:
                    if entry.is_dir() and not denied(Path(entry.path)):
                        yield from walk(Path(entry.path), rest)
                else:
                    yield Path(entry.path)

        dirs_only = pattern.endswith("/")
        for found in walk(base, segments):
            if not dirs_only or found.is_dir():
                yield found

    def glob_paths(
        self,
        pattern: str,
        root: str | None = None,
        *,
        files_only: bool = True,
    ) -> GlobResult:
        if not pattern or not pattern.strip():
            raise WorkspaceError("pattern is required", code="missing_pattern")
        pattern = pattern.strip()
        if pattern.startswith("/") or ".." in pattern:
            raise WorkspaceError("Invalid glob pattern", code="invalid_pattern")
        effective_pattern = pattern
        effective_root = root
        if root is None and self._skills_root is not None and pattern.startswith("skills/"):
            effective_root = "skills"
            effective_pattern = pattern.removeprefix("skills/") or "**/*"
        base = self._resolve_read_root_dir(effective_root)
        deadline = time.monotonic() + self._settings.WORKSPACE_GLOB_TIMEOUT_SEC
        max_paths = self._settings.WORKSPACE_GLOB_MAX_PATHS
        paths: list[str] = []
        stop_reason: str | None = None
        skipped_dirs: set[str] = set()
        include_dirs = not files_only or effective_pattern.endswith("/")
        policy: PathPolicySnapshot | None = None
        if (
            self._allow_home_reads
            or self._extra_read_roots
            or self._extra_write_roots
            or self._links_store.links()
        ):
            from monkeybot.computer.safety import build_path_policy_snapshot

            policy = build_path_policy_snapshot()
        base_resolved = base.resolve()
        t0 = time.monotonic()
        try:
            for p in self._iter_glob(
                base, effective_pattern, deadline, skipped_dirs, policy=policy
            ):
                if time.monotonic() > deadline:
                    stop_reason = "timeout"
                    break
                if not (p.is_file() or (p.is_dir() and include_dirs)):
                    continue
                if p.resolve() == base_resolved:
                    continue
                if self._is_denied_extra_root_result(p, policy=policy):
                    continue
                try:
                    self._as_repo_rel(p)
                except WorkspaceError:
                    continue
                paths.append(self._as_repo_rel(p))
                if len(paths) >= max_paths:
                    stop_reason = "max_paths"
                    break
        except FsCancelledError:
            raise
        except _GlobTimeout:
            stop_reason = "timeout"
        except OSError as e:
            raise WorkspaceError(f"Glob failed: {e}", code="glob_failed") from e
        paths.sort()
        duration_ms = int((time.monotonic() - t0) * 1000)
        if stop_reason is not None:
            reason = (
                f"timeout after {self._settings.WORKSPACE_GLOB_TIMEOUT_SEC}s"
                if stop_reason == "timeout"
                else f"path cap {max_paths}"
            )
            partial_cap = min(100, len(paths))
            raise WorkspaceError(
                f"glob found {len(paths)} paths then stopped early ({reason}); "
                "results are incomplete and cannot be used to conclude absence",
                code="incomplete_scan",
                details={
                    "stop_reason": stop_reason,
                    "count": len(paths),
                    "partial_paths": paths[:partial_cap],
                    "partial_paths_omitted": len(paths) - partial_cap,
                    "root": self._as_repo_rel(base) if base != self._root else ".",
                    "pattern": pattern,
                    "duration_ms": duration_ms,
                },
            )
        result: GlobResult = {
            "ok": True,
            "root": self._as_repo_rel(base) if base != self._root else ".",
            "pattern": pattern,
            "paths": paths,
            "count": len(paths),
            "duration_ms": duration_ms,
        }
        if skipped_dirs:
            result["skipped_dirs"] = sorted(skipped_dirs)
        return result

    def grep(
        self,
        pattern: str,
        *,
        root: str | None = None,
        ignore_case: bool = False,
        file_glob: str | list[str] | None = None,
        max_matches: int | None = None,
        offset: int | None = None,
        context: int = 0,
        files_only: bool = False,
        respect_gitignore: bool = True,
    ) -> GrepResult:
        if not pattern or not str(pattern).strip():
            raise WorkspaceError("pattern is required", code="missing_pattern")
        if not 0 <= context <= _GREP_MAX_CONTEXT:
            raise WorkspaceError(
                f"context must be between 0 and {_GREP_MAX_CONTEXT}", code="invalid_context"
            )
        pat = pattern.strip()
        flags = re.IGNORECASE if ignore_case else 0
        try:
            regex = re.compile(pat, flags)
        except re.error as e:
            raise WorkspaceError(f"Invalid regex: {e}", code="invalid_regex") from e
        globs = _normalize_file_globs(file_glob)
        base = self._resolve_read_root(root, allow_file=True)
        max_m = (
            max_matches if max_matches is not None else self._settings.WORKSPACE_GREP_MAX_MATCHES
        )
        if max_m < 1:
            raise WorkspaceError("max_matches must be >= 1", code="invalid_max_matches")
        off = 0 if offset is None else int(offset)
        if off < 0:
            raise WorkspaceError("offset must be >= 0", code="invalid_offset")
        max_files = self._settings.WORKSPACE_GREP_MAX_FILES
        max_file_bytes = self._settings.WORKSPACE_GREP_MAX_FILE_BYTES
        t0 = time.monotonic()

        use_rg = (
            shutil.which("rg") is not None
            and not base.is_file()
            and not _regex_needs_python_engine(pat)
        )
        if use_rg:
            try:
                return self._grep_with_rg(
                    pat,
                    base=base,
                    ignore_case=ignore_case,
                    globs=globs,
                    max_matches=max_m,
                    offset=off,
                    max_file_bytes=max_file_bytes,
                    t0=t0,
                    context=context,
                    files_only=files_only,
                    respect_gitignore=respect_gitignore,
                )
            except FsCancelledError:
                raise
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
                logger.warning("grep rg fallback %s", kv(error=str(exc)))

        return self._grep_python(
            regex,
            pat,
            base=base,
            globs=globs,
            max_matches=max_m,
            offset=off,
            max_files=max_files,
            max_file_bytes=max_file_bytes,
            t0=t0,
            context=context,
            files_only=files_only,
            respect_gitignore=respect_gitignore,
        )

    def _grep_result(
        self,
        *,
        pattern: str,
        base: Path,
        matches: list[GrepMatch],
        total_match_count: int,
        files_scanned: int,
        offset: int,
        t0: float,
        files_only: bool = False,
        incomplete: GrepIncomplete | None = None,
    ) -> GrepResult:
        duration_ms = int((time.monotonic() - t0) * 1000)
        files: list[str] | None = None
        if files_only:
            files = [m["path"] for m in matches]
        payload: GrepResult = {
            "ok": True,
            "root": self._as_repo_rel(base) if base != self._root else ".",
            "pattern": pattern,
            "matches": matches,
            "match_count": len(matches),
            "total_match_count": total_match_count,
            "files_scanned": files_scanned,
            "scan_complete": incomplete is None,
            "duration_ms": duration_ms,
        }
        if files is not None:
            payload["files"] = files
            payload["matches"] = []
        if incomplete is not None:
            payload["incomplete"] = incomplete
        next_offset = offset + len(matches)
        if next_offset < total_match_count:
            payload["next_offset"] = next_offset
        return payload

    def _iter_grep_candidates(
        self,
        base: Path,
        globs: list[str] | None,
        *,
        respect_gitignore: bool = True,
    ) -> Iterator[tuple[Path, str]]:
        at_ws_root = base.resolve() == self._root.resolve()
        links_at_root = self._links_store.links() if at_ws_root else ()
        bases: list[tuple[Path, MountedLink | None]] = [(base, None)]
        for link in links_at_root:
            if link.root_path.exists():
                bases.append((link.root_path, link))
        for search_base, active_link in bases:
            walk_iter: Iterator[tuple[str, list[str], list[str]]]
            if search_base.is_file():
                walk_iter = iter([(str(search_base.parent), [], [search_base.name])])
            else:
                walk_iter = os.walk(search_base)
            use_gitignore = respect_gitignore and not search_base.is_file()
            anchor = search_base if search_base.is_dir() else search_base.parent
            rules_by_dir: dict[str, GitignoreRules] = {}
            if use_gitignore:
                rules_by_dir[str(anchor)] = GitignoreRules().with_directory(anchor, "")
            for dirpath, dirnames, filenames in walk_iter:
                rules = rules_by_dir.get(dirpath) if use_gitignore else None
                if use_gitignore and rules is None:
                    rules = GitignoreRules()
                if not search_base.is_file():
                    kept: list[str] = []
                    for d in sorted(dirnames):
                        if d in _GREP_IGNORE_DIRS:
                            continue
                        child = Path(dirpath) / d
                        if active_link is not None and is_excluded(
                            active_link, child.relative_to(anchor).as_posix()
                        ):
                            continue
                        if self._is_denied_extra_root_result(child):
                            continue
                        if rules is not None:
                            rel_dir = child.relative_to(anchor).as_posix()
                            if rules.is_ignored(rel_dir, is_dir=True):
                                continue
                            rules_by_dir[str(child)] = rules.with_directory(child, rel_dir)
                        kept.append(d)
                    dirnames[:] = kept
                for name in sorted(filenames):
                    fp = Path(dirpath) / name
                    if active_link is not None and is_excluded(
                        active_link, fp.relative_to(anchor).as_posix()
                    ):
                        continue
                    if self._is_denied_extra_root_result(fp):
                        continue
                    if rules is not None and rules.is_ignored(
                        fp.relative_to(anchor).as_posix(), is_dir=False
                    ):
                        continue
                    try:
                        rel = self._as_repo_rel(fp)
                    except WorkspaceError:
                        continue
                    if not _path_matches_globs(rel, globs):
                        continue
                    yield fp, rel

    def _grep_python(
        self,
        regex: re.Pattern[str],
        pattern: str,
        *,
        base: Path,
        globs: list[str] | None,
        max_matches: int,
        offset: int,
        max_files: int,
        max_file_bytes: int,
        t0: float,
        context: int = 0,
        files_only: bool = False,
        respect_gitignore: bool = True,
    ) -> GrepResult:
        matches: list[GrepMatch] = []
        files_scanned = 0
        total_match_count = 0
        candidates_remaining = False
        oversized: list[str] = []
        unreadable: list[str] = []

        for fp, rel in self._iter_grep_candidates(base, globs, respect_gitignore=respect_gitignore):
            _raise_if_cancelled()
            kind, data = _grep_classify(fp, max_file_bytes)
            if kind == "binary":
                continue
            if kind == "oversized":
                oversized.append(rel)
                continue
            if kind == "unreadable":
                unreadable.append(rel)
                continue
            if files_scanned >= max_files:
                candidates_remaining = True
                break
            assert data is not None
            files_scanned += 1
            text = data.decode("utf-8", errors="replace")
            file_lines = text.splitlines()
            for line_no, line in enumerate(file_lines, start=1):
                m = regex.search(line)
                if m is None:
                    continue
                total_match_count += 1
                if total_match_count > offset and len(matches) < max_matches:
                    match: GrepMatch = {
                        "path": rel,
                        "line": line_no,
                        "text": _clip_grep_match_line(line, m.start(), m.end()),
                    }
                    if context and not files_only:
                        _attach_grep_context(
                            match,
                            lambda n: file_lines[n - 1] if 1 <= n <= len(file_lines) else None,
                            context,
                        )
                    matches.append(match)
                if files_only:
                    break

        return self._grep_result(
            pattern=pattern,
            base=base,
            matches=matches,
            total_match_count=total_match_count,
            files_scanned=files_scanned,
            offset=offset,
            t0=t0,
            files_only=files_only,
            incomplete=_grep_incomplete(
                hit_max_files=candidates_remaining,
                max_files=max_files,
                oversized=oversized,
                unreadable=unreadable,
                max_file_bytes=max_file_bytes,
            ),
        )

    def _run_rg(
        self,
        cmd: list[str],
        *,
        cwd: str,
        pattern: str,
    ) -> subprocess.CompletedProcess[str]:
        try:
            proc = _spawn_rg(cmd, cwd=cwd, timeout=_RG_TIMEOUT_SEC)
        except FsCancelledError:
            raise
        except subprocess.TimeoutExpired as exc:
            logger.warning(
                "grep rg timed out %s",
                kv(timeout_sec=_RG_TIMEOUT_SEC, pattern=pattern),
            )
            raise WorkspaceError(
                f"grep rg timed out after {_RG_TIMEOUT_SEC}s; results are incomplete and "
                "cannot be used to conclude absence",
                code="incomplete_scan",
                details={
                    "stop_reason": "rg_timed_out",
                    "timeout_sec": _RG_TIMEOUT_SEC,
                },
            ) from exc
        if proc.returncode not in (0, 1):
            raise OSError(proc.stderr.strip() or f"rg exited {proc.returncode}")
        return proc

    def _grep_with_rg(
        self,
        pattern: str,
        *,
        base: Path,
        ignore_case: bool,
        globs: list[str] | None,
        max_matches: int,
        offset: int,
        max_file_bytes: int,
        t0: float,
        context: int = 0,
        files_only: bool = False,
        respect_gitignore: bool = True,
    ) -> GrepResult:
        rg_bin = shutil.which("rg")
        if not rg_bin:
            raise OSError("rg not found")
        filter_args: list[str] = ["--no-config", "--hidden"]
        if respect_gitignore:
            filter_args.extend(
                [
                    "--no-require-git",
                    "--no-ignore-global",
                    "--no-ignore-parent",
                    "--no-ignore-dot",
                    "--no-ignore-exclude",
                ]
            )
        else:
            filter_args.append("--no-ignore")
        for ignore_dir in sorted(_GREP_IGNORE_DIRS):
            filter_args.extend(["--glob", f"!{ignore_dir}"])
            filter_args.extend(["--glob", f"!**/{ignore_dir}/**"])
        if globs:
            for g in globs:
                filter_args.extend(["--glob", g])
        base_resolved = base.resolve()
        at_ws_root = base_resolved == self._root.resolve()
        external = self._mounted_read_root(base_resolved) is None
        active_links: list[MountedLink] = []
        if at_ws_root:
            active_links = [link for link in self._links_store.links() if link.root_path.exists()]
        targets: list[tuple[Path, str, bool, MountedLink | None]] = []
        search_root = self._root.resolve()
        try:
            rg_target = base_resolved.relative_to(search_root).as_posix() or "."
        except ValueError:
            rg_target = str(base_resolved)
        targets.append((search_root, rg_target, external, None))
        for link in active_links:
            if link.kind == "folder":
                targets.append((link.root_path, ".", True, link))
            else:
                targets.append((link.root_path.parent, link.root_path.name, True, link))

        matches: list[GrepMatch] = []
        total_match_count = 0
        files_begun = 0
        files_scanned = 0
        oversized: list[str] = []
        unreadable: list[str] = []
        candidates = 0

        from monkeybot.computer.safety import credential_exclude_globs

        cred_globs = credential_exclude_globs()
        for t_cwd, t_target, t_external, t_link in targets:
            t_filter_args = list(filter_args)
            if t_external:
                for g in cred_globs:
                    t_filter_args.extend(["--iglob", f"!{g}"])
            if t_link is not None and t_link.kind == "folder":
                for exc in t_link.excludes:
                    t_filter_args.extend(["--glob", f"!{exc}", "--glob", f"!{exc}/**"])
            cmd: list[str] = [
                rg_bin,
                "--json",
                "--max-filesize",
                str(max_file_bytes),
                *t_filter_args,
            ]
            if files_only:
                cmd.extend(["--max-count", "1"])
            elif context:
                cmd.extend(["-C", str(context)])
            if ignore_case:
                cmd.append("-i")
            cmd.extend(["--", pattern, t_target])
            proc = self._run_rg(cmd, cwd=str(t_cwd), pattern=pattern)

            file_lines: dict[int, str] = {}
            file_matches: list[GrepMatch] = []
            for line in proc.stdout.splitlines():
                if not line.strip():
                    continue
                event = json.loads(line)
                etype = event.get("type")
                data = event.get("data") or {}
                if etype == "begin":
                    files_begun += 1
                    file_lines = {}
                    file_matches = []
                elif etype == "context":
                    ctx_no = data.get("line_number")
                    ctx_lines = data.get("lines") or {}
                    ctx_text = ctx_lines.get("text") if isinstance(ctx_lines, dict) else None
                    if isinstance(ctx_no, int) and isinstance(ctx_text, str):
                        file_lines[ctx_no] = ctx_text.rstrip("\n\r")
                elif etype == "end":
                    for pending in file_matches:
                        _attach_grep_context(pending, file_lines.get, context)
                    file_matches = []
                    file_lines = {}
                elif etype == "match":
                    path_info = data.get("path") or {}
                    path_text = path_info.get("text") if isinstance(path_info, dict) else None
                    if not isinstance(path_text, str):
                        continue
                    fp = Path(path_text)
                    if not fp.is_absolute():
                        fp = t_cwd / fp
                    resolved_fp = fp.resolve()
                    if self._is_denied_extra_root_result(resolved_fp):
                        continue
                    if t_link is not None and t_link.kind == "folder":
                        try:
                            rel_in = resolved_fp.relative_to(t_link.root_path).as_posix()
                        except ValueError:
                            continue
                        if is_excluded(t_link, rel_in):
                            continue
                    lines_info = data.get("lines") or {}
                    text = lines_info.get("text") if isinstance(lines_info, dict) else ""
                    if not isinstance(text, str):
                        text = ""
                    text = text.rstrip("\n\r")
                    raw_line_no = data.get("line_number")
                    if isinstance(raw_line_no, int):
                        file_lines[raw_line_no] = text
                    total_match_count += 1
                    if total_match_count <= offset or len(matches) >= max_matches:
                        continue
                    try:
                        rel = self._as_repo_rel(resolved_fp)
                    except WorkspaceError:
                        continue
                    match_start: int | None = None
                    match_end: int | None = None
                    submatches = data.get("submatches")
                    if isinstance(submatches, list) and submatches:
                        first = submatches[0]
                        if isinstance(first, dict):
                            raw_start = first.get("start")
                            raw_end = first.get("end")
                            if isinstance(raw_start, int):
                                end_arg = raw_end if isinstance(raw_end, int) else None
                                match_start, match_end = _utf8_byte_offsets_to_char_offsets(
                                    text, raw_start, end_arg
                                )
                    text = _clip_grep_match_line(text, match_start, match_end)
                    line_no = data.get("line_number")
                    if not isinstance(line_no, int):
                        line_no = 0
                    entry: GrepMatch = {"path": rel, "line": line_no, "text": text}
                    matches.append(entry)
                    if context and not files_only:
                        file_matches.append(entry)
                elif etype == "summary":
                    if not t_external:
                        stats = data.get("stats") or {}
                        searches = stats.get("searches")
                        if isinstance(searches, int):
                            files_scanned += searches

            listed = self._run_rg(
                [rg_bin, "--files", *t_filter_args, "--", t_target],
                cwd=str(t_cwd),
                pattern=pattern,
            )
            for raw in listed.stdout.splitlines():
                if not raw:
                    continue
                listed_path = Path(raw)
                if not listed_path.is_absolute():
                    listed_path = t_cwd / listed_path
                try:
                    resolved = listed_path.resolve()
                except OSError:
                    resolved = listed_path
                if self._is_denied_extra_root_result(resolved):
                    continue
                if t_link is not None and t_link.kind == "folder":
                    try:
                        rel_in = resolved.relative_to(t_link.root_path).as_posix()
                    except ValueError:
                        continue
                    if is_excluded(t_link, rel_in):
                        continue
                try:
                    rel = self._as_repo_rel(resolved)
                except WorkspaceError:
                    continue
                candidates += 1
                try:
                    size = resolved.stat().st_size
                except OSError:
                    unreadable.append(rel)
                    continue
                if size > max_file_bytes:
                    oversized.append(rel)
        files_scanned = max(
            files_scanned,
            files_begun,
            candidates - len(oversized) - len(unreadable),
        )

        return self._grep_result(
            pattern=pattern,
            base=base,
            matches=matches,
            total_match_count=total_match_count,
            files_scanned=files_scanned,
            offset=offset,
            t0=t0,
            files_only=files_only,
            incomplete=_grep_incomplete(
                hit_max_files=False,
                max_files=self._settings.WORKSPACE_GREP_MAX_FILES,
                oversized=oversized,
                unreadable=unreadable,
                max_file_bytes=max_file_bytes,
            ),
        )

    def repo_rel(self, p: Path) -> str:
        return self._as_repo_rel(p)

    def _as_repo_rel(self, p: Path) -> str:
        if self._skills_root is not None:
            try:
                rel = p.resolve().relative_to(self._skills_root.resolve()).as_posix()
                return "skills" if rel == "." else f"skills/{rel}"
            except ValueError:
                pass
        if self._artifacts_root is not None:
            try:
                rel = p.resolve().relative_to(self._artifacts_root.resolve()).as_posix()
                return "artifacts" if rel == "." else f"artifacts/{rel}"
            except ValueError:
                pass
        linked_rel = self._links_store.as_rel(p.resolve())
        if linked_rel is not None:
            return linked_rel
        try:
            rel = p.relative_to(self._root).as_posix()
            return rel or "."
        except ValueError:
            pass
        try:
            rel = p.resolve().relative_to(self._root).as_posix()
            return rel or "."
        except ValueError:
            pass
        resolved = p.resolve()
        if (
            self._granted_read_path(resolved) is not None
            or self._granted_write_path(resolved) is not None
        ):
            return str(resolved)
        if self._allow_home_reads and self._under_home(resolved):
            return str(resolved)
        raise WorkspaceError("path escapes workspace root", code="path_escape")
