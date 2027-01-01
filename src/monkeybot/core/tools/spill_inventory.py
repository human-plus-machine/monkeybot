from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from monkeybot.core.config.cache_registry import register_config_cache_invalidator
from monkeybot.core.context.tool_shapers import (
    classify_content,
    shape_json,
    shape_json_value,
    shape_logs,
)
from monkeybot.core.logging_utils import kv
from monkeybot.core.path_safety import is_legacy_path_component_safe, sanitize_path_component
from monkeybot.core.runtime.context_budget import diff_inventory_lines

logger = logging.getLogger(__name__)

_INVENTORY_PREFIX = "[Spill inventory —"
_SPILL_DIR_REL = Path(".monkeybot") / "spill"

_PREVIEW_MAX_CHARS = 2000
_PREVIEW_HEAD_LINES = 40
_PREVIEW_TAIL_LINES = 20
_PREVIEW_JSON_ARRAY_ITEMS = 15

CHARS_PER_TOKEN = 4
SPILL_BASE_FRACTION = 0.02
INLINE_MULTIPLIER = 2.5
READ_MULTIPLIER = 5.0
_DEFAULT_INLINE_HARD_FLOOR = 32_768
_MIN_WINDOW_TOKENS = 10


@dataclass(frozen=True)
class SpillBudgets:
    spill_threshold: int
    inline_budget: int
    spill_read_budget: int
    inline_hard_cap: int
    summary_max_chars: int

    def __post_init__(self) -> None:
        if not (0 < self.spill_threshold < self.inline_budget < self.spill_read_budget):
            raise ValueError(
                "spill budget ordering broken: "
                f"threshold={self.spill_threshold} inline={self.inline_budget} "
                f"read={self.spill_read_budget}"
            )


def _clamp(value: float, lo: float, hi: float) -> int:
    return int(max(lo, min(hi, value)))


@lru_cache(maxsize=8)
def spill_budgets_from_window(window_tokens: int) -> SpillBudgets:
    window = max(_MIN_WINDOW_TOKENS, int(window_tokens))
    window_chars = window * CHARS_PER_TOKEN
    base = window_chars * SPILL_BASE_FRACTION

    spill_threshold = _clamp(base, min(8_000, window_chars * 0.05), 64_000)
    inline_budget = _clamp(base * INLINE_MULTIPLIER, min(16_000, window_chars * 0.15), 128_000)
    spill_read_budget = _clamp(base * READ_MULTIPLIER, min(32_000, window_chars * 0.25), 256_000)
    inline_hard_cap = max(_DEFAULT_INLINE_HARD_FLOOR, spill_threshold)
    summary_max_chars = _clamp(base, min(4_096, window_chars * 0.025), 16_384)

    return SpillBudgets(
        spill_threshold=spill_threshold,
        inline_budget=inline_budget,
        spill_read_budget=spill_read_budget,
        inline_hard_cap=inline_hard_cap,
        summary_max_chars=summary_max_chars,
    )


register_config_cache_invalidator(spill_budgets_from_window.cache_clear)


def _line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _try_parse_json(text: str) -> Any | None:
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _unwrap_tool_envelope(text: str) -> tuple[str, bool, Any | None]:
    parsed = _try_parse_json(text)
    if not isinstance(parsed, dict):
        return text, False, parsed
    if "stdout" not in parsed and "stderr" not in parsed:
        return text, False, parsed

    parts: list[str] = []
    stdout = parsed.get("stdout")
    stderr = parsed.get("stderr")
    if stdout not in (None, ""):
        parts.append(str(stdout))
    if stderr not in (None, ""):
        parts.append(str(stderr))
    if not parts:
        return text, False, parsed

    body = "\n".join(parts)
    return body, True, _try_parse_json(body)


_JSON_INLINE_ARRAY_CAPS = (200, 80, 40, 15)


def _spill_content_kind(
    body: str,
    tool_name: str,
    *,
    parsed: Any | None,
) -> tuple[str, list[str] | None]:
    if parsed is not None:
        return "json", None
    diff_paths = diff_inventory_lines(body)
    if diff_paths:
        return "diff", diff_paths
    return classify_content(body, tool_name=tool_name), None


def _truncate_preview(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}\n… (+{omitted} chars omitted from spill preview)"


def _head_tail_preview(text: str) -> str:
    lines = text.splitlines()
    head, tail = _PREVIEW_HEAD_LINES, _PREVIEW_TAIL_LINES
    if len(lines) <= head + tail:
        return text
    omitted = len(lines) - head - tail
    return "\n".join(
        [
            *lines[:head],
            f"… (+{omitted} lines omitted from spill preview)",
            *lines[-tail:],
        ]
    )


