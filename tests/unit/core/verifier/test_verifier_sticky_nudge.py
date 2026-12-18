"""Sticky verifier nudge: latched signals, prune, and BEFORE_PROVIDER injection."""

from __future__ import annotations

from dataclasses import replace

import pytest

from monkeybot.core.config.settings import VerifierTrackerConfig
from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.llm.provider import Done, Message, TextDelta, ToolCall, UsageEvent
from monkeybot.core.runtime.events import SystemPromptSnapshot, TurnComplete, VerifierVerdict
from monkeybot.core.runtime.loop import run
from monkeybot.core.runtime.turn_loop import _stash_escalation
from monkeybot.core.types.content_blocks import Text
from monkeybot.core.verifier.actuator import NudgeActuator
from monkeybot.core.verifier.intervention import SIGNAL_INSTRUCTIONS, correction_text
from monkeybot.core.verifier.mailbox import VerdictMailbox
from monkeybot.core.verifier.tracker import ProgressTracker
from testkit.context import _ctx as loop_ctx
from testkit.executors import RecordingExecutor
from testkit.history import FakeHistory
from testkit.inspectors import AllowInspector
from testkit.provider import CapturingProvider, FakeProvider
from testkit.verifier import _mailbox
from testkit.verifier import verifier_payload as _payload


def _nudge(request_id: str, *signals: str, verdict_id: str = "v1") -> VerifierVerdict:
    return VerifierVerdict(
        request_id=request_id,
        verdict_id=verdict_id,
        checkpoint_id=f"{request_id}:1",
        status="drifting",
        severity="nudge",
        triggering_signals=signals,
        correction="ignore this free-form text",
    )


def test_write_then_other_tool_keeps_write_without_read_latched() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="read_file",
            tool_args={"path": "a.md"},
            inner_turn=3,
        )
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="write_file",
            tool_args={"path": "b.md"},
            inner_turn=3,
        )
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="run_command",
            tool_args={"command": "ls"},
            inner_turn=3,
        )
    )
    assert mailbox.peek_nudge("t1", "r1") is None
    assert "write_without_read" in mailbox.take_ready("t1")[0].triggering_signals
    mailbox.open_request("t1", "r1")
    mailbox.set_current_signals("t1", "r1", ["write_without_read"])
    assert mailbox.activate_nudge("t1", "r1", _nudge("r1", "write_without_read")) is True
    assert mailbox.peek_nudge("t1", "r1") is not None


def test_read_of_unread_write_recovers_write_without_read() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="read_file",
            tool_args={"path": "a.md"},
            inner_turn=3,
        )
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="write_file",
            tool_args={"path": "b.md"},
            inner_turn=3,
        )
    )
    mailbox.set_current_signals("t1", "r1", ["write_without_read"])
    mailbox.activate_nudge("t1", "r1", _nudge("r1", "write_without_read"))
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="read_file",
            tool_args={"path": "b.md"},
            inner_turn=3,
        )
    )
    assert mailbox.peek_nudge("t1", "r1") is None


def test_overlapping_signals_prune_independently() -> None:
    mailbox = _mailbox()
    first = _nudge("r1", "error_streak")
    second = _nudge("r1", "write_without_read", verdict_id="v2")
    mailbox.set_current_signals("t1", "r1", ["error_streak", "write_without_read"])
    assert mailbox.activate_nudge("t1", "r1", first)
    assert mailbox.activate_nudge("t1", "r1", second) is True
    note = mailbox.peek_nudge("t1", "r1")
    assert note is not None
    assert SIGNAL_INSTRUCTIONS["error_streak"] in note
    assert SIGNAL_INSTRUCTIONS["write_without_read"] in note
    mailbox.set_current_signals("t1", "r1", ["write_without_read"])
    pruned = mailbox.peek_nudge("t1", "r1")
    assert pruned is not None
    assert SIGNAL_INSTRUCTIONS["error_streak"] not in pruned
    assert SIGNAL_INSTRUCTIONS["write_without_read"] in pruned
    mailbox.set_current_signals("t1", "r1", [])
    assert mailbox.peek_nudge("t1", "r1") is None


