"""Pre-PR hook: --no-verify must skip CI without rewriting the rest of the shell."""

from __future__ import annotations

import importlib.util
import io
import json
import re
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PRE_PR = ROOT / ".cursor" / "hooks" / "pre-pr.py"
HOOKS_JSON = ROOT / ".cursor" / "hooks.json"


def _load():
    spec = importlib.util.spec_from_file_location("monkeybot_pre_pr_hook", PRE_PR)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MONKEYBOT_SKIP_PR_CI", raising=False)
    return _load()


def _invoke(fn, data: dict) -> dict:
    buf = io.StringIO()
    with redirect_stdout(buf), pytest.raises(SystemExit) as raised:
        fn(data)
    assert raised.value.code in (0, None)
    return json.loads(buf.getvalue())


def _cwd(hook) -> str:
    return hook.ROOT


def _pre(hook, command: str) -> dict:
    return {
        "hook_event_name": "preToolUse",
        "tool_name": "Shell",
        "cwd": _cwd(hook),
        "tool_input": {"command": command},
    }


def _shell(hook, command: str) -> dict:
    return {
        "hook_event_name": "beforeShellExecution",
        "command": command,
        "cwd": _cwd(hook),
    }


def test_strip_no_verify_removes_only_the_flag_token(hook) -> None:
    heredoc = 'gh pr create --no-verify --body "$(cat <<EOF\nhello && world\nEOF\n)"'
    cases = {
        'gh pr create --no-verify --title "x" && echo done': (
            'MONKEYBOT_SKIP_PR_CI=1 gh pr create --title "x" && echo done'
        ),
        'gh pr create --no-verify --title "$TITLE" --body "$(cat note.txt)" 2>&1': (
            'MONKEYBOT_SKIP_PR_CI=1 gh pr create --title "$TITLE" --body "$(cat note.txt)" 2>&1'
        ),
        heredoc: heredoc.replace(" --no-verify", "", 1).replace(
            "gh pr create", "MONKEYBOT_SKIP_PR_CI=1 gh pr create", 1
        ),
        'cd /repo && gh pr create --no-verify --title "a && b"': (
            'cd /repo && MONKEYBOT_SKIP_PR_CI=1 gh pr create --title "a && b"'
        ),
        'gh pr create --title "x" && echo --no-verify': (
            'gh pr create --title "x" && echo --no-verify'
        ),
        "sudo gh pr create --no-verify --title t": (
            "MONKEYBOT_SKIP_PR_CI=1 sudo gh pr create --title t"
        ),
        'echo "gh pr create --title x" && gh pr create --no-verify --title "y"': (
            'echo "gh pr create --title x" && MONKEYBOT_SKIP_PR_CI=1 gh pr create --title "y"'
        ),
        "gh pr create --no-verify --title t # note": (
            "MONKEYBOT_SKIP_PR_CI=1 gh pr create --title t # note"
        ),
        "gh pr create --title t # --no-verify": "gh pr create --title t # --no-verify",
    }
    for command, expected in cases.items():
        assert hook.strip_no_verify(command) == expected
    commented = "gh pr create --title t # --no-verify"
    assert hook.command_has_no_verify(commented) is False


def test_title_text_does_not_skip_the_shell_gate(hook, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hook, "run_ci", lambda: calls.append("ci") or 0)
    command = 'gh pr create --title "fix --no-verify handling" --body "see --no-verify"'
    decision = _invoke(hook.gate_shell, _shell(hook, command))
    assert decision["permission"] == "allow"
    assert calls == ["ci"]
    matcher = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]["beforeShellExecution"][
        0
    ]["matcher"]
    assert re.search(matcher, command)


def test_rewritten_command_still_skips_local_ci(hook, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hook, "run_ci", lambda: calls.append("ci") or 0)
    command = "gh pr create --no-verify --title t"
    pre = _invoke(hook.gate_pre_tool_use, _pre(hook, command))
    rewritten = pre["updated_input"]["command"]
    assert "--no-verify" not in rewritten.split()
    shell = _invoke(hook.gate_shell, _shell(hook, rewritten))
    assert shell["permission"] == "allow"
    assert calls == []