def _preview_for_kind(
    kind: str,
    body: str,
    *,
    parsed: Any | None,
    diff_paths: list[str] | None,
) -> str:
    if kind == "json":
        if parsed is not None:
            shaped = shape_json_value(parsed, max_array_items=_PREVIEW_JSON_ARRAY_ITEMS)
            return json.dumps(shaped, indent=2, ensure_ascii=False, default=str)
        return shape_json(body, max_array_items=_PREVIEW_JSON_ARRAY_ITEMS)
    if kind == "diff":
        paths = diff_paths or []
        header = f"Changed files ({len(paths)}): " + ", ".join(paths[:80])
        if len(paths) > 80:
            header += f", ... and {len(paths) - 80} more"
        return header + "\n" + _head_tail_preview(body)
    if kind == "logs":
        return shape_logs(
            body,
            max_lines=_PREVIEW_HEAD_LINES + _PREVIEW_TAIL_LINES,
            keep_patterns=(),
            collapse_repeated=True,
        )
    if kind == "code":
        return _head_tail_preview(body)
    return body


def _build_spill_preview(
    text: str,
    *,
    tool_name: str = "unknown",
) -> tuple[str, str, bool, int]:
    body, unwrapped, parsed = _unwrap_tool_envelope(text)
    kind, diff_paths = _spill_content_kind(body, tool_name, parsed=parsed)
    preview = _preview_for_kind(kind, body, parsed=parsed, diff_paths=diff_paths)
    return (
        kind,
        _truncate_preview(preview, _PREVIEW_MAX_CHARS),
        unwrapped,
        _line_count(body),
    )


def _spill_header(
    text: str,
    *,
    tool_name: str,
    kind: str,
    unwrapped: bool,
    body_lines: int,
) -> str:
    total_chars = len(text)
    total_lines = _line_count(text)
    unwrapped_bit = (
        f" | unwrapped_lines={body_lines}" if unwrapped and body_lines != total_lines else ""
    )
    return (
        f"{_INVENTORY_PREFIX} {total_chars} total chars, {total_lines} total lines"
        f" | kind={kind} | tool={tool_name}{unwrapped_bit}."
    )


def _spill_pointer_line(
    rel_spill_path: str,
    *,
    need_more_than_preview: bool,
    json_shaped: bool = False,
) -> str:
    if need_more_than_preview:
        return (
            f"Full output at: {rel_spill_path} — "
            "use read_file with offset/limit only if you need more than the preview.]"
        )
    if json_shaped:
        return (
            f"Full output at: {rel_spill_path} — inlined JSON is array-capped "
            "(see the '… (+N more items)' markers); read_file the path for every item.]"
        )
    return (
        f"Full output at: {rel_spill_path} — "
        "use read_file with offset/limit to page beyond the inlined body.]"
    )


def _classify_without_preview(
    text: str,
    *,
    tool_name: str,
) -> tuple[str, bool, int, Any | None]:
    body, unwrapped, parsed = _unwrap_tool_envelope(text)
    kind, _diff_paths = _spill_content_kind(body, tool_name, parsed=parsed)
    return kind, unwrapped, _line_count(body), parsed


def _json_inline_candidate(parsed: Any, budget: int) -> str | None:
    for cap in _JSON_INLINE_ARRAY_CAPS:
        shaped = json.dumps(
            shape_json_value(parsed, max_array_items=cap),
            indent=2,
            ensure_ascii=False,
            default=str,
        )
        if len(shaped) <= budget:
            return shaped
    return None


def _spill_inventory_note_with_kind(
    text: str,
    rel_spill_path: str,
    *,
    tool_name: str = "unknown",
) -> tuple[str, str]:
    kind, preview, unwrapped, body_lines = _build_spill_preview(text, tool_name=tool_name)
    header = _spill_header(
        text, tool_name=tool_name, kind=kind, unwrapped=unwrapped, body_lines=body_lines
    )
    note = "\n".join(
        [
            header,
            "Preview:",
            preview,
            _spill_pointer_line(rel_spill_path, need_more_than_preview=True),
        ]
    )
    return note, kind


def spill_inventory_note(
    text: str,
    rel_spill_path: str,
    *,
    tool_name: str = "unknown",
) -> str:
    note, _kind = _spill_inventory_note_with_kind(text, rel_spill_path, tool_name=tool_name)
    return note


