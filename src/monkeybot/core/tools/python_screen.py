"""AST screen of the Python a ``run_command`` call executes (``wsp.python_screen``).

Ported from wsp_harness's computation audit (MIT). The argv allowlist and
``deny_patterns`` only see the command line, so ``python -c "import subprocess;
subprocess.run(['rm', '-rf', 'x'])"`` passes them untouched. This inspector finds the
Python that will actually run, then parses it with :mod:`ast` and refuses calls that
leave the command policy (``wsp.python_screen.deny_calls``) and denied imports.

Sources it reads:
  * ``python -c CODE`` (also ``-cCODE`` and combined flags such as ``-uc``)
  * ``python script.py`` / ``python dir`` (``dir/__main__.py``), resolved under the
    workspace root, ``cwd`` and any ``cd`` in the same script; ``uv run [opts] python``
    and ``uv run script.py`` too
  * ``python`` / ``python -`` fed by a heredoc, a here-string or ``< file`` inside a shell

Inside a shell script, Python whose code the screen cannot pin down is "unreadable"
(``on_unreadable`` decides): code piped in from another command, an unquoted heredoc
or here-string with ``$`` or backticks (the shell rewrites it first), a script that
does not exist yet, one the same script writes or changes, or one behind a ``cd`` the
screen cannot follow.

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
    ShellIO,
    UnscreenableScript,
    _strip_command_prefixes,
    norm_run_command_line,
    parse_run_command,
    shell_script_arg,
    shell_script_segments,
)

_PYTHON_NAME_RE = re.compile(r"^python(\d+(\.\d+)?)?$")
# A command line that may start Python: a ``python*`` or ``uv`` word anywhere in it.
_MENTIONS_PYTHON_RE = re.compile(r"(?<![\w.-])(?:python[\d.]*|uv)(?![\w-])")
# Short interpreter options that take a value, attached (``-cCODE``) or next (``-c CODE``).
_PY_SHORT_VALUE_FLAGS = frozenset("cmWX")
_PY_LONG_VALUE_OPTS = frozenset({"--check-hash-based-pycs"})
# ``uv run`` options that take a value (``uv run --with rich python x.py``).
_UV_RUN_VALUE_OPTS = frozenset(
    {
        "--with",
        "-w",
        "--with-editable",
        "--with-requirements",
        "-p",
        "--python",
        "--package",
        "--extra",
        "--group",
        "--no-group",
        "--only-group",
        "--env-file",
        "--directory",
        "--project",
        "--index",
        "--default-index",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-f",
        "--find-links",
        "-C",
        "--config-setting",
        "--config-file",
        "--cache-dir",
        "--color",
        "--index-strategy",
        "--keyring-provider",
        "--resolution",
        "--prerelease",
        "--link-mode",
        "--exclude-newer",
        "--python-platform",
        "--allow-insecure-host",
        "--refresh-package",
        "--reinstall-package",
        "--upgrade-package",
        "-P",
    }
)
_DYNAMIC_IMPORTERS = frozenset(
    {"__import__", "builtins.__import__", "importlib.import_module", "importlib.__import__"}
)
_DYNAMIC_EXEC = frozenset(
    {"exec", "eval", "compile", "builtins.exec", "builtins.eval", "builtins.compile"}
)
# Keyword that carries the module name / source when not passed positionally.
_FIRST_ARG_KEYWORDS = ("name", "source")
# Commands that only read the files they name, so naming the script is harmless.
_READ_ONLY_COMMANDS = frozenset(
    {
        "[",
        "[[",
        "basename",
        "cat",
        "diff",
        "dirname",
        "echo",
        "file",
        "grep",
        "head",
        "ls",
        "md5sum",
        "printf",
        "readlink",
        "realpath",
        "rg",
        "sha256sum",
        "shasum",
        "stat",
        "tail",
        "test",
        "wc",
    }
)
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


def python_args(argv: Sequence[str]) -> list[str] | None:
    """The arguments a Python interpreter gets from a prefix-stripped argv, or ``None``.

    Recognises ``python``, ``python3.12``, ``./python``, ``.venv/bin/python``,
    ``uv run [opts] python ...`` and ``uv run [opts] script.py ...`` (returned as
    ``["script.py", ...]``) and ``uv run -m mod`` (``["-m", "mod", ...]``).
    """
    if not argv:
        return None
    if _PYTHON_NAME_RE.match(Path(argv[0]).name):
        return list(argv[1:])
    if Path(argv[0]).name != "uv" or len(argv) < 3 or argv[1] != "run":
        return None
    i = 2
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg in ("-m", "--module"):
            return ["-m", *argv[i + 1 :]]
        if arg in _UV_RUN_VALUE_OPTS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1  # a flag, or ``--opt=value`` / ``-pVALUE``
            continue
        break
    if i >= len(argv):
        return None
    if _PYTHON_NAME_RE.match(Path(argv[i]).name):
        return list(argv[i + 1 :])
    if argv[i].endswith((".py", ".pyw")):
        return list(argv[i:])
    return None


def _interpreter_target(args: Sequence[str]) -> tuple[str, str | None]:
    """What a Python argv runs: ``("code", CODE)``, ``("script", path)``,
    ``("module", name)`` or ``("stdin", None)``."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-":
            return "stdin", None
        if arg == "--":
            return ("script", args[i + 1]) if i + 1 < len(args) else ("stdin", None)
        if arg.startswith("--"):
            i += 2 if arg in _PY_LONG_VALUE_OPTS else 1
            continue
        if arg.startswith("-"):
            # Combined short flags: ``-uc CODE``, ``-cCODE``, ``-Wignore``, ``-Bm mod``.
            step = 1
            for k in range(1, len(arg)):
                flag = arg[k]
                if flag not in _PY_SHORT_VALUE_FLAGS:
                    continue
                attached = arg[k + 1 :]
                value = attached or (args[i + 1] if i + 1 < len(args) else "")
                if flag == "c":
                    return "code", value
                if flag == "m":
                    return "module", value
                step = 1 if attached else 2
                break
            i += step
            continue
        return "script", arg
    return "stdin", None


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _resolve_script(
    rel: str,
    *,
    root: Path,
    bases: Sequence[Path],
    max_bytes: int,
) -> list[tuple[PythonSource, Path | None]] | None:
    """Every existing file ``rel`` names under ``bases``, with the file it resolved to.

    ``None`` when it names none. A directory runs its ``__main__.py``, which is
    resolved (symlinks too) and checked against the workspace on its own.
    """
    out: list[tuple[PythonSource, Path | None]] = []
    seen: set[Path] = set()
    for base in bases:
        path = (base / rel).resolve()
        if not _inside(path, root):
            return [(PythonSource(rel, None, "script is outside the workspace"), None)]
        if path.is_dir():
            path = (path / "__main__.py").resolve()
            if not _inside(path, root):
                return [(PythonSource(rel, None, "script is outside the workspace"), None)]
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        if path.stat().st_size > max_bytes:
            out.append((PythonSource(rel, None, f"script is larger than {max_bytes} bytes"), path))
            continue
        try:
            out.append(
                (PythonSource(rel, path.read_text(encoding="utf-8", errors="replace")), path)
            )
        except OSError as exc:
            out.append((PythonSource(rel, None, f"cannot read script: {exc}"), path))
    return out or None


