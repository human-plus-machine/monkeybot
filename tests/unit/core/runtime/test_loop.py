"""Unit tests for monkeybot.core.runtime.loop."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest

import monkeybot.core.runtime.loop as loop_mod
from monkeybot.core.attachments.catalog import AttachmentRecord, SessionAttachmentCatalog
from monkeybot.core.config.runtime_env import (
    apply_monkeybot_runtime_env,
    reset_runtime_env_state_for_tests,
)
from monkeybot.core.context import SkillRef, TurnContext
from monkeybot.core.llm.provider import (
    Done,
    Message,
    ProviderEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    UsageEvent,
)
from monkeybot.core.llm.provider import (
    GroundingEvent as ProviderGroundingEvent,
)
from monkeybot.core.llm.usage import Usage
from monkeybot.core.messages.transform_context import transform_context
from monkeybot.core.persistence.thread_summary import CONTEXT_SUMMARY_PREFIX
from monkeybot.core.persistence.transcript import TranscriptWriter
from monkeybot.core.runtime.context_budget import SUMMARY_TRIGGER_RATIO
from monkeybot.core.runtime.events import (
    AgentEvent,
    AssistantDelta,
    ContextSummarized,
    ContextSummarizing,
    ContextUsage,
    Error,
    GroundingEvent,
    ImageBlock,
    SystemPromptSnapshot,
    Thinking,
    ThinkingBlockComplete,
    ThinkingBlockDelta,
    ToolCallResult,
    ToolCallStarted,
    ToolConfirmationRequestEvent,
    TurnComplete,
)
from monkeybot.core.runtime.history_compaction import (
    _compact_history_if_needed,
    _summarization_viable,
)
from monkeybot.core.runtime.loop import run
from monkeybot.core.runtime.loop_messages import _messages_for_provider
from monkeybot.core.runtime.loop_usage import _merge_usage_event, _usage_to_totals
from monkeybot.core.runtime.tool_batch import _chunk_tool_calls
from monkeybot.core.runtime.tool_dispatch import _media_events, _resolved_path_for_call
from monkeybot.core.runtime.turn_loop import _token_pressure_should_summarize
from monkeybot.core.testing.mocks_provider import fake_provider_prompt_tokens
from monkeybot.core.tools.inspector import Decision
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.types.content_blocks import (
    AttachmentDescriptor,
    File,
    Image,
    SystemNotification,
    Text,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.types.content_blocks import Thinking as ThinkingBlock
from monkeybot.core.types.types_tools import ToolDef
from regression.t3.tools.from_transcript import from_transcript
from testkit.context import _ctx, _ctx_with_task
from testkit.executors import RecordingExecutor
from testkit.history import FakeHistory
from testkit.inspectors import AllowInspector
from testkit.pending_bus import PresetPendingBus
from testkit.provider import FakeProvider


def _flatten_text_from_message(m: Message) -> str:
    return "".join(b.text for b in m.content if isinstance(b, Text))


def test_run_signature_has_no_unused_run_id() -> None:
    assert "run_id" not in inspect.signature(run).parameters


@pytest.mark.asyncio
async def test_run_logs_uncancel_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenTask:
        def uncancel(self) -> None:
            raise RuntimeError("boom")

    async def raise_cancelled(*_args: object, **_kwargs: object) -> AsyncIterator[object]:
        raise asyncio.CancelledError
        yield

    monkeypatch.setattr(loop_mod, "_run_inner", raise_cancelled)
    monkeypatch.setattr(asyncio, "current_task", lambda: BrokenTask())

    provider = FakeProvider([[Done()]])
    events = []
    with caplog.at_level(logging.DEBUG, logger="monkeybot.core.runtime.loop"):
        async for evt in run(
            "hi",
            _ctx(),
            provider=provider,
            history=FakeHistory(),
            inspectors=[],
            tool_executor=RecordingExecutor(),
        ):
            events.append(evt)

    assert any(isinstance(evt, Error) and evt.error == "Request cancelled" for evt in events)
    assert "uncancel cleanup failed" in caplog.text


class CountingFakeProvider(FakeProvider):
    """FakeProvider that records messages passed to count_input_tokens."""

    def __init__(self, scripted: list[list[object]]) -> None:
        super().__init__(scripted)
        self.count_snapshots: list[list[Message]] = []

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        vertex_google_search: bool = False,
    ) -> int:
        self.count_snapshots.append(list(messages))
        return await super().count_input_tokens(
            messages,
            tools,
            model=model,
            thinking_budget=thinking_budget,
            vertex_google_search=vertex_google_search,
        )


class DenyingInspector:
    async def check(self, call, ctx):
        del call, ctx
        return Decision(kind="deny", message="tier deny")


class OrderRecordingInspector:
    def __init__(self) -> None:
        self.seen_call_ids: list[str] = []

    async def check(self, call, ctx):
        del ctx
        self.seen_call_ids.append(call.call_id)
        return Decision(kind="allow")


class ConfirmInspector:
    async def check(self, call, ctx):
        del call, ctx
        return Decision(kind="confirm", message=None)


@pytest.mark.asyncio
async def test_run_no_tools_yields_assistant_then_turn_complete() -> None:
    prov = FakeProvider(
        [
            [
                TextDelta(text="hi"),
                UsageEvent(input_tokens=1, output_tokens=2, cached_tokens=3),
                Done(),
            ]
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    events = []
    async for e in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        events.append(e)
    assert any(isinstance(e, Thinking) for e in events)
    deltas = [e for e in events if isinstance(e, AssistantDelta)]
    assert [e.delta for e in deltas] == ["hi"]
    usage_events = [e for e in events if isinstance(e, ContextUsage)]
    assert len(usage_events) == 1
    assert usage_events[0].estimated_tokens > 0
    assert usage_events[0].context_window_tokens == 200_000
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].usage.input_tokens == 1
    assert events[-1].usage.output_tokens == 2
    assert events[-1].usage.cached_tokens == 3


@pytest.mark.asyncio
async def test_run_streams_thinking_block_deltas_before_assistant() -> None:
    prov = FakeProvider(
        [
            [
                ThinkingDelta(text="consider greeting"),
                ThinkingDelta(text=" then reply", signature="sig-1"),
                TextDelta(text="Hello!"),
                UsageEvent(input_tokens=1, output_tokens=2),
                Done(),
            ]
        ]
    )
    hist = FakeHistory()
    events = []
    async for e in run(
        "hello",
        _ctx(),
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)

    thinking_deltas = [e for e in events if isinstance(e, ThinkingBlockDelta)]
    assert [e.text for e in thinking_deltas] == ["consider greeting", " then reply"]
    assert thinking_deltas[-1].signature == "sig-1"

    complete = next(e for e in events if isinstance(e, ThinkingBlockComplete))
    assert complete.signature == "sig-1"

    assistant = [e for e in events if isinstance(e, AssistantDelta)]
    assert [e.delta for e in assistant] == ["Hello!"]
    # Thinking block must close before the first assistant text delta.
    complete_idx = events.index(complete)
    assistant_idx = events.index(assistant[0])
    assert complete_idx < assistant_idx


@pytest.mark.asyncio
async def test_run_closes_thinking_block_when_tools_follow() -> None:
    prov = FakeProvider(
        [
            [
                ThinkingDelta(text="need a tool"),
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
            [
                TextDelta(text="done"),
                UsageEvent(input_tokens=1, output_tokens=1),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    events = []
    async for e in run(
        "hello",
        _ctx(),
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=5,
    ):
        events.append(e)

    assert any(isinstance(e, ThinkingBlockDelta) and e.text == "need a tool" for e in events)
    complete = next(e for e in events if isinstance(e, ThinkingBlockComplete))
    tool_started = next(e for e in events if isinstance(e, ToolCallStarted))
    assert events.index(complete) < events.index(tool_started)


def test_merge_usage_event_accumulates_cache_fields() -> None:
    usage = Usage()
    ev = UsageEvent(
        input_tokens=0,
        output_tokens=0,
        cached_tokens=14,
        cache_read_tokens=10,
        cache_creation_tokens=4,
    )
    _merge_usage_event(usage, ev)
    assert usage.cache_read_tokens == 10
    assert usage.cache_creation_tokens == 4
    assert usage.cached_tokens == 14


def test_usage_to_totals_carries_cache_fields() -> None:
    usage = Usage(cache_read_tokens=10, cache_creation_tokens=4)
    totals = _usage_to_totals(usage)
    assert totals.cache_read_tokens == 10
    assert totals.cache_creation_tokens == 4


@pytest.mark.asyncio
async def test_run_computes_cost_for_priced_model() -> None:
    prov = FakeProvider(
        [
            [
                UsageEvent(input_tokens=1_000_000, output_tokens=0, cached_tokens=0),
                Done(),
            ]
        ]
    )
    hist = FakeHistory()
    ctx = _ctx(model="gpt-5")
    events = []
    async for e in run(
        "m",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)
    tc = events[-1]
    assert isinstance(tc, TurnComplete)
    assert tc.usage.cost_usd == pytest.approx(1.25)
    assert tc.usage.cost_usd > 0


@pytest.mark.asyncio
async def test_run_cost_zero_for_unknown_model() -> None:
    prov = FakeProvider(
        [
            [
                UsageEvent(input_tokens=1000, output_tokens=500, cached_tokens=0),
                Done(),
            ]
        ]
    )
    hist = FakeHistory()
    ctx = _ctx(model="totally-unknown-model")
    events = []
    async for e in run(
        "m",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)
    tc = events[-1]
    assert isinstance(tc, TurnComplete)
    assert tc.usage.input_tokens == 1000
    assert tc.usage.output_tokens == 500
    assert tc.usage.cost_usd == 0.0


@pytest.mark.asyncio
async def test_run_turn_complete_carries_cache_split() -> None:
    prov = FakeProvider(
        [
            [
                UsageEvent(
                    input_tokens=0,
                    output_tokens=0,
                    cached_tokens=14,
                    cache_read_tokens=10,
                    cache_creation_tokens=4,
                ),
                Done(),
            ]
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    events = []
    async for e in run(
        "m",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)
    tc = events[-1]
    assert isinstance(tc, TurnComplete)
    assert tc.usage.cache_read_tokens == 10
    assert tc.usage.cache_creation_tokens == 4


@pytest.mark.asyncio
async def test_run_usage_defaults_when_missing_usage_events() -> None:
    prov = FakeProvider([[TextDelta(text="x"), Done()]])
    hist = FakeHistory()
    ctx = _ctx()
    events = []
    async for e in run(
        "m",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)
    assert not any(isinstance(e, Error) for e in events)
    tc = events[-1]
    assert isinstance(tc, TurnComplete)
    assert tc.usage.input_tokens == 0
    assert tc.usage.output_tokens == 0
    assert tc.usage.cached_tokens == 0
    assert tc.usage.duration_ms >= 0


@pytest.mark.asyncio
async def test_run_inspector_deny_then_second_turn_completes() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                Done(),
            ],
            [TextDelta(text="after deny"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[DenyingInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        events.append(e)
    assert prov.stream_calls == 2
    assert exe.calls == []
    kinds = [type(e).__name__ for e in events]
    assert "ToolCallStarted" in kinds
    assert "ToolCallResult" in kinds
    assert not any(isinstance(e, Error) for e in events)
    assert any(
        isinstance(e, ToolCallResult)
        and e.tool == "run_command"
        and isinstance(e.error, str)
        and "tier deny" in e.error
        for e in events
    )
    assert any(isinstance(e, AssistantDelta) and e.delta == "after deny" for e in events)
    assert isinstance(events[-1], TurnComplete)


@pytest.mark.asyncio
async def test_run_inspector_allow_invokes_executor_once() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                Done(),
            ],
            [TextDelta(text="k"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        if isinstance(e, TurnComplete):
            break
    assert len(exe.calls) == 1
    assert len(hist.rows) >= 2


@pytest.mark.asyncio
async def test_run_counts_routine_resume_with_stream_thinking_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import get_config_store

    class GeminiFakeProvider(FakeProvider):
        @property
        def name(self) -> str:
            return "gemini"

    monkeypatch.setenv("MONKEYBOT_RESUME_THINKING_BUDGET", "999")
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(
        "model:\n  provider: fake\ncompression:\n  resume_thinking_budget: 0\n",
        encoding="utf-8",
    )
    reset_runtime_env_state_for_tests()
    try:
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
        prov = GeminiFakeProvider(
            [
                [
                    ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                    Done(),
                ],
                [TextDelta(text="done"), Done()],
            ]
        )
        async for _ in run(
            "u",
            dataclasses.replace(_ctx(), config=get_config_store().current()),
            provider=prov,
            history=FakeHistory(),
            inspectors=[AllowInspector()],
            tool_executor=RecordingExecutor(),
            max_turns=3,
        ):
            pass
    finally:
        reset_runtime_env_state_for_tests()

    assert prov.stream_calls == 2
    assert prov.count_thinking_budgets[-1] == 0


@pytest.mark.asyncio
async def test_run_parse_error_short_circuits_execution() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="c1",
                    name="run_command",
                    args={},
                    parse_error="malformed tool args JSON: boom",
                ),
                Done(),
            ],
            [TextDelta(text="recovered"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        events.append(e)
    # The tool must NOT execute with the empty args the provider fell back to.
    assert exe.calls == []
    assert prov.stream_calls == 2
    assert any(
        isinstance(e, ToolCallResult)
        and e.tool == "run_command"
        and isinstance(e.error, str)
        and "malformed tool args JSON" in e.error
        for e in events
    )
    assert any(isinstance(e, AssistantDelta) and e.delta == "recovered" for e in events)
    assert isinstance(events[-1], TurnComplete)


@pytest.mark.asyncio
async def test_run_cancellation_between_two_tools_second_skipped() -> None:
    cancel = asyncio.Event()

    class CancelAfterFirst(RecordingExecutor):
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            await super().execute(call=call, ctx=ctx)
            if len(self.calls) == 1:
                cancel.set()
            return self.result

    prov = FakeProvider(
        [
            [
                ToolCall(call_id="a", name="run_command", args={"command": "a"}),
                ToolCall(call_id="b", name="run_command", args={"command": "b"}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    exe = CancelAfterFirst(("first-ok", None))
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        cancelled=cancel,
        max_turns=3,
    ):
        events.append(e)
    assert [c.call_id for c in exe.calls] == ["a"]
    assert any(isinstance(e, Error) and "cancelled" in e.error.lower() for e in events)
    assert isinstance(events[-1], TurnComplete)

    # Completed tool a must land in history; b gets an explicit cancel envelope
    # (not a generic integrity "interrupted" on the next turn).
    tool_user_msgs = [
        m
        for m in hist.rows
        if m.role == "user" and any(isinstance(b, ToolResponse) for b in m.content)
    ]
    assert len(tool_user_msgs) == 1
    by_id = {b.id: b for b in tool_user_msgs[0].content if isinstance(b, ToolResponse)}
    assert set(by_id) == {"a", "b"}
    assert by_id["a"].is_error is False
    assert any(isinstance(block, Text) and "first-ok" in block.text for block in by_id["a"].result)
    assert by_id["b"].is_error is True
    cancel_text = " ".join(block.text for block in by_id["b"].result if isinstance(block, Text))
    assert 'Tool "run_command" was cancelled' in cancel_text
    assert "do not assume the tool never ran" in cancel_text


@pytest.mark.asyncio
async def test_run_cancels_mid_provider_text_stream() -> None:
    """Stop must interrupt token streaming, not wait for the full LLM call."""
    cancel = asyncio.Event()

    class CancelAfterFirstDelta(FakeProvider):
        async def stream(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
            vertex_google_search: bool = False,
        ) -> AsyncIterator[ProviderEvent]:
            del messages, tools, model, thinking_budget, vertex_google_search
            self.stream_calls += 1
            yield TextDelta(text="Hello ")
            cancel.set()
            yield TextDelta(text="world — should not appear")
            yield Done()

    hist = FakeHistory()
    events = []
    async for e in run(
        "u",
        _ctx(),
        provider=CancelAfterFirstDelta([[]]),
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        cancelled=cancel,
        max_turns=2,
    ):
        events.append(e)

    deltas = [e.delta for e in events if isinstance(e, AssistantDelta)]
    assert deltas == ["Hello "]
    assert any(isinstance(e, Error) and "cancelled" in e.error.lower() for e in events)
    assert isinstance(events[-1], TurnComplete)
    # Partial reply must land in history so follow-ups see what the user saw.
    assert [m.role for m in hist.rows] == ["user", "assistant"]
    assert _flatten_text_from_message(hist.rows[1]) == "Hello"


@pytest.mark.asyncio
async def test_run_cancel_after_stream_persists_assistant_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop after a finished stream must still persist text the user already saw."""
    cancel = asyncio.Event()

    async def _cancel_after_stream(*_args: object, **_kwargs: object) -> None:
        cancel.set()

    monkeypatch.setattr(
        "monkeybot.core.runtime.turn_loop._fire_after_provider_response",
        _cancel_after_stream,
    )

    hist = FakeHistory()
    events = []
    async for e in run(
        "u",
        _ctx(),
        provider=FakeProvider([[TextDelta(text="Visible reply"), Done()]]),
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        cancelled=cancel,
        max_turns=2,
    ):
        events.append(e)

    assert any(isinstance(e, Error) and "cancelled" in e.error.lower() for e in events)
    assert [m.role for m in hist.rows] == ["user", "assistant"]
    assert _flatten_text_from_message(hist.rows[1]) == "Visible reply"