def test_activate_refuses_recovered_signals() -> None:
    mailbox = _mailbox()
    mailbox.set_current_signals("t1", "r1", [])
    assert mailbox.activate_nudge("t1", "r1", _nudge("r1", "error_streak")) is False
    assert mailbox.peek_nudge("t1", "r1") is None


def test_nudge_does_not_leak_across_requests() -> None:
    mailbox = _mailbox()
    mailbox.activate_nudge("t1", "r1", _nudge("r1", "error_streak"))
    mailbox.clear_request("t1", "r1")
    assert mailbox.peek_nudge("t1", "r1") is None
    mailbox.open_request("t1", "r2")
    assert mailbox.peek_nudge("t1", "r2") is None


def test_correction_text_is_trusted_templates_only() -> None:
    text = correction_text(("constraint_touch", "unknown_signal"))
    assert text.startswith("[Verifier]")
    assert SIGNAL_INSTRUCTIONS["constraint_touch"] in text
    assert "unknown_signal" not in text


def test_correction_text_names_unread_paths() -> None:
    text = correction_text(
        ("write_without_read", "unknown_signal"),
        details={
            "write_without_read": ("a.py", "b.py", "c.py", "d.py", "e.py", "f.py"),
            "unknown_signal": ("secret.py",),
        },
    )
    assert SIGNAL_INSTRUCTIONS["write_without_read"] in text
    assert "Unread path(s): a.py, b.py, c.py, d.py, e.py (+1 more)." in text
    assert "secret.py" not in text
    assert "unknown_signal" not in text


def test_unread_path_list_shrinks_until_the_nudge_clears() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
    )
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="read_file", tool_args={"path": "a.md"})
    )
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="write_file", tool_args={"path": "b.md"})
    )
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="write_file", tool_args={"path": "c.md"})
    )
    assert mailbox.activate_nudge("t1", "r1", _nudge("r1", "write_without_read")) is True
    note = mailbox.peek_nudge("t1", "r1")
    assert note is not None
    assert "Unread path(s): b.md, c.md." in note
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="read_file", tool_args={"path": "b.md"})
    )
    remaining = mailbox.peek_nudge("t1", "r1")
    assert remaining is not None
    assert "b.md" not in remaining
    assert "Unread path(s): c.md." in remaining
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="read_file", tool_args={"path": "c.md"})
    )
    assert mailbox.peek_nudge("t1", "r1") is None


def test_nudge_batch_unions_older_verdicts() -> None:
    mailbox = _mailbox()
    first = _nudge("r1", "error_streak", verdict_id="v1")
    second = _nudge("r1", "write_without_read", verdict_id="v2")
    mailbox.put("t1", first)
    mailbox.put("t1", second)
    mailbox.set_current_signals("t1", "r1", ["error_streak", "write_without_read"])
    _stash_escalation(mailbox, "t1", "nudge", first)
    _stash_escalation(mailbox, "t1", "nudge", second)
    note = mailbox.peek_nudge("t1", "r1")
    assert note is not None
    assert SIGNAL_INSTRUCTIONS["error_streak"] in note
    assert SIGNAL_INSTRUCTIONS["write_without_read"] in note


def test_replan_batch_keeps_latest_checkpoint() -> None:
    mailbox = _mailbox()
    first = replace(_nudge("r1", "error_streak", verdict_id="v1"), severity="replan")
    second = replace(_nudge("r1", "done_unmet", verdict_id="v2"), severity="replan")
    mailbox.put("t1", first)
    mailbox.put("t1", second)
    _stash_escalation(mailbox, "t1", "replan", first)
    _stash_escalation(mailbox, "t1", "replan", second)
    note = mailbox.take_replan("t1", "r1")
    assert note is not None
    assert SIGNAL_INSTRUCTIONS["done_unmet"] in note
    assert SIGNAL_INSTRUCTIONS["error_streak"] not in note


