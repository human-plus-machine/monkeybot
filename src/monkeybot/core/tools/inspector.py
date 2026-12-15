"""Tool inspectors: ``run_command`` policy (allowlists + optional deny-regex YAML)."""

from __future__ import annotations

import json
import re
import secrets
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml

from monkeybot.core.context import TurnContext
from monkeybot.core.tools.grant_store import GrantStoreCache
from monkeybot.core.tools.terminal import ALLOWED_COMMANDS, ALLOWED_PATHS
from monkeybot.core.types.interfaces import MonkeybotError

# Default deny-regex lines when YAML omits ``deny_patterns``. Blocks package installs
# via common verbs (pip, uv, npm, apt, brew, etc.) while leaving script execution allowed.
DEFAULT_DENY_PATTERNS: tuple[str, ...] = (
    r"pip3?\s+install",
    r"python3?\s+-m\s+pip\s+install",
    r"(^|\s)uv\s+(add|remove|sync|pip\s+install|pip\s+sync)",
    r"(^|\s)poetry\s+(add|install)",
    r"(^|\s)conda\s+install",
    r"(^|\s)(npm|pnpm|yarn)\s+(install|add|i)(\s|$)",
    r"(^|\s)(apt|apt-get)\s+install",
    r"(^|\s)brew\s+install",
)


