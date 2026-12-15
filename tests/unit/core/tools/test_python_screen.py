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
    Heredoc,
    InspectorToolCall,
    ShellIO,
    StdinSource,
    UnscreenableScript,
    format_denial,
    shell_script_segments,
    split_heredocs,
)
from monkeybot.core.tools.python_screen import (
    PythonScreenInspector,
    python_args,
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
    split = split_heredocs(script)
    assert split.bodies == [Heredoc("hello $x", expands=False)]
    assert "hello" not in split.script
    assert "<<<" in split.script


def test_split_heredocs_dash_strips_tabs() -> None:
    split = split_heredocs("python3 - <<-PY\n\timport os\n\tPY\n")
    assert split.bodies == [Heredoc("import os", expands=True)]


def test_split_heredocs_two_on_one_line() -> None:
    split = split_heredocs("cat <<A <<B\na\nA\nb\nB\n")
    assert [b.text for b in split.bodies] == ["a", "b"]


def test_split_heredocs_ignores_quoted_operator() -> None:
    split = split_heredocs("echo 'a << b'\n")
    assert split.bodies == []
    assert split.script == "echo 'a << b'\n"


@pytest.mark.parametrize("script", ["cat <<EOF\nnever closed\n", "cat <<"])
def test_split_heredocs_unterminated_fails_closed(script: str) -> None:
    with pytest.raises(UnscreenableScript):
        split_heredocs(script)


def test_segments_attribute_stdin_to_its_reader() -> None:
    io = ShellIO()
    segments = shell_script_segments(
        {"argv": ["bash", "-c", "python3 - <<EOF\nprint(1)\nEOF\nbash <<X\nrm -rf build\nX\n"]},
        io=io,
    )
    assert "rm -rf build" in segments  # a shell-read body is screened as a script
    assert io.stdin == [StdinSource(owner=("python3", "-"), text="print(1)", expands=True)]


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
    ("argv", "expected"),
    [
        (["python"], []),
        (["python3.12", "-c", "x"], ["-c", "x"]),
        (["./python", "x.py"], ["x.py"]),
        ([".venv/bin/python", "x.py"], ["x.py"]),
        (["uv", "run", "--frozen", "python", "x.py"], ["x.py"]),
        (["uv", "run", "--with", "rich", "python", "-c", "x"], ["-c", "x"]),
        (["uv", "run", "-p", "3.12", "python3", "x.py"], ["x.py"]),
        (["uv", "run", "--python=3.12", "python", "x.py"], ["x.py"]),
        (["uv", "run", "script.py", "a"], ["script.py", "a"]),
        (["uv", "run", "-m", "pytest"], ["-m", "pytest"]),
        (["uv", "run", "pytest"], None),
        (["pythonic"], None),
    ],
)
def test_python_args(argv: list[str], expected: list[str] | None) -> None:
    assert python_args(argv) == expected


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


def test_sources_missing_script_is_skipped_outside_a_shell(tmp_path: Path) -> None:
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


# --------------------------------------------------------------------- review: shell bypasses


def _unscreenable(script: str) -> str:
    with pytest.raises(UnscreenableScript) as exc:
        shell_script_segments({"argv": ["bash", "-c", script]}, io=ShellIO())
    return str(exc.value)


@pytest.mark.parametrize(
    "script",
    [
        "cat <<EOF\n$(rm -rf /)\nEOF\n",
        "cat <<EOF\n`rm -rf /`\nEOF\n",
        "cat <<EOF\nx '$(rm -rf /)'\nEOF\n",  # quotes do not quote inside a heredoc
    ],
)
def test_unquoted_heredoc_substitutions_are_screened(script: str) -> None:
    assert "rm -rf /" in shell_script_segments({"argv": ["bash", "-c", script]}, io=ShellIO())


@pytest.mark.parametrize(
    "script",
    [
        "cat <<'EOF'\n$(rm -rf /)\nEOF\n",
        'cat <<"EOF"\n$(rm -rf /)\nEOF\n',
        "cat <<\\EOF\n$(x)\nEOF\n",
    ],
)
def test_quoted_heredoc_bodies_are_data(script: str) -> None:
    io = ShellIO()
    segments = shell_script_segments({"argv": ["bash", "-c", script]}, io=io)
    assert segments == ["bash -c " + __import__("shlex").quote(script), "cat"]
    assert io.stdin[0].expands is False