@pytest.mark.asyncio
async def test_run_cancel_after_stream_settles_pending_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop after a finished stream must settle ToolRequest + cancel ToolResponse pairs."""
    cancel = asyncio.Event()

    async def _cancel_after_stream(*_args: object, **_kwargs: object) -> None:
        cancel.set()

    monkeypatch.setattr(
        "monkeybot.core.runtime.turn_loop._fire_after_provider_response",
        _cancel_after_stream,
    )

    hist = FakeHistory()
    events = []
    async for e in run(
        "u",
        _ctx(),
        provider=FakeProvider(
            [
                [
                    TextDelta(text="Calling tool"),
                    ToolCall(call_id="c1", name="read_file", args={"path": "a.txt"}),
                    Done(),
                ]
            ]
        ),
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        cancelled=cancel,
        max_turns=2,
    ):
        events.append(e)

    assert any(isinstance(e, Error) and "cancelled" in e.error.lower() for e in events)
    assert [m.role for m in hist.rows] == ["user", "assistant", "user"]
    assist = hist.rows[1]
    assert any(isinstance(b, ToolRequest) and b.id == "c1" for b in assist.content)
    assert _flatten_text_from_message(assist) == "Calling tool"
    tool_msgs = [
        m
        for m in hist.rows
        if m.role == "user" and any(isinstance(b, ToolResponse) for b in m.content)
    ]
    assert len(tool_msgs) == 1
    responses = {b.id: b for b in tool_msgs[0].content if isinstance(b, ToolResponse)}
    assert "c1" in responses
    assert responses["c1"].is_error is True
    cancel_text = " ".join(t.text for t in responses["c1"].result if isinstance(t, Text))
    assert "cancelled" in cancel_text.lower()


def test_confirm_wait_stopped_by_user_unknown_is_not_stop() -> None:
    from monkeybot.core.runtime.tool_batch import confirm_wait_stopped_by_user

    class UnknownBus:
        def is_pending_or_terminal(self, key: str) -> str:
            del key
            return "unknown"

    cancelled = asyncio.Event()
    cancelled.set()
    assert confirm_wait_stopped_by_user(UnknownBus(), "c1", cancelled=cancelled) is False
    assert confirm_wait_stopped_by_user(None, "c1") is False


def test_confirm_wait_stopped_by_user_requires_cancelled_event() -> None:
    from collections import deque

    from monkeybot.core.runtime.tool_batch import confirm_wait_stopped_by_user

    class TerminatedBus:
        def __init__(self) -> None:
            self.terminated_pending_keys: deque[str] = deque(["c1"])

        def is_pending_or_terminal(self, key: str) -> str:
            return "terminated" if key in self.terminated_pending_keys else "unknown"

    bus = TerminatedBus()
    unset = asyncio.Event()
    set_evt = asyncio.Event()
    set_evt.set()
    assert confirm_wait_stopped_by_user(bus, "c1") is False
    assert confirm_wait_stopped_by_user(bus, "c1", cancelled=unset) is False
    assert confirm_wait_stopped_by_user(bus, "c1", cancelled=set_evt) is True


@pytest.mark.asyncio
async def test_run_stop_during_confirm_settles_completed_tool_results() -> None:
    """Stop while awaiting tool confirm must settle prior tool results into history."""
    from collections import deque
    from typing import Literal

    class CancelOnConfirmBus:
        def __init__(self) -> None:
            self.pending_responses: dict[str, asyncio.Future[Any]] = {}
            self.terminated_pending_keys: deque[str] = deque(maxlen=256)

        def register_pending(self, key: str) -> asyncio.Future[Any]:
            fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            self.pending_responses[key] = fut
            return fut

        def is_pending_or_terminal(self, key: str) -> Literal["pending", "terminated", "unknown"]:
            if key in self.pending_responses:
                return "pending"
            if key in self.terminated_pending_keys:
                return "terminated"
            return "unknown"

        def resolve_pending(self, key: str, payload: Any) -> bool:
            fut = self.pending_responses.get(key)
            if fut is None or fut.done():
                return False
            fut.set_result(payload)
            self.pending_responses.pop(key, None)
            self.terminated_pending_keys.append(key)
            return True

        def abandon_pending_timeout(self, key: str) -> None:
            fut = self.pending_responses.pop(key, None)
            if fut is not None and not fut.done():
                fut.cancel()
            self.terminated_pending_keys.append(key)

        def abandon_pending_cancel_all(self) -> None:
            for key in list(self.pending_responses.keys()):
                fut = self.pending_responses.pop(key, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                self.terminated_pending_keys.append(key)

    bus = CancelOnConfirmBus()

    class ConfirmOnlyRunCommand:
        async def check(self, call, ctx):  # type: ignore[no-untyped-def]
            del ctx
            if call.name == "run_command":
                return Decision(kind="confirm", message="Allow shell?")
            return Decision(kind="allow")

    class WriteThenShellExecutor(RecordingExecutor):
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            del ctx
            self.calls.append(call)
            if call.name == "write_file":
                return ToolExecutionResult.ok_text("wrote-ok")
            return ToolExecutionResult.ok_text("should-not-run")

    tools = [
        ToolDef("write_file", "Write a file", {}),
        ToolDef("run_command", "Run shell", {}),
    ]
    cancel = asyncio.Event()
    ctx = dataclasses.replace(
        _ctx(),
        tools=tools,
        sse_bus=bus,
        cancelled=cancel,
    )
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="w1", name="write_file", args={"path": "a.txt"}),
                ToolCall(call_id="c1", name="run_command", args={"command": "true"}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    events: list[object] = []

    async def _consume() -> None:
        async for e in run(
            "u",
            ctx,
            provider=prov,
            history=hist,
            inspectors=[ConfirmOnlyRunCommand()],
            tool_executor=WriteThenShellExecutor(),
            cancelled=cancel,
            max_turns=3,
        ):
            events.append(e)
            if isinstance(e, ToolConfirmationRequestEvent):
                # Match POST /cancel: set the Event, then abandon pending futures.
                cancel.set()
                bus.abandon_pending_cancel_all()

    await _consume()

    assert any(isinstance(e, Error) and "cancelled" in e.error.lower() for e in events)
    tool_msgs = [
        m
        for m in hist.rows
        if m.role == "user" and any(isinstance(b, ToolResponse) for b in m.content)
    ]
    assert tool_msgs, "completed tool results must be settled into history on confirm-cancel"
    responses = {b.id: b for m in tool_msgs for b in m.content if isinstance(b, ToolResponse)}
    assert "w1" in responses
    assert responses["w1"].is_error is False
    assert "wrote-ok" in " ".join(t.text for t in responses["w1"].result if isinstance(t, Text))
    assert "c1" in responses
    assert responses["c1"].is_error is True
    cancel_text = " ".join(t.text for t in responses["c1"].result if isinstance(t, Text))
    assert 'Tool "run_command" was cancelled' in cancel_text


@pytest.mark.asyncio
async def test_run_task_cancel_during_confirm_propagates() -> None:
    """Task cancellation during HITL must not be swallowed as a Stop settle."""
    from collections import deque
    from typing import Literal

    class WaitOnConfirmBus:
        def __init__(self) -> None:
            self.pending_responses: dict[str, asyncio.Future[Any]] = {}
            self.terminated_pending_keys: deque[str] = deque(maxlen=256)
            self.confirm_event = asyncio.Event()

        def register_pending(self, key: str) -> asyncio.Future[Any]:
            fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            self.pending_responses[key] = fut
            self.confirm_event.set()
            return fut

        def is_pending_or_terminal(self, key: str) -> Literal["pending", "terminated", "unknown"]:
            if key in self.pending_responses:
                return "pending"
            if key in self.terminated_pending_keys:
                return "terminated"
            return "unknown"

        def resolve_pending(self, key: str, payload: Any) -> bool:
            fut = self.pending_responses.get(key)
            if fut is None or fut.done():
                return False
            fut.set_result(payload)
            self.pending_responses.pop(key, None)
            self.terminated_pending_keys.append(key)
            return True

        def abandon_pending_timeout(self, key: str) -> None:
            fut = self.pending_responses.pop(key, None)
            if fut is not None and not fut.done():
                fut.cancel()
            self.terminated_pending_keys.append(key)

        def abandon_pending_cancel_all(self) -> None:
            for key in list(self.pending_responses.keys()):
                fut = self.pending_responses.pop(key, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                self.terminated_pending_keys.append(key)

    bus = WaitOnConfirmBus()

    class ConfirmShell:
        async def check(self, call, ctx):  # type: ignore[no-untyped-def]
            del ctx
            if call.name == "run_command":
                return Decision(kind="confirm", message="Allow shell?")
            return Decision(kind="allow")

    ctx = dataclasses.replace(
        _ctx(),
        tools=[ToolDef("run_command", "Run shell", {})],
        sse_bus=bus,
    )
    prov = FakeProvider(
        [[ToolCall(call_id="c1", name="run_command", args={"command": "true"}), Done()]]
    )
    hist = FakeHistory()

    async def _consume() -> None:
        async for _ in run(
            "u",
            ctx,
            provider=prov,
            history=hist,
            inspectors=[ConfirmShell()],
            tool_executor=RecordingExecutor(),
            max_turns=2,
        ):
            pass

    task = asyncio.create_task(_consume())
    await bus.confirm_event.wait()
    await asyncio.sleep(0.05)
    task.cancel()
    await task
    assert task.cancelling() == 0
    tool_msgs = [
        m
        for m in hist.rows
        if m.role == "user" and any(isinstance(b, ToolResponse) for b in m.content)
    ]
    assert not tool_msgs, "task cancel must not settle confirm-cancel tool responses"


@pytest.mark.asyncio
async def test_run_generator_closes_without_pending_tasks() -> None:
    cancel = asyncio.Event()

    class CancelAfterFirst(RecordingExecutor):
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            await super().execute(call=call, ctx=ctx)
            if len(self.calls) == 1:
                cancel.set()
            return self.result

    before = set(asyncio.all_tasks())
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="a", name="run_command", args={"command": "a"}),
                ToolCall(call_id="b", name="run_command", args={"command": "b"}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    exe = CancelAfterFirst()
    ctx = _ctx()
    agen = run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        cancelled=cancel,
        max_turns=3,
    )
    async for _ in agen:
        pass
    await asyncio.sleep(0)
    after = set(asyncio.all_tasks())
    extra = after - before
    assert len(extra) == 0


@pytest.mark.asyncio
async def test_run_empty_model_after_tools_retries_then_succeeds() -> None:
    """Regression: do not end the run after tools when the model streams no text (only Done)."""
    from monkeybot.core.runtime.events import Error
    from monkeybot.core.runtime.turn_loop import _EMPTY_COMPLETION_RECOVERY_NOTE

    prov = FakeProvider(
        [
            [ToolCall(call_id="c1", name="run_command", args={"command": "x"}), Done()],
            [Done()],
            [TextDelta(text="summary"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=6,
    ):
        events.append(e)
    assert prov.stream_calls == 3
    deltas = [e.delta for e in events if isinstance(e, AssistantDelta)]
    assert deltas == ["summary"]
    assert isinstance(events[-1], TurnComplete)
    # A successful post-tool recovery must not surface an Error.
    assert not any(isinstance(e, Error) for e in events)
    # Post-tool empty uses a distinct note (answer from results; don't burn tools).
    from monkeybot.core.runtime.turn_loop import _POST_TOOL_EMPTY_COMPLETION_NOTE

    followup_msgs = prov.stream_messages[2]
    system_text = "".join(
        b.text for m in followup_msgs if m.role == "system" for b in m.content if hasattr(b, "text")
    )
    sent = "".join(
        b.text for m in followup_msgs for b in m.content if hasattr(b, "text") and b.text
    )
    assert _POST_TOOL_EMPTY_COMPLETION_NOTE in sent
    assert _POST_TOOL_EMPTY_COMPLETION_NOTE not in system_text
    assert _EMPTY_COMPLETION_RECOVERY_NOTE not in sent


@pytest.mark.asyncio
async def test_run_tool_image_result_yields_image_block() -> None:
    b64 = "iVBORw0KGgo="
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="load_file", args={"path": "./x.png"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor(
        ToolExecutionResult.ok_blocks(
            [Image(mime_type="image/png", data=b64, metadata={"filename": "x.png"})]
        )
    )
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        events.append(e)
    image_blocks = [e for e in events if isinstance(e, ImageBlock)]
    assert len(image_blocks) == 1
    assert image_blocks[0].mime_type == "image/png"
    assert image_blocks[0].data == b64
    assert image_blocks[0].image_id == "c1:0"
    tool_results = [e for e in events if isinstance(e, ToolCallResult)]
    assert any("[loaded image" in tr.result for tr in tool_results)


def test_image_events_assign_unique_image_ids() -> None:
    result = ToolExecutionResult.ok_blocks(
        [
            Image(mime_type="image/png", data="a"),
            Image(mime_type="image/jpeg", data="b"),
        ]
    )
    events = _media_events("req-1", "call-9", result)
    assert len(events) == 2
    assert events[0].image_id == "call-9:0"
    assert events[1].image_id == "call-9:1"
    assert events[0].request_id == events[1].request_id == "req-1"


def test_file_events_from_pdf_block() -> None:
    result = ToolExecutionResult.ok_blocks(
        [
            File(
                mime_type="application/pdf",
                data="abc",
                metadata={"path": "generated-media/doc.pdf", "filename": "doc.pdf"},
            )
        ]
    )
    events = _media_events("req-1", "call-9", result)
    assert len(events) == 1
    assert events[0].file_id == "call-9:0"
    assert events[0].path == "generated-media/doc.pdf"
    assert events[0].filename == "doc.pdf"
    assert events[0].mime_type == "application/pdf"
    assert events[0].data == ""


def test_file_events_skip_pathless_pdf_payload() -> None:
    result = ToolExecutionResult.ok_blocks([File(mime_type="application/pdf", data="A" * 50_000)])
    assert _media_events("req-1", "call-9", result) == []


@pytest.mark.asyncio
async def test_run_max_turns_emits_error_and_turn_complete() -> None:
    script = [
        ToolCall(call_id="t", name="run_command", args={"command": "echo x"}),
        Done(),
    ]
    prov = FakeProvider([script, script, script])
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=2,
    ):
        events.append(e)
    assert prov.stream_calls == 2
    assert any(isinstance(e, Error) and "Max turns exceeded" in e.error for e in events)
    assert isinstance(events[-1], TurnComplete)


@pytest.mark.asyncio
async def test_run_freezes_images_when_provider_followup_fails() -> None:
    """A 400 on the post-tool provider call must still freeze attachment media."""

    class FailOnFollowup(FakeProvider):
        async def stream(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
            vertex_google_search: bool = False,
        ) -> AsyncIterator[ProviderEvent]:
            del tools, thinking_budget
            self.stream_messages.append(list(messages))
            self.stream_models.append(model)
            self.vertex_google_search_calls.append(vertex_google_search)
            idx = self.stream_calls
            self.stream_calls += 1
            if idx >= 1:
                raise RuntimeError(
                    "Error code: 400 - {'error': {'message': 'failed to read request body'}}"
                )
            for ev in self._scripted[idx]:
                yield ev  # type: ignore[misc]

    b64 = "A" * 8000
    prov = FailOnFollowup(
        [
            [
                ToolCall(call_id="c1", name="load_file", args={"path": "./x.png"}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor(
        ToolExecutionResult.ok_blocks(
            [
                Image(
                    mime_type="image/png",
                    data=b64,
                    metadata={
                        "attachment_id": "att_big",
                        "filename": "x.png",
                        "path": "./x.png",
                    },
                )
            ]
        )
    )
    events = []
    async for e in run(
        "u",
        _ctx(),
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        events.append(e)
    assert any(isinstance(e, Error) for e in events)
    frozen = [
        b
        for m in hist.rows
        if m.role == "user"
        for b in m.content
        if isinstance(b, ToolResponse)
        for b in b.result
    ]
    assert frozen
    assert all(isinstance(b, Text) for b in frozen)
    assert any("shown earlier" in b.text for b in frozen if isinstance(b, Text))
    assert not any(
        isinstance(b, Image)
        for m in hist.rows
        for b in m.content
        if not isinstance(b, ToolResponse)
    )

    follow = FakeProvider([[TextDelta(text="ok"), Done()]])
    async for _ in run(
        "continue",
        _ctx(),
        provider=follow,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=2,
    ):
        pass

    def _has_image(messages: list[Message]) -> bool:
        for msg in messages:
            for block in msg.content:
                if isinstance(block, Image):
                    return True
                if isinstance(block, ToolResponse) and any(
                    isinstance(inner, Image) for inner in block.result
                ):
                    return True
        return False

    assert not any(_has_image(msgs) for msgs in follow.stream_messages)


def test_chunk_tool_calls_groups_consecutive_tasks() -> None:
    a = ToolCall(call_id="a", name="task", args={"task": "1"})
    b = ToolCall(call_id="b", name="task", args={"task": "2"})
    c = ToolCall(call_id="c", name="run_command", args={"command": "x"})
    d = ToolCall(call_id="d", name="task", args={"task": "3"})
    chunks = _chunk_tool_calls([a, b, c, d])
    assert len(chunks) == 3
    assert [len(ch) for ch in chunks] == [2, 1, 1]
    assert chunks[0] == [a, b]
    assert chunks[1] == [c]
    assert chunks[2] == [d]


def test_chunk_tool_calls_groups_consecutive_parallel_safe() -> None:
    a = ToolCall(call_id="a", name="read_file", args={"path": "a"})
    b = ToolCall(call_id="b", name="glob", args={"pattern": "*"})
    c = ToolCall(call_id="c", name="write_file", args={"path": "x", "content": ""})
    d = ToolCall(call_id="d", name="grep", args={"pattern": "q"})
    safe = frozenset({"read_file", "glob", "grep"})
    chunks = _chunk_tool_calls([a, b, c, d], parallel_safe=safe)
    assert [len(ch) for ch in chunks] == [2, 1, 1]
    assert [x.name for x in chunks[0]] == ["read_file", "glob"]
    assert chunks[1][0].name == "write_file"
    assert chunks[2][0].name == "grep"


@pytest.mark.asyncio
async def test_parallel_safe_tools_results_in_submission_order() -> None:
    """Parallel-safe read tools run concurrently; results persist in provider order.

    Order follows the stream (not wall-clock completion or call_id sort) so Gemini
    thought_signature stays on the first functionCall part.
    """
    delays = {"c1": 0.04, "a1": 0.01, "b1": 0.02}
    concurrent = {"n": 0, "max": 0}
    lock = asyncio.Lock()

    class SlowReadExecutor:
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            del ctx
            async with lock:
                concurrent["n"] += 1
                concurrent["max"] = max(concurrent["max"], concurrent["n"])
            await asyncio.sleep(delays.get(call.call_id, 0.01))
            async with lock:
                concurrent["n"] -= 1
            return ToolExecutionResult.ok_text(f"result:{call.call_id}")

    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="read_file", args={"path": "c"}),
                ToolCall(call_id="a1", name="glob", args={"pattern": "*"}),
                ToolCall(call_id="b1", name="grep", args={"pattern": "q"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    tools = [
        ToolDef("read_file", "r", {"type": "object"}, parallel_safe=True),
        ToolDef("glob", "g", {"type": "object"}, parallel_safe=True),
        ToolDef("grep", "s", {"type": "object"}, parallel_safe=True),
    ]
    ctx = TurnContext(**{**_ctx().__dict__, "tools": tools})
    events: list[object] = []
    async for e in run(
        "go",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=SlowReadExecutor(),
        max_turns=4,
    ):
        events.append(e)

    assert concurrent["max"] >= 2
    tool_resp_messages = [
        m
        for m in hist.rows
        if m.role == "user" and m.content and isinstance(m.content[0], ToolResponse)
    ]
    assert len(tool_resp_messages) == 1
    assert [b.id for b in tool_resp_messages[0].content] == ["c1", "a1", "b1"]

    result_events = [e for e in events if isinstance(e, ToolCallResult)]
    assert [e.result for e in result_events] == ["result:c1", "result:a1", "result:b1"]


@pytest.mark.asyncio
async def test_parallel_task_tools_cap_concurrent_executions() -> None:
    """Up to 12 ``task`` calls in one batch; at most 10 run inside the semaphore at once."""
    _gate: dict[str, int] = {"n": 0, "max": 0}
    _lock = asyncio.Lock()

    class CountingExecutor:
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            del ctx
            if call.name != "task":
                return ToolExecutionResult.ok_text("x")
            async with _lock:
                _gate["n"] += 1
                _gate["max"] = max(_gate["max"], _gate["n"])
            await asyncio.sleep(0.04)
            async with _lock:
                _gate["n"] -= 1
            return ToolExecutionResult.ok_text('{"ok": true}')

    calls = [ToolCall(call_id=f"t{i:02d}", name="task", args={"task": f"j{i}"}) for i in range(12)]
    prov = FakeProvider([[*calls, Done()]])
    hist = FakeHistory()
    exe = CountingExecutor()
    ctx = _ctx_with_task()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        pass
    assert _gate["max"] == 10


@pytest.mark.asyncio
async def test_run_provider_raises_wrapped_as_error() -> None:
    class BoomProvider:
        @property
        def name(self) -> str:
            return "boom"

        @property
        def supports_streaming(self) -> bool:
            return True

        async def stream(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
        ) -> AsyncIterator[ProviderEvent]:
            del messages, tools, model, thinking_budget
            raise RuntimeError("boom")
            yield  # pragma: no cover

        async def count_input_tokens(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
        ) -> int:
            del messages, tools, model, thinking_budget
            return 0

    hist = FakeHistory()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=BoomProvider(),
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=2,
    ):
        events.append(e)
    assert isinstance(events[0], Thinking)
    assert any(isinstance(e, SystemPromptSnapshot) for e in events)
    err = next(e for e in events if isinstance(e, Error))
    assert err.error == "The request failed (RuntimeError). (ref r1)"
    assert "boom" not in err.error
    assert isinstance(events[-1], TurnComplete)


@pytest.mark.asyncio
async def test_run_provider_raises_logs_exception(caplog: pytest.LogCaptureFixture) -> None:
    class BoomProvider:
        @property
        def name(self) -> str:
            return "boom"

        @property
        def supports_streaming(self) -> bool:
            return True

        async def stream(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
        ) -> AsyncIterator[ProviderEvent]:
            del messages, tools, model, thinking_budget
            raise RuntimeError("boom")
            yield  # pragma: no cover

        async def count_input_tokens(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
        ) -> int:
            del messages, tools, model, thinking_budget
            return 0

    hist = FakeHistory()
    ctx = _ctx()
    with caplog.at_level(logging.ERROR):
        async for _ in run(
            "u",
            ctx,
            provider=BoomProvider(),
            history=hist,
            inspectors=[],
            tool_executor=RecordingExecutor(),
            max_turns=2,
        ):
            pass
    assert any("provider stream failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_run_preserves_spill_across_turns(tmp_path: Path) -> None:
    """Spill files must survive turn starts so later turns can read inventory pointers."""
    spill = tmp_path / ".monkeybot" / "spill" / "t1"
    spill.mkdir(parents=True)
    (spill / "prev.txt").write_text("keep", encoding="utf-8")
    prov = FakeProvider([[TextDelta(text="ok"), Done()]])
    hist = FakeHistory()
    ctx = _ctx(workspace_root=tmp_path)
    async for _ in run(
        "hi",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        pass
    assert (spill / "prev.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.asyncio
async def test_run_emits_context_summarize_events_when_over_cap(tmp_path: Path) -> None:
    preload = [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text="z" * 600)],
        )
        for i in range(8)
    ]
    hist = FakeHistory(preload)
    prov = FakeProvider(
        [
            [TextDelta(text=" compressed summary "), Done()],
            [TextDelta(text="final"), Done()],
        ]
    )
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=1_600)
    events = []
    async for e in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        events.append(e)
    kinds = [type(x).__name__ for x in events]
    assert "ContextSummarizing" in kinds
    assert "ContextSummarized" in kinds
    assert prov.stream_calls == 2
    assert prov.stream_models == ["gemini-2.5-flash", "gemini-2.5-flash"]
    assert len(hist.reset_calls) == 1
    summarizer_msgs = prov.stream_messages[0]
    assert summarizer_msgs[0].role == "system"
    assert isinstance(summarizer_msgs[0].content[0], Text)
    assert "## Objective" in summarizer_msgs[0].content[0].text
    assert "## Relevant Files" in summarizer_msgs[0].content[0].text
    assert "task-progress" in summarizer_msgs[0].content[0].text
    assert "answer-format" in summarizer_msgs[0].content[0].text
    assert any(
        isinstance(x, Text)
        and x.text.startswith("[Context Summary]:\n")
        and "Standing instructions (still in effect after compaction)" in x.text
        for m in hist.rows
        for x in m.content
    )
    summarizing = next(e for e in events if isinstance(e, ContextSummarizing))
    summarized_idx = next(i for i, e in enumerate(events) if isinstance(e, ContextSummarized))
    post_usage = next(
        (e for e in events[summarized_idx + 1 :] if isinstance(e, ContextUsage)),
        None,
    )
    assert post_usage is not None
    assert post_usage.estimated_tokens < summarizing.estimated_tokens
    assert post_usage.estimated_tokens > 0


def _verdict_row() -> Message:
    return Message(
        role="user",
        content=[SystemNotification(notification_type="verifierVerdict", msg="verdict-kept")],
    )


def _blocks(rows: list[Message], kind: type) -> list:
    return [b for m in rows for b in m.content if isinstance(b, kind)]


async def _run_over_cap(tmp_path: Path, preload: list[Message]) -> FakeHistory:
    hist = FakeHistory(preload)
    prov = FakeProvider(
        [[TextDelta(text=" compressed summary "), Done()], [TextDelta(text="final"), Done()]]
    )
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=1_600)
    async for _ in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass
    assert len(hist.reset_calls) == 1
    return hist


@pytest.mark.asyncio
async def test_compaction_records_the_raw_summary_call_on_the_transcript(tmp_path: Path) -> None:
    """The summary model call is a transcript exchange, before the stored row is rewritten."""
    hist = FakeHistory(_padded(8))
    prov = FakeProvider(
        [
            [
                TextDelta(text=" compressed summary "),
                UsageEvent(input_tokens=3, output_tokens=2),
                Done(),
            ],
            [TextDelta(text="final"), Done()],
        ]
    )
    writer = TranscriptWriter("sess-compact", workspace_root=tmp_path)
    async for _ in run(
        "hello",
        _ctx(workspace_root=tmp_path, context_window_tokens=1_600),
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
        transcript_writer=writer,
    ):
        pass

    lines = [
        json.loads(line)
        for line in writer.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    summary_requests = [
        line for line in lines if line.get("type") == "ProviderRequest" and line.get("exchange_id")
    ]
    summary_responses = [
        line for line in lines if line.get("type") == "ProviderResponse" and line.get("exchange_id")
    ]
    assert len(summary_requests) == 1
    assert summary_requests[0]["tools"] == []
    assert summary_responses[0]["exchange_id"] == summary_requests[0]["exchange_id"]
    assert summary_responses[0]["text"] == " compressed summary "
    assert summary_responses[0]["tool_requests"] == []
    assert CONTEXT_SUMMARY_PREFIX not in summary_responses[0]["text"]
    stored = " ".join(_flatten_text_from_message(row) for row in hist.rows)
    assert CONTEXT_SUMMARY_PREFIX in stored

    cassette = from_transcript(writer.session_dir, scenario="demo/compact", harness_commit="abc")
    assert cassette.calls[0].request.tool_names == []
    assert cassette.calls[0].model_dump()["events"][0]["text"] == " compressed summary "
    assert cassette.calls[1].request.tool_names
    assert cassette.calls[1].model_dump()["events"][0]["text"] == "final"


def _padded(n: int) -> list[Message]:
    return [
        Message(role="user" if i % 2 == 0 else "assistant", content=[Text(text="z" * 600)])
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_token_pressure_compaction_keeps_verdict_row(tmp_path: Path) -> None:
    preload = _padded(8)
    preload.insert(3, _verdict_row())
    hist = await _run_over_cap(tmp_path, preload)
    persisted = hist.reset_calls[0][1]
    assert _blocks(persisted, SystemNotification)
    assert _blocks(hist.rows, SystemNotification)


@pytest.mark.asyncio
async def test_token_pressure_compaction_keeps_tail_thinking(tmp_path: Path) -> None:
    preload = _padded(8)
    preload[-1] = Message(
        role="assistant",
        content=[ThinkingBlock(thinking="deep", signature="s"), Text(text="z" * 600)],
    )
    hist = await _run_over_cap(tmp_path, preload)
    assert _blocks(hist.reset_calls[0][1], ThinkingBlock)


@pytest.mark.asyncio
async def test_token_pressure_compaction_keeps_tail_attachment_descriptor(
    tmp_path: Path,
) -> None:
    preload = _padded(8)
    preload[-1] = Message(
        role="user",
        content=[
            Text(text="z" * 600),
            AttachmentDescriptor(attachment_id="a1", mime_type="image/png", description="d"),
        ],
    )
    hist = await _run_over_cap(tmp_path, preload)
    assert _blocks(hist.reset_calls[0][1], AttachmentDescriptor)


@pytest.mark.asyncio
async def test_token_pressure_compaction_does_not_persist_synthetic_repairs(
    tmp_path: Path,
) -> None:
    preload = _padded(8)
    preload.append(
        Message(role="assistant", content=[ToolRequest(id="orphan", name="echo", args={})])
    )
    hist = await _run_over_cap(tmp_path, preload)
    marker = "was interrupted or its result is missing"
    for m in hist.reset_calls[0][1]:
        for b in m.content:
            if isinstance(b, ToolResponse):
                assert marker not in " ".join(x.text for x in b.result if isinstance(x, Text))


def _short(role: str) -> Message:
    return Message(role=role, content=[Text(text="z" * 40)])


# Raw rows viable, coalesced view (user + assistant) is not.
_RAW_ONLY_VIABLE = [_short("user")] * 4 + [_short("assistant")]
# Raw rows are under the compaction minimum. Each orphan result makes repair
# insert a synthetic request, so the provider view is long enough to compact.
_VIEW_ONLY_VIABLE = [
    Message(
        role="user",
        content=[ToolResponse(id="o1", tool_name="echo", result=[Text(text="z" * 40)])],
    ),
    _short("assistant"),
    Message(
        role="user",
        content=[ToolResponse(id="o2", tool_name="echo", result=[Text(text="z" * 40)])],
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected"),
    [(_RAW_ONLY_VIABLE, True), (_VIEW_ONLY_VIABLE, False)],
    ids=["raw_only_viable", "view_only_viable"],
)
async def test_token_pressure_trigger_agrees_with_raw_compaction(
    raw: list[Message], expected: bool
) -> None:
    """Trigger judges viability on raw rows, matching what compaction actually splits."""
    view = transform_context(raw)
    assert _summarization_viable(view, window_tokens=100) is not expected
    hist = FakeHistory(raw)
    fired = await _token_pressure_should_summarize(
        history=hist, thread_id="t1", preflight=10, cap=10, window_tokens=100
    )
    assert fired is expected
    turns = await _compact_history_if_needed(
        thread_id="t1",
        history=hist,
        provider=FakeProvider([[TextDelta(text="summary"), Done()]]),
        model="gemini-2.5-flash",
        window_tokens=100,
    )
    assert (turns > 0) is expected


@pytest.mark.asyncio
async def test_token_pressure_trigger_skips_load_below_cap() -> None:
    class NoLoadHistory(FakeHistory):
        async def load(self, thread_id: str, limit: int | None = None) -> list[Message]:
            raise AssertionError("history.load must not run below cap")

    assert not await _token_pressure_should_summarize(
        history=NoLoadHistory(_RAW_ONLY_VIABLE),
        thread_id="t1",
        preflight=9,
        cap=10,
        window_tokens=100,
    )


async def _run_over_cap_events(tmp_path: Path, hist: FakeHistory) -> list[AgentEvent]:
    prov = FakeProvider([[TextDelta(text="final"), Done()]])
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=800)
    return [
        e
        async for e in run(
            "hello",
            ctx,
            provider=prov,
            history=hist,
            inspectors=[],
            tool_executor=RecordingExecutor(),
            max_turns=4,
        )
    ]


@pytest.mark.asyncio
async def test_run_over_cap_skips_summarizing_when_not_viable(tmp_path: Path) -> None:
    hist = FakeHistory(_padded(1))
    events = await _run_over_cap_events(tmp_path, hist)
    assert any(
        isinstance(e, ContextUsage) and e.estimated_tokens >= 800 * SUMMARY_TRIGGER_RATIO
        for e in events
    )
    assert not any(isinstance(e, ContextSummarizing) for e in events)
    assert not hist.reset_calls
    assert not any(isinstance(e, Error) for e in events)
    assert "".join(e.delta for e in events if isinstance(e, AssistantDelta)) == "final"


@pytest.mark.asyncio
async def test_run_over_cap_survives_trigger_history_load_failure(tmp_path: Path) -> None:
    class FlakyHistory(FakeHistory):
        loads = 0

        async def load(self, thread_id: str, limit: int | None = None) -> list[Message]:
            self.loads += 1
            if self.loads == 2:
                raise RuntimeError("database is locked")
            return await super().load(thread_id, limit)

    hist = FlakyHistory(_padded(8))
    events = await _run_over_cap_events(tmp_path, hist)
    assert hist.loads >= 2  # load 2 is the token-pressure trigger's
    assert not any(isinstance(e, ContextSummarizing) for e in events)
    assert not any(isinstance(e, Error) for e in events)
    assert "".join(e.delta for e in events if isinstance(e, AssistantDelta)) == "final"


@pytest.mark.asyncio
async def test_run_emits_context_usage_after_tools_without_compaction() -> None:
    """Tool dispatch still yields ContextUsage when needs_compaction is False."""
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    events = []
    async for e in run(
        "u",
        _ctx(context_window_tokens=200_000),
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(("short result", None)),
        max_turns=4,
    ):
        events.append(e)

    assert not any(isinstance(e, ContextSummarizing) for e in events)
    assert not any(isinstance(e, ContextSummarized) for e in events)

    tool_result_idx = next(i for i, e in enumerate(events) if isinstance(e, ToolCallResult))
    post_tool_usage = next(
        (e for e in events[tool_result_idx + 1 :] if isinstance(e, ContextUsage)),
        None,
    )
    assert post_tool_usage is not None
    assert post_tool_usage.estimated_tokens > 0
    assert post_tool_usage.context_window_tokens == 200_000


@pytest.mark.asyncio
async def test_summarization_call_never_receives_vertex_google_search(tmp_path: Path) -> None:
    """History summarization is an internal harness call, not an agent turn.

    Regression guard: even with ``vertex_google_search=True`` on the main run,
    the summarization LLM call (``loop.py`` calling ``provider.stream`` directly)
    must never receive the flag. It uses the same model as the turn.
    """
    preload = [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text="z" * 600)],
        )
        for i in range(8)
    ]
    hist = FakeHistory(preload)
    prov = FakeProvider(
        [
            [TextDelta(text=" compressed summary "), Done()],
            [TextDelta(text="final"), Done()],
        ],
        name="gemini",
    )
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=1_600)
    async for _ in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
        vertex_google_search=True,
    ):
        pass
    assert prov.stream_models == ["gemini-2.5-flash", "gemini-2.5-flash"]
    summarizer_call, main_turn_call = prov.vertex_google_search_calls
    assert summarizer_call is False
    assert main_turn_call is True


@pytest.mark.asyncio
async def test_run_no_context_summarize_events_when_under_cap(tmp_path: Path) -> None:
    preload = [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text="z" * 600)],
        )
        for i in range(8)
    ]
    hist = FakeHistory(preload)
    prov = FakeProvider([[TextDelta(text="final"), Done()]])
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=2_000_000)
    events = []
    async for e in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        events.append(e)
    kinds = [type(x).__name__ for x in events]
    assert "ContextSummarizing" not in kinds
    assert "ContextSummarized" not in kinds
    assert prov.stream_calls == 1
    assert hist.reset_calls == []


@pytest.mark.asyncio
async def test_run_does_not_compact_on_message_count_under_token_cap(tmp_path: Path) -> None:
    """Long chatty threads under the token bar must not compact on row count alone."""
    preload = [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text=f"msg-{i}")],
        )
        for i in range(100)
    ]
    hist = FakeHistory(preload)
    prov = FakeProvider([[TextDelta(text="final"), Done()]])
    # Huge window so token path never fires.
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=2_000_000)
    events = []
    async for e in run(
        "continue",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        events.append(e)
    kinds = [type(x).__name__ for x in events]
    assert "ContextSummarizing" not in kinds
    assert "ContextSummarized" not in kinds
    assert hist.reset_calls == []
    assert prov.stream_calls == 1


@pytest.mark.asyncio
async def test_run_persists_load_max_tail_when_compact_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Load-max safety must history.reset the truncated tail, not only trim memory."""
    import monkeybot.core.runtime.history_compaction as hc
    import monkeybot.core.runtime.turn_loop as tl

    monkeypatch.setattr(tl, "HISTORY_LOAD_MAX", 12)
    monkeypatch.setattr(hc, "HISTORY_LOAD_MAX", 12)

    preload = [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text=f"row-{i}")],
        )
        for i in range(20)
    ]
    preload.insert(1, _verdict_row())
    hist = FakeHistory(preload)
    prov = FakeProvider([[TextDelta(text="final"), Done()]])
    # Huge window: token compact won't fire; load-max still truncates oversize history.
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=2_000_000)
    async for _ in run(
        "continue",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass

    assert hist.reset_calls, "expected durable truncate via history.reset"
    _thread, persisted = hist.reset_calls[-1]
    assert len(persisted) == 12
    assert _blocks(persisted, SystemNotification), "pinned verdict must survive truncation"
    flat_persisted = [b.text for m in persisted for b in m.content if isinstance(b, Text)]
    assert "row-0" not in flat_persisted
    assert "row-19" in flat_persisted
    # Final assistant reply may append after the safety reset.
    assert len(hist.rows) >= 12
    assert len(hist.rows) <= 13


@pytest.mark.asyncio
async def test_run_loads_full_history_not_silent_100_slide(tmp_path: Path) -> None:
    """Agent load must not drop oldest rows when under compact threshold."""
    preload = [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text=f"keep-{i}")],
        )
        for i in range(40)
    ]
    hist = FakeHistory(preload)
    prov = FakeProvider([[TextDelta(text="final"), Done()]])
    ctx = _ctx(workspace_root=tmp_path, context_window_tokens=2_000_000)
    async for _ in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass
    # Original early content still present (plus new user/assistant rows).
    flat = [b.text for m in hist.rows for b in m.content if isinstance(b, Text)]
    assert "keep-0" in flat
    assert hist.reset_calls == []


