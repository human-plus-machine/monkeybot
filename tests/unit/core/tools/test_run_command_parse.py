from __future__ import annotations

import json

import pytest

from monkeybot.core.tools.inspector import parse_run_command as _parse_run_command
from monkeybot.core.tools.inspector import coerce_run_command_argv


def test_parse_run_command_argv_list() -> None:
    cmd, argv = _parse_run_command({"argv": ["ls", "-R", "."]})
    assert cmd == "ls"
    assert argv == ["-R", "."]


def test_parse_run_command_argv_string_raises() -> None:
    raw = json.dumps(["git", "-C", "repos/foo", "grep", "-n", "retry", "file.py"])
    with pytest.raises(ValueError, match="argv must be an array"):
        _parse_run_command({"argv": raw})


def test_parse_run_command_argv_invalid_string_raises() -> None:
    with pytest.raises(ValueError, match="argv must be an array"):
        _parse_run_command({"argv": "git status"})


def test_coerce_run_command_argv_list_only() -> None:
    assert coerce_run_command_argv(["ls", "."]) == ["ls", "."]
    assert coerce_run_command_argv(None) is None
    assert coerce_run_command_argv([]) is None
    with pytest.raises(ValueError, match="argv must be an array"):
        coerce_run_command_argv('["grep", "-n", "foo", "a.py"]')


@pytest.mark.asyncio
async def test_provider_stream_normalizes_stringified_array_args() -> None:
    from monkeybot.core.llm.provider import (
        Done,
        ToolCall,
        normalize_tool_call_args,
        provider_stream,
    )
    from monkeybot.core.types.types_tools import ToolDef

    schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "argv": {"type": "array", "items": {"type": "string"}},
            "note": {"type": "string"},
            "maybe_list": {"anyOf": [{"type": "array"}, {"type": "null"}]},
        },
    }
    normalized = normalize_tool_call_args(
        {
            "argv": '["git", "status"]',
            "note": '["keep", "as-string"]',
            "maybe_list": '["a", "b"]',
        },
        schema,
    )
    assert normalized == {
        "argv": ["git", "status"],
        "note": '["keep", "as-string"]',
        "maybe_list": ["a", "b"],
    }
    bad = normalize_tool_call_args({"argv": "[not json]"}, schema)
    assert bad == {"argv": "[not json]"}

    class _FakeProv:
        name = "fake"
        supports_streaming = True

        async def count_input_tokens(self, *a: object, **kw: object) -> int:
            return 0

        async def stream(self, *a: object, **kw: object):
            yield ToolCall(call_id="1", name="run_command", args={"argv": '["echo", "hi"]'})
            yield Done()

    tools = [ToolDef("run_command", "Run command", schema)]
    events = [
        ev
        async for ev in provider_stream(_FakeProv(), [], tools, model="fake")  # type: ignore[arg-type]
    ]
    assert isinstance(events[0], ToolCall)
    assert events[0].args == {"argv": ["echo", "hi"]}


def test_parse_run_command_command_with_args() -> None:
    cmd, argv = _parse_run_command({"command": "ls", "args": ["-la"]})
    assert cmd == "ls"
    assert argv == ["-la"]


def test_parse_run_command_splits_compound_command_when_args_empty() -> None:
    cmd, argv = _parse_run_command({"command": "ls -R", "args": []})
    assert cmd == "ls"
    assert argv == ["-R"]


def test_parse_run_command_bare_binary_empty_args() -> None:
    cmd, argv = _parse_run_command({"command": "ls", "args": []})
    assert cmd == "ls"
    assert argv == []


def test_parse_run_command_shell_script() -> None:
    cmd, argv = _parse_run_command({"shell": "grep -n foo bar.txt"})
    assert cmd == "grep"
    assert argv == ["-n", "foo", "bar.txt"]


def test_parse_run_command_wraps_and_chain_with_bash_c() -> None:
    cmd, argv = _parse_run_command({"command": 'echo "sandbox works" && date', "args": []})
    assert cmd == "bash"
    assert argv == ["-c", 'echo "sandbox works" && date']


def test_parse_run_command_wraps_semicolon_chain() -> None:
    cmd, argv = _parse_run_command({"command": "echo a; echo b", "args": []})
    assert cmd == "bash"
    assert argv == ["-c", "echo a; echo b"]


def test_parse_run_command_wraps_pipe() -> None:
    cmd, argv = _parse_run_command({"command": "echo hi | wc -c", "args": []})
    assert cmd == "bash"
    assert argv == ["-c", "echo hi | wc -c"]


def test_parse_run_command_does_not_wrap_bash_c_invocation() -> None:
    cmd, argv = _parse_run_command({"command": 'bash -c "echo ok"', "args": []})
    assert cmd == "bash"
    assert argv == ["-c", "echo ok"]