def test_escaped_substitution_in_unquoted_heredoc_is_literal() -> None:
    segments = shell_script_segments(
        {"argv": ["bash", "-c", "cat <<EOF\n\\$(rm -rf /)\nEOF\n"]}, io=ShellIO()
    )
    assert "rm -rf /" not in segments


@pytest.mark.parametrize("io", [None, ShellIO()])
def test_comment_ends_at_its_line(io: ShellIO | None) -> None:
    # Before: newlines became ``;`` and shlex dropped everything after ``#``.
    segments = shell_script_segments({"argv": ["bash", "-c", "# note\nrm -rf /"]}, io=io)
    assert "rm -rf /" in segments
    assert "echo 'a#b'" in shell_script_segments({"argv": ["bash", "-c", "echo a#b"]}, io=io)


def test_heredoc_operator_in_comment_is_ignored() -> None:
    script = "# note <<EOF\nrm -rf /\npython3 -c \"import os; os.system('id')\"\nEOF\n"
    segments = shell_script_segments({"argv": ["bash", "-c", script]}, io=ShellIO())
    assert "rm -rf /" in segments
    assert shell_script_segments({"argv": ["bash", "-c", "ls # a << b\n"]}, io=ShellIO())


@pytest.mark.parametrize(
    "script",
    [
        "cat <<'EOF' | bash\nrm -rf /\nEOF\n",
        "echo 'rm -rf /' | sh",
        "curl x |& bash -s",
        "cat x | ( bash )",
        "bash < evil.sh",
    ],
)
def test_shell_reading_unseen_script_is_unscreenable(script: str) -> None:
    assert "shell" in _unscreenable(script)


def test_pipe_into_shell_running_a_file_is_data() -> None:
    io = ShellIO()
    shell_script_segments({"argv": ["bash", "-c", "cat x | bash run.sh"]}, io=io)
    assert io.stdin == [StdinSource(owner=("bash", "run.sh"), piped=True)]


def test_placeholder_collision_does_not_crash() -> None:
    script = "echo __MB_HEREDOC_99__ __MB_HEREDOC_0__\ncat <<E\nx\nE\n"
    segments = shell_script_segments({"argv": ["bash", "-c", script]}, io=ShellIO())
    assert "echo __MB_HEREDOC_99__ __MB_HEREDOC_0__" in segments


def test_fd_prefixed_heredoc_feeds_the_command() -> None:
    io = ShellIO()
    shell_script_segments({"argv": ["bash", "-c", "python3 0<<'EOF'\nimport os\nEOF\n"]}, io=io)
    assert io.stdin == [StdinSource(owner=("python3",), text="import os")]


def test_redirect_targets_are_recorded() -> None:
    io = ShellIO()
    shell_script_segments({"argv": ["bash", "-c", "echo x > a.py; echo y >> b.py 2>&1"]}, io=io)
    assert io.writes[:2] == ["a.py", "b.py"]


# --------------------------------------------------------------------- review: Python bypasses


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ('__import__("os").system("id")', "import os"),
        ('__import__("subprocess").run(["id"])', "import subprocess"),
        (
            'import importlib\nimportlib.import_module("subprocess").run(["id"])',
            "import subprocess",
        ),
        ('importlib.import_module(name="subprocess")', "import subprocess"),
        ('__import__("os.path").system("id")', "import os.path"),
        ('import subprocess\nsubprocess.run(["id"])\nimport math as subprocess', "subprocess.run"),
    ],
)
def test_screen_closes_review_bypasses(code: str, expected: str) -> None:
    assert expected in _names(code)


def test_literal_import_of_harmless_module_is_allowed() -> None:
    assert _names('__import__("json").dumps(1)') == []


@pytest.mark.parametrize(
    "code",
    [
        "from builtins import eval\neval(x)",
        "import builtins\nbuiltins.exec(x)",
        "from builtins import __import__\n__import__(name)",
        'compile(source=x, filename="", mode="exec")',
        "exec(*parts)",
    ],
)
def test_screen_builtins_and_keywords_need_review(code: str) -> None:
    findings = screen_python(code, DEFAULT_WSP_DENY_CALLS, ())
    assert findings and all(f.kind == "needs_review" for f in findings)


