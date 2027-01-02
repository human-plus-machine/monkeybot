from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from monkeybot.core.config.settings import CodingConfig, VerifierTrackerConfig
from monkeybot.core.context import TurnContext
from monkeybot.core.hooks import HookEvent
from monkeybot.core.persistence.goal_ledger import (
    Channel,
    Classification,
    Constraint,
    ConstraintDraft,
    ConstraintKind,
    InMemoryGoalLedgerStore,
    Intent,
    Provenance,
)
from monkeybot.core.runtime.events import Error, ToolCallResult, TurnComplete, VerifierVerdict
from monkeybot.core.runtime.loop import run
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.core.verifier.ledger import GoalLedger
from monkeybot.core.verifier.mailbox import VerdictMailbox
from monkeybot.core.verifier.match import constraint_matches, glob_match
from monkeybot.core.verifier.tracker import ProgressTracker
from testkit.context import _ctx as loop_ctx
from testkit.executors import RecordingExecutor
from testkit.history import FakeHistory
from testkit.inspectors import AllowInspector
from testkit.provider import FakeProvider
from testkit.verifier import ScriptedClassifier, _mailbox
from testkit.verifier import verifier_payload as _payload


def _ctx() -> TurnContext:
    return TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[ToolDef("write_file", "w", {})],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
    )


def test_path_glob_matches_nested_and_skips_unrelated() -> None:
    constraint = Constraint(
        kind=ConstraintKind.PATH_GLOB,
        pattern="db/migrations/**",
        source_entry_id="e1",
        verbatim="leave migrations",
    )
    assert constraint_matches(
        constraint, tool_name="write_file", args={"path": "db/migrations/001.sql"}
    )
    assert constraint_matches(
        constraint,
        tool_name="write_file",
        args={"paths": ["db/migrations/002.sql"]},
    )
    assert not constraint_matches(
        constraint, tool_name="write_file", args={"path": "src/models.py"}
    )
    assert not constraint_matches(
        constraint, tool_name="write_file", args={"content": "db/migrations/001.sql"}
    )


def test_tool_name_and_command_regex_and_free_text() -> None:
    tool_c = Constraint(
        kind=ConstraintKind.TOOL_NAME,
        pattern="write_file",
        source_entry_id="e1",
        verbatim="don't write",
    )
    cmd_c = Constraint(
        kind=ConstraintKind.COMMAND_REGEX,
        pattern=r"rm\s+-rf",
        source_entry_id="e1",
        verbatim="no rm",
    )
    free = Constraint(
        kind=ConstraintKind.FREE_TEXT,
        pattern="be careful",
        source_entry_id="e1",
        verbatim="be careful",
    )
    assert constraint_matches(tool_c, tool_name="write_file", args={"path": "x"})
    assert not constraint_matches(tool_c, tool_name="read_file", args={"path": "x"})
    assert constraint_matches(cmd_c, tool_name="run_command", args={"command": "rm -rf /tmp/x"})
    assert not constraint_matches(free, tool_name="write_file", args={"path": "be careful"})
    assert glob_match("db/migrations/001.sql", "db/migrations/**")


def test_cold_state_first_write_is_not_write_without_read() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="write_file",
            tool_args={"path": "new.md"},
            inner_turn=3,
        )
    )
    assert mailbox.take_ready("t1") == []


def test_created_file_does_not_emit_write_without_read() -> None:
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
            tool_result='{"ok": true, "path": "b.md", "bytes": 1, "created": true}',
            inner_turn=3,
        )
    )
    assert mailbox.take_ready("t1") == []


def test_second_unread_write_emits_write_without_read() -> None:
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
    verdicts = mailbox.take_ready("t1")
    assert len(verdicts) == 1
    assert "write_without_read" in verdicts[0].triggering_signals
    assert verdicts[0].severity == "none"


def test_fresh_signal_evidence_includes_epochs() -> None:
    class _RecordingJudge:
        def __init__(self) -> None:
            self.bundles: list = []

        def enqueue(self, evidence: object) -> None:
            self.bundles.append(evidence)

        def note_agent_tokens(self, thread_id: str, request_id: str, tokens: int) -> None:
            del thread_id, request_id, tokens

    mailbox = _mailbox()
    judge: Any = _RecordingJudge()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
        judge=judge,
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
    assert len(judge.bundles) == 1
    epochs = dict(judge.bundles[0].signal_epochs)
    assert epochs.get("write_without_read", 0) >= 1


def test_min_turn_suppresses_non_ledger_signals() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=3),
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="read_file",
            tool_args={"path": "a.md"},
            inner_turn=1,
        )
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="write_file",
            tool_args={"path": "b.md"},
            inner_turn=1,
        )
    )
    assert mailbox.take_ready("t1") == []


