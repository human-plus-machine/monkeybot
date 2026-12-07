"""Tests for the ``wsp.python_screen`` heredoc handling and Python AST screen."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from monkeybot.core.config.settings import (
    DEFAULT_WSP_DENY_CALLS,
    WspConfig,
    wsp_config_from_section,
)
from monkeybot.core.context import TurnContext
from monkeybot.core.tools.inspector import (
    CommandTierInspector,
    InspectorToolCall,
    StdinSource,
    UnscreenableScript,
    format_denial,
    shell_script_segments,
    split_heredocs,
)
from monkeybot.core.tools.python_screen import (
    PythonScreenInspector,
    is_python_interpreter,
    python_sources,
    screen_python,
)


def _ctx(wsp: WspConfig | None = None, workspace_root: Path | None = None) -> TurnContext:
    config: Any = SimpleNamespace(wsp=wsp) if wsp is not None else None
    return TurnContext(
        thread_id="t",
        request_id="r",
        agent_md="",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
        workspace_root=workspace_root,
        config=config,
    )


_ON = wsp_config_from_section({"enabled": True})
_OFF = WspConfig()


def _call(**args: object) -> InspectorToolCall:
    return InspectorToolCall("1", "run_command", dict(args))


def _bash(script: str) -> InspectorToolCall:
    return _call(argv=["bash", "-c", script])


# --------------------------------------------------------------------- heredoc split


def test_split_heredocs_cuts_bodies_and_keeps_here_strings() -> None:
    script = "cat > f <<'EOF'\nhello $x\nEOF\npython3 <<< 'print(1)'\n"
    stripped, bodies = split_heredocs(script)
    assert bodies == ["hello $x"]
    assert "hello" not in stripped
    assert "<<<" in stripped


def test_split_heredocs_dash_strips_tabs() -> None:
    _, bodies = split_heredocs("python3 - <<-PY\n\timport os\n\tPY\n")
    assert bodies == ["import os"]


def test_split_heredocs_two_on_one_line() -> None:
    _, bodies = split_heredocs("cat <<A <<B\na\nA\nb\nB\n")
    assert bodies == ["a", "b"]


def test_split_heredocs_ignores_quoted_operator() -> None:
    stripped, bodies = split_heredocs("echo 'a << b'\n")
    assert bodies == []
    assert stripped == "echo 'a << b'\n"


@pytest.mark.parametrize("script", ["cat <<EOF\nnever closed\n", "cat <<"])
def test_split_heredocs_unterminated_fails_closed(script: str) -> None:
    with pytest.raises(UnscreenableScript):
        split_heredocs(script)


def test_segments_attribute_stdin_to_its_reader() -> None:
    inputs: list[StdinSource] = []
    segments = shell_script_segments(
        {"argv": ["bash", "-c", "python3 - <<EOF\nprint(1)\nEOF\nbash <<X\nrm -rf build\nX\n"]},
        inputs=inputs,
    )
    assert "rm -rf build" in segments  # a shell-read body is screened as a script
    assert inputs == [StdinSource(owner=("python3", "-"), text="print(1)")]


def test_segments_without_inputs_still_refuse_heredocs() -> None:
    with pytest.raises(UnscreenableScript, match="heredoc"):
        shell_script_segments({"argv": ["bash", "-c", "cat <<EOF\nx\nEOF\n"]})


# --------------------------------------------------------------------- AST screen


def _names(code: str, **kw: Any) -> list[str]:
    deny_calls = kw.get("deny_calls", DEFAULT_WSP_DENY_CALLS)
    deny_imports = kw.get("deny_imports", ())
    return [f.name for f in screen_python(code, deny_calls, deny_imports) if f.kind == "violation"]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("import subprocess\nsubprocess.run(['ls'])", "subprocess.run"),
        ("import subprocess as sp\nsp.Popen(['ls'])", "subprocess.Popen"),
        ("from os import system\nsystem('ls')", "os.system"),
        ("import os\nos.execvp('ls', ['ls'])", "os.execvp"),
        ("import shutil\nrun = shutil.rmtree", "shutil.rmtree"),
        ("from subprocess import *\ncheck_output(['ls'])", "subprocess.check_output"),
        ("exec('import os; os.system(1)')", "os.system"),
    ],
)
def test_screen_flags_policy_escapes(code: str, expected: str) -> None:
    assert expected in _names(code)


@pytest.mark.parametrize(
    "code",
    [
        "import os\nprint(os.path.exists('x'))",
        "# subprocess.run(['rm'])\nprint('os.system is not called')",
        "import json\njson.dumps({'a': 1})",
    ],
)
def test_screen_ignores_comments_strings_and_safe_calls(code: str) -> None:
    assert screen_python(code, DEFAULT_WSP_DENY_CALLS, ()) == []


def test_screen_deny_imports() -> None:
    assert "import ctypes" in _names("import ctypes", deny_imports=("ctypes",))
    assert "import ctypes.util" in _names("import ctypes.util", deny_imports=("ctypes",))
    assert _names("import ctypes", deny_imports=()) == []


@pytest.mark.parametrize(
    "code",
    [
        "def f(:\n  pass",
        "import importlib\nimportlib.import_module(name)",
        "__import__(name)",
        "eval(user_code)",
    ],
)
def test_screen_needs_review(code: str) -> None:
    findings = screen_python(code, DEFAULT_WSP_DENY_CALLS, ())
    assert findings and all(f.kind == "needs_review" for f in findings)


# --------------------------------------------------------------------- sources


@pytest.mark.parametrize(
    ("argv", "index"),
    [
        (["python"], 0),
        (["python3.12", "-c", "x"], 0),
        (["./python", "x.py"], 0),
        ([".venv/bin/python", "x.py"], 0),
        (["uv", "run", "--frozen", "python", "x.py"], 3),
        (["uv", "run", "pytest"], None),
        (["pythonic"], None),
    ],
)
def test_is_python_interpreter(argv: list[str], index: int | None) -> None:
    assert is_python_interpreter(argv) == index


def test_sources_from_c_script_heredoc_herestring_and_redirect(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "run.py").write_text("print('script')", encoding="utf-8")
    (tmp_path / "sub" / "feed.py").write_text("print('fed')", encoding="utf-8")
    script = (
        "python3 -c 'print(1)'; python3 run.py; python3 - <<EOF\nprint(2)\nEOF\n"
        "python3 <<< 'print(3)'; python3 < feed.py; python3 -m pytest"
    )
    sources = python_sources(
        {"argv": ["bash", "-c", script], "cwd": "sub"},
        workspace_root=tmp_path,
        max_script_bytes=1 << 20,
    )
    assert sorted(s.code or "" for s in sources) == sorted(
        ["print(1)", "print('script')", "print(2)", "print(3)", "print('fed')"]
    )


def test_sources_script_outside_workspace_is_unreadable(tmp_path: Path) -> None:
    sources = python_sources(
        {"argv": ["python3", "../../etc/x.py"]}, workspace_root=tmp_path, max_script_bytes=1024
    )
    assert len(sources) == 1 and sources[0].code is None


def test_sources_missing_script_is_skipped(tmp_path: Path) -> None:
    assert (
        python_sources(
            {"argv": ["python3", "nope.py"]}, workspace_root=tmp_path, max_script_bytes=1024
        )
        == []
    )


def test_stdin_of_a_script_is_data_not_code(tmp_path: Path) -> None:
    (tmp_path / "run.py").write_text("print(1)", encoding="utf-8")
    sources = python_sources(
        {"argv": ["bash", "-c", "python3 run.py <<EOF\nimport os; os.system('x')\nEOF\n"]},
        workspace_root=tmp_path,
        max_script_bytes=1024,
    )
    assert [s.code for s in sources] == ["print(1)"]


# --------------------------------------------------------------------- inspector


@pytest.mark.asyncio
async def test_inspector_off_allows_everything() -> None:
    call = _call(argv=["python3", "-c", "import os; os.system('rm -rf /')"])
    assert (await PythonScreenInspector().check(call, _ctx(_OFF))).kind == "allow"
    assert (await PythonScreenInspector().check(call, _ctx(None))).kind == "allow"


@pytest.mark.asyncio
async def test_inspector_denies_violation_with_code() -> None:
    call = _bash("python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['ls'])\nEOF\n")
    decision = await PythonScreenInspector().check(call, _ctx(_ON))
    assert decision.kind == "deny"
    assert decision.error_code == "python_screen_violation"
    payload = json.loads(format_denial(decision.message, code=decision.error_code))
    assert payload["details"]["code"] == "python_screen_violation"
    assert "subprocess.run" in payload["message"]


@pytest.mark.asyncio
async def test_inspector_allows_clean_python(tmp_path: Path) -> None:
    (tmp_path / "ok.py").write_text("import json\nprint(json.dumps({}))", encoding="utf-8")
    ctx = _ctx(_ON, workspace_root=tmp_path)
    for call in (
        _call(argv=["python3", "ok.py"]),
        _bash("python3 - <<EOF\nprint(1)\nEOF\n"),
        _call(argv=["ls", "-la"]),
    ):
        assert (await PythonScreenInspector().check(call, ctx)).kind == "allow", call


@pytest.mark.asyncio
async def test_inspector_unreadable_follows_on_unreadable() -> None:
    call = _call(argv=["python3", "-c", "eval(code)"])
    deny = await PythonScreenInspector().check(call, _ctx(_ON))
    assert deny.kind == "deny" and deny.error_code == "python_screen_unreadable"
    lenient = wsp_config_from_section(
        {"enabled": True, "python_screen": {"on_unreadable": "allow"}}
    )
    assert (await PythonScreenInspector().check(call, _ctx(lenient))).kind == "allow"


@pytest.mark.asyncio
async def test_inspector_ignores_other_tools() -> None:
    call = InspectorToolCall(
        "1", "write_file", {"path": "x.py", "content": "import os; os.system(1)"}
    )
    assert (await PythonScreenInspector().check(call, _ctx(_ON))).kind == "allow"


# --------------------------------------------------------------------- CommandTierInspector


def _tier(tmp_path: Path) -> CommandTierInspector:
    path = tmp_path / "policy.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "allowed_commands": ["bash", "cat", "python3", "rm"],
                "deny_patterns": [r"^rm\s+-rf"],
            }
        ),
        encoding="utf-8",
    )
    return CommandTierInspector(path)


@pytest.mark.asyncio
async def test_tier_screens_heredocs_when_flag_on(tmp_path: Path) -> None:
    inspector = _tier(tmp_path)
    benign = _bash("cat > notes.md <<'EOF'\nhello\nEOF\n")
    assert (await inspector.check(benign, _ctx(_OFF))).kind == "deny"  # today: refused
    assert (await inspector.check(benign, _ctx(_ON))).kind == "allow"
    shell_body = _bash("bash <<EOF\nrm -rf build\nEOF\n")
    assert (await inspector.check(shell_body, _ctx(_ON))).kind == "deny"


@pytest.mark.asyncio
async def test_tier_unterminated_heredoc_still_denied_when_flag_on(tmp_path: Path) -> None:
    decision = await _tier(tmp_path).check(_bash("cat <<EOF\nno end\n"), _ctx(_ON))
    assert decision.kind == "deny"
    assert decision.message is not None and "unterminated heredoc" in decision.message
