#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

BASELINE_FILENAME = ".comment-ratchet.json"
EXCLUDED_PREFIXES: tuple[str, ...] = ("regression/fixtures/workspaces/",)
CONTEXT_LINES = 3

RUNTIME_DOCSTRING_DECORATOR_ATTRS: frozenset[str] = frozenset(
    {"tool", "resource", "prompt", "command", "callback"}
)

CODING_COOKIE_RE = re.compile(r"^#.*?coding[:=][ \t]*[-_.a-zA-Z0-9]+")
DIRECTIVE_COMMENT_RE = re.compile(
    r"^(?:"
    r"type:\s*ignore(?:\[[^\]]*\])?(?:\s|$)"
    r"|noqa(?:\s*:|\s|$)"
    r"|pragma:\s*\S"
    r"|ruff:\s*\S"
    r"|mypy:\s*\S"
    r"|pyright:\s*\S"
    r"|fmt:\s*\S"
    r"|isort:\s*\S"
    r"|nosec(?:\s*:|\s|$)"
    r"|bandit:\s*\S"
    r")",
    re.IGNORECASE,
)

FindingKind = Literal["comment", "docstring"]


class RatchetEntry(TypedDict):
    comments: int
    comment_lines: int
    docstrings: int
    docstring_lines: int


class DumpEntry(TypedDict):
    file: str
    kind: FindingKind
    startLine: int
    endLine: int
    raw: str
    contextBefore: str
    contextAfter: str


@dataclass(frozen=True, slots=True)
class Finding:
    kind: FindingKind
    start_line: int
    end_line: int
    raw: str
    context_before: str
    context_after: str


@dataclass(frozen=True, slots=True)
class FileScanResult:
    comments: int
    comment_lines: int
    docstrings: int
    docstring_lines: int
    sheddable_lines: int
    findings: tuple[Finding, ...]

    def to_ratchet_entry(self) -> RatchetEntry:
        return {
            "comments": self.comments,
            "comment_lines": self.comment_lines,
            "docstrings": self.docstrings,
            "docstring_lines": self.docstring_lines,
        }

    def is_clean(self) -> bool:
        return (
            self.comments == 0
            and self.comment_lines == 0
            and self.docstrings == 0
            and self.docstring_lines == 0
        )


def to_posix_relpath(path: Path, root: Path) -> str | None:
    resolved_root = root.resolve()
    resolved_path = path.resolve() if path.is_absolute() else (resolved_root / path).resolve()
    try:
        rel = resolved_path.relative_to(resolved_root)
    except ValueError:
        return None
    return rel.as_posix()


def normalize_prefix(raw_prefix: str) -> str:
    cleaned = raw_prefix.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def matches_prefix(rel_path: str, prefix: str) -> bool:
    if not prefix:
        return True
    return rel_path == prefix or rel_path.startswith(f"{prefix}/")