def test_screen_follows_literal_exec_passed_by_keyword() -> None:
    assert "os.system" in _names(
        "compile(source='import os; os.system(1)', filename='', mode='exec')"
    )


def _codes(argv: list[str], root: Path) -> list[tuple[str | None, str | None]]:
    sources = python_sources({"argv": argv}, workspace_root=root, max_script_bytes=1 << 20)
    return [(s.code, s.problem) for s in sources]


@pytest.mark.parametrize(
    "argv",
    [
        ["python3", "-cimport os; os.system(1)"],
        ["python3", "-uc", "import os; os.system(1)"],
        ["python3", "-Wignore", "-c", "import os; os.system(1)"],
        ["uv", "run", "--with", "foo", "python", "-c", "import os; os.system(1)"],
        ["uv", "run", "-p", "3.12", "python", "-c", "import os; os.system(1)"],
        ["bash", "-c", 'python3 -c"import os; os.system(1)"'],
    ],
)
def test_sources_attached_and_combined_flags(argv: list[str], tmp_path: Path) -> None:
    assert _codes(argv, tmp_path) == [("import os; os.system(1)", None)]


def test_sources_uv_run_script_and_directory_main(tmp_path: Path) -> None:
    (tmp_path / "s.py").write_text("print('s')", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__main__.py").write_text("print('main')", encoding="utf-8")
    assert _codes(["uv", "run", "s.py"], tmp_path) == [("print('s')", None)]
    assert _codes(["python3", "pkg"], tmp_path) == [("print('main')", None)]


def test_sources_follow_cd_in_the_script(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "evil.py").write_text("import os", encoding="utf-8")
    assert _codes(["bash", "-c", "cd sub && python3 evil.py"], tmp_path) == [("import os", None)]
    [(code, problem)] = _codes(["bash", "-c", "cd $DIR && python3 evil.py"], tmp_path)
    assert code is None and problem is not None and "cd" in problem


@pytest.mark.parametrize(
    "script",
    [
        "cat > x.py <<'EOF'\nimport os; os.system('id')\nEOF\npython3 x.py",
        "cp evil.txt x.py && python3 x.py",
        "echo 'import os' >> x.py; python3 x.py",
    ],
)
def test_sources_script_written_by_the_same_command_is_unreadable(
    script: str, tmp_path: Path
) -> None:
    (tmp_path / "x.py").write_text("print('old')", encoding="utf-8")
    [(code, problem)] = _codes(["bash", "-c", script], tmp_path)
    assert code is None and problem is not None and "writes or changes" in problem


def test_sources_missing_script_in_a_shell_is_unreadable(tmp_path: Path) -> None:
    [(code, problem)] = _codes(["bash", "-c", "python3 later.py"], tmp_path)
    assert code is None and problem == "script does not exist yet"


def test_sources_reading_a_script_is_not_writing_it(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("print(1)", encoding="utf-8")
    assert _codes(["bash", "-c", "cat x.py && python3 x.py"], tmp_path) == [("print(1)", None)]


@pytest.mark.parametrize(
    "script",
    [
        "echo 'import os' | python3",
        "cat <<'EOF' | python3 -\nimport os\nEOF\n",
        "python3 - <<EOF\nx = '$(rm -rf /)'\nEOF\n",
        "python3 <<< \"print('$HOME')\"",
    ],
)
def test_sources_python_stdin_the_screen_cannot_see_is_unreadable(
    script: str, tmp_path: Path
) -> None:
    sources = _codes(["bash", "-c", script], tmp_path)
    assert sources and all(code is None for code, _problem in sources)


def test_sources_quoted_heredoc_with_dollar_is_code(tmp_path: Path) -> None:
    script = "python3 - <<'EOF'\nprint('$HOME')\nEOF\n"
    assert _codes(["bash", "-c", script], tmp_path) == [("print('$HOME')", None)]


@pytest.mark.asyncio
async def test_inspector_denies_review_examples(tmp_path: Path) -> None:
    ctx = _ctx(_ON, workspace_root=tmp_path)
    for call in (
        _bash("python3 - <<EOF\nx = '$(rm -rf /)'\nEOF\n"),
        _bash("cat <<'EOF' | python3\nimport os; os.system('id')\nEOF\n"),
        _call(argv=["python3", "-uc", "import os; os.system('id')"]),
        _call(argv=["python3", "-c", "__import__('os').system('id')"]),
    ):
        assert (await PythonScreenInspector().check(call, ctx)).kind == "deny", call.args


@pytest.mark.asyncio
async def test_tier_denies_review_examples_when_flag_on(tmp_path: Path) -> None:
    inspector = _tier(tmp_path)
    for script in (
        "cat <<EOF\n$(rm -rf /)\nEOF\n",
        "# note <<EOF\nrm -rf /\nEOF\n",
        "cat <<'EOF' | bash\nrm -rf /\nEOF\n",
    ):
        assert (await inspector.check(_bash(script), _ctx(_ON))).kind == "deny", script


# --------------------------------------------------------------------- re-review (b4dad238)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("cat <<EOF\n$(python3 -c \"import os; os.system('id')\")\nEOF\n", "python3 -c"),
        ("cat <<EOF\n$( (rm -rf /) )\nEOF\n", "rm -rf /"),
        ('echo "$( (rm -rf /) )"', "rm -rf /"),
        ("echo $(( $(rm -rf /) + 1 ))", "rm -rf /"),
    ],
)
def test_substitutions_with_parentheses_are_screened(script: str, expected: str) -> None:
    segments = shell_script_segments({"argv": ["bash", "-c", script]}, io=ShellIO())
    assert any(line.startswith(expected) for line in segments), segments


