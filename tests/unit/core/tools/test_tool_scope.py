"""T1-SUB-02: unit tests for ToolScope parsing, filtering, and metadata."""

from __future__ import annotations

from typing import Any

import pytest

from monkeybot.core.config.settings import ConfigError
from monkeybot.core.context import (
    MCP_PROGRESSIVE_META_TOOL_DEFS,
    SCHEDULED_LOOP_TOOL_DEFS,
    _core_tool_defs,
)
from monkeybot.core.tools.scope import (
    ALL_TOOLS,
    READ_ONLY_TOOLS,
    ToolScope,
    filter_tools,
    is_scope_read_only,
    parse_tool_scope,
)
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.web_search.protocol import SearchResult
from monkeybot.web_search.tool import WebSearchTool


class _StubSearchBackend:
    name = "stub"

    async def search(self, query: str, *, max_results: int = 5) -> list[SearchResult]:
        return []


@pytest.mark.case("T1-SUB-02")
def test_parse_tool_scope_variants() -> None:
    assert parse_tool_scope(None) == ALL_TOOLS
    assert ALL_TOOLS.is_unrestricted is True
    assert ALL_TOOLS.to_json_value() is None

    assert parse_tool_scope("read_only") == READ_ONLY_TOOLS
    assert parse_tool_scope("  READ_ONLY ") == READ_ONLY_TOOLS
    assert READ_ONLY_TOOLS.is_unrestricted is False
    assert READ_ONLY_TOOLS.to_json_value() == "read_only"

    allow = parse_tool_scope(["read_file", " grep ", "read_file", "docs__*"])
    assert allow == ToolScope(mode="allowlist", allowlist=("read_file", "grep", "docs__*"))
    assert allow.to_json_value() == ["read_file", "grep", "docs__*"]
    assert ToolScope.from_json_value(allow.to_json_value()) == allow


@pytest.mark.case("T1-SUB-02")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "write_only",
        [],
        [""],
        ["   "],
        [123],
        True,
        123,
        {"mode": "read_only"},
    ],
)
def test_parse_tool_scope_rejects_invalid_values(bad: Any) -> None:
    with pytest.raises(ConfigError):
        parse_tool_scope(bad, field_path="subagents.personas['x'].tools", error_cls=ConfigError)


@pytest.mark.case("T1-SUB-02")
def test_parse_tool_scope_forbids_task() -> None:
    with pytest.raises(ConfigError, match="forbidden tool 'task'"):
        parse_tool_scope(
            ["read_file", "task"],
            field_path="subagents.personas['x'].tools",
            forbid_tools=("task",),
            error_cls=ConfigError,
        )


@pytest.mark.case("T1-SUB-02")
def test_filter_tools_read_only_and_allowlist() -> None:
    core = _core_tool_defs(
        include_task_tool=False,
        include_ask_user=False,
        include_enable_loops=False,
        catalog_mcp_servers=("docs",),
    )
    mcp_tool = ToolDef("docs__search_api", "Search docs", {})
    web_tool = WebSearchTool(_StubSearchBackend()).tool_def
    all_defs = [
        *core,
        *MCP_PROGRESSIVE_META_TOOL_DEFS,
        *SCHEDULED_LOOP_TOOL_DEFS,
        mcp_tool,
        web_tool,
    ]

    ro_names = {t.name for t in filter_tools(all_defs, READ_ONLY_TOOLS)}
    assert {"read_file", "glob", "grep", "list_dir", "list_skills", "web_search"} <= ro_names
    assert {
        "list_mcp_resources",
        "read_mcp_resource",
        "list_mcp_prompts",
        "get_mcp_prompt",
    } <= ro_names
    assert ro_names.isdisjoint(
        {
            "write_file",
            "replace_in_file",
            "apply_patch",
            "run_command",
            "kill_command",
            "enable_mcp",
            "disable_mcp",
            "start_loop",
            "docs__search_api",
        }
    )

    wildcard_scope = parse_tool_scope(["read_file", "docs__*"])
    assert [t.name for t in filter_tools(all_defs, wildcard_scope)] == [
        "read_file",
        "docs__search_api",
    ]


@pytest.mark.case("T1-SUB-02")
def test_is_scope_read_only() -> None:
    tools = [
        ToolDef("read_file", "r", {}, read_only=True),
        ToolDef("write_file", "w", {}, read_only=False),
    ]
    assert is_scope_read_only(READ_ONLY_TOOLS, tools) is True
    assert is_scope_read_only(ALL_TOOLS, tools) is False
    assert is_scope_read_only(ToolScope(mode="allowlist", allowlist=("read_file",)), tools) is True
    assert (
        is_scope_read_only(
            ToolScope(mode="allowlist", allowlist=("read_file", "write_file")), tools
        )
        is False
    )
