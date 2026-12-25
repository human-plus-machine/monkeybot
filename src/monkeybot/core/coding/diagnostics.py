"""Fast, file-scoped post-edit diagnostics for workspace write tools.

Runs immediately after ``write_file``, ``replace_in_file``, and ``apply_patch``
when ``coding.diagnostics.enabled`` is true. All checks are strictly advisory
and fail-open: a missing binary, linter crash, or timeout never fails a
successful file write and never clears ``VerificationGate``'s unverified set.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from monkeybot.core.config.settings import (
    DiagnosticParserName,
    DiagnosticsCheckerConfig,
    DiagnosticsConfig,
)
from monkeybot.core.tools.fs_worker import FsCancel, FsCancelledError, run_fs
from monkeybot.core.tools.workspace_service import WorkspaceError, WorkspaceFileService

logger = logging.getLogger(__name__)

DiagnosticSeverity = Literal["error", "warning", "info"]

_SEVERITY_RANK: dict[str, int] = {"error": 0, "warning": 1, "info": 2}
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_MESSAGE_CHARS = 400
_RUFF_SYNTAX_CODES = frozenset({"invalid-syntax", "E999", "SyntaxError"})
_RUFF_HARD_ERROR_CODES = frozenset(
    {
        "F601",
        "F602",
        "F621",
        "F622",
        "F631",
        "F701",
        "F702",
        "F704",
        "F706",
        "F707",
        "F722",
        "F821",
        "F822",
        "F823",
        "F831",
    }
)

_JS_TS_EXTENSIONS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
_ESLINT_MARKERS = (
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    ".eslintrc",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.json",
    ".eslintrc.yml",
    ".eslintrc.yaml",
)
_BIOME_MARKERS = ("biome.json", "biome.jsonc")

_TSC_PAREN_RE = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\):\s*(?P<sev>error|warning|info)\s+(?P<code>TS\d+):\s*(?P<msg>.+)$"
)
_TSC_COLON_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+)\s*-\s*(?P<sev>error|warning|info)\s+(?P<code>TS\d+):\s*(?P<msg>.+)$"
)
_GO_VET_RE = re.compile(r"^(?P<file>.+?):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<msg>.+)$")
_GENERIC_LINE_RE = re.compile(
    r"^(?P<file>[^:\s][^:]*?):(?P<line>\d+)(?::(?P<col>\d+))?:\s*"
    r"(?:(?P<sev>error|warning|warn|info|note)\s*[:\-]\s*)?"
    r"(?:(?P<code>[A-Za-z][A-Za-z0-9_.-]{1,24})\s*[:\-]\s*)?"
    r"(?P<msg>.+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Diagnostic:
    """One compact diagnostic finding on an edited workspace file."""

    file: str
    line: int
    severity: DiagnosticSeverity
    source: str
    message: str
    col: int | None = None
    end_line: int | None = None
    code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        msg = self.message.strip()
        if len(msg) > _MAX_MESSAGE_CHARS:
            msg = msg[: _MAX_MESSAGE_CHARS - 1] + "…"
        out: dict[str, Any] = {
            "file": self.file,
            "line": self.line,
            "severity": self.severity,
            "source": self.source,
            "message": msg,
        }
        if self.col is not None:
            out["col"] = self.col
        if self.end_line is not None and self.end_line != self.line:
            out["end_line"] = self.end_line
        if self.code:
            out["code"] = self.code
        return out


@dataclass(frozen=True)
class DiagnosticsReport:
    """Aggregated diagnostics across one write/edit/patch tool call."""

    items: tuple[Diagnostic, ...] = ()
    truncated: bool = False
    sources: tuple[str, ...] = ()
    elapsed_ms: int = 0

    def summary(self) -> str:
        errors = sum(1 for item in self.items if item.severity == "error")
        warnings = sum(1 for item in self.items if item.severity == "warning")
        infos = sum(1 for item in self.items if item.severity == "info")
        parts: list[str] = []
        if errors or not (warnings or infos):
            parts.append(f"{errors} {'error' if errors == 1 else 'errors'}")
        if warnings:
            parts.append(f"{warnings} {'warning' if warnings == 1 else 'warnings'}")
        if infos:
            parts.append(f"{infos} info")
        meta = (
            ", ".join([*self.sources, f"{self.elapsed_ms}ms"])
            if self.sources
            else f"{self.elapsed_ms}ms"
        )
        suffix = ", truncated" if self.truncated else ""
        return f"{', '.join(parts)} ({meta}{suffix})"


def _normalize_severity(
    raw: str | None, default: DiagnosticSeverity = "error"
) -> DiagnosticSeverity:
    if not raw:
        return default
    low = raw.strip().lower()
    if low in ("error", "fatal", "err"):
        return "error"
    if low in ("warning", "warn"):
        return "warning"
    if low in ("info", "information", "note", "hint"):
        return "info"
    return default


def _normalize_reported_path(reported: str, fallback_rel: str, workspace_root: Path) -> str:
    cleaned = reported.strip().replace("\\", "/")
    if not cleaned:
        return fallback_rel
    p = Path(cleaned)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(workspace_root.resolve()).as_posix()
        except ValueError:
            return fallback_rel
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or fallback_rel


def _same_file(reported: str, rel_path: str, workspace_root: Path) -> bool:
    norm = _normalize_reported_path(reported, "", workspace_root)
    if not norm:
        return False
    return norm == rel_path or norm.endswith("/" + rel_path) or rel_path.endswith("/" + norm)


def _offset_to_line_col(source: str, byte_offset: int) -> tuple[int, int]:
    """Convert a UTF-8 byte offset (used by Biome spans) to 1-based (line, col)."""
    raw = source.encode("utf-8", errors="replace")[: max(0, byte_offset)]
    prefix = raw.decode("utf-8", errors="replace")
    line = prefix.count("\n") + 1
    last_nl = prefix.rfind("\n")
    col = len(prefix) + 1 if last_nl == -1 else len(prefix) - last_nl
    return line, max(1, col)


def _ruff_severity(code: str | None) -> DiagnosticSeverity:
    if code is None or code in _RUFF_SYNTAX_CODES or code in _RUFF_HARD_ERROR_CODES:
        return "error"
    if code.startswith("E9"):
        return "error"
    return "warning"


def parse_ruff_json(
    output: str,
    *,
    rel_path: str,
    workspace_root: Path,
    source_name: str = "ruff",
) -> list[Diagnostic]:
    """Parse ``ruff check --output-format json`` output."""
    text = output.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[Diagnostic] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        loc = entry.get("location")
        row = loc.get("row") if isinstance(loc, dict) else None
        col = loc.get("column") if isinstance(loc, dict) else None
        end_loc = entry.get("end_location")
        end_row = end_loc.get("row") if isinstance(end_loc, dict) else None
        msg = entry.get("message")
        if not isinstance(msg, str) or not msg.strip():
            continue
        code_raw = entry.get("code")
        code = str(code_raw) if isinstance(code_raw, str) and code_raw.strip() else None
        filename = str(entry.get("filename") or "")
        out.append(
            Diagnostic(
                file=_normalize_reported_path(filename, rel_path, workspace_root),
                line=max(1, int(row)) if isinstance(row, int) else 1,
                col=max(1, int(col)) if isinstance(col, int) and col > 0 else None,
                end_line=max(1, int(end_row)) if isinstance(end_row, int) and end_row > 0 else None,
                severity=_ruff_severity(code),
                code=code,
                source=source_name,
                message=msg,
            )
        )
    return out


def parse_eslint_json(
    output: str,
    *,
    rel_path: str,
    workspace_root: Path,
    source_name: str = "eslint",
) -> list[Diagnostic]:
    """Parse ``eslint --format json`` output."""
    text = output.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[Diagnostic] = []
    for file_entry in parsed:
        if not isinstance(file_entry, dict):
            continue
        file_path = _normalize_reported_path(
            str(file_entry.get("filePath") or ""), rel_path, workspace_root
        )
        messages = file_entry.get("messages")
        if not isinstance(messages, list):
            continue
        for item in messages:
            if not isinstance(item, dict):
                continue
            msg = item.get("message")
            if not isinstance(msg, str) or not msg.strip():
                continue
            sev_num = item.get("severity")
            sev: DiagnosticSeverity = "error" if sev_num == 2 else "warning"
            line = item.get("line")
            col = item.get("column")
            end_line = item.get("endLine")
            rule = item.get("ruleId")
            out.append(
                Diagnostic(
                    file=file_path,
                    line=max(1, int(line)) if isinstance(line, int) else 1,
                    col=max(1, int(col)) if isinstance(col, int) and col > 0 else None,
                    end_line=(
                        max(1, int(end_line))
                        if isinstance(end_line, int) and end_line > 0
                        else None
                    ),
                    severity=sev,
                    code=str(rule) if isinstance(rule, str) and rule.strip() else None,
                    source=source_name,
                    message=msg,
                )
            )
    return out


def parse_biome_json(
    output: str,
    *,
    rel_path: str,
    workspace_root: Path,
    source_text: str = "",
    source_name: str = "biome",
) -> list[Diagnostic]:
    """Parse ``biome check --reporter=json`` output."""
    text = output.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    raw_diags = parsed.get("diagnostics")
    if not isinstance(raw_diags, list):
        return []
    out: list[Diagnostic] = []
    for entry in raw_diags:
        if not isinstance(entry, dict):
            continue
        msg = entry.get("description")
        if not isinstance(msg, str) or not msg.strip():
            msg_parts = entry.get("message")
            if isinstance(msg_parts, list):
                msg = "".join(
                    str(part.get("content", "")) for part in msg_parts if isinstance(part, dict)
                ).strip()
        if not isinstance(msg, str) or not msg.strip():
            continue
        sev = _normalize_severity(
            str(entry.get("severity")) if entry.get("severity") is not None else None,
            default="warning",
        )
        cat = entry.get("category")
        code = str(cat) if isinstance(cat, str) and cat.strip() else None
        loc = entry.get("location")
        file_path = rel_path
        line = 1
        col: int | None = None
        if isinstance(loc, dict):
            path_obj = loc.get("path")
            if isinstance(path_obj, dict) and isinstance(path_obj.get("file"), str):
                file_path = _normalize_reported_path(path_obj["file"], rel_path, workspace_root)
            elif isinstance(path_obj, str):
                file_path = _normalize_reported_path(path_obj, rel_path, workspace_root)
            span = loc.get("span")
            code_text = loc.get("sourceCode")
            basis = code_text if isinstance(code_text, str) else source_text
            if isinstance(span, list) and span and isinstance(span[0], int) and basis:
                line, col = _offset_to_line_col(basis, span[0])
        out.append(
            Diagnostic(
                file=file_path,
                line=line,
                col=col,
                severity=sev,
                code=code,
                source=source_name,
                message=msg,
            )
        )
    return out


def parse_tsc(
    output: str,
    *,
    rel_path: str,
    workspace_root: Path,
    source_name: str = "tsc",
) -> list[Diagnostic]:
    """Parse ``tsc --noEmit`` diagnostic lines, keeping hits for ``rel_path``."""
    out: list[Diagnostic] = []
    for raw_line in output.splitlines():
        line_str = raw_line.strip()
        match = _TSC_PAREN_RE.match(line_str) or _TSC_COLON_RE.match(line_str)
        if not match:
            continue
        reported = match.group("file")
        if not _same_file(reported, rel_path, workspace_root):
            continue
        out.append(
            Diagnostic(
                file=_normalize_reported_path(reported, rel_path, workspace_root),
                line=max(1, int(match.group("line"))),
                col=max(1, int(match.group("col"))),
                severity=_normalize_severity(match.group("sev"), default="error"),
                code=match.group("code"),
                source=source_name,
                message=match.group("msg").strip(),
            )
        )
    return out


def parse_go_vet(
    output: str,
    *,
    rel_path: str,
    workspace_root: Path,
    source_name: str = "go-vet",
) -> list[Diagnostic]:
    """Parse ``go vet`` stderr lines, keeping hits for ``rel_path``."""
    out: list[Diagnostic] = []
    for raw_line in output.splitlines():
        line_str = raw_line.strip()
        if not line_str or line_str.startswith("#"):
            continue
        match = _GO_VET_RE.match(line_str)
        if not match:
            continue
        reported = match.group("file")
        if not _same_file(reported, rel_path, workspace_root):
            continue
        col_raw = match.group("col")
        out.append(
            Diagnostic(
                file=_normalize_reported_path(reported, rel_path, workspace_root),
                line=max(1, int(match.group("line"))),
                col=max(1, int(col_raw)) if col_raw else None,
                severity="error",
                source=source_name,
                message=match.group("msg").strip(),
            )
        )
    return out


def parse_generic_line(
    output: str,
    *,
    rel_path: str,
    workspace_root: Path,
    source_name: str,
) -> list[Diagnostic]:
    """Parse ``file:line[:col]: [severity:] [code:] message`` output."""
    out: list[Diagnostic] = []
    for raw_line in output.splitlines():
        line_str = raw_line.strip()
        if not line_str:
            continue
        match = _GENERIC_LINE_RE.match(line_str)
        if not match:
            continue
        reported = match.group("file")
        if not _same_file(reported, rel_path, workspace_root):
            continue
        col_raw = match.group("col")
        code_raw = match.group("code")
        out.append(
            Diagnostic(
                file=_normalize_reported_path(reported, rel_path, workspace_root),
                line=max(1, int(match.group("line"))),
                col=max(1, int(col_raw)) if col_raw else None,
                severity=_normalize_severity(match.group("sev"), default="error"),
                code=code_raw.strip() if code_raw else None,
                source=source_name,
                message=match.group("msg").strip(),
            )
        )
    return out


def parse_checker_output(
    parser: DiagnosticParserName,
    *,
    stdout: str,
    stderr: str,
    rel_path: str,
    workspace_root: Path,
    source_name: str,
    source_text: str = "",
) -> list[Diagnostic]:
    """Dispatch CLI checker output to the configured parser."""
    if parser == "ruff_json":
        return parse_ruff_json(
            stdout, rel_path=rel_path, workspace_root=workspace_root, source_name=source_name
        )
    if parser == "eslint_json":
        return parse_eslint_json(
            stdout, rel_path=rel_path, workspace_root=workspace_root, source_name=source_name
        )
    if parser == "biome_json":
        return parse_biome_json(
            stdout,
            rel_path=rel_path,
            workspace_root=workspace_root,
            source_text=source_text,
            source_name=source_name,
        )
    combined = "\n".join(part for part in (stdout, stderr) if part)
    if parser == "tsc":
        return parse_tsc(
            combined, rel_path=rel_path, workspace_root=workspace_root, source_name=source_name
        )
    if parser == "go_vet":
        return parse_go_vet(
            combined, rel_path=rel_path, workspace_root=workspace_root, source_name=source_name
        )
    return parse_generic_line(
        combined, rel_path=rel_path, workspace_root=workspace_root, source_name=source_name
    )


def check_builtin_syntax(rel_path: str, text: str) -> list[Diagnostic]:
    """In-process syntax checks (<5ms, zero subprocesses) for Python, JSON, and YAML."""
    ext = Path(rel_path).suffix.lower()
    if ext in (".py", ".pyi"):
        try:
            ast.parse(text, filename=rel_path)
        except SyntaxError as exc:
            line = max(1, int(exc.lineno)) if exc.lineno else 1
            col = int(exc.offset) if exc.offset and exc.offset > 0 else None
            end_line = int(exc.end_lineno) if exc.end_lineno and exc.end_lineno > 0 else None
            return [
                Diagnostic(
                    file=rel_path,
                    line=line,
                    col=col,
                    end_line=end_line,
                    severity="error",
                    code=type(exc).__name__,
                    source="python-ast",
                    message=exc.msg or str(exc),
                )
            ]
        return []
    if ext == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return [
                Diagnostic(
                    file=rel_path,
                    line=max(1, exc.lineno),
                    col=max(1, exc.colno),
                    severity="error",
                    code="JSONDecodeError",
                    source="json",
                    message=exc.msg,
                )
            ]
        return []
    if ext in (".yaml", ".yml"):
        try:
            # Exhaust generator so multi-document YAML (with `---`) validates completely.
            for _ in yaml.safe_load_all(text):
                pass
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            line = max(1, int(mark.line) + 1) if mark is not None else 1
            col = max(1, int(mark.column) + 1) if mark is not None else None
            problem = getattr(exc, "problem", None)
            msg = str(problem) if problem else str(exc)
            return [
                Diagnostic(
                    file=rel_path,
                    line=line,
                    col=col,
                    severity="error",
                    code=type(exc).__name__,
                    source="yaml",
                    message=msg,
                )
            ]
        return []
    return []


def _is_internal_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    return bool(parts) and parts[0] == ".monkeybot"


def _read_text_if_checkable(fp: Path) -> str | None:
    try:
        if not fp.is_file():
            return None
        if fp.stat().st_size > _MAX_FILE_BYTES:
            return None
        raw = fp.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _run_checker_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: float,
    cancel: FsCancel | None,
) -> tuple[str, str] | None:
    """Run one CLI checker subprocess with bounded timeout and FsCancel teardown."""
    if cancel is not None and cancel.cancelled():
        raise FsCancelledError()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(cwd),
        )
    except OSError as exc:
        logger.debug("diagnostic checker failed to launch cmd=%s err=%s", cmd[0], exc)
        return None
    try:
        if cancel is not None:
            cancel.attach(proc)
        try:
            stdout, stderr = proc.communicate(timeout=max(0.05, timeout_s))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            logger.debug("diagnostic checker timed out cmd=%s timeout_s=%.2f", cmd[0], timeout_s)
            return None
        if cancel is not None and cancel.cancelled():
            raise FsCancelledError()
        return stdout, stderr
    finally:
        if cancel is not None:
            cancel.detach(proc)


def _has_any_marker(root: Path, markers: Sequence[str]) -> bool:
    return any((root / name).is_file() for name in markers)


def _render_command(
    template: Sequence[str],
    *,
    rel_path: str,
    abs_path: Path,
) -> list[str]:
    parent = Path(rel_path).parent.as_posix()
    rel_dir = "." if parent in ("", ".") else f"./{parent}"
    return [
        token.replace("{file}", rel_path)
        .replace("{abs_file}", str(abs_path))
        .replace("{dir}", rel_dir)
        for token in template
    ]


def _dedupe_and_filter(
    diagnostics: Sequence[Diagnostic],
    *,
    allowed_severities: frozenset[str],
    max_diagnostics: int,
) -> tuple[tuple[Diagnostic, ...], bool]:
    # Suppress redundant ruff syntax diagnostics when python-ast already flagged that file.
    python_ast_files = {d.file for d in diagnostics if d.source == "python-ast"}
    seen: set[tuple[str, int, str | None, str]] = set()
    kept: list[Diagnostic] = []
    for diag in diagnostics:
        if diag.severity not in allowed_severities:
            continue
        if (
            diag.source == "ruff"
            and diag.file in python_ast_files
            and (diag.code is None or diag.code in _RUFF_SYNTAX_CODES)
        ):
            continue
        key = (diag.file, diag.line, diag.code, diag.message.strip())
        if key in seen:
            continue
        seen.add(key)
        kept.append(diag)
    kept.sort(key=lambda d: (_SEVERITY_RANK.get(d.severity, 9), d.file, d.line, d.col or 0))
    truncated = len(kept) > max_diagnostics
    return tuple(kept[:max_diagnostics]), truncated


class DiagnosticsService:
    """Runs fast post-edit syntax and CLI linter checks on edited workspace files."""

    def __init__(
        self,
        config: DiagnosticsConfig,
        *,
        sandbox_enabled: bool = False,
    ) -> None:
        self._config = config
        self._sandbox_enabled = sandbox_enabled
        self._which_cache: dict[str, str | None] = {}

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    def _which(self, binary: str) -> str | None:
        if binary not in self._which_cache:
            self._which_cache[binary] = shutil.which(binary)
        return self._which_cache[binary]

    def _auto_checkers_for(
        self, ext: str, repo_root: Path, *, sandbox_enabled: bool
    ) -> list[DiagnosticsCheckerConfig]:
        if not self._config.cli_checkers or sandbox_enabled:
            return []
        checkers: list[DiagnosticsCheckerConfig] = []
        if ext in (".py", ".pyi"):
            if self._which("ruff"):
                checkers.append(
                    DiagnosticsCheckerConfig(
                        name="ruff",
                        extensions=(".py", ".pyi"),
                        command=("ruff", "check", "--no-fix", "--output-format", "json", "{file}"),
                        parser="ruff_json",
                        timeout_s=self._config.timeout_s,
                    )
                )
        elif ext in _JS_TS_EXTENSIONS:
            if _has_any_marker(repo_root, _BIOME_MARKERS) and self._which("biome"):
                checkers.append(
                    DiagnosticsCheckerConfig(
                        name="biome",
                        extensions=tuple(sorted(_JS_TS_EXTENSIONS)),
                        command=("biome", "check", "--reporter=json", "{file}"),
                        parser="biome_json",
                        timeout_s=self._config.timeout_s,
                    )
                )
            elif _has_any_marker(repo_root, _ESLINT_MARKERS) and self._which("eslint"):
                checkers.append(
                    DiagnosticsCheckerConfig(
                        name="eslint",
                        extensions=tuple(sorted(_JS_TS_EXTENSIONS)),
                        command=("eslint", "--format", "json", "{file}"),
                        parser="eslint_json",
                        timeout_s=self._config.timeout_s,
                    )
                )
        elif ext == ".go" and (repo_root / "go.mod").is_file() and self._which("go"):
            checkers.append(
                DiagnosticsCheckerConfig(
                    name="go-vet",
                    extensions=(".go",),
                    command=("go", "vet", "{dir}"),
                    parser="go_vet",
                    timeout_s=self._config.timeout_s,
                )
            )
        return checkers

    def _checkers_for(
        self, ext: str, repo_root: Path, *, sandbox_enabled: bool
    ) -> list[DiagnosticsCheckerConfig]:
        if sandbox_enabled:
            return []
        custom = [c for c in self._config.custom_checkers if ext in c.extensions]
        auto = self._auto_checkers_for(ext, repo_root, sandbox_enabled=sandbox_enabled)
        seen_names = {c.name for c in custom}
        return custom + [c for c in auto if c.name not in seen_names]

    def check_files_sync(
        self,
        paths: Sequence[str],
        *,
        workspace: WorkspaceFileService,
        cancel: FsCancel | None = None,
        sandbox_enabled: bool | None = None,
    ) -> DiagnosticsReport:
        """Synchronous implementation; call via :meth:`check_files` from async code."""
        if not self._config.enabled or not paths:
            return DiagnosticsReport()
        effective_sandbox = self._sandbox_enabled if sandbox_enabled is None else sandbox_enabled
        started = time.monotonic()
        deadline = started + self._config.total_timeout_s
        repo_root = workspace.repo_root
        all_diags: list[Diagnostic] = []
        sources_seen: list[str] = []

        unique_paths = list(dict.fromkeys(p for p in paths if p and p.strip()))
        for raw_path in unique_paths:
            if time.monotonic() >= deadline:
                logger.debug("diagnostics total timeout reached before %s", raw_path)
                break
            try:
                fp = workspace.resolve_read_path(raw_path)
            except WorkspaceError:
                continue
            rel_path = workspace.repo_rel(fp)
            if Path(rel_path).is_absolute() or _is_internal_path(rel_path):
                continue
            text = _read_text_if_checkable(fp)
            if text is None:
                continue

            if self._config.builtin_syntax:
                builtin = check_builtin_syntax(rel_path, text)
                if builtin:
                    all_diags.extend(builtin)
                    for d in builtin:
                        if d.source not in sources_seen:
                            sources_seen.append(d.source)

            ext = fp.suffix.lower()
            for checker in self._checkers_for(ext, repo_root, sandbox_enabled=effective_sandbox):
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                binary = checker.command[0]
                if not Path(binary).is_absolute() and self._which(binary) is None:
                    continue
                cmd = _render_command(checker.command, rel_path=rel_path, abs_path=fp)
                per_call_timeout = min(checker.timeout_s, self._config.timeout_s, remaining)
                res = _run_checker_subprocess(
                    cmd, cwd=repo_root, timeout_s=per_call_timeout, cancel=cancel
                )
                if res is None:
                    continue
                stdout, stderr = res
                parsed = parse_checker_output(
                    checker.parser,
                    stdout=stdout,
                    stderr=stderr,
                    rel_path=rel_path,
                    workspace_root=repo_root,
                    source_name=checker.name,
                    source_text=text,
                )
                if parsed:
                    all_diags.extend(parsed)
                    if checker.name not in sources_seen:
                        sources_seen.append(checker.name)

        allowed = frozenset(self._config.severities)
        items, truncated = _dedupe_and_filter(
            all_diags,
            allowed_severities=allowed,
            max_diagnostics=self._config.max_diagnostics,
        )
        # Keep only sources that contributed to the surviving diagnostics.
        active_sources = tuple(s for s in sources_seen if any(d.source == s for d in items))
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return DiagnosticsReport(
            items=items,
            truncated=truncated,
            sources=active_sources,
            elapsed_ms=elapsed_ms,
        )

    async def check_files(
        self,
        paths: Sequence[str],
        *,
        workspace: WorkspaceFileService,
        cancel: FsCancel | None = None,
        sandbox_enabled: bool | None = None,
    ) -> DiagnosticsReport:
        """Run fast post-edit checks off the event loop (fail-open)."""
        if not self._config.enabled or not paths:
            return DiagnosticsReport()
        try:
            return await run_fs(
                self.check_files_sync,
                list(paths),
                workspace=workspace,
                cancel=cancel,
                sandbox_enabled=sandbox_enabled,
            )
        except FsCancelledError:
            raise
        except Exception:
            logger.debug("post-edit diagnostics failed (ignored)", exc_info=True)
            return DiagnosticsReport()