def spill_inline_and_note(
    text: str,
    rel_spill_path: str,
    *,
    tool_name: str = "unknown",
    inline_budget: int,
) -> tuple[str, str]:

    def _preview_only() -> tuple[str, str]:
        note, _kind = _spill_inventory_note_with_kind(text, rel_spill_path, tool_name=tool_name)
        return "", note

    if inline_budget <= 0:
        return _preview_only()

    kind, unwrapped, body_lines, parsed = _classify_without_preview(text, tool_name=tool_name)

    def _note(*, json_shaped: bool = False) -> str:
        return "\n".join(
            [
                _spill_header(
                    text,
                    tool_name=tool_name,
                    kind=kind,
                    unwrapped=unwrapped,
                    body_lines=body_lines,
                ),
                _spill_pointer_line(
                    rel_spill_path,
                    need_more_than_preview=False,
                    json_shaped=json_shaped,
                ),
            ]
        )

    if len(text) <= inline_budget:
        return text, _note()

    if kind == "json" and parsed is not None:
        shaped = _json_inline_candidate(parsed, inline_budget)
        if shaped is None:
            return _preview_only()
        return shaped, _note(json_shaped=True)

    return text[:inline_budget], _note()


def _safe_spill_filename(call_id: str) -> str:
    safe = "".join(c for c in call_id if c.isalnum() or c in "-_")[:200]
    return safe or "call"


def _spill_file_matches(out_path: Path, text: str) -> bool:
    try:
        return out_path.is_file() and out_path.stat().st_size == len(text.encode("utf-8"))
    except OSError:
        return False


def _spill_dir_for_thread(workspace_root: Path, thread_id: str) -> tuple[str, Path] | None:
    safe_thread = sanitize_path_component(thread_id)
    root = spill_root(workspace_root)
    for component in (safe_thread, "_"):
        out_dir = root / component
        if _spill_path_contained(root, out_dir) is None:
            continue
        rel = f"{_SPILL_DIR_REL.as_posix()}/{component}"
        if component != safe_thread:
            logger.warning(
                "spill path escapes spill root, using contained fallback %s",
                kv(thread_id=thread_id, safe_thread=safe_thread, fallback=component),
            )
        return rel, out_dir
    logger.warning(
        "spill write skipped; no contained directory %s",
        kv(thread_id=thread_id, safe_thread=safe_thread),
    )
    return None


def write_spill_with_inventory(
    text: str,
    workspace_root: Path,
    thread_id: str,
    call_id: str,
    *,
    tool_name: str = "unknown",
    inline_budget: int = 0,
    reuse_existing: bool = False,
) -> str:
    rel_dir_out = _spill_dir_for_thread(workspace_root, thread_id)
    if rel_dir_out is None:
        body_prefix, note = spill_inline_and_note(
            text, "(unavailable)", tool_name=tool_name, inline_budget=inline_budget
        )
        return f"{body_prefix}\n{note}" if body_prefix else note
    rel_dir, out_dir = rel_dir_out
    filename = f"{_safe_spill_filename(call_id)}.txt"
    rel = f"{rel_dir}/{filename}"
    out_path = out_dir / filename
    if _spill_path_contained(spill_root(workspace_root), out_path) is None:
        body_prefix, note = spill_inline_and_note(
            text, "(unavailable)", tool_name=tool_name, inline_budget=inline_budget
        )
        return f"{body_prefix}\n{note}" if body_prefix else note
    if not (reuse_existing and _spill_file_matches(out_path, text)):
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    body_prefix, note = spill_inline_and_note(
        text, rel, tool_name=tool_name, inline_budget=inline_budget
    )
    history = f"{body_prefix}\n{note}" if body_prefix else note
    logger.debug(
        "tool result spilled %s",
        kv(
            tool=tool_name,
            path=rel,
            chars=len(text),
            inline_chars=len(body_prefix),
            note_chars=len(note),
        ),
    )
    return history


_TIMEOUT_PARTIAL_TAIL_CHARS = 1500


def partial_output_tail(
    stdout: str, stderr: str, *, max_chars: int = _TIMEOUT_PARTIAL_TAIL_CHARS
) -> str:
    parts: list[str] = []
    if stdout:
        parts.append(f"--- stdout ---\n{stdout}")
    if stderr:
        parts.append(f"--- stderr ---\n{stderr}")
    if not parts:
        return ""
    combined = "\n\n".join(parts)
    if len(combined) <= max_chars:
        return combined
    omitted = len(combined) - max_chars
    return f"…(+{omitted} chars omitted)\n{combined[-max_chars:]}"