class CommandTierConfigError(MonkeybotError):
    """Invalid or unloadable run_command policy file."""

    def __init__(self, path: Path, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


@dataclass(frozen=True)
class Decision:
    """Allow, deny, or confirm outcome from a tool inspector.

    ``confirm`` requires an SSE session so the user can approve via tool-confirmations.
    """

    kind: Literal["allow", "deny", "confirm"]
    message: str | None = None
    grant_key: str | None = None
    """What an "Always allow"/"Allow once" click on this ``confirm`` actually
    remembers — e.g. a binary name (``"ffmpeg"``) or a folder
    (``"/Users/x/Desktop"``), never the full resource string (a whole argv or
    path would make a durable rule near-useless: it would cover exactly one
    invocation). ``None`` means "fall back to ``resource_for_call()``", which
    is what every inspector predating this field still does."""
    grant_kind: Literal["command", "path", "path_write"] | None = None
    """Which grant store ``grant_key`` belongs to, so ``tool_dispatch.py`` can
    route the "always" persist call to ``TurnContext.grants_persist`` instead
    of ``TurnContext.approvals_persist`` (the ``computer_*``-only overlay).
    ``None`` alongside a set ``grant_key`` is a caller bug, not a valid state."""
    error_code: str | None = None
    """Stable ``details.code`` for a deny. ``None`` leaves the tool error as
    the plain message. A set code is wrapped into the same JSON envelope a
    workspace error uses, so the model can tell a credential denial from a
    generic protected-path refusal."""
    error_kind: str | None = None
    """Envelope ``error_kind`` when a deny has no ``error_code``. A coded deny
    already uses ``policy``."""


def format_denial(message: str | None, *, code: str | None, error_kind: str | None = None) -> str:
    """Tool-error text for an inspector deny.

    A denial with no code and no kind stays a plain sentence. A coded denial,
    or one that names an ``error_kind``, is the built-in tool-error envelope
    so callers that only see the tool result can name the reason.
    """
    text = message or "tool call denied"
    kind = error_kind or ("policy" if code else None)
    if kind is None:
        return text
    if code == "credential_denied":
        hint = (
            "A folder grant does not unlock a credential file. Do not copy, move, "
            "or symlink it into the workspace to get around this."
        )
    else:
        hint = "This call is denied by policy. Do not work around the denial."
    payload: dict[str, Any] = {
        "ok": False,
        "error_kind": kind,
        "message": text,
        "hint": hint,
    }
    if code:
        payload["details"] = {"code": code}
    return json.dumps(payload, ensure_ascii=False)


@dataclass(frozen=True)
class InspectorToolCall:
    """Normalized tool call at the inspection boundary (Story 6 maps provider calls here)."""

    call_id: str
    name: str
    args: dict[str, object]


class ToolInspector(Protocol):
    """Pre-flight gate for tool execution."""

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        """Return allow or deny before executing the tool."""
        ...


@dataclass(frozen=True)
class CommandTierPolicy:
    """Parsed ``command_allowlist.yaml``: execution allowlists + optional deny-regex lines."""

    allowed_commands: tuple[str, ...]
    allowed_path_prefixes: tuple[str, ...]
    deny_patterns: tuple[str, ...]


def _optional_nonempty_str_list(path: Path, data: dict[str, Any], key: str) -> list[str] | None:
    if key not in data:
        return None
    val = data[key]
    if not isinstance(val, list) or not val:
        raise CommandTierConfigError(
            path, f"'{key}' must be a non-empty list of strings when present"
        )
    out: list[str] = []
    for i, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            raise CommandTierConfigError(path, f"'{key}[{i}]' must be a non-empty string")
        out.append(item)
    return out


def coerce_run_command_argv(argv_raw: object) -> list[str] | None:
    """Normalize ``argv`` to a non-empty ``list[str]``.

    Accepts a real list or a JSON-encoded list string (common LLM tool-arg quirk).
    Returns ``None`` when ``argv`` is absent or empty.
    Raises ``ValueError`` when ``argv`` is present but not coercible to a list.
    """
    if argv_raw is None:
        return None

    if isinstance(argv_raw, list):
        if not argv_raw:
            return None
        return [str(x) for x in argv_raw]

    if isinstance(argv_raw, str):
        stripped = argv_raw.strip()
        if not stripped:
            return None
        if not stripped.startswith("["):
            raise ValueError("argv must be an array (or JSON array string), got string")
        try:
            parsed: object = json.loads(stripped)
        except json.JSONDecodeError as e:
            raise ValueError(
                "argv must be an array (or JSON array string), "
                f"got string that is not valid JSON: {e}"
            ) from e
        if isinstance(parsed, list) and parsed:
            return [str(x) for x in parsed]
        kind = type(parsed).__name__
        raise ValueError(f"argv must be a non-empty array (or JSON array string), got JSON {kind}")

    raise ValueError(f"argv must be an array (or JSON array string), got {type(argv_raw).__name__}")


def norm_run_command_line(args: dict[str, object]) -> str | None:
    """Build one line for deny-regex checks (mirrors ``run_command`` argv shapes).

    Raises ``ValueError`` when ``argv`` is present but not coercible (see
    ``coerce_run_command_argv``).
    """
    argv = coerce_run_command_argv(args.get("argv"))
    if argv:
        return shlex.join(argv)

    cmd = args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        extra = args.get("args")
        if extra is None:
            extra = args.get("arguments")
        if isinstance(extra, list) and extra:
            parts = [cmd.strip()] + [str(x) for x in extra]
            return shlex.join(parts)
        parts = shlex.split(cmd.strip(), posix=True)
        if len(parts) > 1:
            return shlex.join(parts)
        return " ".join(cmd.strip().split())

    shell = args.get("shell") or args.get("script")
    if isinstance(shell, str) and shell.strip():
        return " ".join(shell.strip().split())

    return None


_SHELL_OPERATOR_TOKENS = frozenset({"&&", "||", ";", "|", "&"})
_SHELL_BINARIES = frozenset({"bash", "sh", "zsh", "dash"})
_SHELL_C_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_SHELL_PUNCTUATION = frozenset("();<>|&")
_MAX_SHELL_NESTING = 3
# Shell options that consume the next argv entry (``bash -o pipefail -c ...``).
_SHELL_VALUE_OPTS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
# Words that run the command after them: keywords, grouping, and builtins.
_COMMAND_PREFIX_WORDS = frozenset(
    {
        "if",
        "then",
        "elif",
        "else",
        "while",
        "until",
        "do",
        "!",
        "{",
        "time",
        "exec",
        "command",
        "builtin",
        "nohup",
    }
)
# Wrapper binaries that run their trailing argv, with the options that take a value.
_WRAPPER_VALUE_OPTS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "xargs": frozenset({"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a"}),
    "sudo": frozenset({"-u", "-g", "-C", "-h", "-p"}),
}
_WRAPPER_POSITIONALS = {"timeout": 1}  # the duration
_SYSTEM_BIN_DIRS = frozenset({"/bin", "/usr/bin", "/usr/local/bin", "/sbin", "/usr/sbin"})
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A ``case`` inside ``$(...)``: its ``pattern)`` would end a paren count early.
_CASE_WORD_RE = re.compile(r"(?:^|[\s;&|(])case\s")
# Compound commands: a redirect or pipe on one reaches every command inside it.
_GROUP_OPENERS = frozenset({"{", "if", "while", "until", "for", "case", "select"})
_GROUP_CLOSERS = frozenset({"}", "fi", "done", "esac"})


class UnscreenableScript(ValueError):
    """A shell script uses a construct the deny screening does not model (fail closed)."""


