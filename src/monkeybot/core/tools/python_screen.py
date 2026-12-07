"""AST screen of the Python a ``run_command`` call executes (``wsp.python_screen``).

Ported from wsp_harness's computation audit (MIT). The argv allowlist and
``deny_patterns`` only see the command line, so ``python -c "import subprocess;
subprocess.run(['rm', '-rf', 'x'])"`` passes them untouched. This inspector finds the
Python that will actually run, then parses it with :mod:`ast` and refuses calls that
leave the command policy (``wsp.python_screen.deny_calls``) and denied imports.

Sources it reads:
  * ``python -c CODE``
  * ``python script.py`` (resolved under the workspace root and ``cwd``)
  * ``python`` / ``python -`` fed by a heredoc, a here-string or ``< file`` inside a shell

Only executed code is judged: comments, strings and text that is only printed never
trigger a finding. ``python -m module`` is not screened. This is defence in depth,
not a sandbox: ``getattr`` tricks or native extensions can evade it, and the OS jail
around ``run_command`` stays the security boundary.
"""

from __future__ import annotations

import ast
import fnmatch
import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from monkeybot.core.context import TurnContext
from monkeybot.core.tools.inspector import (
    Decision,
    InspectorToolCall,
    StdinSource,
    UnscreenableScript,
    _strip_command_prefixes,
    shell_script_segments,
)

_PYTHON_NAME_RE = re.compile(r"^python(\d+(\.\d+)?)?$")
# Interpreter options that take a value (``-W ignore``, ``-X dev``).
_PY_VALUE_OPTS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
_DYNAMIC_IMPORTERS = frozenset({"__import__", "importlib.import_module"})
_DYNAMIC_EXEC = frozenset({"exec", "eval", "compile"})
_MAX_EXEC_NESTING = 3


@dataclass(frozen=True)
class Finding:
    """One problem in screened code. ``needs_review`` means the screen could not judge it."""

    kind: Literal["violation", "needs_review"]
    name: str
    line: int | None
    source: str


@dataclass(frozen=True)
class PythonSource:
    """Code a call will run, or why it could not be read (``code is None``)."""

    label: str
    code: str | None
    problem: str | None = None


def is_python_interpreter(argv: Sequence[str]) -> int | None:
    """Index of the Python interpreter in a prefix-stripped argv, or ``None``.

    Recognises ``python``, ``python3.12``, ``./python``, ``.venv/bin/python`` and
    ``uv run [opts] python``.
    """
    if not argv:
        return None
    if _PYTHON_NAME_RE.match(Path(argv[0]).name):
        return 0
    if Path(argv[0]).name == "uv" and len(argv) > 2 and argv[1] == "run":
        for i in range(2, len(argv)):
            if _PYTHON_NAME_RE.match(Path(argv[i]).name):
                return i
            if not argv[i].startswith("-"):
                return None
    return None