def _write_run_command_spill(
    *,
    workspace_root: Path,
    thread_id: str,
    call_id: str,
    suffix: str,
    title: str,
    stdout: str,
    stderr: str,
) -> str:
    body = "\n".join(
        [
            title,
            "",
            "--- stdout ---",
            stdout if stdout else "(empty)",
            "",
            "--- stderr ---",
            stderr if stderr else "(empty)",
            "",
        ]
    )
    rel_dir_out = _spill_dir_for_thread(workspace_root, thread_id)
    if rel_dir_out is None:
        return ""
    rel_dir, out_dir = rel_dir_out
    filename = f"{_safe_spill_filename(f'{call_id}-{suffix}')}.txt"
    rel = f"{rel_dir}/{filename}"
    out_path = out_dir / filename
    if _spill_path_contained(spill_root(workspace_root), out_path) is None:
        return ""
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path.write_text(body, encoding="utf-8")
    except OSError as exc:
        logger.warning("run_command %s spill failed %s", suffix, kv(path=rel, error=str(exc)))
        return ""
    logger.debug(
        "run_command %s spill %s",
        suffix,
        kv(path=rel, stdout_chars=len(stdout), stderr_chars=len(stderr)),
    )
    return rel


def write_run_command_timeout_spill(
    *,
    workspace_root: Path,
    thread_id: str,
    call_id: str,
    stdout: str,
    stderr: str,
) -> str:
    return _write_run_command_spill(
        workspace_root=workspace_root,
        thread_id=thread_id,
        call_id=call_id,
        suffix="timeout",
        title="=== run_command partial output (process killed on timeout) ===",
        stdout=stdout,
        stderr=stderr,
    )


def write_run_command_output_spill(
    *,
    workspace_root: Path,
    thread_id: str,
    call_id: str,
    stdout: str,
    stderr: str,
    exit_code: int,
) -> str:
    return _write_run_command_spill(
        workspace_root=workspace_root,
        thread_id=thread_id,
        call_id=call_id,
        suffix="output",
        title=f"=== run_command full output (exit_code={exit_code}) ===",
        stdout=stdout,
        stderr=stderr,
    )


_RUN_COMMAND_HEAD_LINES = 20