def test_error_streak_emits_after_three() -> None:
    mailbox = _mailbox()
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
    )
    for _ in range(3):
        tracker._observe_tool(
            _payload(
                event=HookEvent.POST_TOOL,
                tool_name="read_file",
                tool_args={"path": "x"},
                tool_error="boom",
                inner_turn=3,
            )
        )
    verdicts = mailbox.take_ready("t1")
    assert any("error_streak" in v.triggering_signals for v in verdicts)


def test_high_token_silent_tool_turns_do_not_emit_or_log_uncalibrated_signals(caplog) -> None:
    mailbox = _mailbox()
    recorded: list[int] = []

    class _JudgeStub:
        def note_agent_tokens(self, thread_id: str, request_id: str, tokens: int) -> None:
            recorded.append(tokens)

    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
        judge=_JudgeStub(),  # type: ignore[arg-type]
    )
    with caplog.at_level("INFO"):
        for _ in range(4):
            tracker._observe_provider(
                _payload(
                    event=HookEvent.AFTER_PROVIDER_RESPONSE,
                    inner_turn=4,
                    assistant_text="",
                    tool_requests=[{"name": "run_command"}],
                    usage={"input_tokens": 120_000, "output_tokens": 10},
                )
            )
    assert mailbox.take_ready("t1") == []
    assert recorded == [120_010, 120_010, 120_010, 120_010]
    assert "no_progress" not in caplog.text
    assert "budget_burn" not in caplog.text


@pytest.mark.asyncio
async def test_free_text_never_fires_constraint_touch() -> None:
    mailbox = _mailbox()
    store = InMemoryGoalLedgerStore()
    ledger = GoalLedger(
        store,
        ScriptedClassifier(
            [
                Classification(
                    intent=Intent.NEW_GOAL,
                    relates_to=None,
                    constraints=(
                        ConstraintDraft(
                            kind=ConstraintKind.FREE_TEXT,
                            pattern="don't be silly",
                            verbatim="don't be silly",
                        ),
                    ),
                )
            ]
        ),
    )
    ledger.admit("t1", "don't be silly", provenance=Provenance.HUMAN, channel=Channel.MESSAGE)
    await ledger.wait_idle("t1")
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: ledger,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=1),
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="write_file",
            tool_args={"path": "notes.md"},
            inner_turn=3,
        )
    )
    assert mailbox.take_ready("t1") == []
    ledger.close()


@pytest.mark.asyncio
async def test_path_constraint_touch_from_ledger() -> None:
    mailbox = _mailbox()
    store = InMemoryGoalLedgerStore()
    ledger = GoalLedger(
        store,
        ScriptedClassifier(
            [
                Classification(
                    intent=Intent.NEW_GOAL,
                    relates_to=None,
                    constraints=(
                        ConstraintDraft(
                            kind=ConstraintKind.PATH_GLOB,
                            pattern="db/migrations/**",
                            verbatim="don't touch migrations",
                        ),
                    ),
                )
            ]
        ),
    )
    ledger.admit(
        "t1", "don't touch migrations", provenance=Provenance.HUMAN, channel=Channel.MESSAGE
    )
    await ledger.wait_idle("t1")
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: ledger,
        config=VerifierTrackerConfig(enabled=True, min_turn_before_verdict=3),
    )
    tracker._observe_tool(
        _payload(
            event=HookEvent.POST_TOOL,
            tool_name="write_file",
            tool_args={"path": "db/migrations/001.sql"},
            inner_turn=1,
        )
    )
    verdicts = mailbox.take_ready("t1")
    assert len(verdicts) == 1
    assert "constraint_touch" in verdicts[0].triggering_signals
    assert verdicts[0].severity == "none"
    ledger.close()


@pytest.mark.asyncio
async def test_run_yields_queued_verifier_verdict_before_turn_complete() -> None:
    from monkeybot.core.llm.provider import Done, TextDelta, UsageEvent

    mailbox = _mailbox()
    mailbox.put(
        "t1",
        VerifierVerdict(
            request_id="r1",
            verdict_id="v1",
            checkpoint_id="r1:1",
            status="drifting",
            severity="none",
            confidence=0.9,
            rationale="constraint_touch",
            triggering_signals=("constraint_touch",),
        ),
    )
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    hist = FakeHistory()
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=FakeProvider(
            [[TextDelta(text="hi"), UsageEvent(input_tokens=1, output_tokens=1), Done()]]
        ),
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(event)
    kinds = [type(e) for e in events]
    assert VerifierVerdict in kinds
    assert kinds.index(VerifierVerdict) < kinds.index(TurnComplete)
    system_rows = [m for m in hist.rows if m.role == "system"]
    assert len(system_rows) == 1
    from monkeybot.core.types.content_blocks import SystemNotification

    assert isinstance(system_rows[0].content[0], SystemNotification)
    assert system_rows[0].content[0].notification_type == "verifierVerdict"