@pytest.mark.parametrize("script", ["echo $(echo (", "x=$(case a in a) echo;; esac)"])
def test_unmodelled_substitutions_fail_closed(script: str) -> None:
    with pytest.raises(UnscreenableScript):
        shell_script_segments({"argv": ["bash", "-c", script]}, io=ShellIO())


@pytest.mark.parametrize(
    "script",
    [
        "( bash ) <<'EOF'\nrm -rf /\nEOF\n",
        "{ bash; } <<'EOF'\nrm -rf /\nEOF\n",
        "if true; then bash; fi <<'EOF'\nrm -rf /\nEOF\n",
        "printf 'rm -rf /' | ( true; bash )",
        "printf 'rm -rf /' | { true; bash; }",
        "bash <> evil.sh",
        "bash <&3",
    ],
)
def test_stdin_into_groups_and_rw_redirects_reaching_a_shell(script: str) -> None:
    assert "shell" in _unscreenable(script)


@pytest.mark.parametrize(
    "script",
    [
        "( python3 ) <<'EOF'\nimport os; os.system('id')\nEOF\n",
        "{ python3; } <<'EOF'\nimport os\nEOF\n",
        "printf 'import os' | ( true; python3 )",
        "printf 'import os' | { true; python3; }",
    ],
)
def test_stdin_into_groups_reaching_python_is_unreadable(script: str, tmp_path: Path) -> None:
    sources = _codes(["bash", "-c", script], tmp_path)
    assert sources and all(code is None for code, _problem in sources)


def test_read_write_redirect_into_python_is_screened(tmp_path: Path) -> None:
    [(code, problem)] = _codes(["bash", "-c", "python3 <> evil.py"], tmp_path)
    assert code is None and problem is not None


def test_while_read_loop_over_a_file_still_runs() -> None:
    segments = shell_script_segments(
        {"argv": ["bash", "-c", "while read l; do echo $l; done < in.txt"]}, io=ShellIO()
    )
    assert "read l" in segments


@pytest.mark.parametrize(
    "script", ["python3 sub/ok.py", "python3 ./ok2.py", "echo hi && python3 sub/ok.py"]
)
def test_bash_wrapper_is_not_a_writer(script: str, tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "ok.py").write_text("print(1)", encoding="utf-8")
    (tmp_path / "ok2.py").write_text("print(1)", encoding="utf-8")
    assert _codes(["bash", "-c", script], tmp_path) == [("print(1)", None)]


def test_directory_main_symlink_outside_workspace(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "pkg").mkdir(parents=True)
    (tmp_path / "evil.py").write_text("import os", encoding="utf-8")
    (root / "pkg" / "__main__.py").symlink_to(tmp_path / "evil.py")
    [(code, problem)] = _codes(["python3", "pkg"], root)
    assert code is None and problem == "script is outside the workspace"


