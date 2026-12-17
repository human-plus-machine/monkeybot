"""memory_search is read-only recall through mempalace search."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from monkeybot.core.context import _core_tool_defs
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.scope import READ_ONLY_TOOLS, filter_tools
from monkeybot.core.tools.types import unwrap_tool_execution_result
from testkit.context import tool_ctx as _ctx
from testkit.mcp import NoMCP as _NoMCP
from testkit.memory import mem_sub as _mem_sub


class _RecordingTerminal:
    allowed_commands = ("mempalace",)
    allowed_path_prefixes = (".",)

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    async def execute(self, command: str, args: list[str], **_kwargs: object) -> object:
        self.calls.append((command, list(args)))
        return type("Result", (), {"stdout": "drawer", "stderr": "", "exit_code": 0})()


def test_memory_search_stays_in_read_only_scope() -> None:
    tools = _core_tool_defs(include_task_tool=False, include_ask_user=False)
    names = {tool.name for tool in filter_tools(tools, READ_ONLY_TOOLS)}
    assert "memory_search" in names
    assert "run_command" not in names


@pytest.mark.asyncio
async def test_memory_search_runs_mempalace_search(tmp_path: Path) -> None:
    mem = tmp_path / "mem"
    mem.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    terminal = _RecordingTerminal()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=_mem_sub(mem),
        skills_path=skills,
        mcp=_NoMCP(),
        terminal=terminal,  # type: ignore[arg-type]
    )
    result, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(
                call_id="1",
                name="memory_search",
                args={"query": "vault code", "results": 3},
            ),
            ctx=_ctx(),
        )
    )
    assert err is None
    body = json.loads(result or "")
    assert body["ok"] is True
    assert body["stdout"] == "drawer"
    assert terminal.calls == [("mempalace", ["search", "vault code", "--results", "3"])]


@pytest.mark.asyncio
async def test_memory_search_refuses_when_memory_is_off(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    skills.mkdir()
    terminal = _RecordingTerminal()
    ex = CoreToolExecutor(
        workspace_root=tmp_path,
        memory=None,
        skills_path=skills,
        mcp=_NoMCP(),
        terminal=terminal,  # type: ignore[arg-type]
    )
    _result, err = unwrap_tool_execution_result(
        await ex.execute(
            call=ToolCall(call_id="1", name="memory_search", args={"query": "vault code"}),
            ctx=_ctx(),
        )
    )
    assert err is not None
    body = json.loads(err)
    assert body["error_kind"] == "policy"
    assert terminal.calls == []