@pytest.mark.asyncio
async def test_tail_grace_is_skipped_when_no_judge_call_is_pending() -> None:
    import time

    from monkeybot.core.runtime.turn_loop import _take_ready

    mailbox = _mailbox()
    started = time.monotonic()
    assert await _take_ready(mailbox, "t1", "r1", grace_s=1.0) == []
    assert time.monotonic() - started < 0.2

    mailbox.mark_pending("t1", "r1")
    started = time.monotonic()
    assert await _take_ready(mailbox, "t1", "r1", grace_s=0.2) == []
    assert time.monotonic() - started >= 0.2


def test_cap_severity() -> None:
    from monkeybot.core.verifier.severity import cap_severity

    assert cap_severity("block", "nudge") == "nudge"
    assert cap_severity("nudge", "none") == "none"
    assert cap_severity("none", "nudge") == "none"
    assert cap_severity("replan", "replan") == "replan"


@pytest.mark.asyncio
async def test_nudge_reaches_next_system_message_once() -> None:
    from monkeybot.core.hooks import HookManager
    from monkeybot.core.llm.provider import Done, TextDelta, ToolCall, UsageEvent
    from monkeybot.core.types.content_blocks import Text
    from monkeybot.core.verifier.actuator import NudgeActuator

    mailbox = _mailbox()
    mailbox.put(
        "t1",
        VerifierVerdict(
            request_id="r1",
            verdict_id="v1",
            checkpoint_id="r1:1",
            status="drifting",
            severity="nudge",
            rationale="constraint_touch",
            triggering_signals=("constraint_touch",),
            correction="[Verifier] leave the migrations alone",
        ),
    )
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
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
        hook_manager=mgr,
    ):
        events.append(event)
    assert any(isinstance(e, VerifierVerdict) for e in events)
    assert len(prov.stream_messages) >= 2
    for msgs in prov.stream_messages:
        joined = " ".join(b.text for msg in msgs for b in msg.content if isinstance(b, Text))
        assert "Stay inside the user's stated constraints" in joined
        assert "## Verifier" in joined
        assert "leave the migrations alone" not in joined


@pytest.mark.asyncio
async def test_replan_empties_tools_for_exactly_one_turn() -> None:
    from monkeybot.core.config.settings import VerifierConfig, VerifierEscalationConfig
    from monkeybot.core.llm.provider import Done, TextDelta, ToolCall, UsageEvent
    from monkeybot.core.types.content_blocks import Text
    from testkit.provider import ToolsRecordingProvider

    class _Cfg:
        env_values: dict[str, str] = {}
        coding = CodingConfig()
        verifier = VerifierConfig(
            escalation=VerifierEscalationConfig(max_severity="replan"),
        )

    mailbox = _mailbox()
    mailbox.put(
        "t1",
        VerifierVerdict(
            request_id="r1",
            verdict_id="v1",
            checkpoint_id="r1:1",
            status="drifting",
            severity="replan",
            rationale="constraint_touch",
            triggering_signals=("constraint_touch",),
            correction="[Verifier] leave the migrations alone",
        ),
    )
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox, config=_Cfg())  # type: ignore[arg-type]
    prov = ToolsRecordingProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(event)
    assert any(isinstance(e, VerifierVerdict) for e in events)
    assert prov.stream_tools[0] == []
    assert prov.stream_tools[1] == ["run_command"]
    first = " ".join(
        b.text for msg in prov.stream_messages[0] for b in msg.content if isinstance(b, Text)
    )
    assert "Stay inside the user's stated constraints" in first
    assert "Do not call tools this turn" in first
    assert "leave the migrations alone" not in first


