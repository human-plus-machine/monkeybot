#!/usr/bin/env python3
"""Block pull-request creation until local CI has passed for this repo.

Skip local CI (same idea as ``git push --no-verify``):

* Shell: ``gh pr create --no-verify ...`` or ``MONKEYBOT_SKIP_PR_CI=1 gh pr create ...``.
  ``--no-verify`` is not a gh flag. ``preToolUse`` deletes that one argument and
  prefixes the same simple command with ``MONKEYBOT_SKIP_PR_CI=1``, so the later
  shell gate still skips CI. Quotes, operators, redirections, and expansions stay
  as written. The text ``--no-verify`` inside a title or body does not skip.
* MCP ``create_pull_request``: set env ``MONKEYBOT_SKIP_PR_CI=1`` (or ``no_verify`` in tool
  input — the hook honors it but GitHub's API does not accept that field, so do not send it).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
REPO_NAME = os.path.basename(ROOT)
CREATE_PR = re.compile(r"(?:^|[^\w./-])gh\s+pr\s+create\b")
_GH_PR_CREATE = re.compile(r"gh\s+pr\s+create\b")
REPO_FLAG = re.compile(r"(?:^|\s)(?:-R|--repo)(?:=|\s+)(\S+)")
CD = re.compile(r"(?:^|[;&|]\s*)cd\s+([^;&|\n]+)")
SKIP_CI_ENV = ("1", "true", "yes")
_SKIP_PREFIX = "MONKEYBOT_SKIP_PR_CI="
_WORD_BREAK = set(" \t\n;&|")


def emit(
    permission: str,
    message: str | None = None,
    *,
    updated_input: dict | None = None,
) -> None:
    payload: dict[str, object] = {"permission": permission}
    if message:
        payload["user_message"] = message
        payload["agent_message"] = message
    if updated_input is not None:
        payload["updated_input"] = updated_input
    json.dump(payload, sys.stdout)
    sys.stdout.write("\n")


def allow(*, updated_input: dict | None = None) -> None:
    emit("allow", updated_input=updated_input)
    raise SystemExit(0)


def deny(message: str) -> None:
    emit("deny", message)
    raise SystemExit(0)


def in_repo(path: str) -> bool:
    try:
        return os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(ROOT)]
        ) == os.path.realpath(ROOT)
    except ValueError:
        return False


def is_this_repo(value: str) -> bool:
    name = value.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    return name == REPO_NAME


def effective_cwd(cwd: str, command: str) -> str:
    base = cwd or ROOT
    matches = CD.findall(command)
    if not matches:
        return base
    target = matches[-1].strip().strip('"').strip("'")
    target = os.path.expanduser(target)
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(base, target))
    return target


def skip_ci_env() -> bool:
    return os.environ.get("MONKEYBOT_SKIP_PR_CI", "").strip().lower() in SKIP_CI_ENV


def _skip_single(command: str, i: int) -> int:
    n = len(command)
    i += 1
    while i < n and command[i] != "'":
        i += 1
    return i + 1 if i < n else n


def _skip_backtick(command: str, i: int) -> int:
    n = len(command)
    i += 1
    while i < n:
        if command[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if command[i] == "`":
            return i + 1
        i += 1
    return n


def _skip_paren(command: str, open_at: int) -> int:
    n = len(command)
    i = open_at + 1
    depth = 1
    while i < n and depth:
        c = command[i]
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "'":
            i = _skip_single(command, i)
            continue
        if c == '"':
            i = _skip_double(command, i)
            continue
        if c == "`":
            i = _skip_backtick(command, i)
            continue
        if c == "$" and i + 1 < n and command[i + 1] == "(":
            i = _skip_paren(command, i + 1)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        i += 1
    return i


def _skip_double(command: str, i: int) -> int:
    n = len(command)
    i += 1
    while i < n:
        c = command[i]
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == '"':
            return i + 1
        if c == "$" and i + 1 < n and command[i + 1] == "(":
            i = _skip_paren(command, i + 1)
            continue
        if c == "`":
            i = _skip_backtick(command, i)
            continue
        i += 1
    return n


def _word_end(command: str, i: int) -> int:
    n = len(command)
    while i < n:
        c = command[i]
        if c in _WORD_BREAK:
            break
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "'":
            i = _skip_single(command, i)
            continue
        if c == '"':
            i = _skip_double(command, i)
            continue
        if c == "`":
            i = _skip_backtick(command, i)
            continue
        if c == "$" and i + 1 < n and command[i + 1] == "(":
            i = _skip_paren(command, i + 1)
            continue
        i += 1
    return i


def _separator_len(command: str, i: int) -> int:
    if command.startswith(("&&", "||", "|&"), i):
        return 2
    if command[i] in ";&|\n":
        return 1
    return 0


def _skip_ws(command: str, i: int) -> int:
    n = len(command)
    while i < n:
        if command[i] in " \t":
            i += 1
            continue
        if command.startswith("\\\n", i):
            i += 2
            continue
        if command.startswith("\\\r\n", i):
            i += 3
            continue
        break
    return i


def _tokens(command: str) -> list[tuple[str, int, int]]:
    tokens: list[tuple[str, int, int]] = []
    i = 0
    n = len(command)
    while i < n:
        i = _skip_ws(command, i)
        if i >= n:
            break
        if command[i] == "#":
            i += 1
            while i < n and command[i] != "\n":
                i += 1
            continue
        sep = _separator_len(command, i)
        if sep:
            tokens.append(("sep", i, i + sep))
            i += sep
            continue
        end = _word_end(command, i)
        if end <= i:
            end = i + 1
        tokens.append(("word", i, end))
        i = end
    return tokens


def _gh_pr_create_span(command: str) -> tuple[int, int] | None:
    word_starts = {start for kind, start, _end in _tokens(command) if kind == "word"}
    for match in CREATE_PR.finditer(command):
        inner = _GH_PR_CREATE.search(match.group(0))
        if inner is None:
            continue
        start = match.start() + inner.start()
        if start in word_starts:
            return start, match.start() + inner.end()
    return None


def _simple_command_words(command: str) -> list[tuple[int, int]] | None:
    span = _gh_pr_create_span(command)
    if span is None:
        return None
    gh_start = span[0]
    tokens = _tokens(command)
    idx = next(
        (n for n, (kind, start, _end) in enumerate(tokens) if kind == "word" and start == gh_start),
        None,
    )
    if idx is None:
        return None
    left = idx
    while left > 0 and tokens[left - 1][0] != "sep":
        left -= 1
    right = idx + 1
    while right < len(tokens) and tokens[right][0] != "sep":
        right += 1
    return [(start, end) for kind, start, end in tokens[left:right] if kind == "word"]


def _gh_arg_spans(command: str) -> list[tuple[int, int]]:
    span = _gh_pr_create_span(command)
    words = _simple_command_words(command)
    if span is None or words is None:
        return []
    create_end = span[1]
    return [(start, end) for start, end in words if start >= create_end]


def _word_text(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return raw


def _is_no_verify(raw: str) -> bool:
    return _word_text(raw) == "--no-verify"


def _is_skip_assignment(raw: str) -> bool:
    if not raw.startswith(_SKIP_PREFIX):
        return False
    value = raw[len(_SKIP_PREFIX) :]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value.strip().lower() in SKIP_CI_ENV


def command_has_no_verify(command: str) -> bool:
    return any(_is_no_verify(command[start:end]) for start, end in _gh_arg_spans(command))


def _command_has_skip_assignment(command: str) -> bool:
    words = _simple_command_words(command)
    if words is None:
        return False
    return any(_is_skip_assignment(command[start:end]) for start, end in words)


def skip_ci_for_shell(command: str) -> bool:
    return skip_ci_env() or command_has_no_verify(command) or _command_has_skip_assignment(command)


def skip_ci_for_mcp(payload: dict) -> bool:
    return skip_ci_env() or bool(payload.get("no_verify") or payload.get("skip_ci"))


def _drop_word(command: str, start: int, end: int) -> str:
    if start > 0 and command[start - 1] in " \t":
        start -= 1
    elif end < len(command) and command[end] in " \t":
        end += 1
    return command[:start] + command[end:]


def strip_no_verify(command: str) -> str:
    words = _simple_command_words(command)
    if not words:
        return command
    flags = [(s, e) for s, e in _gh_arg_spans(command) if _is_no_verify(command[s:e])]
    if not flags:
        return command
    if not any(_is_skip_assignment(command[s:e]) for s, e in words):
        prefix = "MONKEYBOT_SKIP_PR_CI=1 "
        at = words[0][0]
        command = command[:at] + prefix + command[at:]
        shift = len(prefix)
        flags = [(s + shift, e + shift) for s, e in flags]
    for start, end in reversed(flags):
        command = _drop_word(command, start, end)
    return command


def shell_targets_this_repo(data: dict, command: str, action: str) -> bool:
    flagged = REPO_FLAG.search(command)
    if flagged is not None:
        return is_this_repo(flagged.group(1))
    cwd = str(data.get("cwd") or "")
    if cwd or CD.search(command):
        return in_repo(effective_cwd(cwd, command))
    roots = data.get("workspace_roots") or []
    if len(roots) != 1 or not in_repo(str(roots[0])):
        deny(
            f"Set the shell working directory to the repository before {action} "
            "so local CI runs in the right project."
        )
    return True


def run_ci() -> int:
    completed = subprocess.run(
        ["bash", "scripts/ci-local.sh", "--if-needed"],
        cwd=ROOT,
        stdout=sys.stderr,
    )
    return completed.returncode


def gate_shell(data: dict) -> None:
    command = str(data.get("command") or "")
    if CREATE_PR.search(command) is None:
        allow()

    if not shell_targets_this_repo(data, command, "creating a pull request"):
        allow()

    if skip_ci_for_shell(command):
        allow()

    if run_ci() != 0:
        deny("Local CI failed, so the pull request was not created.")
    allow()


def gate_pre_tool_use(data: dict) -> None:
    if str(data.get("tool_name") or "") != "Shell":
        allow()

    raw = data.get("tool_input") or {}
    if not isinstance(raw, dict):
        allow()
    command = str(raw.get("command") or "")
    if CREATE_PR.search(command) is None:
        allow()

    if not shell_targets_this_repo(data, command, "creating a pull request"):
        allow()

    if not skip_ci_for_shell(command):
        allow()

    stripped = strip_no_verify(command)
    if stripped != command:
        allow(updated_input={**raw, "command": stripped})
    allow()


def gate_mcp(data: dict) -> None:
    if data.get("tool_name") != "create_pull_request":
        allow()
    raw = data.get("tool_input") or {}
    if isinstance(raw, str):
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            deny("create_pull_request input was not valid JSON, so local CI did not run.")
    elif isinstance(raw, dict):
        payload = raw
    else:
        payload = {}
    repo = str(payload.get("repo") or "")
    if not repo:
        deny(
            "create_pull_request is missing a repo, so local CI cannot tell which project to test."
        )
    if not is_this_repo(repo):
        allow()
    if skip_ci_for_mcp(payload):
        allow()
    if run_ci() != 0:
        deny("Local CI failed, so the pull request was not created.")
    allow()


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        deny("Local CI hook received invalid input.")
    event = str(data.get("hook_event_name") or "")
    if event == "preToolUse":
        gate_pre_tool_use(data)
    elif event == "beforeMCPExecution" or (
        not event and data.get("tool_name") == "create_pull_request"
    ):
        gate_mcp(data)
    else:
        gate_shell(data)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        deny(f"Local CI hook failed: {exc}")