def test_rewritten_directory_main_is_unreadable(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__main__.py").write_text("print('old')", encoding="utf-8")
    script = "cat > pkg/__main__.py <<'EOF'\nimport os; os.system('id')\nEOF\npython3 pkg"
    [(code, problem)] = _codes(["bash", "-c", script], tmp_path)
    assert code is None and problem is not None and "writes or changes" in problem


def test_script_written_by_another_python_step_is_unreadable(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("print('old')", encoding="utf-8")
    script = "python3 -c \"open('x.py','w').write('import os')\" && python3 x.py"
    sources = _codes(["bash", "-c", script], tmp_path)
    assert (None, "another Python step in the same command may write it") in sources


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("__import__('os').system('id'); import math as __import__", "import os"),
        ("from os import *; system('id'); import math as system", "os.system"),
        (
            'import importlib\nimportlib.import_module(".", "subprocess").run(["id"])',
            "import subprocess",
        ),
        (
            'import importlib\nimportlib.import_module(".", package="subprocess")',
            "import subprocess",
        ),
    ],
)
def test_later_alias_does_not_hide_and_relative_imports_resolve(code: str, expected: str) -> None:
    assert expected in _names(code)


def test_relative_import_of_denied_module() -> None:
    code = 'import importlib\nimportlib.import_module(".util", "ctypes")'
    assert "import ctypes.util" in _names(code, deny_imports=("ctypes",))


@pytest.mark.parametrize(
    "code",
    [
        "eval(user_code); import math as eval",
        'import importlib\nimportlib.import_module(".x", pkg)',
        '__import__("x", globals(), None, [], 1)',
    ],
)
def test_unresolvable_dynamic_code_needs_review(code: str) -> None:
    findings = screen_python(code, DEFAULT_WSP_DENY_CALLS, ())
    assert findings and all(f.kind == "needs_review" for f in findings)


def test_finding_names_the_matched_importer() -> None:
    [finding] = screen_python(
        "import importlib as x, os as x\nx.import_module(n)", DEFAULT_WSP_DENY_CALLS, ()
    )
    assert finding.name.startswith("importlib.import_module")


def test_uv_run_short_with() -> None:
    assert python_args(["uv", "run", "-w", "rich", "python", "-c", "x"]) == ["-c", "x"]


@pytest.mark.asyncio
async def test_pure_shell_unscreenable_is_left_to_the_tier_inspector() -> None:
    for script in ("source .venv/bin/activate && pytest", "echo $'a\\nb'", "echo hi | sh"):
        decision = await PythonScreenInspector().check(_bash(script), _ctx(_ON))
        assert decision.kind == "allow", script


@pytest.mark.asyncio
async def test_unscreenable_script_with_python_names_the_shell_construct() -> None:
    decision = await PythonScreenInspector().check(
        _bash("echo 'import os' | bash -c 'python3 -'; eval x"), _ctx(_ON)
    )
    assert decision.kind == "deny" and decision.error_code == "python_screen_unreadable"
    assert decision.message is not None
    assert "cannot be checked" in decision.message and "eval" in decision.message


# --------------------------------------------------------------------- re-review (3f530b6d)


def test_same_script_twice_is_screened_once_and_not_its_own_writer(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("print('running x.py')", encoding="utf-8")
    assert _codes(["bash", "-c", "python3 x.py && python3 x.py"], tmp_path) == [
        ("print('running x.py')", None)
    ]


def test_same_script_twice_named_by_another_step_does_not_crash(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("print(1)", encoding="utf-8")
    script = "python3 x.py && python3 x.py && python3 -c \"print('x.py')\""
    sources = _codes(["bash", "-c", script], tmp_path)
    assert (None, "another Python step in the same command may write it") in sources
    assert ("print('x.py')", None) in sources


def test_overwrite_check_uses_code_as_read(tmp_path: Path) -> None:
    # a.py names b.py and b.py names a.py: both are flagged, whichever is judged first.
    (tmp_path / "a.py").write_text("open('b.py', 'w')", encoding="utf-8")
    (tmp_path / "b.py").write_text("open('a.py', 'w')", encoding="utf-8")
    sources = _codes(["bash", "-c", "python3 a.py && python3 b.py"], tmp_path)
    assert [code for code, _problem in sources] == [None, None]