@dataclass(frozen=True)
class _ShellFacts:
    """What the rest of a shell script does that changes which file a script name means."""

    cd_targets: tuple[str, ...]
    cd_unknown: bool  # a ``cd`` to a computed, ``~`` or ``-`` target
    touched_names: frozenset[str]  # file names other commands write or may change


def _shell_facts(argvs: Sequence[Sequence[str]], io: ShellIO) -> _ShellFacts:
    cd_targets: list[str] = []
    cd_unknown = False
    touched = {Path(target).name for target in io.writes}
    for argv in argvs:
        if not argv:
            continue
        name = Path(argv[0]).name
        if name in ("cd", "pushd"):
            target = next((a for a in argv[1:] if not a.startswith("-")), None)
            if target is None or target.startswith("~") or any(c in target for c in "$`"):
                cd_unknown = True
            else:
                cd_targets.append(target)
            continue
        if (
            python_args(argv) is not None
            or name in _READ_ONLY_COMMANDS
            # ``bash -c SCRIPT``: its commands are lines of their own.
            or shell_script_arg(list(argv)) is not None
        ):
            continue
        touched.update(Path(arg).name for arg in argv[1:] if not arg.startswith("-"))
    return _ShellFacts(tuple(cd_targets), cd_unknown, frozenset(touched))


def _script_bases(base: Path, cd_targets: Sequence[str]) -> list[Path]:
    """``base``, each ``cd`` target from it, and the chain of all of them in order."""
    bases = [base]
    chained = base
    for target in cd_targets:
        bases.append(base / target)
        chained = chained / target
        bases.append(chained)
    return bases


