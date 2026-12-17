"""T1-SUB-02: unit tests for ToolScope parsing, filtering, and metadata."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from monkeybot.core.config.settings import ConfigError
from monkeybot.core.context import (
    MCP_PROGRESSIVE_META_TOOL_DEFS,
    SCHEDULED_LOOP_TOOL_DEFS,
    _core_tool_defs,
)
from monkeybot.core.tools.inspector import InspectorToolCall
from monkeybot.core.tools.scope import (
    ALL_TOOLS,
    READ_ONLY_TOOLS,
    ToolScope,
    filter_tools,
    is_scope_read_only,
    matches_writable_path,
    parse_tool_scope,
    validate_writable_paths,
)
from monkeybot.core.tools.writable_paths_inspector import WritablePathsInspector
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.web_search.protocol import SearchResult
from monkeybot.web_search.tool import WebSearchTool
from testkit.context import _ctx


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
    assert {
        "read_file",
        "glob",
        "grep",
        "list_dir",
        "list_skills",
        "memory_search",
        "web_search",
    } <= ro_names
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


@pytest.mark.case("T1-POL-04")
def test_writable_paths_validation_glob_and_read_only_carve_out() -> None:
    patterns = validate_writable_paths(
        ["./.monkeybot/plans/**/*.md", ".monkeybot\\plans\\*.md", ".monkeybot/plans/**/*.md"],
        error_cls=ConfigError,
    )
    assert patterns == (".monkeybot/plans/**/*.md", ".monkeybot/plans/*.md")

    for bad in ("/abs/path.md", "~/home.md", "C:\\temp\\a.md", "../escape.md", "a/../b.md", ""):
        with pytest.raises(ConfigError):
            validate_writable_paths([bad], error_cls=ConfigError)

    assert matches_writable_path(".monkeybot/plans/feature.md", (".monkeybot/plans/**/*.md",))
    assert matches_writable_path(".monkeybot/plans/sub/feature.md", (".monkeybot/plans/**/*.md",))
    assert not matches_writable_path("src/app.py", (".monkeybot/plans/**/*.md",))

    carved = ToolScope(mode="read_only", writable_paths=(".monkeybot/plans/**/*.md",))
    assert carved.is_unrestricted is False
    tools = [
        ToolDef("read_file", "r", {}, read_only=True),
        ToolDef("write_file", "w", {}, read_only=False),
        ToolDef("replace_in_file", "ri", {}, read_only=False),
        ToolDef("apply_patch", "ap", {}, read_only=False),
        ToolDef("run_command", "rc", {}, read_only=False),
    ]
    assert [t.name for t in filter_tools(tools, carved)] == [
        "read_file",
        "write_file",
        "replace_in_file",
    ]
    assert is_scope_read_only(carved, tools) is False


@pytest.mark.case("T1-POL-04")
async def test_writable_paths_inspector_enforcement_and_symlink_escape(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plans_dir = ws / ".monkeybot" / "plans"
    src_dir = ws / "src"
    outside_dir = tmp_path / "outside"
    plans_dir.mkdir(parents=True)
    src_dir.mkdir(parents=True)
    outside_dir.mkdir(parents=True)
    (src_dir / "app.py").write_text("print(1)\n", encoding="utf-8")

    inspector = WritablePathsInspector()
    carved = ToolScope(mode="read_only", writable_paths=(".monkeybot/plans/**/*.md",))
    ctx = dataclasses.replace(_ctx(workspace_root=ws), tool_scope=carved)

    # Matching relative write/replace allowed (supports path/file_path/file aliases)
    for key in ("path", "file_path", "file"):
        d = await inspector.check(
            InspectorToolCall(
                call_id="c1", name="write_file", args={key: ".monkeybot/plans/plan.md"}
            ),
            ctx,
        )
        assert d.kind == "allow"

    d_replace = await inspector.check(
        InspectorToolCall(
            call_id="c2",
            name="replace_in_file",
            args={"path": ".monkeybot/plans/nested/step.md"},
        ),
        ctx,
    )
    assert d_replace.kind == "allow"

    # Non-matching, traversal, absolute, home, missing target -> deny
    for bad_path in ("src/app.py", "../outside.md", "/etc/passwd", "~/secret.md", "C:/win.md", ""):
        denied = await inspector.check(
            InspectorToolCall(call_id="c3", name="write_file", args={"path": bad_path}),
            ctx,
        )
        assert denied.kind == "deny"
        assert denied.error_code == "writable_path_denied"

    # Symlink escape outside workspace_root denied
    ext_link = plans_dir / "escape.md"
    ext_link.symlink_to(outside_dir / "target.md")
    d_escape = await inspector.check(
        InspectorToolCall(
            call_id="c4", name="write_file", args={"path": ".monkeybot/plans/escape.md"}
        ),
        ctx,
    )
    assert d_escape.kind == "deny"
    assert d_escape.error_code == "writable_path_denied"

    # Symlink inside plans pointing to another workspace dir outside writable_paths denied
    internal_link = plans_dir / "app_link.md"
    internal_link.symlink_to(src_dir / "app.py")
    d_internal = await inspector.check(
        InspectorToolCall(
            call_id="c5", name="write_file", args={"path": ".monkeybot/plans/app_link.md"}
        ),
        ctx,
    )
    assert d_internal.kind == "deny"
    assert d_internal.error_code == "writable_path_denied"

    # apply_patch also checked if included in allowlist scope
    patch_ctx = dataclasses.replace(
        _ctx(workspace_root=ws),
        tool_scope=ToolScope(
            mode="allowlist",
            allowlist=("apply_patch",),
            writable_paths=(".monkeybot/plans/**/*.md",),
        ),
    )
    bad_patch = "*** Begin Patch\n*** Add File: src/evil.py\n+x = 1\n*** End Patch\n"
    d_patch = await inspector.check(
        InspectorToolCall(call_id="c6", name="apply_patch", args={"patch_text": bad_patch}),
        patch_ctx,
    )
    assert d_patch.kind == "deny"
    assert d_patch.error_code == "writable_path_denied"

    # Empty writable_paths is a no-op
    noop = await inspector.check(
        InspectorToolCall(call_id="c7", name="write_file", args={"path": "src/app.py"}),
        dataclasses.replace(_ctx(workspace_root=ws), tool_scope=ALL_TOOLS),
    )
    assert noop.kind == "allow"