def test_messages_for_provider_no_update_is_passthrough() -> None:
    system = Message(role="system", content=[Text(text="SYS")])
    history = [Message(role="user", content=[Text(text="hi")])]
    out = _messages_for_provider(system, history)
    assert [m.role for m in out] == ["system", "user"]


def test_messages_for_provider_folds_update_into_trailing_user_message() -> None:
    """History ending in "user" (e.g. a tool-response row) must not gain a second

    trailing "user" row — Anthropic/Gemini both reject consecutive same-role
    messages.
    """
    system = Message(role="system", content=[Text(text="SYS")])
    tool_response_row = Message(
        role="user",
        content=[
            ToolResponse(id="c1", tool_name="run_command", result=[Text(text="ok")], is_error=False)
        ],
    )
    history = [
        Message(role="user", content=[Text(text="hi")]),
        Message(role="assistant", content=[ToolRequest(id="c1", name="run_command", args={})]),
        tool_response_row,
    ]
    out = _messages_for_provider(system, history, context_tail="## System context update\n...")
    roles = [m.role for m in out]
    assert all(a != b for a, b in zip(roles, roles[1:])), roles
    assert len(out) == len(history) + 1  # system + history rows, no extra message
    last = out[-1]
    assert last.role == "user"
    assert any(isinstance(b, ToolResponse) for b in last.content)
    assert any(isinstance(b, Text) and "System context update" in b.text for b in last.content)