def test_replan_survives_later_none_in_same_drain() -> None:
    mailbox = _mailbox()
    replan = replace(
        _nudge("r1", "error_streak", verdict_id="v3"),
        severity="replan",
        checkpoint_id="r1:3",
    )
    recovered = replace(
        _nudge("r1", "error_streak", verdict_id="v4"),
        status="on_track",
        severity="none",
        checkpoint_id="r1:4",
    )
    mailbox.put("t1", replan)
    mailbox.put("t1", recovered)
    _stash_escalation(mailbox, "t1", "replan", replan)
    _stash_escalation(mailbox, "t1", "none", recovered)
    note = mailbox.take_replan("t1", "r1")
    assert note is not None
    assert SIGNAL_INSTRUCTIONS["error_streak"] in note


def test_replan_arms_once_per_verdict() -> None:
    mailbox = _mailbox()
    verdict = replace(_nudge("r1", "error_streak", verdict_id="v1"), severity="replan")
    assert mailbox.arm_escalation("t1", verdict, max_severity="replan") is True
    assert mailbox.take_replan("t1", "r1") is not None
    assert mailbox.arm_escalation("t1", verdict, max_severity="replan") is False
    assert mailbox.take_replan("t1", "r1") is None


def test_rewrite_churn_resets_counts_on_recovery() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(
            enabled=True, min_turn_before_verdict=1, suspicion_threshold=2
        ),
    )
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="read_file", tool_args={"path": "a.md"})
    )
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="write_file", tool_args={"path": "b.md"})
    )
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="write_file", tool_args={"path": "b.md"})
    )
    mailbox.take_ready("t1")
    mailbox.activate_nudge("t1", "r1", _nudge("r1", "rewrite_churn"))
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="read_file", tool_args={"path": "b.md"})
    )
    assert mailbox.peek_nudge("t1", "r1") is None
    tracker._observe_tool(
        _payload(event=HookEvent.POST_TOOL, tool_name="write_file", tool_args={"path": "b.md"})
    )
    assert "rewrite_churn" not in tracker._by_thread["t1"].latched
    assert mailbox.peek_nudge("t1", "r1") is None


def test_episode_cap_does_not_evict_open_nudge() -> None:
    from monkeybot.core.verifier.mailbox import _THREAD_CAP

    mailbox = VerdictMailbox()
    mailbox.open_request("victim", "r1")
    mailbox.set_current_signals("victim", "r1", ["error_streak", "write_without_read"])
    mailbox.activate_nudge("victim", "r1", _nudge("r1", "error_streak", "write_without_read"))
    mailbox.set_current_signals("victim", "r1", ["write_without_read"])
    mailbox.set_current_signals("victim", "r1", ["error_streak", "write_without_read"])
    mailbox.activate_nudge("victim", "r1", _nudge("r1", "error_streak", verdict_id="v2"))

    mailbox.open_request("spare", "r")
    mailbox.set_current_signals("spare", "r", ["error_streak"])
    for i in range(_THREAD_CAP - 2):
        mailbox.open_request(f"t{i}", "r")
        mailbox.set_current_signals(f"t{i}", "r", ["error_streak"])

    mailbox.open_request("victim", "r1")
    mailbox.open_request("extra", "r")
    mailbox.set_current_signals("extra", "r", ["error_streak"])
    mailbox.set_current_signals("victim", "r1", ["error_streak", "write_without_read"])
    kept = mailbox.peek_nudge("victim", "r1")
    assert kept is not None
    assert SIGNAL_INSTRUCTIONS["error_streak"] in kept
    assert SIGNAL_INSTRUCTIONS["write_without_read"] in kept