@pytest.mark.asyncio
async def test_replan_from_a_finished_request_does_not_leak_into_the_next() -> None:
    from monkeybot.core.config.settings import VerifierConfig, VerifierEscalationConfig
    from monkeybot.core.llm.provider import Done, TextDelta, ToolCall, UsageEvent
    from monkeybot.core.types.content_blocks import Text
    from testkit.provider import ToolsRecordingProvider

    class _Cfg:
        env_values: dict[str, str] = {}
        coding = CodingConfig()
        verifier = VerifierConfig(
            escalation=VerifierEscalationConfig(max_severity="replan"),
        )

    mailbox = _mailbox()
    mailbox.put_replan(
        "t1",
        "r1",
        "[Verifier] leave the migrations alone\nDo not call tools this turn.",
    )
    ctx = replace(
        loop_ctx(),
        request_id="r2",
        verdict_mailbox=mailbox,
        config=_Cfg(),  # type: ignore[arg-type]
    )
    prov = ToolsRecordingProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "date"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    async for _ in run(
        "what is the weather",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        pass
    assert prov.stream_tools[0] == ["run_command"]
    first = " ".join(
        b.text for msg in prov.stream_messages[0] for b in msg.content if isinstance(b, Text)
    )
    assert "leave the migrations alone" not in first


@pytest.mark.asyncio
async def test_block_denies_mutating_tool_and_allows_read_only() -> None:
    from monkeybot.core.config.settings import VerifierConfig, VerifierEscalationConfig
    from monkeybot.core.llm.provider import Done, TextDelta, ToolCall, UsageEvent
    from monkeybot.core.verifier.inspector import VerifierInspector

    class _Cfg:
        env_values: dict[str, str] = {}
        coding = CodingConfig()
        verifier = VerifierConfig(
            escalation=VerifierEscalationConfig(max_severity="block"),
        )

    mailbox = _mailbox()
    mailbox.put(
        "t1",
        VerifierVerdict(
            request_id="r1",
            verdict_id="v1",
            checkpoint_id="r1:1",
            status="drifting",
            severity="block",
            rationale="constraint_touch",
            triggering_signals=("constraint_touch",),
            correction="[Verifier] leave the migrations alone",
        ),
    )
    ctx = replace(
        loop_ctx(),
        verdict_mailbox=mailbox,
        config=_Cfg(),  # type: ignore[arg-type]
        tools=[
            ToolDef("run_command", "Run shell", {}),
            ToolDef("read_file", "Read", {}, parallel_safe=True, read_only=True),
        ],
    )
    exe = RecordingExecutor()
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [
                ToolCall(call_id="c2", name="read_file", args={"path": "README.md"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [TextDelta(text="ok"), UsageEvent(input_tokens=1, output_tokens=1), Done()],
        ]
    )
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector(), VerifierInspector(mailbox)],
        tool_executor=exe,
        max_turns=4,
    ):
        events.append(event)
    assert exe.calls and exe.calls[0].name == "read_file"
    assert all(c.name != "run_command" for c in exe.calls)
    assert any(
        isinstance(e, ToolCallResult)
        and e.tool == "run_command"
        and isinstance(e.error, str)
        and "leave the migrations alone" in e.error
        for e in events
    )