def is_excluded_path(rel_path: str) -> bool:
    posix = rel_path.replace("\\", "/").lstrip("./")
    return any(posix.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def resolve_repo_root(explicit_root: str | None) -> Path:
    if explicit_root is not None:
        return Path(explicit_root).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return Path(__file__).resolve().parents[1]


def list_repo_python_files(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    files: list[str] = []
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        rel_path = raw_entry.decode("utf-8", errors="surrogateescape").replace("\\", "/")
        if not rel_path.endswith(".py"):
            continue
        if is_excluded_path(rel_path):
            continue
        full_path = root / rel_path
        if not full_path.exists() or full_path.is_symlink() or not full_path.is_file():
            continue
        files.append(rel_path)
    files.sort()
    return files


def resolve_target_files(root: Path, explicit_files: list[str]) -> tuple[list[str], bool]:
    if not explicit_files:
        return list_repo_python_files(root), True
    selected: set[str] = set()
    for raw in explicit_files:
        rel_path = to_posix_relpath(Path(raw), root)
        if rel_path is None:
            continue
        if not rel_path.endswith(".py"):
            continue
        if is_excluded_path(rel_path):
            continue
        full_path = root / rel_path
        if not full_path.exists() or full_path.is_symlink() or not full_path.is_file():
            continue
        selected.add(rel_path)
    return sorted(selected), False


def is_allowed_comment(raw: str, start_line: int, start_col: int) -> bool:
    if start_line == 1 and start_col == 0 and raw.startswith("#!"):
        return True
    if start_line in (1, 2) and CODING_COOKIE_RE.match(raw):
        return True
    body = raw[1:].lstrip()
    return DIRECTIVE_COMMENT_RE.match(body) is not None


def _is_runtime_docstring_decorator(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return isinstance(target, ast.Attribute) and target.attr in RUNTIME_DOCSTRING_DECORATOR_ATTRS


def _module_reads_own_doc(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__doc__" and isinstance(node.ctx, ast.Load):
            return True
    return False


def _first_docstring_expr(body: list[ast.stmt]) -> ast.Expr | None:
    if not body:
        return None
    first = body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        return first
    return None


def _slice_ast_source(lines: list[str], node: ast.AST) -> str:
    start_line = getattr(node, "lineno", 1)
    end_line = getattr(node, "end_lineno", start_line) or start_line
    start_col = getattr(node, "col_offset", 0)
    end_col = getattr(node, "end_col_offset", None)
    if start_line == end_line:
        line_bytes = lines[start_line - 1].encode("utf-8")
        if end_col is None:
            return line_bytes[start_col:].decode("utf-8", errors="replace")
        return line_bytes[start_col:end_col].decode("utf-8", errors="replace")
    parts: list[str] = []
    first_bytes = lines[start_line - 1].encode("utf-8")
    parts.append(first_bytes[start_col:].decode("utf-8", errors="replace"))
    for idx in range(start_line, end_line - 1):
        parts.append(lines[idx])
    last_bytes = lines[end_line - 1].encode("utf-8")
    if end_col is None:
        parts.append(last_bytes.decode("utf-8", errors="replace"))
    else:
        parts.append(last_bytes[:end_col].decode("utf-8", errors="replace"))
    return "\n".join(parts)


def _byte_offset_to_char_index(line: str, byte_offset: int) -> int:
    return len(line.encode("utf-8")[:byte_offset].decode("utf-8", errors="replace"))


def _context_window(lines: list[str], start_line: int, end_line: int) -> tuple[str, str]:
    before = "\n".join(lines[max(0, start_line - 1 - CONTEXT_LINES) : start_line - 1])
    after = "\n".join(lines[end_line : min(len(lines), end_line + CONTEXT_LINES)])
    return before, after


def _is_sheddable_line(line: str, intervals: list[tuple[int, int]]) -> bool:
    chars = list(line)
    for start_col, end_col in intervals:
        lo = max(0, start_col)
        hi = min(len(chars), end_col)
        for idx in range(lo, hi):
            chars[idx] = " "
    return "".join(chars).strip() == ""


def read_python_source(path: Path) -> str:
    raw_bytes = path.read_bytes()
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw_bytes).readline)
    except (SyntaxError, LookupError):
        encoding = "utf-8"
    return raw_bytes.decode(encoding, errors="replace")


def scan_source(source: str, filename: str = "<string>") -> FileScanResult:
    lines = source.splitlines()
    findings: list[Finding] = []
    intervals_by_line: dict[int, list[tuple[int, int]]] = {}

    comment_count = 0
    full_comment_lines: set[int] = set()

    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        start_line, start_col = token.start
        end_line, end_col = token.end
        raw = token.string
        if is_allowed_comment(raw, start_line, start_col):
            continue
        comment_count += 1
        line_text = lines[start_line - 1] if 1 <= start_line <= len(lines) else ""
        if line_text[:start_col].strip() == "":
            full_comment_lines.add(start_line)
        intervals_by_line.setdefault(start_line, []).append((start_col, end_col))
        before, after = _context_window(lines, start_line, end_line)
        findings.append(
            Finding(
                kind="comment",
                start_line=start_line,
                end_line=end_line,
                raw=raw,
                context_before=before,
                context_after=after,
            )
        )

    tree = ast.parse(source, filename=filename)
    module_uses_doc = _module_reads_own_doc(tree)

    docstring_count = 0
    docstring_line_numbers: set[int] = set()

    def visit_block(
        node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        nonlocal docstring_count
        exempt = False
        if isinstance(node, ast.Module):
            exempt = module_uses_doc
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            exempt = any(_is_runtime_docstring_decorator(d) for d in node.decorator_list)

        doc_expr = _first_docstring_expr(node.body)
        if doc_expr is not None and not exempt:
            start_line = doc_expr.lineno
            end_line = doc_expr.end_lineno or start_line
            raw = _slice_ast_source(lines, doc_expr)
            before, after = _context_window(lines, start_line, end_line)
            docstring_count += 1
            for line_num in range(start_line, end_line + 1):
                docstring_line_numbers.add(line_num)
                line_text = lines[line_num - 1] if 1 <= line_num <= len(lines) else ""
                if line_num == start_line:
                    col_start = _byte_offset_to_char_index(line_text, doc_expr.col_offset)
                else:
                    col_start = 0
                if line_num == end_line and doc_expr.end_col_offset is not None:
                    col_end = _byte_offset_to_char_index(line_text, doc_expr.end_col_offset)
                else:
                    col_end = len(line_text)
                intervals_by_line.setdefault(line_num, []).append((col_start, col_end))
            findings.append(
                Finding(
                    kind="docstring",
                    start_line=start_line,
                    end_line=end_line,
                    raw=raw,
                    context_before=before,
                    context_after=after,
                )
            )

    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            visit_block(node)

    findings.sort(key=lambda item: (item.start_line, item.end_line, item.kind))

    sheddable_lines = 0
    for line_num, intervals in intervals_by_line.items():
        if 1 <= line_num <= len(lines) and _is_sheddable_line(lines[line_num - 1], intervals):
            sheddable_lines += 1

    return FileScanResult(
        comments=comment_count,
        comment_lines=len(full_comment_lines),
        docstrings=docstring_count,
        docstring_lines=len(docstring_line_numbers),
        sheddable_lines=sheddable_lines,
        findings=tuple(findings),
    )


def scan_files(root: Path, rel_paths: list[str]) -> dict[str, FileScanResult]:
    results: dict[str, FileScanResult] = {}
    for rel_path in rel_paths:
        source = read_python_source(root / rel_path)
        results[rel_path] = scan_source(source, filename=rel_path)
    return results


def read_baseline(root: Path) -> dict[str, RatchetEntry]:
    baseline_path = root / BASELINE_FILENAME
    if not baseline_path.exists():
        raise FileNotFoundError(
            f"Missing {BASELINE_FILENAME}. Run `uv run --no-sync python scripts/check_comments.py --init` first."
        )
    raw_data = json.loads(baseline_path.read_text(encoding="utf-8"))
    if not isinstance(raw_data, dict):
        raise ValueError(f"{BASELINE_FILENAME} must contain a JSON object.")
    baseline: dict[str, RatchetEntry] = {}
    for rel_path, entry in raw_data.items():
        if not isinstance(rel_path, str) or not isinstance(entry, dict):
            raise ValueError(f"Invalid entry in {BASELINE_FILENAME}: {rel_path!r}")
        baseline[rel_path] = {
            "comments": int(entry.get("comments", 0)),
            "comment_lines": int(entry.get("comment_lines", 0)),
            "docstrings": int(entry.get("docstrings", 0)),
            "docstring_lines": int(entry.get("docstring_lines", 0)),
        }
    return baseline


def write_baseline(root: Path, baseline: dict[str, RatchetEntry]) -> None:
    sorted_baseline = {key: baseline[key] for key in sorted(baseline)}
    payload = json.dumps(sorted_baseline, indent=2) + "\n"
    (root / BASELINE_FILENAME).write_text(payload, encoding="utf-8")


def _zero_entry() -> RatchetEntry:
    return {
        "comments": 0,
        "comment_lines": 0,
        "docstrings": 0,
        "docstring_lines": 0,
    }


def _exceeded_fields(actual: RatchetEntry, allowed: RatchetEntry) -> list[str]:
    fields: list[str] = []
    if actual["comments"] > allowed["comments"]:
        fields.append(f"comments {actual['comments']} > {allowed['comments']}")
    if actual["comment_lines"] > allowed["comment_lines"]:
        fields.append(f"comment_lines {actual['comment_lines']} > {allowed['comment_lines']}")
    if actual["docstrings"] > allowed["docstrings"]:
        fields.append(f"docstrings {actual['docstrings']} > {allowed['docstrings']}")
    if actual["docstring_lines"] > allowed["docstring_lines"]:
        fields.append(f"docstring_lines {actual['docstring_lines']} > {allowed['docstring_lines']}")
    return fields


def _preview_raw(raw: str, max_len: int = 80) -> str:
    first_line = raw.splitlines()[0] if raw else ""
    if len(first_line) <= max_len:
        return first_line
    return f"{first_line[: max_len - 3]}..."


def run_init(root: Path) -> int:
    rel_paths = list_repo_python_files(root)
    scanned = scan_files(root, rel_paths)
    baseline: dict[str, RatchetEntry] = {}
    total_comments = 0
    total_comment_lines = 0
    total_docstrings = 0
    total_docstring_lines = 0

    for rel_path, result in scanned.items():
        if result.is_clean():
            continue
        baseline[rel_path] = result.to_ratchet_entry()
        total_comments += result.comments
        total_comment_lines += result.comment_lines
        total_docstrings += result.docstrings
        total_docstring_lines += result.docstring_lines

    write_baseline(root, baseline)
    print(
        f"Initialized {BASELINE_FILENAME}: {len(baseline)} files, "
        f"{total_comments} comments ({total_comment_lines} full lines), "
        f"{total_docstrings} docstrings ({total_docstring_lines} lines)."
    )
    return 0


def run_check(root: Path, explicit_files: list[str]) -> int:
    baseline = read_baseline(root)
    rel_paths, full_repo_mode = resolve_target_files(root, explicit_files)
    scanned = scan_files(root, rel_paths)

    violations: list[str] = []
    for rel_path, result in scanned.items():
        allowed = baseline.get(rel_path, _zero_entry())
        actual = result.to_ratchet_entry()
        exceeded = _exceeded_fields(actual, allowed)
        if not exceeded:
            continue
        violations.append(f"{rel_path}: ratchet exceeded ({', '.join(exceeded)})")
        for finding in result.findings:
            violations.append(
                f"  {rel_path}:{finding.start_line}: [{finding.kind}] {_preview_raw(finding.raw)}"
            )

    stale_entries: list[str] = []
    if full_repo_mode:
        scanned_set = set(scanned)
        for rel_path in sorted(baseline):
            if rel_path not in scanned_set:
                stale_entries.append(rel_path)

    if violations or stale_entries:
        if violations:
            print("Comment ratchet violations detected:", file=sys.stderr)
            for line in violations:
                print(line, file=sys.stderr)
        if stale_entries:
            print(
                f"Stale entries in {BASELINE_FILENAME} (deleted or excluded files):",
                file=sys.stderr,
            )
            for rel_path in stale_entries:
                print(f"  {rel_path}", file=sys.stderr)
            print(
                "Run `uv run --no-sync python scripts/check_comments.py --update` to prune deleted files.",
                file=sys.stderr,
            )
        print(
            "Explanatory comments and non-runtime docstrings are disallowed per AGENTS.md. "
            "Record durable architectural rationale in docs/architecture/decisions/ instead.",
            file=sys.stderr,
        )
        return 1

    return 0


def run_update(root: Path) -> int:
    baseline = read_baseline(root)
    rel_paths = list_repo_python_files(root)
    scanned = scan_files(root, rel_paths)

    violations: list[str] = []
    next_baseline: dict[str, RatchetEntry] = {}

    for rel_path, result in scanned.items():
        allowed = baseline.get(rel_path, _zero_entry())
        actual = result.to_ratchet_entry()
        exceeded = _exceeded_fields(actual, allowed)
        if exceeded:
            violations.append(f"{rel_path}: ratchet exceeded ({', '.join(exceeded)})")
            for finding in result.findings:
                violations.append(
                    f"  {rel_path}:{finding.start_line}: [{finding.kind}] {_preview_raw(finding.raw)}"
                )
            continue
        if not result.is_clean():
            next_baseline[rel_path] = actual

    if violations:
        print(
            f"Refusing to update {BASELINE_FILENAME}: upward drift detected.",
            file=sys.stderr,
        )
        for line in violations:
            print(line, file=sys.stderr)
        print(
            "Explanatory comments and non-runtime docstrings are disallowed per AGENTS.md. "
            "Record durable architectural rationale in docs/architecture/decisions/ instead.",
            file=sys.stderr,
        )
        return 1

    dropped_files = sum(1 for key in baseline if key not in next_baseline)
    lowered_files = sum(
        1
        for key, new_entry in next_baseline.items()
        if key in baseline and baseline[key] != new_entry
    )
    write_baseline(root, next_baseline)
    print(
        f"Updated {BASELINE_FILENAME}: {len(next_baseline)} files remaining "
        f"({dropped_files} dropped, {lowered_files} lowered)."
    )
    return 0


def _bucket_directory(rel_path: str, prefix: str) -> str:
    if prefix and rel_path == prefix:
        return rel_path
    parent = Path(rel_path).parent.as_posix()
    if parent == ".":
        return "."
    parts = parent.split("/")
    if not prefix:
        return "/".join(parts[:2])
    prefix_depth = len(prefix.split("/"))
    return "/".join(parts[: prefix_depth + 1])


def run_stats(root: Path, raw_prefix: str) -> int:
    prefix = normalize_prefix(raw_prefix)
    rel_paths = [p for p in list_repo_python_files(root) if matches_prefix(p, prefix)]
    scanned = scan_files(root, rel_paths)

    buckets: dict[str, list[int]] = {}
    totals = [0, 0, 0, 0, 0, 0]

    for rel_path, result in scanned.items():
        if result.is_clean():
            continue
        bucket = _bucket_directory(rel_path, prefix)
        bucket_counts = buckets.setdefault(bucket, [0, 0, 0, 0, 0, 0])
        values = [
            1,
            result.comments,
            result.comment_lines,
            result.docstrings,
            result.docstring_lines,
            result.sheddable_lines,
        ]
        for idx, value in enumerate(values):
            bucket_counts[idx] += value
            totals[idx] += value

    headers = (
        "Directory",
        "Files",
        "# Comments",
        "# Full Lines",
        "Docstrings",
        "Docstring Lines",
        "Sheddable Lines",
    )
    rows: list[tuple[str, int, int, int, int, int, int]] = [
        (bucket, vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])
        for bucket, vals in sorted(buckets.items())
    ]
    total_row = (
        "TOTAL",
        totals[0],
        totals[1],
        totals[2],
        totals[3],
        totals[4],
        totals[5],
    )

    dir_width = max(len(headers[0]), len(total_row[0]), *(len(r[0]) for r in rows)) if rows else 9
    col_widths = [
        max(len(headers[i]), len(str(total_row[i])), *(len(str(r[i])) for r in rows))
        if rows
        else len(headers[i])
        for i in range(1, 7)
    ]

    def format_row(values: tuple[object, ...]) -> str:
        first = str(values[0]).ljust(dir_width)
        rest = "  ".join(str(values[i]).rjust(col_widths[i - 1]) for i in range(1, 7))
        return f"{first}  {rest}"

    header_line = format_row(headers)
    separator = "-" * len(header_line)
    print(header_line)
    print(separator)
    for row in rows:
        print(format_row(row))
    print(separator)
    print(format_row(total_row))
    return 0


def run_dump(root: Path, raw_prefix: str) -> int:
    prefix = normalize_prefix(raw_prefix)
    rel_paths = [p for p in list_repo_python_files(root) if matches_prefix(p, prefix)]
    scanned = scan_files(root, rel_paths)

    entries: list[DumpEntry] = []
    for rel_path in sorted(scanned):
        for finding in scanned[rel_path].findings:
            entries.append(
                {
                    "file": rel_path,
                    "kind": finding.kind,
                    "startLine": finding.start_line,
                    "endLine": finding.end_line,
                    "raw": finding.raw,
                    "contextBefore": finding.context_before,
                    "contextAfter": finding.context_after,
                }
            )
    print(json.dumps(entries, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_comments.py",
        description="Enforce and ratchet Python code comments and non-runtime docstrings.",
    )
    parser.add_argument("--root", default=None, help="Repository root directory override.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--init",
        action="store_true",
        help="Generate initial sorted .comment-ratchet.json.",
    )
    mode.add_argument(
        "--update",
        action="store_true",
        help="Ratchet .comment-ratchet.json strictly downward.",
    )
    mode.add_argument(
        "--stats",
        nargs="?",
        const="",
        default=None,
        metavar="PATH_PREFIX",
        help="Print per-directory comment and docstring totals.",
    )
    mode.add_argument(
        "--dump",
        default=None,
        metavar="PATH_PREFIX",
        help="Dump non-directive comments and non-runtime docstrings as JSON.",
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Optional file paths to check against .comment-ratchet.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    has_mode = args.init or args.update or args.stats is not None or args.dump is not None
    if has_mode and args.files:
        parser.error("Positional file paths cannot be combined with mode flags.")

    root = resolve_repo_root(args.root)
    if args.init:
        return run_init(root)
    if args.update:
        return run_update(root)
    if args.stats is not None:
        return run_stats(root, args.stats)
    if args.dump is not None:
        return run_dump(root, args.dump)
    return run_check(root, args.files)


if __name__ == "__main__":
    raise SystemExit(main())