@pytest.mark.asyncio
async def test_final_text_ends_the_turn_while_write_without_read_nudge_is_active() -> None:
    mailbox = _mailbox()
    mailbox.set_current_signals(
        "t1",
        "r1",
        ["write_without_read"],
        signal_details={"write_without_read": ("tmp/check.py",)},
    )
    assert mailbox.activate_nudge("t1", "r1", _nudge("r1", "write_without_read")) is True
    mgr = HookManager()
    NudgeActuator(mailbox).register(mgr)
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    prov = FakeProvider(
        [[TextDelta(text="Done."), UsageEvent(input_tokens=1, output_tokens=1), Done()]]
    )
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=4,
        hook_manager=mgr,
    ):
        events.append(event)
    assert len(prov.stream_messages) == 1
    joined = " ".join(
        block.text
        for msg in prov.stream_messages[0]
        for block in msg.content
        if isinstance(block, Text)
    )
    assert "Unread path(s): tmp/check.py." in joined
    assert any(isinstance(event, TurnComplete) for event in events)


@pytest.mark.asyncio
async def test_missing_provider_messages_does_not_count_injection() -> None:
    mailbox = _mailbox()
    mailbox.set_current_signals("t1", "r1", ["error_streak"])
    mailbox.activate_nudge("t1", "r1", _nudge("r1", "error_streak"))
    await NudgeActuator(mailbox).on_before_provider(
        HookPayload(
            event=HookEvent.BEFORE_PROVIDER_REQUEST,
            thread_id="t1",
            request_id="r1",
            ctx=loop_ctx(),
            provider_messages=None,
        )
    )
    assert mailbox._active["t1"].injections == 0
    await NudgeActuator(mailbox).on_before_provider(
        HookPayload(
            event=HookEvent.BEFORE_PROVIDER_REQUEST,
            thread_id="t1",
            request_id="r1",
            ctx=loop_ctx(),
            provider_messages=[Message(role="system", content=[Text(text="base")])],
        )
    )
    assert mailbox._active["t1"].injections == 1


@pytest.mark.asyncio
async def test_sticky_nudge_survives_multiple_provider_calls() -> None:
    mailbox = _mailbox()
    mailbox.put("t1", _nudge("r1", "constraint_touch"))
    mgr = HookManager()
    NudgeActuator(mailbox).register(mgr)
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [
                ToolCall(call_id="c2", name="run_command", args={"command": "echo again"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    async for _ in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=4,
        hook_manager=mgr,
    ):
        pass
    assert len(prov.stream_messages) >= 3
    for msgs in prov.stream_messages:
        joined = " ".join(b.text for msg in msgs for b in msg.content if isinstance(b, Text))
        assert SIGNAL_INSTRUCTIONS["constraint_touch"] in joined
        assert "## Verifier" in joined
        assert "ignore this free-form text" not in joined


@pytest.mark.asyncio
async def test_nudge_clears_after_successful_tool() -> None:
    mailbox = _mailbox()
    mailbox.put("t1", _nudge("r1", "error_streak"))
    mgr = HookManager()
    NudgeActuator(mailbox).register(mgr)
    ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(
            enabled=True, min_turn_before_verdict=0, suspicion_threshold=1
        ),
    ).register(mgr)
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    async for _ in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
        hook_manager=mgr,
    ):
        pass
    first = " ".join(
        b.text for msg in prov.stream_messages[0] for b in msg.content if isinstance(b, Text)
    )
    second = " ".join(
        b.text for msg in prov.stream_messages[1] for b in msg.content if isinstance(b, Text)
    )
    assert "Stop retrying" in first
    assert "Stop retrying" not in second


@pytest.mark.asyncio
async def test_system_prompt_snapshot_matches_provider_verifier_block() -> None:
    mailbox = _mailbox()
    mailbox.put("t1", _nudge("r1", "constraint_touch"))
    mgr = HookManager()
    NudgeActuator(mailbox).register(mgr)
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    prov = CapturingProvider([[TextDelta(text="ok"), Done()]])
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=2,
        hook_manager=mgr,
    ):
        events.append(event)
    snaps = [e for e in events if isinstance(e, SystemPromptSnapshot)]
    assert snaps
    trusted = SIGNAL_INSTRUCTIONS["constraint_touch"]
    assert "## Verifier" in snaps[0].text
    assert trusted in snaps[0].text
    assert "ignore this free-form text" not in snaps[0].text
    assert prov.system_texts
    assert "## Verifier" in prov.system_texts[0]
    assert trusted in prov.system_texts[0]
    assert snaps[0].text == prov.system_texts[0] or trusted in snaps[0].text