@pytest.mark.asyncio
async def test_run_yields_queued_verdict_before_error() -> None:
    class BoomProvider(FakeProvider):
        async def stream(self, *args: object, **kwargs: object):
            raise RuntimeError("boom")
            yield  # pragma: no cover

    mailbox = _mailbox()
    mailbox.put(
        "t1",
        VerifierVerdict(
            request_id="r1",
            verdict_id="v1",
            checkpoint_id="r1:1",
            status="drifting",
            severity="none",
            confidence=0.9,
            rationale="constraint_touch",
            triggering_signals=("constraint_touch",),
        ),
    )
    ctx = replace(loop_ctx(), verdict_mailbox=mailbox)
    events = []
    async for event in run(
        "hello",
        ctx,
        provider=BoomProvider([[]]),
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(event)
    kinds = [type(e) for e in events]
    assert kinds.index(VerifierVerdict) < kinds.index(Error)
    assert kinds.index(Error) < kinds.index(TurnComplete)


def test_mailbox_caps_per_thread_and_evicts_idle_threads() -> None:
    from monkeybot.core.verifier.mailbox import _PER_SCOPE_MAX, _THREAD_CAP

    mailbox = VerdictMailbox()

    def _verdict(i: int) -> VerifierVerdict:
        return VerifierVerdict(
            request_id="r",
            verdict_id=str(i),
            checkpoint_id=f"r:{i}",
            status="drifting",
            severity="none",
        )

    mailbox.open_request("t1", "r")
    for i in range(_PER_SCOPE_MAX + 5):
        mailbox.put("t1", _verdict(i))
    ready = mailbox.take_ready("t1")
    assert len(ready) == _PER_SCOPE_MAX
    assert ready[0].verdict_id == "5"

    for i in range(_THREAD_CAP + 1):
        mailbox.open_request(f"t{i}", f"r{i}")
        mailbox.put(
            f"t{i}",
            VerifierVerdict(
                request_id=f"r{i}",
                verdict_id=str(i),
                checkpoint_id=f"r{i}:1",
                status="drifting",
                severity="none",
            ),
        )
    assert mailbox.take_ready("t0") == []
    assert len(mailbox.take_ready(f"t{_THREAD_CAP}")) == 1


def test_mailbox_nudge_overwrites_and_last_caps_after_drain() -> None:
    from monkeybot.core.verifier.mailbox import _THREAD_CAP

    mailbox = _mailbox()
    mailbox.put_replan("t1", "r1", "first")
    mailbox.put_replan("t1", "r1", "second")
    assert mailbox.take_replan("t1", "r1") == "second"
    assert mailbox.take_replan("t1", "r1") is None

    mailbox.put_replan("t1", "r1", "stale")
    assert mailbox.take_replan("t1", "r2") is None

    def _verdict(i: int) -> VerifierVerdict:
        return VerifierVerdict(
            request_id="r",
            verdict_id=str(i),
            checkpoint_id=f"r:{i}",
            status="drifting",
            severity="none",
        )

    for i in range(_THREAD_CAP + 1):
        mailbox.open_request(f"t{i}", "r")
        mailbox.put(f"t{i}", _verdict(i))
        mailbox.take_ready(f"t{i}")
    assert mailbox.last("t0") is None
    assert mailbox.last(f"t{_THREAD_CAP}") is not None


def test_done_when_requires_path_boundary() -> None:
    from monkeybot.core.verifier.tracker import _done_when_satisfied

    written = {"other/docs/a.md.bak", "notes.md"}
    assert not _done_when_satisfied("docs/a.md", written)
    assert _done_when_satisfied("docs/a.md", {"docs/a.md"})
    assert _done_when_satisfied("docs/a.md", {"src/docs/a.md"})
    assert _done_when_satisfied("notes.md", written)


@pytest.mark.asyncio
async def test_research_spin_fires_on_excessive_searches_and_resets_per_request() -> None:
    import json

    from monkeybot.core.verifier.intervention import correction_text

    mailbox = _mailbox()
    mailbox.open_request("t1", "r1")
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(
            enabled=True,
            min_turn_before_verdict=1,
            research_call_threshold=4,
            empty_search_streak_threshold=0,
        ),
    )
    ok_res = json.dumps({"ok": True, "query": "x", "results": [{"title": "A"}]})
    for i in range(1, 5):
        await tracker.on_after_provider(
            _payload(
                event=HookEvent.AFTER_PROVIDER_RESPONSE,
                inner_turn=i,
            )
        )
        tool = "web_search" if i % 2 else "browser__browser_goto"
        await tracker.on_post_tool(
            _payload(
                event=HookEvent.POST_TOOL,
                inner_turn=i,
                tool_name=tool,
                tool_result=ok_res,
            )
        )

    ready = mailbox.take_ready("t1")
    assert len(ready) == 1
    assert "research_spin" in ready[0].triggering_signals
    assert "synthesize and answer now" in correction_text(["research_spin"]).lower()

    mailbox.open_request("t1", "r2")
    await tracker.on_after_provider(
        replace(_payload(event=HookEvent.AFTER_PROVIDER_RESPONSE, inner_turn=1), request_id="r2")
    )
    await tracker.on_post_tool(
        replace(
            _payload(
                event=HookEvent.POST_TOOL,
                inner_turn=1,
                tool_name="web_search",
                tool_result=ok_res,
            ),
            request_id="r2",
        )
    )
    assert mailbox.take_ready("t1") == []


@pytest.mark.asyncio
async def test_research_spin_fires_on_empty_web_search_streak() -> None:
    import json

    mailbox = _mailbox()
    mailbox.open_request("t1", "r1")
    tracker = ProgressTracker(
        mailbox,
        ledger_fn=lambda: None,
        config=VerifierTrackerConfig(
            enabled=True,
            min_turn_before_verdict=1,
            research_call_threshold=20,
            empty_search_streak_threshold=3,
        ),
    )
    empty_res = json.dumps({"ok": True, "query": "q", "results": [], "hint": "broaden"})
    for i in range(1, 4):
        await tracker.on_after_provider(
            _payload(
                event=HookEvent.AFTER_PROVIDER_RESPONSE,
                inner_turn=i,
            )
        )
        await tracker.on_post_tool(
            _payload(
                event=HookEvent.POST_TOOL,
                inner_turn=i,
                tool_name="web_search",
                tool_result=empty_res,
            )
        )

    ready = mailbox.take_ready("t1")
    assert len(ready) == 1
    assert "research_spin" in ready[0].triggering_signals
