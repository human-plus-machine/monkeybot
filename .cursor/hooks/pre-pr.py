#!/usr/bin/env python3
"""Block pull-request creation until local CI has passed for this repo.

Skip local CI (same idea as ``git push --no-verify``):

* Shell: ``gh pr create --no-verify ...`` or ``MONKEYBOT_SKIP_PR_CI=1 gh pr create ...``
* MCP ``create_pull_request``: set env ``MONKEYBOT_SKIP_PR_CI=1`` (or ``no_verify`` in tool
  input — the hook honors it but GitHub's API does not accept that field, so do not send it).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
REPO_NAME = os.path.basename(ROOT)
CREATE_PR = re.compile(r"(?:^|[^\w./-])gh\s+pr\s+create\b")
CREATE_TAIL = re.compile(r"gh\s+pr\s+create\b(.*)$", re.DOTALL)
REPO_FLAG = re.compile(r"(?:^|\s)(?:-R|--repo)(?:=|\s+)(\S+)")
CD = re.compile(r"(?:^|[;&|]\s*)cd\s+([^;&|\n]+)")
SKIP_CI_ENV = ("1", "true", "yes")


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


def gh_pr_create_tokens(command: str) -> list[str] | None:
    match = CREATE_TAIL.search(command)
    if match is None:
        return None
    tail = match.group(1) or ""
    try:
        return shlex.split(tail, posix=os.name != "nt")
    except ValueError:
        return tail.split()


def command_has_no_verify(command: str) -> bool:
    tokens = gh_pr_create_tokens(command)
    return tokens is not None and "--no-verify" in tokens


def skip_ci_for_shell(command: str) -> bool:
    return skip_ci_env() or command_has_no_verify(command)


def skip_ci_for_mcp(payload: dict) -> bool:
    if skip_ci_env():
        return True
    if payload.get("no_verify") or payload.get("skip_ci"):
        return True
    return False


def strip_no_verify(command: str) -> str:
    match = CREATE_TAIL.search(command)
    if match is None:
        return command
    tokens = gh_pr_create_tokens(command)
    if tokens is None or "--no-verify" not in tokens:
        return command
    filtered = [t for t in tokens if t != "--no-verify"]
    head = command[: match.start()]
    rebuilt = "gh pr create"
    if filtered:
        rebuilt += " " + " ".join(shlex.quote(t) for t in filtered)
    return head + rebuilt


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