def test_messages_for_provider_appends_update_after_trailing_assistant_message() -> None:
    system = Message(role="system", content=[Text(text="SYS")])
    history = [
        Message(role="user", content=[Text(text="hi")]),
        Message(role="assistant", content=[Text(text="ok, thinking...")]),
    ]
    out = _messages_for_provider(system, history, context_tail="## System context update\n...")
    roles = [m.role for m in out]
    assert roles == ["system", "user", "assistant", "user"]
    assert all(a != b for a, b in zip(roles, roles[1:]))


@pytest.mark.asyncio
async def test_loop_picks_up_refreshed_memory_between_turns(tmp_path: Path) -> None:
    mem = tmp_path / "memory"
    mem.mkdir()
    from testkit.memory import make_memory_subsystem

    mem_sys = make_memory_subsystem(mem)
    palace = mem_sys._palace
    palace.upsert_drawer(
        "d1",
        "initial line",
        {"wing": "main", "room": "conversation", "filed_at": "2026-01-01T00:00:00Z"},
    )

    class CaptureFakeProvider:
        def __init__(self, scripted: list[list[object]]) -> None:
            self._scripted = scripted
            self.stream_calls = 0
            self.captured_messages: list[list[Message]] = []

        @property
        def name(self) -> str:
            return "fake"

        @property
        def supports_streaming(self) -> bool:
            return True

        async def stream(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
        ) -> AsyncIterator[ProviderEvent]:
            self.captured_messages.append(list(messages))
            del tools, model, thinking_budget
            idx = self.stream_calls
            self.stream_calls += 1
            if idx >= len(self._scripted):
                return
            for ev in self._scripted[idx]:
                yield ev  # type: ignore[misc]

        async def count_input_tokens(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
        ) -> int:
            del model, thinking_budget
            return fake_provider_prompt_tokens(messages, tools)

    class BumpIndexExecutor(RecordingExecutor):
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            del call, ctx
            palace.upsert_drawer(
                "d2",
                "new memory from tool",
                {"wing": "main", "room": "conversation", "filed_at": "2026-01-02T00:00:00Z"},
            )
            return ToolExecutionResult.ok_text("ok")

    prov = CaptureFakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "noop"}),
                Done(),
            ],
            [
                ToolCall(call_id="c2", name="run_command", args={"command": "noop"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = BumpIndexExecutor()
    ctx = TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="# Agent",
        memory_index=["initial line"],
        skills=[],
        tools=[ToolDef("run_command", "Run shell", {})],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
        memory=mem_sys,
    )
    async for e in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=5,
    ):
        if isinstance(e, TurnComplete):
            break

    assert len(prov.captured_messages) == 3
    sys1 = _flatten_text_from_message(prov.captured_messages[0][0])
    first_all = "\n".join(_flatten_text_from_message(m) for m in prov.captured_messages[0])
    turn2 = prov.captured_messages[1]
    turn2_texts = [_flatten_text_from_message(m) for m in turn2]
    all2 = "\n".join(turn2_texts)
    assert "initial line" not in sys1
    assert "initial line" in first_all
    assert "new memory from tool" not in first_all
    # A memory refresh stays in the tail, so the system text does not change.
    assert "new memory from tool" in all2
    assert "new memory from tool" not in _flatten_text_from_message(turn2[0])
    # Regression guard: the mid-conversation update must never create two
    # consecutive same-role messages (Anthropic/Gemini both reject this shape).
    roles = [m.role for m in turn2]
    assert all(a != b for a, b in zip(roles, roles[1:])), (
        f"consecutive same-role messages in provider payload: {roles}"
    )
    # History ends in a tool-response "user" row; the update must be folded
    # into that same message, not appended as a second trailing "user" row.
    last = turn2[-1]
    assert last.role == "user"
    assert any(isinstance(b, ToolResponse) for b in last.content)
    assert any(isinstance(b, Text) and "new memory from tool" in b.text for b in last.content)
    turn3 = prov.captured_messages[2]
    all3 = "\n".join(_flatten_text_from_message(message) for message in turn3)
    assert "new memory from tool" in all3
    assert "new memory from tool" not in _flatten_text_from_message(turn3[0])
    assert sys1 == _flatten_text_from_message(turn2[0]) == _flatten_text_from_message(turn3[0])
    roles3 = [message.role for message in turn3]
    assert all(left != right for left, right in zip(roles3, roles3[1:])), (
        f"consecutive same-role messages in provider payload: {roles3}"
    )


_TAIL_HEADING = "## System context update"
_OLD_TODO = "OLD-TODO-AT-START"
_NEW_TODO = "NEW-TODO-FROM-CALL-1"


def _tail_texts(messages: Sequence[Message]) -> list[str]:
    texts: list[str] = []
    for message in messages:
        for block in message.content:
            if isinstance(block, Text) and _TAIL_HEADING in block.text:
                texts.append(block.text)
    return texts


def _without_tail(messages: Sequence[Message]) -> list[dict[str, object]]:
    """Provider messages with the live tail block removed, as stored history sees them."""
    out: list[dict[str, object]] = []
    for message in messages:
        blocks = [
            block
            for block in message.content
            if not (isinstance(block, Text) and _TAIL_HEADING in block.text)
        ]
        if not blocks:
            continue
        out.append(Message(role=message.role, content=blocks).to_dict())
    return out


class _AddTodoOnFirst(RecordingExecutor):
    def __init__(self, store: Any) -> None:
        super().__init__(ToolExecutionResult.ok_text("ok"))
        self._store = store
        self._calls = 0

    async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
        self._calls += 1
        if self._calls == 1:
            added = await self._store.add(_NEW_TODO)
            assert not isinstance(added, str)
        return await super().execute(call=call, ctx=ctx)


def _tool_script(n: int) -> list[list[object]]:
    steps: list[list[object]] = [
        [ToolCall(call_id=f"c{i}", name="run_command", args={"command": f"step-{i}"}), Done()]
        for i in range(1, n)
    ]
    steps.append([TextDelta(text="final answer"), Done()])
    return steps


@pytest.mark.asyncio
async def test_context_tail_stays_on_every_later_call(tmp_path: Path) -> None:
    """A todo change and the current-request anchor stay visible after the call that
    first carried them, and no earlier message is rewritten (C1, P2).
    """
    from monkeybot.todo_list.store import TodoListStore

    store = TodoListStore("tail", workspace_root=tmp_path, mirror_to_disk=False)
    seeded = await store.add(_OLD_TODO)
    assert not isinstance(seeded, str)
    provider = FakeProvider(_tool_script(4))
    ctx = dataclasses.replace(_ctx(workspace_root=tmp_path), todo_store=store, request_id="r1")
    async for _event in run(
        "please do the anchored task",
        ctx,
        provider=provider,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=_AddTodoOnFirst(store),
        max_turns=6,
    ):
        pass

    calls = provider.stream_messages
    assert len(calls) == 4
    systems = [_flatten_text_from_message(call[0]) for call in calls]
    assert systems[0] == systems[1] == systems[2] == systems[3]
    assert _OLD_TODO not in systems[0]
    assert _NEW_TODO not in systems[0]
    stripped = [_without_tail(call) for call in calls]
    for earlier, later in zip(stripped, stripped[1:], strict=False):
        assert later[: len(earlier)] == earlier
    first_tails = _tail_texts(calls[0])
    assert len(first_tails) == 1
    assert _OLD_TODO in first_tails[0]
    assert _NEW_TODO not in first_tails[0]
    assert "## Current request" not in first_tails[0]
    for call in calls[1:]:
        tails = _tail_texts(call)
        assert len(tails) == 1
        assert _NEW_TODO in tails[0]
        assert _TAIL_HEADING in tails[0]
        assert "## Current request" in tails[0]
        assert "please do the anchored task" in tails[0]


@pytest.mark.asyncio
async def test_next_user_message_keeps_the_system_text(tmp_path: Path) -> None:
    """The next user message sends the same system text. A todo list that
    changed during the first request is in the tail, and the previous request's
    messages (minus the tail, which was never stored) are unchanged.
    """
    from monkeybot.todo_list.store import TodoListStore

    store = TodoListStore("tail2", workspace_root=tmp_path, mirror_to_disk=False)
    seeded = await store.add(_OLD_TODO)
    assert not isinstance(seeded, str)
    hist = FakeHistory()
    first = FakeProvider(_tool_script(2))
    ctx = dataclasses.replace(_ctx(workspace_root=tmp_path), todo_store=store, request_id="r1")
    exe = _AddTodoOnFirst(store)
    async for _event in run(
        "please do the anchored task",
        ctx,
        provider=first,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        pass
    assert len(first.stream_messages) == 2
    prior = _without_tail(first.stream_messages[-1])

    second = FakeProvider([[TextDelta(text="second answer"), Done()]])
    ctx2 = dataclasses.replace(ctx, request_id="r2")
    async for _event in run(
        "a follow-up question",
        ctx2,
        provider=second,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(ToolExecutionResult.ok_text("ok")),
        max_turns=2,
    ):
        pass
    assert len(second.stream_messages) == 1
    opened = second.stream_messages[0]
    first_system = _flatten_text_from_message(first.stream_messages[0][0])
    assert _flatten_text_from_message(opened[0]) == first_system
    assert _NEW_TODO not in first_system
    opened_tails = _tail_texts(opened)
    assert len(opened_tails) == 1
    assert _NEW_TODO in opened_tails[0]
    opened_body = _without_tail(opened)
    assert opened_body[1 : 1 + (len(prior) - 1)] == prior[1:]
    assert opened_body[-1]["role"] == "user"


class _Clock:
    """Stand-in for ``datetime.date`` so a test can move the calendar day."""

    iso = "2026-11-10"

    @classmethod
    def today(cls) -> _Clock:
        return cls()

    def isoformat(self) -> str:
        return type(self).iso


@pytest.mark.asyncio
async def test_next_user_message_keeps_system_text_when_live_state_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A todo, a git note, a memory write, and the date can all change between
    two user messages. The system text stays byte-identical. Bedrock's block
    before the cache point is the same on both, and the first request's
    messages up to the tail are a prefix of the second.
    """
    from monkeybot.core.coding.git_context_hook import GitContextHook
    from monkeybot.core.hooks import HookManager
    from monkeybot.providers._bedrock_converse import converse_request_kwargs
    from monkeybot.todo_list.store import TodoListStore
    from testkit.memory import make_memory_subsystem

    monkeypatch.setattr("monkeybot.core.prompts.prompt.date", _Clock)
    git_note = {"text": "git: branch main, clean"}

    async def fake_note(root: Path, **_: object) -> str:
        del root
        return git_note["text"]

    monkeypatch.setattr("monkeybot.core.coding.git_context_hook.git_status_note", fake_note)
    mem = make_memory_subsystem(tmp_path / "memory")
    mem._palace.upsert_drawer(
        "d1",
        "memory-before",
        {"wing": "main", "room": "conversation", "filed_at": "2026-01-01T00:00:00Z"},
    )
    store = TodoListStore("live", workspace_root=tmp_path, mirror_to_disk=False)
    seeded = await store.add(_OLD_TODO)
    assert not isinstance(seeded, str)
    hooks = HookManager()
    GitContextHook().register(hooks)
    hist = FakeHistory()
    first = FakeProvider(_tool_script(2))
    ctx = dataclasses.replace(
        _ctx(workspace_root=tmp_path),
        todo_store=store,
        memory=mem,
        request_id="r1",
    )
    async for _event in run(
        "please do the anchored task",
        ctx,
        provider=first,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=_AddTodoOnFirst(store),
        hook_manager=hooks,
        max_turns=4,
    ):
        pass
    assert len(first.stream_messages) == 2

    git_note["text"] = "git: branch main, 1 modified (notes.txt)"
    _Clock.iso = "2026-11-11"
    mem._palace.upsert_drawer(
        "d2",
        "memory-after",
        {"wing": "main", "room": "conversation", "filed_at": "2026-01-02T00:00:00Z"},
    )
    second = FakeProvider([[TextDelta(text="second answer"), Done()]])
    async for _event in run(
        "a follow-up question",
        dataclasses.replace(ctx, request_id="r2"),
        provider=second,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(ToolExecutionResult.ok_text("ok")),
        hook_manager=hooks,
        max_turns=2,
    ):
        pass
    assert len(second.stream_messages) == 1

    systems = [_flatten_text_from_message(call[0]) for call in first.stream_messages]
    systems.append(_flatten_text_from_message(second.stream_messages[0][0]))
    assert systems[0] == systems[1] == systems[2]
    for live in (_NEW_TODO, "memory-after", "2026-11-11", "notes.txt"):
        assert live not in systems[0]

    first_tail = _tail_texts(first.stream_messages[0])
    second_tail = _tail_texts(second.stream_messages[0])
    assert len(first_tail) == 1
    assert len(second_tail) == 1
    assert _OLD_TODO in first_tail[0]
    assert "memory-before" in first_tail[0]
    assert "2026-11-10" in first_tail[0]
    assert "git: branch main, clean" in first_tail[0]
    assert _NEW_TODO not in first_tail[0]
    assert "memory-after" in second_tail[0]
    assert "2026-11-11" in second_tail[0]
    assert "notes.txt" in second_tail[0]
    assert _NEW_TODO in second_tail[0]

    prior = _without_tail(first.stream_messages[-1])
    opened = _without_tail(second.stream_messages[0])
    assert opened[: len(prior)] == prior

    def bedrock_system(messages: list[Message]) -> list[dict[str, object]]:
        kwargs = converse_request_kwargs(
            model="us.amazon.nova-pro-v1:0",
            messages=messages,
            tools=[],
            max_tokens=16,
            temperature=0,
        )
        system = kwargs["system"]
        assert isinstance(system, list)
        return system

    first_system = bedrock_system(first.stream_messages[0])
    second_system = bedrock_system(second.stream_messages[0])

    def joined(system: list[dict[str, object]]) -> str:
        return "".join(str(block["text"]) for block in system if "text" in block)

    def before_cache_point(system: list[dict[str, object]]) -> dict[str, object]:
        stable: dict[str, object] = {}
        for block in system:
            if "cachePoint" in block:
                return stable
            if "text" in block:
                stable = block
        return stable

    assert joined(first_system) == systems[0]
    assert joined(second_system) == systems[0]
    assert before_cache_point(first_system) == before_cache_point(second_system)


@pytest.mark.asyncio
async def test_parallel_task_results_appended_in_submission_order() -> None:
    """Parallel task calls append in provider stream order, not completion order.

    The executor finishes b1 first, then a1, then c1. History and ToolCallResult
    events must still follow submission order (c1, a1, b1) so Gemini
    functionResponse parts align with functionCall parts (thought_signature on
    the first FC).
    """
    # Reverse-alphabetical finish order: b1 (0.01s) → a1 (0.02s) → c1 (0.05s)
    delays = {"c1": 0.05, "a1": 0.02, "b1": 0.01}

    class SlowExecutor:
        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            del ctx
            await asyncio.sleep(delays.get(call.call_id, 0.01))
            return ToolExecutionResult.ok_text(f"result:{call.call_id}")

    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="task", args={"task": "C"}),
                ToolCall(call_id="a1", name="task", args={"task": "A"}),
                ToolCall(call_id="b1", name="task", args={"task": "B"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx_with_task()
    events: list[object] = []
    async for e in run(
        "go",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=SlowExecutor(),
        max_turns=4,
    ):
        events.append(e)

    # All three parallel task responses must be batched into a single user
    # Message so that Gemini sees one functionResponse turn matching one
    # functionCall turn (enforced by 400 INVALID_ARGUMENT otherwise).
    tool_resp_messages = [
        m
        for m in hist.rows
        if m.role == "user" and m.content and isinstance(m.content[0], ToolResponse)
    ]
    assert len(tool_resp_messages) == 1, (
        "parallel task responses must be consolidated into one user Message"
    )
    consolidated = tool_resp_messages[0].content
    assert [b.id for b in consolidated] == ["c1", "a1", "b1"], (
        "tool result blocks must follow provider submission order"
    )

    result_events = [e for e in events if isinstance(e, ToolCallResult)]
    assert [e.tool for e in result_events] == ["task", "task", "task"]
    result_bodies = [e.result for e in result_events]
    assert result_bodies == ["result:c1", "result:a1", "result:b1"], (
        "ToolCallResult events must be emitted in submission order"
    )


@pytest.mark.asyncio
async def test_serial_mixed_tool_results_consolidated_into_one_user_message() -> None:
    """Serial non-task tools (separate chunks) must share one user Message for Gemini."""
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="b", name="run_command", args={"command": "echo b"}),
                ToolCall(call_id="a", name="read_file", args={"path": "x.md"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor(
        ToolExecutionResult.ok_text("ok"),
    )
    ctx = _ctx()
    async for _ in run(
        "go",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        pass

    tool_resp_messages = [
        m
        for m in hist.rows
        if m.role == "user" and m.content and isinstance(m.content[0], ToolResponse)
    ]
    assert len(tool_resp_messages) == 1, (
        "serial tool responses must be consolidated into one user Message"
    )
    consolidated = tool_resp_messages[0].content
    by_id = {b.id: b.tool_name for b in consolidated}
    assert by_id == {"a": "read_file", "b": "run_command"}
    assert [b.id for b in consolidated] == ["b", "a"], (
        "tool result blocks must follow provider submission order"
    )


@pytest.mark.asyncio
async def test_loop_tool_only_assistant_history_no_placeholder_json() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="c1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [TextDelta(text="x"), Done()],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass
    tool_only_assistant = next(
        m
        for m in hist.rows
        if m.role == "assistant" and len(m.content) == 1 and isinstance(m.content[0], ToolRequest)
    )
    assert not any(isinstance(b, Text) for b in tool_only_assistant.content)
    serialized = json.dumps([b.to_dict() for b in tool_only_assistant.content])
    assert 'tool_calls"' not in serialized


@pytest.mark.asyncio
async def test_loop_mixed_text_and_tools_assistant_order() -> None:
    prov = FakeProvider(
        [
            [
                TextDelta(text="ok"),
                ToolCall(
                    call_id="c1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [TextDelta(text="tail"), Done()],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass
    mixed = next(
        m
        for m in hist.rows
        if m.role == "assistant"
        and len(m.content) >= 2
        and isinstance(m.content[0], Text)
        and isinstance(m.content[1], ToolRequest)
    )
    assert mixed.content[0].text == "ok"
    assert mixed.content[1].id == "c1"


@pytest.mark.asyncio
async def test_loop_tool_success_user_row_shape() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="x1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [TextDelta(text="k"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor(("tool-output-ok", None))
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        pass
    block = next(
        b for m in hist.rows for b in m.content if isinstance(b, ToolResponse) and b.id == "x1"
    )
    assert block.tool_name == "run_command"
    assert block.is_error is False
    assert len(block.result) == 1
    assert isinstance(block.result[0], Text)
    assert block.result[0].text == "tool-output-ok"


@pytest.mark.asyncio
async def test_loop_tool_error_user_row_shape() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="e1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [TextDelta(text="k"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor((None, "executor err line"))
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=4,
    ):
        pass
    block = next(
        b for m in hist.rows for b in m.content if isinstance(b, ToolResponse) and b.id == "e1"
    )
    assert block.is_error is True
    assert len(block.result) == 1
    assert isinstance(block.result[0], Text)
    assert block.result[0].text == "executor err line"


@pytest.mark.asyncio
async def test_loop_inspector_deny_user_row_shape() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="d1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [TextDelta(text="after"), Done()],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[DenyingInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass
    block = next(
        b for m in hist.rows for b in m.content if isinstance(b, ToolResponse) and b.id == "d1"
    )
    assert block.is_error is True
    assert len(block.result) == 1
    assert isinstance(block.result[0], Text)
    assert "deny" in block.result[0].text.lower()


@pytest.mark.asyncio
async def test_loop_follow_up_after_tool_uses_tool_response_detection() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="c1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [Done()],
            [TextDelta(text="summary"), Done()],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=6,
    ):
        events.append(e)
    assert prov.stream_calls == 3
    deltas = [e.delta for e in events if isinstance(e, AssistantDelta)]
    assert deltas == ["summary"]
    usage_events = [e for e in events if isinstance(e, ContextUsage)]
    # Preflight per inner turn (3) + post-tool after the tool batch (1).
    assert len(usage_events) >= 4
    assert any(
        m.role == "user" and any(isinstance(b, ToolResponse) for b in m.content) for m in hist.rows
    )


@pytest.mark.asyncio
async def test_system_prompt_snapshot_still_plain_string_event() -> None:
    prov = FakeProvider([[TextDelta(text="hi"), Done()]])
    hist = FakeHistory()
    ctx = _ctx()
    events = []
    async for e in run(
        "hello",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)
    snaps = [e for e in events if isinstance(e, SystemPromptSnapshot)]
    assert snaps
    assert isinstance(snaps[0].text, str)
    assert len(snaps[0].text) > 0


@pytest.mark.asyncio
async def test_run_vertex_google_search_true_reaches_gemini_provider_stream() -> None:
    prov = FakeProvider([[TextDelta(text="hi"), Done()]], name="gemini")
    async for _ in run(
        "hello",
        _ctx(),
        provider=prov,
        history=FakeHistory(),
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
        vertex_google_search=True,
    ):
        pass
    assert prov.vertex_google_search_calls
    assert all(prov.vertex_google_search_calls)


@pytest.mark.asyncio
async def test_run_vertex_google_search_defaults_false() -> None:
    prov = FakeProvider([[TextDelta(text="hi"), Done()]], name="gemini")
    async for _ in run(
        "hello",
        _ctx(),
        provider=prov,
        history=FakeHistory(),
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        pass
    assert prov.vertex_google_search_calls
    assert not any(prov.vertex_google_search_calls)


@pytest.mark.asyncio
async def test_provider_grounding_event_translates_sources_and_queries_unchanged() -> None:
    prov = FakeProvider(
        [
            [
                ProviderGroundingEvent(
                    sources=[{"title": "Example", "url": "https://example.com"}],
                    search_queries=["weather today"],
                ),
                TextDelta(text="hi"),
                Done(),
            ]
        ],
        name="gemini",
    )
    events = []
    async for e in run(
        "hello",
        _ctx(),
        provider=prov,
        history=FakeHistory(),
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=3,
        vertex_google_search=True,
    ):
        events.append(e)
    grounding_events = [e for e in events if isinstance(e, GroundingEvent)]
    assert len(grounding_events) == 1
    assert grounding_events[0].sources == [{"title": "Example", "url": "https://example.com"}]
    assert grounding_events[0].search_queries == ["weather today"]


@pytest.mark.asyncio
async def test_system_prompt_snapshot_includes_skills_memory_and_attachments() -> None:
    """Regression guard for PR #62: skills, memory, and attachments must survive into

    the actual system prompt sent through ``run()`` — not just be non-empty.
    """
    catalog = SessionAttachmentCatalog(session_id="t1")
    catalog.upsert(
        AttachmentRecord(
            attachment_id="att1",
            filename="report.pdf",
            mime_type="application/pdf",
            description="Q1 report",
            storage_path=".monkeybot/attachments/t1/att1",
        )
    )
    ctx = TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="# Agent",
        memory_index=["remembers the sky is blue"],
        skills=[SkillRef(name="pdf-skill", description="Handles PDFs")],
        tools=[ToolDef("run_command", "Run shell", {})],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
    )
    prov = FakeProvider([[TextDelta(text="hi"), Done()]])
    events = []
    async for e in run(
        "hello",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[],
        tool_executor=RecordingExecutor(),
        attachment_catalog=catalog,
        max_turns=3,
    ):
        events.append(e)
    snaps = [e for e in events if isinstance(e, SystemPromptSnapshot)]
    assert snaps
    text = snaps[0].text
    assert "\n\n## Skills\n- pdf-skill" in text
    assert "## Memory wake-up" in text
    assert "remembers the sky is blue" in text
    assert "\n\n## Session attachments\n- att1 (report.pdf, application/pdf): Q1 report" in text


@pytest.mark.asyncio
async def test_inspector_dispatches_per_tool_request_block_order() -> None:
    """Inspectors see tools in provider stream order (not sorted by call_id)."""
    insp = OrderRecordingInspector()
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="z9",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                ToolCall(
                    call_id="a1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                ToolCall(
                    call_id="m2",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
            [TextDelta(text="tail"), Done()],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[insp],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass
    assert insp.seen_call_ids == ["z9", "a1", "m2"]


@pytest.mark.asyncio
async def test_loop_confirm_decision_raises_if_produced() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="c1",
                    name="run_command",
                    args={"command": "python skills/foo/run.py"},
                ),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    events = []
    async for e in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[ConfirmInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        events.append(e)
    err_blob = " ".join(
        (e.error or "")
        for e in events
        if isinstance(e, ToolCallResult) and isinstance(e.error, str)
    ).lower()
    assert "confirm" in err_blob or "reserved" in err_blob


@pytest.mark.asyncio
async def test_loop_confirm_approve_executes_executor() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(
                    call_id="c1",
                    name="run_command",
                    args={"command": "true"},
                ),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    ctx = dataclasses.replace(
        _ctx(),
        sse_bus=PresetPendingBus({"c1": {"approved": True}}),
    )
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[ConfirmInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        pass
    assert exe.calls
    assert any(
        isinstance(b, ToolResponse) and not b.is_error
        for row in hist.rows
        if row.role == "user"
        for b in row.content
    )


class GrantConfirmInspector:
    """Emits a confirm carrying grant_key/grant_kind, like CommandTierInspector."""

    async def check(self, call, ctx):
        del ctx
        if call.name == "run_command":
            return Decision(
                kind="confirm",
                message="`ffmpeg` isn't allowed yet.",
                grant_key="ffmpeg",
                grant_kind="command",
            )
        return Decision(kind="allow")


@pytest.mark.asyncio
async def test_loop_confirm_always_routes_to_grants_persist_and_turn_grant() -> None:
    """An "always" approval on a grant_kind="command" confirm must persist via
    ctx.grants_persist (not approvals_persist) and record the grant on
    ctx.turn_command_grants for the rest of the turn — see
    core/tools/inspector.py::Decision.grant_key and tool_dispatch.py's confirm
    branch."""
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "ffmpeg -version"}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    approvals_persist_calls: list[tuple[str, str]] = []
    grants_persist_calls: list[tuple[str, str]] = []

    def _approvals_persist(tool: str, resource: str) -> bool:
        approvals_persist_calls.append((tool, resource))
        return True

    def _grants_persist(tool: str, resource: str) -> bool:
        grants_persist_calls.append((tool, resource))
        return True

    ctx = dataclasses.replace(
        _ctx(),
        sse_bus=PresetPendingBus({"c1": {"approved": True, "always": True}}),
        approvals_persist=_approvals_persist,
        grants_persist=_grants_persist,
    )
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[GrantConfirmInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        pass
    assert exe.calls
    assert grants_persist_calls == [("run_command", "ffmpeg")]
    assert approvals_persist_calls == []
    assert ctx.turn_command_grants == {"ffmpeg"}


class TwoStepGrantInspector:
    """One run_command needs a binary grant and then a folder write grant."""

    async def check(self, call, ctx):
        del call
        if "ffmpeg" not in ctx.turn_command_grants:
            return Decision(
                kind="confirm",
                message="allow ffmpeg",
                grant_key="ffmpeg",
                grant_kind="command",
            )
        if "/tmp/Desktop" not in ctx.turn_write_path_grants:
            return Decision(
                kind="confirm",
                message="allow folder",
                grant_key="/tmp/Desktop",
                grant_kind="path_write",
            )
        return Decision(kind="allow")


@pytest.mark.asyncio
async def test_loop_confirm_can_grant_a_command_and_a_folder() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "ffmpeg -version"}),
                Done(),
            ],
        ]
    )
    exe = RecordingExecutor()
    persisted: list[tuple[str, str, str | None]] = []

    def _grants_persist(tool: str, resource: str, grant_kind: str | None = None) -> bool:
        persisted.append((tool, resource, grant_kind))
        return True

    ctx = dataclasses.replace(
        _ctx(),
        sse_bus=PresetPendingBus({"c1": {"approved": True, "always": True}}),
        grants_persist=_grants_persist,
    )
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[TwoStepGrantInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        pass
    assert persisted == [
        ("run_command", "ffmpeg", "command"),
        ("run_command", "/tmp/Desktop", "path_write"),
    ]
    assert ctx.turn_command_grants == {"ffmpeg"}
    assert "/tmp/Desktop" in ctx.turn_write_path_grants
    assert exe.calls


@pytest.mark.asyncio
async def test_loop_confirm_allow_once_records_turn_grant_without_persist() -> None:
    """ "Allow once" (no ``always``) must still populate ``turn_command_grants``
    so a second call to the same binary later this turn does not re-ask, but
    must not durably persist anything."""
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "ffmpeg -version"}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    exe = RecordingExecutor()
    grants_persist_calls: list[tuple[str, str]] = []

    def _grants_persist(tool: str, resource: str) -> bool:
        grants_persist_calls.append((tool, resource))
        return True

    ctx = dataclasses.replace(
        _ctx(),
        sse_bus=PresetPendingBus({"c1": {"approved": True}}),
        grants_persist=_grants_persist,
    )
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[GrantConfirmInspector()],
        tool_executor=exe,
        max_turns=3,
    ):
        pass
    assert exe.calls
    assert grants_persist_calls == []
    assert ctx.turn_command_grants == {"ffmpeg"}


@pytest.mark.asyncio
async def test_loop_confirm_deny_appends_error_response() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    ctx = dataclasses.replace(
        _ctx(),
        sse_bus=PresetPendingBus({"c1": {"approved": False, "reason": "no"}}),
    )
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[ConfirmInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        pass
    assert any(
        isinstance(b, ToolResponse)
        and b.is_error
        and any(isinstance(x, Text) and x.text == "no" for x in b.result)
        for row in hist.rows
        if row.role == "user"
        for b in row.content
    )


@pytest.mark.asyncio
async def test_loop_confirm_timeout_synthetic_response() -> None:
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={}),
                Done(),
            ],
        ]
    )
    hist = FakeHistory()
    ctx = dataclasses.replace(
        _ctx(),
        sse_bus=PresetPendingBus({"c1": {"_timeout": True}}),
    )
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[ConfirmInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=3,
    ):
        pass
    assert any(
        isinstance(b, ToolResponse)
        and b.is_error
        and any(isinstance(x, Text) and "did not respond" in x.text for x in b.result)
        for row in hist.rows
        if row.role == "user"
        for b in row.content
    )


@pytest.mark.asyncio
async def test_tool_budget_recounts_after_assistant_append() -> None:
    """Budgeter seeds from a post-assistant provider count, not pre-stream preflight."""
    prov = CountingFakeProvider(
        [
            [
                ToolCall(call_id="c1", name="run_command", args={"command": "echo hi"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    hist = FakeHistory()
    ctx = _ctx()
    async for _ in run(
        "u",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(("tool-output", None)),
        max_turns=3,
    ):
        pass
    assert len(prov.count_snapshots) >= 2
    budget_messages = prov.count_snapshots[1]
    history_msgs = [m for m in budget_messages if m.role != "system"]
    assert any(
        m.role == "assistant" and any(isinstance(b, ToolRequest) for b in m.content)
        for m in history_msgs
    )


@pytest.mark.asyncio
async def test_compact_history_does_not_persist_synthetic_tool_repairs() -> None:
    """Compaction must reset unrepaired rows so in-memory repairs are not stored."""
    from monkeybot.core.messages.tool_integrity import repair_tool_turn_integrity

    preload: list[Message] = []
    for i in range(7):
        role = "user" if i % 2 == 0 else "assistant"
        preload.append(Message(role=role, content=[Text(text=f"turn-{i}")]))
    broken_tail = Message(
        role="assistant",
        content=[ToolRequest(id="c1", name="echo", args={})],
    )
    preload.append(broken_tail)
    assert len(preload) == 8

    repaired = repair_tool_turn_integrity(preload)
    assert len(repaired) == len(preload) + 1

    hist = FakeHistory(preload)
    prov = FakeProvider([[TextDelta(text=" compressed summary "), Done()]])
    turns = await _compact_history_if_needed(
        thread_id="t1",
        history=hist,
        provider=prov,
        model="gemini-2.5-flash",
        window_tokens=100_000,
    )
    assert turns == 1
    assert len(hist.reset_calls) == 1
    _, persisted = hist.reset_calls[0]
    synthetic_marker = "was interrupted or its result is missing"
    for msg in persisted:
        for block in msg.content:
            if isinstance(block, ToolResponse):
                texts = [b.text for b in block.result if isinstance(b, Text)]
                assert synthetic_marker not in " ".join(texts)


@pytest.mark.asyncio
async def test_run_replays_repaired_history_to_provider() -> None:
    """A corrupted stored turn (orphaned tool request, no result) must be repaired
    in-memory before the *next* real turn hits the provider — this is the actual
    wiring path (`turn_loop` -> `_load_agent_chat_history` -> `transform_context` ->
    `repair_tool_turn_integrity`), not just the pure-function unit tests."""
    broken_tail = Message(
        role="assistant",
        content=[ToolRequest(id="orphan-1", name="echo", args={})],
    )
    hist = FakeHistory([Message(role="user", content=[Text(text="earlier")]), broken_tail])
    prov = FakeProvider([[TextDelta(text="ok"), Done()]])
    ctx = _ctx()
    async for _ in run(
        "follow up",
        ctx,
        provider=prov,
        history=hist,
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=4,
    ):
        pass

    assert prov.stream_calls >= 1
    sent = prov.stream_messages[0]
    synthetic = [
        b
        for m in sent
        if m.role == "user"
        for b in m.content
        if isinstance(b, ToolResponse) and b.id == "orphan-1"
    ]
    assert len(synthetic) == 1
    assert synthetic[0].is_error is True
    assert isinstance(synthetic[0].result[0], Text)
    assert 'Tool "echo" was interrupted or its result is missing' in synthetic[0].result[0].text
    assert "do not assume the tool never ran" in synthetic[0].result[0].text

    # The repair is in-memory only: the stored/persisted history must remain
    # unrepaired (still just the orphaned request, no synthesized result).
    stored_tool_requests = [
        b for m in hist.rows for b in m.content if isinstance(b, ToolRequest) and b.id == "orphan-1"
    ]
    stored_tool_responses = [
        b
        for m in hist.rows
        for b in m.content
        if isinstance(b, ToolResponse) and b.id == "orphan-1"
    ]
    assert len(stored_tool_requests) == 1
    assert stored_tool_responses == []


@pytest.mark.asyncio
async def test_run_refreshes_tools_after_enable_mcp_same_turn() -> None:
    """After enable_mcp, the next provider_stream sees newly connected MCP tools."""

    class ToolRecordingProvider(FakeProvider):
        def __init__(self, scripted: list[list[object]]) -> None:
            super().__init__(scripted)
            self.tools_seen: list[list[str]] = []

        async def stream(
            self,
            messages: Sequence[Message],
            tools: Sequence[ToolDef],
            *,
            model: str,
            thinking_budget: int | None = None,
            vertex_google_search: bool = False,
        ) -> AsyncIterator[ProviderEvent]:
            self.tools_seen.append([t.name for t in tools])
            async for ev in super().stream(
                messages,
                tools,
                model=model,
                thinking_budget=thinking_budget,
                vertex_google_search=vertex_google_search,
            ):
                yield ev

    class CatalogMCP:
        def __init__(self) -> None:
            self._connected: dict[str, list[ToolDef]] = {}

        async def connect(self, *a: object, **k: object) -> list[ToolDef]:
            return []

        async def connect_streamable_http(self, *a: object, **k: object) -> list[ToolDef]:
            return []

        async def disconnect(self, name: str) -> None:
            self._connected.pop(name, None)

        async def call_tool(self, *a: object, **k: object) -> str:
            return ""

        def all_tools(self) -> list[ToolDef]:
            out: list[ToolDef] = []
            for tools in self._connected.values():
                out.extend(tools)
            return out

        def catalog_names(self) -> list[str]:
            return ["browser"]

        def known_server_names(self) -> list[str]:
            return ["browser"]

        def is_connected(self, name: str) -> bool:
            return name in self._connected

        def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None:
            return None

        async def connect_from_catalog(self, name: str) -> list[ToolDef]:
            defs = [ToolDef("browser__goto", "Navigate", {"type": "object"})]
            self._connected[name] = defs
            return defs

        async def load_from_config(self, *a: object, **k: object) -> None:
            return None

    class EnableThenAnswerExecutor(RecordingExecutor):
        def __init__(self, mcp: CatalogMCP) -> None:
            super().__init__(("ok", None))
            self._mcp = mcp

        @property
        def mcp(self) -> CatalogMCP:
            return self._mcp

        async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
            self.calls.append(call)
            if call.name == "enable_mcp":
                defs = await self._mcp.connect_from_catalog("browser")
                return ToolExecutionResult.ok_text(
                    json.dumps(
                        {
                            "ok": True,
                            "server": "browser",
                            "tools": [{"name": t.name, "description": t.description} for t in defs],
                        }
                    )
                )
            return self.result

    mcp = CatalogMCP()
    exe = EnableThenAnswerExecutor(mcp)
    prov = ToolRecordingProvider(
        [
            [
                ToolCall(name="enable_mcp", args={"name": "browser"}, call_id="c1"),
                Done(),
            ],
            [
                TextDelta(text="done"),
                UsageEvent(input_tokens=1, output_tokens=1, cached_tokens=0),
                Done(),
            ],
        ]
    )
    ctx = TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[
            ToolDef("enable_mcp", "Enable MCP", {}),
            ToolDef("run_command", "Run shell", {}),
        ],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
        catalog_mcp_servers=("browser",),
    )
    events = []
    async for e in run(
        "open the site",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=exe,
        max_turns=5,
    ):
        events.append(e)

    assert isinstance(events[-1], TurnComplete)
    assert len(prov.tools_seen) >= 2
    assert "browser__goto" not in prov.tools_seen[0]
    assert "browser__goto" in prov.tools_seen[1]
    assert any(c.name == "enable_mcp" for c in exe.calls)


@pytest.mark.asyncio
async def test_tool_call_started_carries_inspector_and_resolved_path(tmp_path: Path) -> None:
    ctx = dataclasses.replace(
        _ctx(workspace_root=tmp_path),
        tools=[
            ToolDef(
                "read_file",
                "Read a file",
                {"type": "object", "properties": {"path": {"type": "string"}}},
            )
        ],
    )
    prov = FakeProvider(
        [
            [ToolCall(call_id="c1", name="read_file", args={"path": "notes.md"}), Done()],
            [TextDelta(text="done"), Done()],
        ]
    )
    events = []
    async for e in run(
        "read it",
        ctx,
        provider=prov,
        history=FakeHistory(),
        inspectors=[AllowInspector()],
        tool_executor=RecordingExecutor(),
        max_turns=5,
    ):
        events.append(e)

    started = next(e for e in events if isinstance(e, ToolCallStarted))
    assert started.inspector_decision == "allow"
    assert started.resource == "notes.md"
    assert started.resolved_path == "notes.md"
    result = next(e for e in events if isinstance(e, ToolCallResult))
    assert result.error is None
    assert result.duration_ms is not None
    assert result.duration_ms >= 0


def test_resolved_path_skips_non_filesystem_tools(tmp_path: Path) -> None:
    ctx = _ctx(workspace_root=tmp_path)
    call = ToolCall(call_id="c1", name="enable_mcp", args={"path": "mcp.json"})
    assert _resolved_path_for_call(call, ctx) is None


# --- coding mode: workspace trailer + read-ledger reset on compaction ---


class _CodingCfg:
    """Minimal pinned-config double: coding verify patterns, nothing else configured."""

    from monkeybot.core.config.settings import CodingConfig as _CodingConfig
    from monkeybot.core.config.settings import VerifierConfig as _VerifierConfig

    env_values: dict[str, str] = {}
    coding = _CodingConfig()
    verifier = _VerifierConfig()


def _ledger_ctx(tmp_path: Path, ledger: Any) -> TurnContext:
    return dataclasses.replace(
        _ctx(workspace_root=tmp_path, context_window_tokens=1_600),
        read_ledger=ledger,
        config=_CodingCfg(),  # type: ignore[arg-type]
    )


async def _compact_with_ledger(
    tmp_path: Path, ledger: Any, *, summary: str = " compressed summary ", hooks: Any = None
) -> tuple[FakeHistory, list[Any]]:
    hist = FakeHistory(_padded(8))
    prov = FakeProvider([[TextDelta(text=summary), Done()], [TextDelta(text="final"), Done()]])
    events = [
        e
        async for e in run(
            "hello",
            _ledger_ctx(tmp_path, ledger),
            provider=prov,
            history=hist,
            inspectors=[],
            tool_executor=RecordingExecutor(),
            max_turns=4,
            hook_manager=hooks,
        )
    ]
    assert len(hist.reset_calls) == 1
    return hist, events


def _summary_text(hist: FakeHistory) -> str:
    return next(
        x.text
        for m in hist.rows
        for x in m.content
        if isinstance(x, Text) and x.text.startswith("[Context Summary]:")
    )


@pytest.mark.asyncio
async def test_compaction_appends_harness_generated_workspace_trailer(tmp_path: Path) -> None:
    from monkeybot.core.tools.read_ledger import FileReadLedger

    ledger = FileReadLedger()
    ledger.record_write("calc/ops.py", (1, 1))
    ledger.record_write("tests/test_ops.py", (1, 1))
    ledger.record_command("ls -la", 0)
    ledger.record_command("python -m pytest -q", 1)
    ledger.record_command("git status", 0)
    hist, _ = await _compact_with_ledger(tmp_path, ledger)
    text = _summary_text(hist)

    assert "## Workspace state (harness-generated)" in text
    assert "- Files written this session: calc/ops.py, tests/test_ops.py" in text
    assert "- Last verification run: `python -m pytest -q` → exit 1 (FAILED)" in text
    assert "read_file` again before editing" in text
    # Order: model summary, then the deterministic facts, then the standing instructions.
    assert (
        text.index("compressed summary")
        < text.index("## Workspace state")
        < text.index("Standing instructions (still in effect after compaction)")
    )
    assert text.count("Standing instructions (still in effect") == 1


def test_compaction_trailer_ignores_exits_that_do_not_prove_the_check(tmp_path: Path) -> None:
    from monkeybot.core.runtime.history_compaction import _workspace_trailer_from_ctx
    from monkeybot.core.tools.read_ledger import FileReadLedger

    ledger = FileReadLedger()
    ledger.record_write("a.py", (1, 1))
    ledger.record_command("python -m pytest -q", 1)
    ledger.record_command("bash -c 'pytest || true'", 0)
    text = _workspace_trailer_from_ctx(_ledger_ctx(tmp_path, ledger))
    assert text is not None
    assert "`python -m pytest -q` → exit 1 (FAILED)" in text
    assert "pytest || true" not in text


@pytest.mark.asyncio
async def test_compaction_trailer_replaces_an_echoed_older_trailer(tmp_path: Path) -> None:
    from monkeybot.core.tools.read_ledger import FileReadLedger

    ledger = FileReadLedger()
    ledger.record_write("new.py", (1, 1))
    echoed = "kept summary\n\n## Workspace state (harness-generated)\n- Files written this session: STALE.py"
    hist, _ = await _compact_with_ledger(tmp_path, ledger, summary=echoed)
    text = _summary_text(hist)
    assert text.count("## Workspace state (harness-generated)") == 1
    assert "STALE.py" not in text and "new.py" in text and "kept summary" in text


@pytest.mark.asyncio
async def test_compaction_without_ledger_or_activity_adds_no_trailer(tmp_path: Path) -> None:
    from monkeybot.core.tools.read_ledger import FileReadLedger

    hist, _ = await _compact_with_ledger(tmp_path, FileReadLedger())  # nothing written or run
    assert "Workspace state" not in _summary_text(hist)
    hist2 = await _run_over_cap(tmp_path, _padded(8))  # no ledger at all
    assert "Workspace state" not in _summary_text(hist2)


@pytest.mark.asyncio
async def test_compaction_fires_history_compacted_and_resets_the_ledger(tmp_path: Path) -> None:
    from monkeybot.core.coding.read_ledger_hook import ReadLedgerCompactionHook
    from monkeybot.core.hooks import HookEvent, HookManager
    from monkeybot.core.tools.read_ledger import FileReadLedger

    ledger = FileReadLedger()
    ledger.record_read("calc/ops.py", (5, 50))
    ledger.record_write("calc/ops.py", (6, 60))
    assert ledger.check_write("calc/ops.py", (6, 60)) is None

    seen: list[int | None] = []

    async def spy(p: Any) -> None:
        seen.append(p.turns_summarized)

    mgr = HookManager()
    mgr.register(HookEvent.HISTORY_COMPACTED, spy)
    ReadLedgerCompactionHook().register(mgr)
    await _compact_with_ledger(tmp_path, ledger, hooks=mgr)

    assert seen and seen[0] is not None and seen[0] > 0
    assert ledger.check_write("calc/ops.py", (6, 60)) == "read_before_write"
    assert ledger.written == {"calc/ops.py"}  # the record of what was written survives


@pytest.mark.asyncio
async def test_compaction_resets_the_ledger_without_a_hook_manager(tmp_path: Path) -> None:
    """Subagents compact in this loop and do not register ReadLedgerCompactionHook."""
    from monkeybot.core.tools.read_ledger import FileReadLedger

    ledger = FileReadLedger()
    ledger.record_read("calc/ops.py", (5, 50))
    ledger.record_write("calc/ops.py", (6, 60))
    ledger.record_command("pytest -q", 0)
    await _compact_with_ledger(tmp_path, ledger)

    assert ledger.check_write("calc/ops.py", (6, 60)) == "read_before_write"
    assert ledger.written == {"calc/ops.py"}
    assert ledger.recent_commands[0].command == "pytest -q"
    assert ledger.recent_commands[0].exit_code == 0


@pytest.mark.asyncio
async def test_no_compaction_means_no_history_compacted_event(tmp_path: Path) -> None:
    from monkeybot.core.hooks import HookEvent, HookManager

    fired: list[int | None] = []

    async def spy(p: Any) -> None:
        fired.append(p.turns_summarized)

    mgr = HookManager()
    mgr.register(HookEvent.HISTORY_COMPACTED, spy)
    prov = FakeProvider([[TextDelta(text="hi"), Done()]])
    async for _ in run(
        "hello",
        _ctx(workspace_root=tmp_path),
        provider=prov,
        history=FakeHistory(),
        inspectors=[],
        tool_executor=RecordingExecutor(),
        max_turns=2,
        hook_manager=mgr,
    ):
        pass
    assert fired == []


@pytest.mark.asyncio
async def test_post_tool_compaction_also_resets_the_ledger_and_adds_the_trailer(
    tmp_path: Path,
) -> None:
    from monkeybot.core.coding.read_ledger_hook import ReadLedgerCompactionHook
    from monkeybot.core.hooks import HookManager
    from monkeybot.core.runtime.context_budget import ContextBudgeter
    from monkeybot.core.runtime.history_compaction import _append_budgeted_tool_responses
    from monkeybot.core.tools.read_ledger import FileReadLedger

    ledger = FileReadLedger()
    ledger.record_read("a.py", (1, 1))
    ledger.record_write("a.py", (2, 2))
    ledger.record_command("make test", 0)
    mgr = HookManager()
    ReadLedgerCompactionHook().register(mgr)
    hist = FakeHistory(_padded(8))
    prov = FakeProvider([[TextDelta(text=" tool-time summary "), Done()]])
    ctx = _ledger_ctx(tmp_path, ledger)
    budgeter = ContextBudgeter(
        window_tokens=800, used_tokens=790, safety_fraction=0.5, floor_tokens=10
    )
    big = ToolResponse(id="c1", tool_name="run_command", result=[Text(text="o" * 20_000)])
    async for _ in _append_budgeted_tool_responses(
        chunk_responses=[big],
        ctx=ctx,
        history=hist,
        usage=Usage(),
        budgeter=budgeter,
        provider=prov,
        hook_manager=mgr,
    ):
        pass
    assert len(hist.reset_calls) == 1
    text = _summary_text(hist)
    assert "- Files written this session: a.py" in text
    assert "`make test` → exit 0 (passed)" in text
    assert ledger.check_write("a.py", (2, 2)) == "read_before_write"


class _SilentErrorProvider:
    """Raises an exception whose ``str()`` is empty, like ``httpx.ReadTimeout``."""

    name = "silent"
    supports_streaming = True

    async def stream(self, messages: Any, tools: Any, *, model: str, **_: Any) -> Any:
        raise TimeoutError()
        yield  # pragma: no cover

    async def count_input_tokens(self, messages: Any, tools: Any, *, model: str, **_: Any) -> int:
        return 0


@pytest.mark.asyncio
async def test_provider_failure_with_empty_message_still_reports_something() -> None:
    events = [
        e
        async for e in run(
            "hi",
            _ctx(),
            provider=_SilentErrorProvider(),  # type: ignore[arg-type]
            history=FakeHistory(),
            inspectors=[],
            tool_executor=RecordingExecutor(),
            max_turns=2,
        )
    ]
    errors = [e.error for e in events if type(e).__name__ == "Error"]
    assert errors == ["Lost the connection to the model provider. (ref r1)"]
    assert type(events[-1]).__name__ == "TurnComplete"