@dataclass(frozen=True)
class StdinSource:
    """What a shell feeds to a command's stdin: a heredoc, a here-string, ``< file`` or a pipe.

    ``owner`` is the prefix-stripped argv of the command that reads it. At most one
    of ``text`` / ``path`` is set; neither is set when ``piped`` (the text comes from
    another command and cannot be known). ``expands`` marks text the shell rewrites
    before the reader sees it (``$var``, ``$(...)`` and backticks in an unquoted
    heredoc or a here-string).
    """

    owner: tuple[str, ...]
    text: str | None = None
    path: str | None = None
    expands: bool = False
    piped: bool = False


@dataclass
class ShellIO:
    """Filled by :func:`shell_script_segments` when heredocs are screened, not refused."""

    stdin: list[StdinSource] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)  # ``>`` / ``>>`` / ``<>`` redirect targets
    commands: list[tuple[str, ...]] = field(default_factory=list)  # every simple command seen


@dataclass(frozen=True)
class Heredoc:
    text: str
    expands: bool  # unquoted delimiter: ``$`` and backticks in the body are live


@dataclass(frozen=True)
class HeredocSplit:
    script: str
    bodies: list[Heredoc]
    token: str  # placeholder prefix; ``f"{token}{i}__"`` stands for ``bodies[i]``

    def body_at(self, word: str) -> Heredoc | None:
        if not self.bodies or not word.startswith(self.token) or not word.endswith("__"):
            return None
        index = word[len(self.token) : -2]
        if not index.isdigit() or int(index) >= len(self.bodies):
            return None
        return self.bodies[int(index)]


# The delimiter word of ``<<WORD``: any mix of plain, quoted and backslash-escaped parts.
_HEREDOC_WORD_RE = re.compile(r"""-?[ \t]*((?:[^\s;&|<>()'"\\]|\\.|'[^'\n]*'|"[^"\n]*")+)""")
# Characters after which an unquoted ``#`` starts a comment (it starts a word).
_WORD_BREAK = frozenset(" \t\n;&|()")