def _interpreter_target(args: Sequence[str]) -> tuple[str, str | None]:
    """What a Python argv runs: ``("code", CODE)``, ``("script", path)``,
    ``("module", name)`` or ``("stdin", None)``."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-c":
            return "code", args[i + 1] if i + 1 < len(args) else ""
        if arg == "-m":
            return "module", args[i + 1] if i + 1 < len(args) else ""
        if arg == "-":
            return "stdin", None
        if arg in _PY_VALUE_OPTS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return "script", arg
    return "stdin", None


def _read_script(
    rel: str, *, workspace_root: Path | None, cwd: str | None, max_bytes: int
) -> PythonSource | None:
    """Read a script the call names. ``None`` when it does not exist (Python fails itself)."""
    if workspace_root is None:
        return PythonSource(rel, None, "no workspace root to resolve the script against")
    root = workspace_root.resolve()
    base = (root / cwd) if cwd else root
    path = (base / rel).resolve()
    if path != root and root not in path.parents:
        return PythonSource(rel, None, "script is outside the workspace")
    if not path.is_file():
        return None
    if path.stat().st_size > max_bytes:
        return PythonSource(rel, None, f"script is larger than {max_bytes} bytes")
    try:
        return PythonSource(rel, path.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        return PythonSource(rel, None, f"cannot read script: {exc}")


def python_sources(
    args: dict[str, object],
    *,
    workspace_root: Path | None,
    max_script_bytes: int,
) -> list[PythonSource]:
    """Every piece of Python a ``run_command`` call will execute.

    Raises ``UnscreenableScript`` when the shell around it cannot be parsed.
    """
    inputs: list[StdinSource] = []
    lines = shell_script_segments(args, inputs=inputs)
    raw_cwd = args.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() else None

    def script(rel: str) -> PythonSource | None:
        return _read_script(rel, workspace_root=workspace_root, cwd=cwd, max_bytes=max_script_bytes)

    out: list[PythonSource] = []
    seen: set[tuple[str, str | None]] = set()

    def add(source: PythonSource | None) -> None:
        if source is None or (source.label, source.code) in seen:
            return
        seen.add((source.label, source.code))
        out.append(source)

    for line in lines:
        try:
            argv = _strip_command_prefixes(shlex.split(line))
        except ValueError:
            continue
        index = is_python_interpreter(argv)
        if index is None:
            continue
        kind, value = _interpreter_target(argv[index + 1 :])
        if kind == "code":
            add(PythonSource("python -c", value or ""))
        elif kind == "script" and value is not None:
            add(script(value))
        # ``module`` is not screened; ``stdin`` is covered by ``inputs`` below.
    for fed in inputs:
        index = is_python_interpreter(fed.owner)
        if index is None:
            continue
        kind, _value = _interpreter_target(fed.owner[index + 1 :])
        if kind != "stdin":
            continue  # stdin is data for a script or -c program, not code
        if fed.text is not None:
            add(PythonSource("python stdin", fed.text))
        elif fed.path is not None:
            add(script(fed.path))
    return out


def _matches(name: str, patterns: Iterable[str]) -> bool:
    """``os.exec*`` globs; a bare module pattern also covers its submodules."""
    for pattern in patterns:
        if fnmatch.fnmatchcase(name, pattern):
            return True
        if not pattern.endswith("*") and name.startswith(pattern + "."):
            return True
    return False


class _Screen(ast.NodeVisitor):
    def __init__(
        self, deny_calls: Sequence[str], deny_imports: Sequence[str], label: str, depth: int
    ) -> None:
        self.deny_calls = tuple(deny_calls)
        self.deny_imports = tuple(deny_imports)
        self.label = label
        self.depth = depth
        self.aliases: dict[str, str] = {}
        self.star_modules: list[str] = []
        self.findings: list[Finding] = []

    def collect_aliases(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.aliases[alias.asname] = alias.name
                    else:
                        head = alias.name.split(".", 1)[0]
                        self.aliases[head] = head
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    if alias.name == "*":
                        self.star_modules.append(node.module)
                    else:
                        self.aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def _resolve(self, node: ast.AST) -> list[str]:
        """Dotted names an expression may refer to (several when a star import is in play)."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return []
        tail = list(reversed(parts))
        if node.id in self.aliases:
            return [".".join([self.aliases[node.id], *tail])]
        names = [".".join([node.id, *tail])]
        names.extend(".".join([mod, node.id, *tail]) for mod in self.star_modules)
        return names

    def _add(self, kind: Literal["violation", "needs_review"], name: str, node: ast.AST) -> None:
        line = getattr(node, "lineno", None)
        finding = Finding(kind, name, line, self.label)
        if finding not in self.findings:
            self.findings.append(finding)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if _matches(alias.name, self.deny_imports):
                self._add("violation", f"import {alias.name}", node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module and not node.level:
            if _matches(node.module, self.deny_imports):
                self._add("violation", f"import {node.module}", node)
            for alias in node.names:
                full = f"{node.module}.{alias.name}"
                if alias.name != "*" and _matches(full, self.deny_calls):
                    self._add("violation", full, node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # A reference is enough (``run = subprocess.run``), not only a call.
        for name in self._resolve(node):
            if _matches(name, self.deny_calls):
                self._add("violation", name, node)
                return
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id not in self.aliases and not self.star_modules:
            return  # a plain local name; star imports may also bind it
        for name in self._resolve(node):
            if _matches(name, self.deny_calls):
                self._add("violation", name, node)
                return

    def visit_Call(self, node: ast.Call) -> None:
        names = self._resolve(node.func)
        first = node.args[0] if node.args else None
        literal = (
            first.value
            if isinstance(first, ast.Constant) and isinstance(first.value, str)
            else None
        )
        if any(n in _DYNAMIC_IMPORTERS for n in names):
            if literal is None:
                self._add("needs_review", f"{names[0]} with a computed module name", node)
            elif _matches(literal, self.deny_imports) or _matches(literal, self.deny_calls):
                self._add("violation", f"import {literal}", node)
        elif any(n in _DYNAMIC_EXEC for n in names) and first is not None:
            if literal is None or self.depth >= _MAX_EXEC_NESTING:
                self._add("needs_review", f"{names[0]} of computed code", node)
            else:
                self.findings.extend(
                    f
                    for f in screen_python(
                        literal,
                        self.deny_calls,
                        self.deny_imports,
                        label=self.label,
                        depth=self.depth + 1,
                    )
                    if f not in self.findings
                )
        self.generic_visit(node)


def screen_python(
    code: str,
    deny_calls: Sequence[str],
    deny_imports: Sequence[str],
    *,
    label: str = "python",
    depth: int = 0,
) -> list[Finding]:
    """Findings for ``code``: denied calls/imports, or what the screen could not judge."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError) as exc:
        return [Finding("needs_review", f"code that does not parse ({exc})", None, label)]
    screen = _Screen(deny_calls, deny_imports, label, depth)
    screen.collect_aliases(tree)
    screen.visit(tree)
    return screen.findings


def _where(finding: Finding) -> str:
    return f"{finding.source}, line {finding.line}" if finding.line else finding.source


class PythonScreenInspector:
    """Refuse ``run_command`` calls whose Python leaves the command policy.

    Always registered; a no-op unless the turn's pinned config has
    ``wsp.python_screen.enabled``.
    """

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        if call.name != "run_command" or ctx.config is None:
            return Decision(kind="allow")
        cfg = ctx.config.wsp.python_screen
        if not cfg.enabled:
            return Decision(kind="allow")
        unreadable: list[str] = []
        violations: list[Finding] = []
        try:
            sources = python_sources(
                call.args, workspace_root=ctx.workspace_root, max_script_bytes=cfg.max_script_bytes
            )
        except UnscreenableScript as exc:
            sources = []
            unreadable.append(f"the shell script uses {exc}")
        for source in sources:
            if source.code is None:
                unreadable.append(f"{source.label}: {source.problem}")
                continue
            for finding in screen_python(
                source.code, cfg.deny_calls, cfg.deny_imports, label=source.label
            ):
                if finding.kind == "violation":
                    violations.append(finding)
                else:
                    unreadable.append(f"{_where(finding)}: {finding.name}")
        if violations:
            listed = "; ".join(f"{f.name} ({_where(f)})" for f in violations[:5])
            return Decision(
                kind="deny",
                message=(
                    f"run_command runs Python that uses {listed}. Python in run_command may not "
                    "start processes, delete trees or use denied modules; run a separate "
                    "run_command call instead."
                ),
                error_code="python_screen_violation",
            )
        if unreadable and cfg.on_unreadable == "deny":
            return Decision(
                kind="deny",
                message=(
                    "run_command runs Python the screen cannot check: "
                    + "; ".join(unreadable[:5])
                    + ". Write the code to a workspace file and run it with python <file>."
                ),
                error_code="python_screen_unreadable",
            )
        return Decision(kind="allow")
