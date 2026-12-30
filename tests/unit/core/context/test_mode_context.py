"""T1-CTX-03: mode context resolution, tool filtering, ContextEpoch transitions, VerificationGate opt-out, and task anti-escalation."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from monkeybot.core.coding.verification_gate import VerificationGate
from monkeybot.core.config import reset_runtime_env_state_for_tests
from monkeybot.core.config.settings import SessionModeConfig, SubagentConfig, VerificationGateConfig
from monkeybot.core.context import (
    build_context,
    refresh_tools_after_mcp_change,
    resolve_mode_overrides,
)
from monkeybot.core.context.epoch import ContextEpochTracker
from monkeybot.core.hooks import HookEvent, HookPayload
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.runtime.loop_messages import _admit_system_context
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.scope import ALL_TOOLS, READ_ONLY_TOOLS, ToolScope
from monkeybot.core.types.types_tools import ToolDef
from testkit.context import _ctx


@pytest.fixture(autouse=True)
def _reset_runtime_config() -> None:
    reset_runtime_env_state_for_tests()
    yield
    reset_runtime_env_state_for_tests()


def _fake_mcp(
    extra_tools: list[ToolDef] | None = None, servers: list[str] | None = None
) -> MagicMock:
    mcp = MagicMock()
    mcp.wait_until_ready = AsyncMock()
    mcp.catalog_names.return_value = list(servers or [])
    mcp.known_server_names.return_value = list(servers or [])
    mcp.is_connected.side_effect = lambda name: name in (servers or [])
    mcp.all_tools.return_value = list(extra_tools or [])
    return mcp


def _setup_workspace(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_dir = tmp_path / "monkeybot_config"
    modes_dir = config_dir / "modes"
    modes_dir.mkdir(parents=True)
    agent_md = config_dir / "AGENT.md"
    agent_md.write_text("# Default Agent\n", encoding="utf-8")
    plan_md = modes_dir / "plan.md"
    plan_md.write_text("# Plan Mode\n", encoding="utf-8")
    skills_dir = tmp_path / "skills"
    for skill_name in ("alpha", "beta"):
        sdir = skills_dir / skill_name
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(f"# {skill_name}\nSkill {skill_name}\n", encoding="utf-8")
    return workspace, agent_md, plan_md, skills_dir


@pytest.mark.case("T1-CTX-03")
@pytest.mark.asyncio
async def test_resolve_mode_overrides_and_build_context(tmp_path: Path) -> None:
    workspace, agent_md, _plan_md, skills_dir = _setup_workspace(tmp_path)
    subagents = {
        "explorer": SubagentConfig("explorer", "Inspect code", [], tool_scope=READ_ONLY_TOOLS),
        "worker": SubagentConfig("worker", "Edit code", [], tool_scope=ALL_TOOLS),
    }
    plan_mode = SessionModeConfig(
        name="plan",
        agent_md="./monkeybot_config/modes/plan.md",
        tool_scope=READ_ONLY_TOOLS,
        skills=("alpha",),
        allow_task=True,
        allowed_subagents=("explorer",),
        verification_gate=False,
    )
    resolved = resolve_mode_overrides(
        plan_mode,
        default_agent_md_path=agent_md,
        agent_root=tmp_path,
        subagent_registry=subagents,
    )
    assert resolved.agent_md_path == (tmp_path / "monkeybot_config" / "modes" / "plan.md").resolve()
    assert resolved.include_task_tool is True
    assert resolved.subagent_registry is not None
    assert list(resolved.subagent_registry) == ["explorer"]
    assert "task" in resolved.preserved_scope_tools

    mcp = _fake_mcp(
        extra_tools=[
            ToolDef("docs__read", "Read docs", {}, read_only=True),
            ToolDef("github__write", "Mutate github", {}, read_only=False),
        ],
        servers=["docs", "github"],
    )
    ctx = await build_context(
        "t1",
        "r1",
        agent_md_path=resolved.agent_md_path,
        memory=None,
        skills_path=skills_dir,
        mcp_client=mcp,
        include_task_tool=resolved.include_task_tool,
        workspace_root=workspace,
        subagent_registry=resolved.subagent_registry,
        skill_names=resolved.skill_names,
        tool_scope=resolved.tool_scope,
        active_mode=plan_mode.name,
        verification_gate_override=resolved.verification_gate_override,
        restrict_subagents=resolved.restrict_subagents,
        preserved_scope_tools=resolved.preserved_scope_tools,
    )

    assert ctx.agent_md == "# Plan Mode"
    assert ctx.active_mode == "plan"
    assert ctx.verification_gate_override is False
    assert [s.name for s in ctx.skills] == ["alpha"]
    tool_names = {t.name for t in ctx.tools}
    assert {
        "read_file",
        "glob",
        "grep",
        "list_dir",
        "task",
        "docs__read",
        "memory_search",
    } <= tool_names
    assert {
        "write_file",
        "replace_in_file",
        "apply_patch",
        "run_command",
        "github__write",
    }.isdisjoint(tool_names)

    # Preserved `task` survives refresh_tools_after_mcp_change
    refresh_tools_after_mcp_change(ctx, mcp)
    assert "task" in {t.name for t in ctx.tools}
    assert "github__write" not in {t.name for t in ctx.tools}

    # Without any read-only persona, `tools: read_only` + `allow_task=True` omits `task`
    no_ro_resolved = resolve_mode_overrides(
        SessionModeConfig(name="strict-ro", tool_scope=READ_ONLY_TOOLS, allow_task=True),
        default_agent_md_path=agent_md,
        agent_root=tmp_path,
        subagent_registry={"worker": subagents["worker"]},
    )
    assert no_ro_resolved.subagent_registry == {}
    assert no_ro_resolved.include_task_tool is False


@pytest.mark.case("T1-CTX-03")
@pytest.mark.asyncio
async def test_mode_switch_opens_one_epoch_and_keeps_inner_turns_stable(tmp_path: Path) -> None:
    workspace, agent_md, plan_md, skills_dir = _setup_workspace(tmp_path)
    mcp = _fake_mcp()

    plan_ctx = await build_context(
        "t1",
        "r1",
        agent_md_path=plan_md,
        memory=None,
        skills_path=skills_dir,
        mcp_client=mcp,
        workspace_root=workspace,
        tool_scope=READ_ONLY_TOOLS,
        active_mode="plan",
    )
    agent_ctx = await build_context(
        "t1",
        "r2",
        agent_md_path=agent_md,
        memory=None,
        skills_path=skills_dir,
        mcp_client=mcp,
        workspace_root=workspace,
        tool_scope=ToolScope(),
        active_mode="agent",
    )

    tracker = ContextEpochTracker()
    admit1 = _admit_system_context(tracker, plan_ctx, [])
    admit2 = _admit_system_context(tracker, plan_ctx, [])
    admit3 = _admit_system_context(tracker, agent_ctx, [])
    admit4 = _admit_system_context(tracker, agent_ctx, [])

    assert admit1.kind == "new_epoch"
    assert admit1.epoch_id == 1
    assert admit2.kind == "unchanged"
    assert admit2.epoch_id == 1
    assert admit3.kind == "new_epoch"
    assert admit3.epoch_id == 2
    assert admit4.kind == "unchanged"
    assert admit4.epoch_id == 2


@pytest.mark.case("T1-CTX-03")
@pytest.mark.asyncio
async def test_verification_gate_skips_when_mode_opts_out() -> None:
    gate = VerificationGate(VerificationGateConfig(enabled=True))
    # Simulate an earlier edit before switching to read-only plan mode
    await gate.on_post_tool(
        HookPayload(
            event=HookEvent.POST_TOOL,
            thread_id="t1",
            request_id="r1",
            ctx=_ctx(),
            tool_name="write_file",
            tool_args={"path": "a.py"},
            tool_result='{"ok": true}',
        )
    )
    ro_ctx = dataclasses.replace(_ctx(), verification_gate_override=False)
    before = HookPayload(
        event=HookEvent.BEFORE_PROVIDER_REQUEST, thread_id="t1", request_id="r2", ctx=ro_ctx
    )
    final = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r2",
        ctx=ro_ctx,
        assistant_text="plan ready",
    )
    await gate.on_before_provider(before)
    await gate.on_pre_final_answer(final)
    assert before.hold_assistant_text is False
    assert final.reject_final_answer is None

    # Regular mode still enforces the gate
    regular_final = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r3",
        ctx=_ctx(),
        assistant_text="done",
    )
    await gate.on_pre_final_answer(regular_final)
    assert regular_final.reject_final_answer is not None


@pytest.mark.case("T1-CTX-03")
@pytest.mark.asyncio
async def test_tool_task_anti_escalation_blocks_unrestricted_or_disallowed_subagent(
    tmp_path: Path,
) -> None:
    workspace, _agent_md, _plan_md, skills_dir = _setup_workspace(tmp_path)
    executor = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        mcp=_fake_mcp(),
        skills_path=skills_dir,
        subagent_registry={
            "explorer": SubagentConfig("explorer", "ro", [], tool_scope=READ_ONLY_TOOLS),
            "worker": SubagentConfig("worker", "rw", [], tool_scope=ALL_TOOLS),
        },
    )
    restricted_ctx = dataclasses.replace(
        _ctx(),
        tool_scope=READ_ONLY_TOOLS,
        restrict_subagents=True,
    )

    _out1, err1 = await executor._tool_task(
        ToolCall(call_id="c1", name="task", args={"task": "inspect"}),
        restricted_ctx,
    )
    assert err1 is not None
    assert json.loads(err1)["error_kind"] == "policy"

    _out2, err2 = await executor._tool_task(
        ToolCall(call_id="c2", name="task", args={"task": "edit", "subagent_type": "worker"}),
        restricted_ctx,
    )
    assert err2 is not None
    payload2 = json.loads(err2)
    assert payload2["error_kind"] == "policy"
    assert "not read-only" in payload2["message"]


@pytest.mark.case("T1-CTX-03")
@pytest.mark.asyncio
async def test_prompt_append_file_extends_agent_md_without_replacing(tmp_path: Path) -> None:
    from monkeybot.core.config.settings import modes_config_from_section

    workspace, agent_md, _plan_md, skills_dir = _setup_workspace(tmp_path)
    append_md = tmp_path / "monkeybot_config" / "includes" / "plan-mode.md"
    append_md.parent.mkdir(parents=True, exist_ok=True)
    append_md.write_text("# Plan Mode Addendum\nReframe and sharpen first.\n", encoding="utf-8")

    modes = modes_config_from_section(
        {
            "default": "agent",
            "definitions": [
                {"name": "agent"},
                {
                    "name": "plan",
                    "tools": "read_only",
                    "prompt_append_file": "./monkeybot_config/includes/plan-mode.md",
                },
            ],
        },
        subagents=None,
    )
    plan_mode = modes.get("plan")
    assert plan_mode is not None
    assert plan_mode.prompt_append_file == "./monkeybot_config/includes/plan-mode.md"

    resolved = resolve_mode_overrides(
        plan_mode,
        default_agent_md_path=agent_md,
        agent_root=tmp_path,
        subagent_registry=None,
    )
    assert resolved.agent_md_path == agent_md
    assert resolved.prompt_append_path == append_md.resolve()

    ctx = await build_context(
        "t-append",
        "r-append",
        agent_md_path=resolved.agent_md_path,
        prompt_append_path=resolved.prompt_append_path,
        memory=None,
        skills_path=skills_dir,
        mcp_client=_fake_mcp(),
        workspace_root=workspace,
        tool_scope=resolved.tool_scope,
        active_mode="plan",
    )
    assert "# Default Agent" in ctx.agent_md
    assert "# Plan Mode Addendum" in ctx.agent_md
    assert ctx.agent_md.index("# Default Agent") < ctx.agent_md.index("# Plan Mode Addendum")