def python_sources(
    args: dict[str, object],
    *,
    workspace_root: Path | None,
    max_script_bytes: int,
) -> list[PythonSource]:
    """Every piece of Python a ``run_command`` call will execute.

    Raises ``UnscreenableScript`` when the shell around it cannot be parsed.
    """
    io = ShellIO()
    lines = shell_script_segments(args, io=io)
    raw_cwd = args.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd.strip() else None
    try:
        binary, rest = parse_run_command(args)
        in_shell = shell_script_arg(_strip_command_prefixes([binary, *rest])) is not None
    except ValueError:
        in_shell = False
    argvs: list[list[str]] = []
    for line in lines:
        try:
            argvs.append(_strip_command_prefixes(shlex.split(line)))
        except ValueError:
            continue
    facts = _shell_facts(argvs, io)

    out: list[PythonSource] = []
    seen: set[tuple[str, str | None]] = set()
    # Script files read, with the names another step would use to write them.
    files: list[tuple[PythonSource, frozenset[str]]] = []

    def add(source: PythonSource) -> bool:
        """Append ``source`` unless an equal one is already there; ``True`` when appended."""
        if (source.label, source.code) in seen:
            return False
        seen.add((source.label, source.code))
        out.append(source)
        return True

    def script(rel: str) -> None:
        if workspace_root is None:
            add(PythonSource(rel, None, "no workspace root to resolve the script against"))
            return
        root = workspace_root.resolve()
        base = (root / cwd) if cwd else root
        relative = not Path(rel).is_absolute()
        if in_shell and Path(rel).name in facts.touched_names:
            add(PythonSource(rel, None, "the same command writes or changes the script"))
            return
        if in_shell and relative and facts.cd_unknown:
            add(PythonSource(rel, None, "the script path depends on a cd the screen cannot follow"))
            return
        bases = _script_bases(base, facts.cd_targets) if in_shell and relative else [base]
        found = _resolve_script(rel, root=root, bases=bases, max_bytes=max_script_bytes)
        if found is None:
            # A lone ``python missing.py`` fails by itself; inside a script, an earlier
            # step may create it.
            if in_shell:
                add(PythonSource(rel, None, "script does not exist yet"))
            return
        written = "the same command writes or changes the script"
        for source, path in found:
            names = frozenset({Path(rel).name, *([path.name] if path is not None else [])})
            if in_shell and names & facts.touched_names:
                add(PythonSource(rel, None, written))  # e.g. ``cat > pkg/__main__.py``
                continue
            if add(source):  # ``python x.py && python x.py`` screens x.py once
                files.append((source, names))

    for argv in argvs:
        py_args = python_args(argv)
        if py_args is None:
            continue
        kind, value = _interpreter_target(py_args)
        if kind == "code":
            add(PythonSource("python -c", value or ""))
        elif kind == "script" and value is not None:
            script(value)
        # ``module`` is not screened; ``stdin`` is covered by ``io.stdin`` below.
    for fed in io.stdin:
        py_args = python_args(fed.owner)
        if py_args is None:
            continue
        kind, _value = _interpreter_target(py_args)
        if kind != "stdin":
            continue  # stdin is data for a script or -c program, not code
        if fed.piped:
            add(PythonSource("python stdin", None, "code is piped in from another command"))
        elif fed.text is not None:
            if fed.expands and any(c in fed.text for c in "$`"):
                add(
                    PythonSource(
                        "python stdin",
                        None,
                        "the shell expands $ and backticks in it first; quote the heredoc "
                        "delimiter (<<'EOF')",
                    )
                )
            else:
                add(PythonSource("python stdin", fed.text))
        elif fed.path is not None:
            script(fed.path)
    if in_shell:
        # ``python -c "open('x.py','w')..." && python x.py``: another Python step that
        # names the file may rewrite it before it runs.
        # Judge every file against the code as read, before any entry is replaced.
        snapshot = [(o, o.code) for o in out if o.code is not None]
        for source, names in files:
            others = [code for o, code in snapshot if o is not source]
            if any(name in code for name in names for code in others):
                index = next(i for i, o in enumerate(out) if o is source)
                out[index] = PythonSource(
                    source.label, None, "another Python step in the same command may write it"
                )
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
        self.aliases: dict[str, set[str]] = {}
        self.star_modules: list[str] = []
        self.findings: list[Finding] = []

    def collect_aliases(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            # Every binding of a name is kept: a later ``import math as subprocess``
            # must not hide an earlier ``import subprocess``.
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.aliases.setdefault(alias.asname, set()).add(alias.name)
                    else:
                        head = alias.name.split(".", 1)[0]
                        self.aliases.setdefault(head, set()).add(head)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    if alias.name == "*":
                        self.star_modules.append(node.module)
                    else:
                        self.aliases.setdefault(alias.asname or alias.name, set()).add(
                            f"{node.module}.{alias.name}"
                        )

    def _resolve(self, node: ast.AST) -> list[str]:
        """Dotted names an expression may refer to (several when a star import is in play)."""
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return []
        tail = list(reversed(parts))
        # An alias binding is only one of the things a name may be: the whole module is
        # parsed up front, so a later ``import math as eval`` must not hide ``eval(x)``.
        names = [".".join([target, *tail]) for target in sorted(self.aliases.get(node.id, ()))]
        names.append(".".join([node.id, *tail]))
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

    def _module_denied(self, module: str) -> bool:
        """A dynamically imported module the screen cannot follow past the call.

        ``__import__("os").system(...)`` or ``m = import_module("subprocess")`` hides
        every later call, so a module (or any parent: ``__import__("os.path")``
        returns ``os``) that holds a denied call is denied outright.
        """
        parts = module.split(".")
        for k in range(1, len(parts) + 1):
            prefix = ".".join(parts[:k])
            if _matches(prefix, self.deny_imports) or _matches(prefix, self.deny_calls):
                return True
            if any(p.startswith(prefix + ".") for p in self.deny_calls):
                return True
        return False

    @staticmethod
    def _argument(node: ast.Call, index: int, keyword: str) -> ast.expr | None:
        if len(node.args) > index:
            return node.args[index]
        return next((kw.value for kw in node.keywords if kw.arg == keyword), None)

    @staticmethod
    def _literal(expr: ast.expr | None) -> str | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        return None

    def _imported_module(self, node: ast.Call, importer: str, literal: str) -> str | None:
        """The absolute module a literal dynamic import loads; ``None`` when unknown.

        ``import_module(".util", "ctypes")`` is ``ctypes.util``; a relative
        ``__import__`` (``level`` > 0) is relative to the script's own package.
        """
        if importer.endswith("import_module"):
            if not literal.startswith("."):
                return literal
            package = self._literal(self._argument(node, 1, "package"))
            if package is None:
                return None
            level = len(literal) - len(literal.lstrip("."))
            parts = package.split(".")
            if level - 1 >= len(parts):
                return None
            base = parts[: len(parts) - (level - 1)]
            rest = literal[level:]
            return ".".join([*base, rest] if rest else base)
        level_arg = self._argument(node, 4, "level")
        if level_arg is not None and not (
            isinstance(level_arg, ast.Constant) and level_arg.value == 0
        ):
            return None
        return literal

    def visit_Call(self, node: ast.Call) -> None:
        names = self._resolve(node.func)
        first: ast.expr | None = node.args[0] if node.args else None
        if first is None:
            first = next((kw.value for kw in node.keywords if kw.arg in _FIRST_ARG_KEYWORDS), None)
        literal = (
            first.value
            if isinstance(first, ast.Constant) and isinstance(first.value, str)
            else None
        )
        importer = next((n for n in names if n in _DYNAMIC_IMPORTERS), None)
        executor = next((n for n in names if n in _DYNAMIC_EXEC), None)
        if importer is not None:
            module = self._imported_module(node, importer, literal) if literal is not None else None
            if module is None:
                self._add("needs_review", f"{importer} of a computed or relative module name", node)
            elif self._module_denied(module):
                self._add("violation", f"import {module}", node)
        elif executor is not None:
            if literal is None or self.depth >= _MAX_EXEC_NESTING:
                self._add("needs_review", f"{executor} of computed code", node)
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


def _mentions_python(args: dict[str, object]) -> bool:
    try:
        line = norm_run_command_line(args)
    except ValueError:
        return True  # malformed: CommandTierInspector refuses it anyway
    return bool(line and _MENTIONS_PYTHON_RE.search(line))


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
            # A shell construct the screen cannot model. Without Python in sight it is
            # CommandTierInspector's call (it allows it when deny_patterns is empty).
            if not _mentions_python(call.args):
                return Decision(kind="allow")
            if cfg.on_unreadable == "allow":
                return Decision(kind="allow")
            return Decision(
                kind="deny",
                message=(
                    f"run_command script uses {exc}, so the Python it runs cannot be checked. "
                    "Run the steps as separate argv calls, or write the code to a workspace "
                    "file and run it with python <file>."
                ),
                error_code="python_screen_unreadable",
            )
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