def _unquote_word(raw: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch in "'\"":
            end = raw.index(ch, i + 1)
            out.append(raw[i + 1 : end])
            i = end + 1
        elif ch == "\\" and i + 1 < len(raw):
            out.append(raw[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _line_end(script: str, i: int) -> int:
    end = script.find("\n", i)
    return len(script) if end == -1 else end


def split_heredocs(script: str) -> HeredocSplit:
    """Cut heredoc bodies out of ``script``.

    Each ``<<DELIM`` / ``<<-DELIM`` operator (with any ``0`` fd prefix) becomes a
    placeholder word so the command that owns it can be found after lexing; the body
    lines are dropped from the returned script and returned in order. A body is
    ``expands`` when the delimiter is unquoted, as bash then runs ``$(...)`` and
    backticks inside it. Comments and here-strings (``<<<``) are left alone. An
    unterminated heredoc raises ``UnscreenableScript``.
    """
    token = f"__MB_HEREDOC_{secrets.token_hex(4)}_"
    while token in script:
        token = f"__MB_HEREDOC_{secrets.token_hex(4)}_"
    out: list[str] = []
    bodies: list[Heredoc] = []
    pending: list[tuple[str, bool, bool]] = []  # (delimiter, strip leading tabs, expands)
    quote = ""
    word_start = True
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            out.append(ch)
            word_start = False
        elif ch == "\\" and i + 1 < n:
            out.append(script[i : i + 2])
            i += 2
            word_start = False
            continue
        elif not quote and ch == "#" and word_start:
            end = _line_end(script, i)
            out.append(script[i:end])  # a comment: ``<<`` in it is not an operator
            i = end
            continue
        elif not quote and script.startswith("<<<", i):
            out.append("<<<")
            i += 3
            word_start = False
            continue
        elif not quote and script.startswith("<<", i):
            match = _HEREDOC_WORD_RE.match(script, i + 2)
            if match is None:
                raise UnscreenableScript("heredoc without a delimiter")
            raw = match[1]
            # ``0<<EOF``: the fd prefix belongs to the operator, not the command.
            j = i
            while j > 0 and script[j - 1].isdigit():
                j -= 1
            if j < i and (j == 0 or script[j - 1] in _WORD_BREAK):
                del out[len(out) - (i - j) :]
            pending.append(
                (
                    _unquote_word(raw),
                    script[i + 2 : i + 3] == "-",
                    not any(c in raw for c in "'\"\\"),
                )
            )
            out.append(f" {token}{len(bodies) + len(pending) - 1}__ ")
            i = match.end()
            word_start = False
            continue
        elif ch == "\n" and not quote and pending:
            out.append("\n")
            i += 1
            for delim, strip_tabs, expands in pending:
                body: list[str] = []
                while True:
                    if i >= n:
                        raise UnscreenableScript("unterminated heredoc")
                    end = _line_end(script, i)
                    line = script[i:end]
                    i = min(end + 1, n)
                    if strip_tabs:
                        line = line.lstrip("\t")  # ``<<-`` strips leading tabs, as bash does
                    if line == delim:
                        break
                    body.append(line)
                bodies.append(Heredoc("\n".join(body), expands))
            pending = []
            word_start = True
            continue
        else:
            if ch in "'\"" and (not quote or quote == ch):
                quote = "" if quote else ch
            out.append(ch)
            word_start = not quote and ch in _WORD_BREAK
        i += 1
    if pending:
        raise UnscreenableScript("unterminated heredoc")
    return HeredocSplit("".join(out), bodies, token)


def _scan_script(script: str) -> tuple[str, str]:
    """``(separated, substitutable)`` views of ``script`` from one quote-aware pass.

    ``separated`` turns unquoted newlines into ``;`` so a quoted string spanning lines
    stays whole when lexed, and drops comments (a ``#`` that starts a word runs to the
    end of its line, not of the script). ``substitutable`` blanks single-quoted text and
    escaped ``$``/backticks, where ``$(...)`` is literal. Constructs this screen cannot
    judge (heredocs, ``$'...'``) raise ``UnscreenableScript`` so the call fails closed.
    """
    sep: list[str] = []
    sub: list[str] = []
    quote = ""
    word_start = True
    i = 0
    while i < len(script):
        ch = script[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            sep.append(ch)
            sub.append(" " if ch != "'" else ch)
            word_start = False
        elif ch == "\\" and i + 1 < len(script):
            nxt = script[i + 1]
            if nxt == "\n" and not quote:
                sep.append(" ")
                sub.append(" ")
            else:
                sep.extend((ch, nxt))
                # An escaped ``$`` or backtick is literal, not a substitution.
                sub.extend((" ", " ") if nxt in "$`" else (ch, nxt))
            word_start = False
            i += 1
        elif not quote and ch == "#" and word_start:
            i = _line_end(script, i)  # the newline itself still separates commands
            continue
        elif not quote and ch == "$" and script[i + 1 : i + 2] == "'":
            raise UnscreenableScript("ANSI-C $'...' quoting")
        elif not quote and ch == "<" and script[i : i + 3] == "<<<":
            sep.append("<<<")
            sub.append("<<<")
            word_start = False
            i += 2
        elif not quote and ch == "<" and script[i : i + 2] == "<<":
            raise UnscreenableScript("heredoc")
        elif ch == "\n" and not quote:
            sep.append(";")
            sub.append("\n")
            word_start = True
        else:
            if ch in "'\"" and (not quote or quote == ch):
                quote = "" if quote else ch
            sep.append(ch)
            sub.append(ch)
            word_start = not quote and ch in _WORD_BREAK
        i += 1
    return "".join(sep), "".join(sub)


def _closing_paren(text: str, start: int) -> int:
    """Index of the ``)`` closing a ``(`` just before ``start``; quotes inside are honoured."""
    depth = 1
    quote = ""
    i = start
    while i < len(text):
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = ""
        elif ch == "\\":
            i += 2
            continue
        elif quote == '"':
            if ch == '"':
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise UnscreenableScript("an unbalanced $(...)")


def _command_substitutions(text: str) -> list[str]:
    """The commands in ``$(...)`` (balanced, so ``$( (rm x) )`` counts) and backticks.

    ``$((...))`` arithmetic is searched for substitutions but not run as a command.
    An unbalanced ``$(`` or backtick, or a ``case`` inside ``$(...)``, raises
    ``UnscreenableScript``.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("$(", i):
            end = _closing_paren(text, i + 2)
            inner = text[i + 2 : end]
            if (
                len(inner) >= 2
                and inner[0] == "("
                and inner[-1] == ")"
                and _closing_paren(inner, 1) == len(inner) - 1
            ):
                out.extend(_command_substitutions(inner[1:-1]))  # ``$((1 + 2))``
            elif _CASE_WORD_RE.search(inner):
                raise UnscreenableScript("case inside a command substitution")
            else:
                out.append(inner)
            i = end + 1
        elif text[i] == "`":
            end = text.find("`", i + 1)
            if end == -1:
                raise UnscreenableScript("an unbalanced backtick")
            out.append(text[i + 1 : end])
            i = end + 1
        else:
            i += 1
    return out


def _expanded_substitutions(body: str) -> list[str]:
    """``$(...)`` / backtick commands bash runs in an unquoted heredoc body.

    Quotes do not quote inside a heredoc; only ``\\$``, ``\\``` and ``\\\\`` are escapes.
    """
    return _command_substitutions(re.sub(r"\\[$`\\]", "  ", body))


@dataclass(frozen=True)
class _Fed:
    text: str | None = None
    path: str | None = None
    expands: bool = False


def _is_pipe(token: str) -> bool:
    return "|" in token and "||" not in token


def _split_shell_script(script: str, depth: int = 0, io: ShellIO | None = None) -> list[str]:
    """Return each simple command in ``script`` as its own normalized line.

    With ``io`` (filled in place), heredocs are cut out instead of failing closed:
    a body read by a shell is split as a script of its own, every other body,
    here-string, ``< file`` and pipe is recorded in ``io.stdin`` for its reader,
    and ``>`` targets in ``io.writes``.
    """
    segments: list[str] = []
    split: HeredocSplit | None = None
    if io is not None:
        split = split_heredocs(script)
        script = split.script
        for body in split.bodies:
            commands = _expanded_substitutions(body.text) if body.expands else []
            if commands and depth >= _MAX_SHELL_NESTING:
                raise UnscreenableScript("deeply nested shell")
            for command in commands:
                segments.extend(_split_shell_script(command, depth + 1, io))
    separated, substitutable = _scan_script(script)
    if depth < _MAX_SHELL_NESTING:
        # ``$(...)`` and backticks run even inside double quotes.
        for command in _command_substitutions(substitutable):
            segments.extend(_split_shell_script(command, depth + 1, io))
    lexer = shlex.shlex(separated, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""  # ``_scan_script`` already dropped the real comments
    try:
        tokens = list(lexer)
    except ValueError as exc:
        raise UnscreenableScript("unparseable quoting") from exc
    current: list[str] = []
    fed: list[_Fed] = []  # what ``current`` reads on stdin
    piped = False  # ``current`` reads the previous command's output (or an unknown fd)
    # stdin reaches a compound command (``( bash ) <<EOF``, ``a | { b; c; }``), so
    # it may reach any command inside it.
    group_stdin = False
    skip_target = ""
    for token in [*tokens, ";"]:
        if skip_target:
            # Redirect target, not a command word.
            if skip_target == "<<<":
                fed.append(_Fed(text=token, expands=True))
            else:
                if ">" in skip_target and io is not None:
                    io.writes.append(token)  # ``>``, ``>>``, and ``<>`` (read-write)
                if "<" in skip_target:
                    if skip_target.endswith("&"):
                        piped = True  # ``<&3``: stdin from another descriptor
                    else:
                        fed.append(_Fed(path=token))  # ``<`` and ``<>``
            skip_target = ""
            continue
        if token and all(ch in _SHELL_PUNCTUATION for ch in token):
            if ("<" in token or ">" in token) and not token.endswith("("):
                if current and current[-1].isdigit():
                    current.pop()  # fd prefix of ``2>&1``
                skip_target = token
                continue
            if io is not None and "(" in token and (piped or _is_pipe(token)):
                group_stdin = True  # ``a | ( b )``, ``a |( b )``
            if current or fed:
                if io is not None and (
                    (fed and (not current or current[0] in _GROUP_CLOSERS))
                    or (piped and current and current[0] in _GROUP_OPENERS)
                ):
                    group_stdin = True
                segments.extend(_finish_command(current, fed, depth, io, piped=piped))
                piped = _is_pipe(token)
            else:
                piped = piped or _is_pipe(token)
            current = []
            fed = []
        else:
            heredoc = split.body_at(token) if split is not None else None
            if heredoc is not None:
                fed.append(_Fed(text=heredoc.text, expands=heredoc.expands))
            else:
                current.append(token)
    if group_stdin and io is not None:
        # Every command seen may be the one reading it: a shell would run it unseen,
        # and Python reading stdin cannot be screened.
        for owner in io.commands:
            if Path(owner[0]).name in _SHELL_BINARIES and _shell_reads_stdin(owner):
                raise UnscreenableScript("stdin into a compound command that runs a shell")
            io.stdin.append(StdinSource(owner=owner, piped=True))
    return segments


def _shell_reads_stdin(argv: Sequence[str]) -> bool:
    """``bash``, ``bash -s`` or ``bash -``: the shell runs whatever arrives on stdin."""
    if shell_script_arg(list(argv)) is not None:
        return False
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "-":
            return True
        if arg == "--":
            return i + 1 >= len(argv)
        if arg in _SHELL_VALUE_OPTS:
            i += 2
            continue
        if arg.startswith(("-", "+")):
            if arg.startswith("-") and not arg.startswith("--") and "s" in arg[1:]:
                return True
            i += 1
            continue
        return False  # a script file operand: stdin is data for it
    return True


def _finish_command(
    argv: list[str],
    fed: list[_Fed],
    depth: int,
    io: ShellIO | None,
    *,
    piped: bool,
) -> list[str]:
    """Lines for one simple command, plus whatever its stdin runs (shell) or feeds (others)."""
    lines = _command_lines(argv, depth, io) if argv else []
    if io is None:
        return lines
    owner = tuple(_strip_command_prefixes(argv))
    if owner:
        io.commands.append(owner)
    reads_script = (
        bool(owner) and Path(owner[0]).name in _SHELL_BINARIES and _shell_reads_stdin(owner)
    )
    if reads_script and piped:
        raise UnscreenableScript("a pipe or another descriptor into a shell")
    if piped and owner:
        io.stdin.append(StdinSource(owner=owner, piped=True))
    for item in fed:
        if item.text is not None and reads_script:
            if depth >= _MAX_SHELL_NESTING:
                raise UnscreenableScript("deeply nested shell")
            lines.extend(_split_shell_script(item.text, depth + 1, io))
        elif item.path is not None and reads_script:
            raise UnscreenableScript("a shell reading its script from a file")
        else:
            io.stdin.append(
                StdinSource(owner=owner, text=item.text, path=item.path, expands=item.expands)
            )
    return lines


def _strip_command_prefixes(argv: list[str]) -> list[str]:
    """The command ``argv`` actually runs: keywords, ``VAR=x``, wrappers and ``""`` removed."""
    i = 0
    while i < len(argv):
        token = argv[i]
        name = Path(token).name
        if token in _COMMAND_PREFIX_WORDS or _ASSIGNMENT_RE.match(token):
            i += 1
        elif name in _WRAPPER_VALUE_OPTS:
            value_opts = _WRAPPER_VALUE_OPTS[name]
            positionals = _WRAPPER_POSITIONALS.get(name, 0)
            i += 1
            while i < len(argv):
                arg = argv[i]
                if arg == "--":
                    i += 1
                    break
                if arg in value_opts:
                    i += 2
                elif (arg.startswith("-") and len(arg) > 1) or (
                    name == "env" and _ASSIGNMENT_RE.match(arg)
                ):
                    i += 1
                elif positionals:
                    positionals -= 1
                    i += 1
                else:
                    break
        else:
            break
    return [arg for arg in argv[i:] if arg != ""]


def _command_lines(argv: list[str], depth: int, io: ShellIO | None = None) -> list[str]:
    lines = [shlex.join(argv)]
    inner = _strip_command_prefixes(argv)
    if inner and inner != argv:
        lines.append(shlex.join(inner))
    if inner and str(Path(inner[0]).parent) in _SYSTEM_BIN_DIRS:
        # ``/bin/rm -rf x`` must meet the same ``^rm`` patterns as ``rm -rf x``.
        lines.append(shlex.join([Path(inner[0]).name, *inner[1:]]))
    nested = shell_script_arg(inner)
    if nested is not None:
        if depth >= _MAX_SHELL_NESTING:
            raise UnscreenableScript("deeply nested shell")
        lines.extend(_split_shell_script(nested, depth + 1, io))
    if inner and Path(inner[0]).name in ("eval", "source", ".") and len(inner) > 1:
        raise UnscreenableScript(f"{Path(inner[0]).name} runs dynamic code")
    if inner and Path(inner[0]).name == "find" and depth < _MAX_SHELL_NESTING:
        lines.extend(_find_exec_lines(inner, depth, io))
    return lines


def _find_exec_lines(argv: list[str], depth: int, io: ShellIO | None = None) -> list[str]:
    """Commands run by ``find -exec|-execdir|-ok|-okdir <cmd> ;|+``."""
    lines: list[str] = []
    for i, arg in enumerate(argv):
        if arg in _FIND_EXEC_FLAGS:
            cmd: list[str] = []
            for tok in argv[i + 1 :]:
                if tok in (";", "+"):
                    break
                cmd.append(tok)
            if cmd:
                lines.extend(_command_lines(cmd, depth + 1, io))
    return lines


def shell_script_arg(argv: list[str]) -> str | None:
    """Script text of ``bash|sh|zsh -c <script>``; ``None`` for any other argv."""
    if len(argv) < 3 or Path(argv[0]).name not in _SHELL_BINARIES:
        return None
    i = 1
    while i < len(argv) - 1:
        arg = argv[i]
        if _SHELL_C_FLAG_RE.match(arg):
            return argv[i + 1]
        if arg in _SHELL_VALUE_OPTS:
            i += 2
            continue
        if not arg.startswith(("-", "+")):
            return None
        i += 1
    return None


def shell_script_segments(args: dict[str, object], *, io: ShellIO | None = None) -> list[str]:
    """The commands a ``run_command`` call really runs, one normalized line each.

    The whole-call line from ``norm_run_command_line`` quotes a ``bash -c`` script
    as a single token and keeps wrappers like ``env``/``timeout`` in front, so
    line-anchored deny patterns never see the command that runs.

    Pass ``io=ShellIO()`` to screen heredocs instead of refusing them; it is filled
    with what each command reads on stdin and the files redirects write (see
    :func:`_split_shell_script`).
    """
    try:
        binary, rest = parse_run_command(args)
    except ValueError:
        return []
    return _command_lines([binary, *rest], 0, io)


def heredoc_screening_enabled(ctx: TurnContext) -> bool:
    """``wsp.python_screen`` also turns heredoc refusal into heredoc screening."""
    return ctx.config is not None and ctx.config.wsp.python_screen.enabled


def _needs_shell_wrapper(stripped: str, parts: list[str]) -> bool:
    if any(part in _SHELL_OPERATOR_TOKENS for part in parts):
        return True
    return any(op in stripped for op in _SHELL_OPERATOR_TOKENS)


def _argv_from_command_string(stripped: str) -> tuple[str, list[str]]:
    """Parse a command string; wrap in ``bash -c`` when shell operators are present."""
    if not any(ch.isspace() for ch in stripped):
        parts = shlex.split(stripped, posix=True)
        if parts and _needs_shell_wrapper(stripped, parts):
            return "bash", ["-c", stripped]
        return stripped, []
    parts = shlex.split(stripped, posix=True)
    if not parts:
        return stripped, []
    if _needs_shell_wrapper(stripped, parts):
        return "bash", ["-c", stripped]
    return parts[0], parts[1:]


def parse_run_command(args: dict[str, Any]) -> tuple[str, list[str]]:
    """Resolve ``run_command`` args to ``(binary, rest_of_argv)``.

    Single source of truth for "what binary is this call actually about" —
    used both here (to decide whether to ask) and by
    ``CoreToolExecutor._tool_run_command`` (to decide what actually runs).
    Keeping one implementation means the inspector's confirm prompt and the
    executor's allowlist check can never resolve a call to two different
    binaries.
    """
    argv = coerce_run_command_argv(args.get("argv"))
    if argv:
        return argv[0], argv[1:]

    cmd = args.get("command")
    if isinstance(cmd, str) and cmd.strip():
        extra = args.get("args")
        if extra is None:
            extra = args.get("arguments")
        if isinstance(extra, list):
            if extra:
                return cmd.strip(), [str(x) for x in extra]
            return _argv_from_command_string(cmd.strip())
        return _argv_from_command_string(cmd.strip())

    shell = args.get("shell") or args.get("script")
    if isinstance(shell, str) and shell.strip():
        stripped = shell.strip()
        parts = shlex.split(stripped, posix=True)
        if not parts:
            raise ValueError("shell/script is empty after parsing")
        return _argv_from_command_string(stripped)

    raise ValueError(
        "run_command needs one of: argv (non-empty list), command+args/arguments, "
        "or shell/script (parsed with shlex)"
    )


def load_command_tier_policy(path: Path) -> CommandTierPolicy:
    """Load ``run_command`` allowlists and optional ``deny_patterns`` from policy YAML."""
    raw_bytes = path.read_bytes()
    try:
        data = yaml.safe_load(raw_bytes)
    except yaml.YAMLError as e:
        raise CommandTierConfigError(path, f"invalid YAML: {e}") from e

    if data is None:
        raise CommandTierConfigError(path, "file is empty")
    if not isinstance(data, dict):
        raise CommandTierConfigError(path, "root must be a mapping")

    for legacy_key in ("tier_order", "default"):
        if legacy_key in data:
            raise CommandTierConfigError(
                path,
                f"obsolete key {legacy_key!r}: tier-based policy was removed; use "
                "'allowed_commands', 'allowed_path_prefixes', and optional 'deny_patterns'",
            )

    ac_raw = _optional_nonempty_str_list(path, data, "allowed_commands")
    ap_raw = _optional_nonempty_str_list(path, data, "allowed_path_prefixes")

    deny_raw = data.get("deny_patterns")
    if deny_raw is None:
        deny_patterns = DEFAULT_DENY_PATTERNS
    elif isinstance(deny_raw, list):
        for i, item in enumerate(deny_raw):
            if not isinstance(item, str) or not item.strip():
                raise CommandTierConfigError(
                    path, f"'deny_patterns[{i}]' must be a non-empty string"
                )
        deny_patterns = tuple(str(x) for x in deny_raw)
    else:
        raise CommandTierConfigError(path, "'deny_patterns' must be a list of strings when present")

    allowed_commands = tuple(ac_raw) if ac_raw is not None else tuple(ALLOWED_COMMANDS)
    allowed_path_prefixes = tuple(ap_raw) if ap_raw is not None else tuple(ALLOWED_PATHS)

    return CommandTierPolicy(
        allowed_commands=allowed_commands,
        allowed_path_prefixes=allowed_path_prefixes,
        deny_patterns=deny_patterns,
    )


class CommandTierInspector:
    """YAML policy: deny-regex preflight, then an allow/ask gate on the binary.

    A binary in ``allowed_commands`` (or durably granted via ``grants.json``,
    or granted "Allow once" earlier this turn) is allowed and the chain
    continues — ``permissions.yaml`` can still ask/deny a finer-grained
    pattern on top, unchanged from before this gate existed. A binary that is
    none of those now asks (``confirm``) instead of silently falling through
    to ``TerminalExecutor``, which would have hard-rejected it with no way for
    the user to grant it. This mirrors how ``deny_patterns`` already
    short-circuits the chain before ``permissions.yaml`` is even evaluated —
    the same "position in the chain is authority" convention, not a new one.
    """

    def __init__(self, tier_config_path: Path, *, grants_path: Path | None = None) -> None:
        self._path = tier_config_path
        self._policy = load_command_tier_policy(tier_config_path)
        compiled: list[re.Pattern[str]] = []
        for i, pat in enumerate(self._policy.deny_patterns):
            try:
                compiled.append(re.compile(pat, flags=re.IGNORECASE))
            except re.error as e:
                raise CommandTierConfigError(
                    tier_config_path, f"deny_patterns[{i}]: invalid regex: {e}"
                ) from e
        self._deny_regexes = tuple(compiled)
        self._grants_cache = GrantStoreCache(grants_path) if grants_path is not None else None

    @property
    def allowed_commands(self) -> tuple[str, ...]:
        return self._policy.allowed_commands

    @property
    def allowed_path_prefixes(self) -> tuple[str, ...]:
        return self._policy.allowed_path_prefixes

    def _binary_allowed(self, binary: str, ctx: TurnContext) -> bool:
        if binary in self._policy.allowed_commands:
            return True
        if self._grants_cache is not None and binary in self._grants_cache.command_names():
            return True
        return binary in ctx.turn_command_grants

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        """Deny on ``deny_patterns``; else ask for a binary outside every allowlist."""
        if call.name != "run_command":
            return Decision(kind="allow")

        try:
            cmd_norm = norm_run_command_line(call.args)
        except ValueError as e:
            return Decision(kind="deny", message=str(e))
        if not cmd_norm:
            return Decision(
                kind="deny",
                message="run_command policy check needs argv, command, or shell/script",
            )

        try:
            segments = shell_script_segments(
                call.args, io=ShellIO() if heredoc_screening_enabled(ctx) else None
            )
        except UnscreenableScript as exc:
            if self._deny_regexes:
                return Decision(
                    kind="deny",
                    message=(
                        f"run_command script uses {exc} and cannot be screened against "
                        "deny_patterns; run the steps as separate argv calls or write the "
                        "content with write_file"
                    ),
                    error_kind="policy",
                )
            segments = []
        lines = [cmd_norm, *segments]
        for rx in self._deny_regexes:
            if any(rx.search(line) for line in lines):
                return Decision(kind="deny", message="denied by run_command deny_patterns policy")

        try:
            binary, _rest = parse_run_command(call.args)
        except ValueError:
            # norm_run_command_line succeeded above, so this call shape is
            # coherent; treat a parse mismatch here as non-fatal and let the
            # rest of the chain (and TerminalExecutor's own validation) judge
            # it, rather than denying a call the deny-regex preflight already
            # accepted.
            return Decision(kind="allow")

        if self._binary_allowed(binary, ctx):
            return Decision(kind="allow")

        return Decision(
            kind="confirm",
            message=f"`{binary}` is not on the allowed-commands list yet.",
            grant_key=binary,
            grant_kind="command",
        )


class RulesInspector:
    """Blocks tool calls whose serialized arguments contain any denied substring."""

    def __init__(self, denied_patterns: list[str]) -> None:
        self.denied_patterns = denied_patterns

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        del ctx
        args_str = str(call.args)
        for pattern in self.denied_patterns:
            if pattern in args_str:
                return Decision(kind="deny", message=f"Blocked by rules: {pattern}")
        return Decision(kind="allow")