def _tail_chars(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[-max_chars:]
    newline = cut.find("\n")
    if 0 <= newline < max_chars // 4:
        cut = cut[newline + 1 :]
    return cut


def _head_chars(text: str, max_chars: int) -> str:
    lines = text.splitlines()[:_RUN_COMMAND_HEAD_LINES]
    head = "\n".join(lines)
    return head[:max_chars]


def collapse_run_command_streams(stdout: str, stderr: str) -> tuple[str, str]:
    return (
        shape_logs(stdout, max_lines=None, keep_patterns=(), collapse_repeated=True),
        shape_logs(stderr, max_lines=None, keep_patterns=(), collapse_repeated=True),
    )


_JSON_TWO_CHAR_ESCAPES = frozenset({'"', "\\", "\b", "\f", "\n", "\r", "\t"})


def _json_escaped_char_len(ch: str) -> int:
    if ch in _JSON_TWO_CHAR_ESCAPES:
        return 2
    if ord(ch) < 0x20:
        return 6
    return 1


def _json_escaped_len(text: str) -> int:
    return sum(_json_escaped_char_len(ch) for ch in text)


def _head_for_json_budget(text: str, max_json_chars: int) -> str:
    if max_json_chars <= 0 or not text:
        return ""
    lines = text.splitlines()[:_RUN_COMMAND_HEAD_LINES]
    head = "\n".join(lines)
    used = 0
    end = 0
    for idx, ch in enumerate(head):
        cost = _json_escaped_char_len(ch)
        if used + cost > max_json_chars:
            break
        used += cost
        end = idx + 1
    return head[:end]


def _tail_for_json_budget(text: str, max_json_chars: int) -> str:
    if max_json_chars <= 0 or not text:
        return ""
    used = 0
    start = len(text)
    for idx in range(len(text) - 1, -1, -1):
        cost = _json_escaped_char_len(text[idx])
        if used + cost > max_json_chars:
            break
        used += cost
        start = idx
    cut = text[start:]
    if start > 0:
        newline = cut.find("\n")
        if 0 <= newline < len(cut) // 4:
            cut = cut[newline + 1 :]
    return cut


def slice_run_command_streams(
    collapsed: tuple[str, str],
    *,
    stdout_chars: int,
    stderr_chars: int,
    unit_chars: int,
) -> dict[str, Any]:
    shaped_out, shaped_err = collapsed
    tail_chars = unit_chars * 2
    shaped: dict[str, Any] = {}
    if len(shaped_out) > tail_chars:
        shaped["stdout_head"] = _head_chars(shaped_out, unit_chars)
    shaped.update(
        stdout_tail=_tail_chars(shaped_out, tail_chars),
        stderr_tail=_tail_chars(shaped_err, tail_chars),
        stdout_chars=stdout_chars,
        stderr_chars=stderr_chars,
    )
    return shaped


def shape_run_command_payload(
    *,
    base: dict[str, Any],
    collapsed: tuple[str, str],
    stdout_chars: int,
    stderr_chars: int,
    note: str,
    max_json_chars: int,
) -> str:
    def _dumps(obj: dict[str, Any]) -> str:
        return json.dumps(obj, ensure_ascii=False)

    empty_no_head: dict[str, Any] = {
        **base,
        "stdout_tail": "",
        "stderr_tail": "",
        "stdout_chars": stdout_chars,
        "stderr_chars": stderr_chars,
        "note": note,
    }
    available = max_json_chars - len(_dumps(empty_no_head))
    if available <= 0:
        return _dumps(
            {
                **base,
                "stdout_chars": stdout_chars,
                "stderr_chars": stderr_chars,
                "note": note,
            }
        )

    shaped_out, shaped_err = collapsed
    nominal_unit = max(1, max_json_chars // 12)
    head_key_overhead = len(_dumps({**empty_no_head, "stdout_head": ""})) - len(
        _dumps(empty_no_head)
    )
    stderr_budget = min(2 * nominal_unit, available // 2 if shaped_out else available)
    stderr_tail = _tail_for_json_budget(shaped_err, stderr_budget)
    available -= _json_escaped_len(stderr_tail)

    shaped: dict[str, Any] = dict(base)
    single_tail_budget = min(2 * nominal_unit, available)
    if _json_escaped_len(shaped_out) > single_tail_budget and available > head_key_overhead:
        available -= head_key_overhead
        head_budget = min(nominal_unit, available // 3)
        stdout_head = _head_for_json_budget(shaped_out, head_budget)
        available -= _json_escaped_len(stdout_head)
        tail_budget = min(2 * nominal_unit, available)
        stdout_tail = _tail_for_json_budget(shaped_out, tail_budget)
        shaped["stdout_head"] = stdout_head
    else:
        stdout_tail = _tail_for_json_budget(shaped_out, single_tail_budget)

    shaped.update(
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        stdout_chars=stdout_chars,
        stderr_chars=stderr_chars,
        note=note,
    )
    return _dumps(shaped)


def spill_root(workspace_root: Path) -> Path:
    return (Path(workspace_root).resolve() / _SPILL_DIR_REL).resolve()


def _spill_path_contained(root: Path, candidate: Path) -> Path | None:
    try:
        candidate.resolve().relative_to(root)
    except ValueError:
        logger.warning(
            "skipping spill dir outside spill root %s",
            kv(path=str(candidate)),
        )
        return None
    return candidate


def session_spill_dirs(workspace_root: Path, session_id: str) -> list[Path]:
    root = spill_root(workspace_root)
    safe_session = sanitize_path_component(session_id)
    dirs: list[Path] = [root / safe_session]
    if root.is_dir():
        dirs.extend(sorted(root.glob(f"subagent:{safe_session}:*")))
        if safe_session != session_id and is_legacy_path_component_safe(session_id):
            legacy = root / session_id
            if legacy.exists():
                dirs.append(legacy)
            prefix = f"subagent:{session_id}:"
            dirs.extend(sorted(p for p in root.iterdir() if p.name.startswith(prefix)))
    seen: set[Path] = set()
    contained: list[Path] = []
    for path in dirs:
        if path in seen:
            continue
        contained_path = _spill_path_contained(root, path)
        if contained_path is None:
            continue
        if contained_path in seen:
            continue
        seen.add(contained_path)
        contained.append(contained_path)
    return contained


def _rmtree_spill(path: Path) -> None:
    if not path.exists():
        return
    try:
        if path.is_symlink():
            path.unlink()
        else:
            shutil.rmtree(path)
    except OSError:
        logger.warning("failed to remove spill directory path=%s", path, exc_info=True)
        raise


async def cleanup_session_spill_files(workspace_root: Path, session_id: str) -> None:
    targets = [p for p in session_spill_dirs(workspace_root, session_id) if p.exists()]
    if not targets:
        return
    await asyncio.gather(*(asyncio.to_thread(_rmtree_spill, p) for p in targets))