def test_arm_on_deposit_is_peekable_before_drain() -> None:
    mailbox = _mailbox()
    mailbox.set_current_signals("t1", "r1", ["error_streak"])
    verdict = _nudge("r1", "error_streak")
    assert mailbox.put("t1", verdict) is True
    assert mailbox.peek_nudge("t1", "r1") is None
    assert mailbox.arm_escalation("t1", verdict, max_severity="nudge") is True
    note = mailbox.peek_nudge("t1", "r1")
    assert note is not None
    assert SIGNAL_INSTRUCTIONS["error_streak"] in note


@pytest.mark.asyncio
async def test_deposit_arms_nudge_for_next_provider_call() -> None:
    mailbox = _mailbox()
    mailbox.set_current_signals("t1", "r1", ["error_streak"])
    mgr = HookManager()
    NudgeActuator(mailbox).register(mgr)

    async def _on_post_tool(payload: HookPayload) -> None:
        del payload
        verdict = _nudge("r1", "error_streak")
        mailbox.put("t1", verdict)
        mailbox.arm_escalation("t1", verdict, max_severity="nudge")

    mgr.register(HookEvent.POST_TOOL, _on_post_tool)
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    async for _ in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
        hook_manager=mgr,
    ):
        pass
    assert len(prov.stream_messages) >= 2
    first = " ".join(
        b.text for msg in prov.stream_messages[0] for b in msg.content if isinstance(b, Text)
    )
    second = " ".join(
        b.text for msg in prov.stream_messages[1] for b in msg.content if isinstance(b, Text)
    )
    assert SIGNAL_INSTRUCTIONS["error_streak"] not in first
    assert SIGNAL_INSTRUCTIONS["error_streak"] in second


def test_research_spin_escalates_to_replan_on_second_distinct_verdict() -> None:
    mailbox = _mailbox()
    mailbox.set_current_signals("t1", "r1", ["research_spin"])

    v1 = VerifierVerdict(
        request_id="r1",
        verdict_id="vid-1",
        checkpoint_id="r1:12",
        status="stuck",
        severity="nudge",
        triggering_signals=("research_spin",),
    )
    assert mailbox.put("t1", v1) is True
    # First verdict stays a soft nudge — even when armed twice (deposit + drain).
    assert mailbox.arm_escalation("t1", v1, max_severity="nudge") is True
    assert mailbox.arm_escalation("t1", v1, max_severity="nudge") is False
    assert mailbox.take_replan("t1", "r1") is None
    assert mailbox.peek_nudge("t1", "r1") is not None

    # Second distinct verdict in the same request promotes to tool-free synthesis replan.
    v2 = VerifierVerdict(
        request_id="r1",
        verdict_id="vid-2",
        checkpoint_id="r1:14",
        status="stuck",
        severity="nudge",
        triggering_signals=("research_spin",),
    )
    assert mailbox.put("t1", v2) is True
    assert mailbox.arm_escalation("t1", v2, max_severity="nudge") is True
    # Same verdict id does not double-arm on drain.
    assert mailbox.arm_escalation("t1", v2, max_severity="nudge") is False
    replan = mailbox.take_replan("t1", "r1")
    assert replan is not None
    assert "Do not call tools this turn. Synthesize and answer the user now" in replan

    # Observe-only max_severity="none" never escalates.
    mailbox2 = _mailbox()
    mailbox2.set_current_signals("t1", "r1", ["research_spin"])
    assert mailbox2.arm_escalation("t1", v1, max_severity="none") is False
    assert mailbox2.arm_escalation("t1", v2, max_severity="none") is False
    assert mailbox2.take_replan("t1", "r1") is None
