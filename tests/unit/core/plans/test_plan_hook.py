"""T1-CTX-04: PlanContextHook volatile PRE_TURN summary injection and optional unchecked gating."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from monkeybot.core.config.settings import PlansConfig
from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.plans import PlanContextHook
from monkeybot.core.tools.scope import ALL_TOOLS, ToolScope
from testkit.context import _ctx


@pytest.mark.case("T1-CTX-04")
async def test_plan_context_hook_pre_turn_injects_summary(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plans = ws / ".monkeybot" / "plans"
    plans.mkdir(parents=True)
    (plans / "feature.md").write_text(
        "# Feature\n- [x] Done step\n- [ ] Remaining step\n", encoding="utf-8"
    )

    mgr = HookManager()
    PlanContextHook(PlansConfig(enabled=True, inject_active_summary=True)).register(mgr)

    ctx = dataclasses.replace(
        _ctx(workspace_root=ws),
        tool_scope=ALL_TOOLS,
        active_plan_path=".monkeybot/plans/feature.md",
    )
    payload = HookPayload(
        event=HookEvent.PRE_TURN,
        thread_id="t1",
        request_id="r1",
        ctx=ctx,
        inject_text="prior note",
    )
    await mgr.fire(payload)
    assert "prior note" in payload.inject_text
    assert "Active plan: `.monkeybot/plans/feature.md` (1/2 done)." in payload.inject_text
    assert "Remaining step" in payload.inject_text


@pytest.mark.case("T1-CTX-04")
async def test_plan_context_hook_unchecked_gate_behavior(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    plans = ws / ".monkeybot" / "plans"
    plans.mkdir(parents=True)
    (plans / "feature.md").write_text("# Feature\n- [ ] Next task\n", encoding="utf-8")

    mgr = HookManager()
    PlanContextHook(
        PlansConfig(enabled=True, inject_active_summary=False, gate_unchecked_on_complete=True),
        max_rejections=1,
    ).register(mgr)

    # Read-only mode (even with writable_paths carve-out) skips the completion gate
    ro_ctx = dataclasses.replace(
        _ctx(workspace_root=ws),
        tool_scope=ToolScope(mode="read_only", writable_paths=(".monkeybot/plans/**/*.md",)),
    )
    ro_before = HookPayload(
        event=HookEvent.BEFORE_PROVIDER_REQUEST, thread_id="t1", request_id="r1", ctx=ro_ctx
    )
    ro_final = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r1",
        ctx=ro_ctx,
        assistant_text="plan ready",
    )
    await mgr.fire(ro_before)
    await mgr.fire(ro_final)
    assert ro_before.hold_assistant_text is False
    assert ro_final.reject_final_answer is None

    # verification_gate_override=False also skips gate
    override_ctx = dataclasses.replace(
        _ctx(workspace_root=ws), tool_scope=ALL_TOOLS, verification_gate_override=False
    )
    ov_final = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r2",
        ctx=override_ctx,
        assistant_text="done",
    )
    await mgr.fire(ov_final)
    assert ov_final.reject_final_answer is None

    # Agent mode with unchecked item holds & rejects once, then allows second final answer
    rw_ctx = dataclasses.replace(_ctx(workspace_root=ws), tool_scope=ALL_TOOLS)
    before = HookPayload(
        event=HookEvent.BEFORE_PROVIDER_REQUEST, thread_id="t1", request_id="r3", ctx=rw_ctx
    )
    await mgr.fire(before)
    assert before.hold_assistant_text is True

    first_final = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r3",
        ctx=rw_ctx,
        assistant_text="finished",
    )
    await mgr.fire(first_final)
    assert first_final.reject_final_answer is not None
    assert "Next task" in first_final.reject_final_answer

    second_final = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r4",
        ctx=rw_ctx,
        assistant_text="explained why deferred",
    )
    await mgr.fire(second_final)
    assert second_final.reject_final_answer is None

    # New USER_MESSAGE resets budget
    await mgr.fire(
        HookPayload(event=HookEvent.USER_MESSAGE, thread_id="t1", request_id="r5", ctx=rw_ctx)
    )
    after_reset = HookPayload(
        event=HookEvent.PRE_FINAL_ANSWER,
        thread_id="t1",
        request_id="r5",
        ctx=rw_ctx,
        assistant_text="finished again",
    )
    await mgr.fire(after_reset)
    assert after_reset.reject_final_answer is not None
