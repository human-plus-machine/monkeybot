"""Tool inspectors: ``run_command`` policy (allowlists + optional deny-regex YAML)."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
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
_SUBSTITUTION_RE = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


class UnscreenableScript(ValueError):
    """A shell script uses a construct the deny screening does not model (fail closed)."""


@dataclass(frozen=True)
class StdinSource:
    """Text a shell feeds to a command's stdin: a heredoc, a here-string, or ``< file``.

    ``owner`` is the prefix-stripped argv of the command that reads it; exactly one
    of ``text`` / ``path`` is set.
    """

    owner: tuple[str, ...]
    text: str | None = None
    path: str | None = None


_HEREDOC_PLACEHOLDER = "__MB_HEREDOC_{}__"
_HEREDOC_PLACEHOLDER_RE = re.compile(r"^__MB_HEREDOC_(\d+)__$")
_HEREDOC_DELIM_RE = re.compile(r"""-?[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|([^\s;&|<>()'"]+))""")


def split_heredocs(script: str) -> tuple[str, list[str]]:
    """Cut heredoc bodies out of ``script``.

    Each ``<<DELIM`` / ``<<-DELIM`` operator becomes a placeholder token so the
    command that owns it can be found after lexing; the body lines are dropped
    from the returned script and returned in order. Here-strings (``<<<``) are
    left alone. An unterminated heredoc raises ``UnscreenableScript``.
    """
    out: list[str] = []
    bodies: list[str] = []
    pending: list[tuple[str, bool]] = []  # (delimiter, strip leading tabs)
    quote = ""
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            out.append(ch)
        elif ch == "\\" and i + 1 < n:
            out.append(script[i : i + 2])
            i += 2
            continue
        elif not quote and script.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        elif not quote and script.startswith("<<", i):
            match = _HEREDOC_DELIM_RE.match(script, i + 2)
            if match is None:
                raise UnscreenableScript("heredoc without a delimiter")
            delim = match[1] if match[1] is not None else match[2] or match[3] or ""
            pending.append((delim, script[i + 2 : i + 3] == "-"))
            out.append(" " + _HEREDOC_PLACEHOLDER.format(len(bodies) + len(pending) - 1) + " ")
            i = match.end()
            continue
        elif ch == "\n" and not quote and pending:
            out.append("\n")
            i += 1
            for delim, strip_tabs in pending:
                body: list[str] = []
                while True:
                    if i >= n:
                        raise UnscreenableScript("unterminated heredoc")
                    end = script.find("\n", i)
                    line = script[i:] if end == -1 else script[i:end]
                    i = n if end == -1 else end + 1
                    if strip_tabs:
                        line = line.lstrip("\t")  # ``<<-`` strips leading tabs, as bash does
                    if line == delim:
                        break
                    body.append(line)
                bodies.append("\n".join(body))
            pending = []
            continue
        else:
            if ch in "'\"" and (not quote or quote == ch):
                quote = "" if quote else ch
            out.append(ch)
        i += 1
    if pending:
        raise UnscreenableScript("unterminated heredoc")
    return "".join(out), bodies


def _scan_script(script: str) -> tuple[str, str]:
    """``(separated, substitutable)`` views of ``script`` from one quote-aware pass.

    ``separated`` turns unquoted newlines into ``;`` so a quoted string spanning lines
    stays whole when lexed. ``substitutable`` blanks single-quoted text and escaped
    ``$``/backticks, where ``$(...)`` is literal. Constructs this screen cannot judge
    (heredocs, ``$'...'``) raise ``UnscreenableScript`` so the call fails closed.
    """
    sep: list[str] = []
    sub: list[str] = []
    quote = ""
    i = 0
    while i < len(script):
        ch = script[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            sep.append(ch)
            sub.append(" " if ch != "'" else ch)
        elif ch == "\\" and i + 1 < len(script):
            nxt = script[i + 1]
            if nxt == "\n" and not quote:
                sep.append(" ")
                sub.append(" ")
            else:
                sep.extend((ch, nxt))
                # An escaped ``$`` or backtick is literal, not a substitution.
                sub.extend((" ", " ") if nxt in "$`" else (ch, nxt))
            i += 1
        elif not quote and ch == "$" and script[i + 1 : i + 2] == "'":
            raise UnscreenableScript("ANSI-C $'...' quoting")
        elif not quote and ch == "<" and script[i : i + 3] == "<<<":
            sep.append("<<<")
            sub.append("<<<")
            i += 2
        elif not quote and ch == "<" and script[i : i + 2] == "<<":
            raise UnscreenableScript("heredoc")
        elif ch == "\n" and not quote:
            sep.append(";")
            sub.append("\n")
        else:
            if ch in "'\"" and (not quote or quote == ch):
                quote = "" if quote else ch
            sep.append(ch)
            sub.append(ch)
        i += 1
    return "".join(sep), "".join(sub)


def _split_shell_script(
    script: str, depth: int = 0, inputs: list[StdinSource] | None = None
) -> list[str]:
    """Return each simple command in ``script`` as its own normalized line.

    With ``inputs`` (a list to fill), heredocs are cut out instead of failing
    closed: a body read by a shell is split as a script of its own, every other
    body, here-string and ``< file`` is recorded in ``inputs`` for its reader.
    """
    segments: list[str] = []
    bodies: list[str] = []
    if inputs is not None:
        script, bodies = split_heredocs(script)
    separated, substitutable = _scan_script(script)
    if depth < _MAX_SHELL_NESTING:
        # ``$(...)`` and backticks run even inside double quotes.
        for match in _SUBSTITUTION_RE.finditer(substitutable):
            segments.extend(_split_shell_script(match[1] or match[2] or "", depth + 1, inputs))
    lexer = shlex.shlex(separated, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError as exc:
        raise UnscreenableScript("unparseable quoting") from exc
    current: list[str] = []
    fed: list[tuple[str | None, str | None]] = []  # (text, path) for ``current``'s stdin
    skip_target = ""
    for token in [*tokens, ";"]:
        if skip_target:
            # Redirect target, not a command word.
            if skip_target == "<<<":
                fed.append((token, None))
            elif skip_target == "<":
                fed.append((None, token))
            skip_target = ""
            continue
        if token and all(ch in _SHELL_PUNCTUATION for ch in token):
            if ("<" in token or ">" in token) and not token.endswith("("):
                if current and current[-1].isdigit():
                    current.pop()  # fd prefix of ``2>&1``
                skip_target = token
                continue
            if current or fed:
                segments.extend(_finish_command(current, fed, bodies, depth, inputs))
            current = []
            fed = []
        else:
            placeholder = _HEREDOC_PLACEHOLDER_RE.match(token) if bodies else None
            if placeholder is not None:
                fed.append((bodies[int(placeholder[1])], None))
            else:
                current.append(token)
    return segments


def _finish_command(
    argv: list[str],
    fed: list[tuple[str | None, str | None]],
    bodies: list[str],
    depth: int,
    inputs: list[StdinSource] | None,
) -> list[str]:
    """Lines for one simple command, plus whatever its stdin runs (shell) or feeds (others)."""
    lines = _command_lines(argv, depth, inputs) if argv else []
    if inputs is None or not fed:
        return lines
    owner = tuple(_strip_command_prefixes(argv))
    reads_script = (
        bool(owner)
        and Path(owner[0]).name in _SHELL_BINARIES
        and shell_script_arg(list(owner)) is None
    )
    for text, path in fed:
        if text is not None and reads_script:
            if depth >= _MAX_SHELL_NESTING:
                raise UnscreenableScript("deeply nested shell")
            lines.extend(_split_shell_script(text, depth + 1, inputs))
        else:
            inputs.append(StdinSource(owner=owner, text=text, path=path))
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


def _command_lines(
    argv: list[str], depth: int, inputs: list[StdinSource] | None = None
) -> list[str]:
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
        lines.extend(_split_shell_script(nested, depth + 1, inputs))
    if inner and Path(inner[0]).name in ("eval", "source", ".") and len(inner) > 1:
        raise UnscreenableScript(f"{Path(inner[0]).name} runs dynamic code")
    if inner and Path(inner[0]).name == "find" and depth < _MAX_SHELL_NESTING:
        lines.extend(_find_exec_lines(inner, depth, inputs))
    return lines


def _find_exec_lines(
    argv: list[str], depth: int, inputs: list[StdinSource] | None = None
) -> list[str]:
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
                lines.extend(_command_lines(cmd, depth + 1, inputs))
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


def shell_script_segments(
    args: dict[str, object], *, inputs: list[StdinSource] | None = None
) -> list[str]:
    """The commands a ``run_command`` call really runs, one normalized line each.

    The whole-call line from ``norm_run_command_line`` quotes a ``bash -c`` script
    as a single token and keeps wrappers like ``env``/``timeout`` in front, so
    line-anchored deny patterns never see the command that runs.

    Pass ``inputs=[]`` to screen heredocs instead of refusing them; the list is
    filled with what each command reads on stdin (see :func:`_split_shell_script`).
    """
    try:
        binary, rest = parse_run_command(args)
    except ValueError:
        return []
    return _command_lines([binary, *rest], 0, inputs)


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
                call.args, inputs=[] if heredoc_screening_enabled(ctx) else None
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
