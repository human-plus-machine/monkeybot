from __future__ import annotations

from monkeybot.core.context import TurnContext
from monkeybot.core.llm.provider import Message, ToolCall
from monkeybot.core.llm.realtime_provider import RealtimeToolCall
from monkeybot.core.runtime.events import (
    AssistantDelta,
    AssistantTextEnded,
    Thinking,
    ToolCallResult,
    ToolCallStarted,
    TurnComplete,
)
from monkeybot.core.runtime.realtime_loop import run_realtime_turn
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.types.content_blocks import Text, ToolRequest, ToolResponse
from monkeybot.core.types.types_tools import ToolDef


class FakeHistory:
    def __init__(self) -> None:
        self.rows: list[Message] = []

    async def load(self, thread_id: str, limit: int = 100) -> list[Message]:
        del thread_id, limit
        return list(self.rows)

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        del thread_id, turn_id, message_id
        self.rows.append(message)

    async def reset(self, thread_id: str, messages: list[Message]) -> None:
        del thread_id, messages


class RecordingExecutor:
    def __init__(self, result: ToolExecutionResult | None = None) -> None:
        self.result = result if result is not None else ToolExecutionResult.ok_text("ok")
        self.calls: list[ToolCall] = []

    async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
        del ctx
        self.calls.append(call)
        return self.result


def _ctx() -> TurnContext:
    return TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[ToolDef("read_file", "Read", {})],
        user_id=None,
        parent_run_id=None,
        model="gemini-2.5-flash",
    )


async def _collect_events(gen) -> list[object]:  # type: ignore[no-untyped-def]
    return [ev async for ev in gen]


class TestRunRealtimeTurn:
    async def test_commits_user_and_assistant_messages(self) -> None:
        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        events = await _collect_events(
            run_realtime_turn(
                "hello",
                "hi there",
                [],
                ctx,
                history=history,
                tool_executor=executor,
            )
        )
        assert any(isinstance(e, Thinking) for e in events)
        assert events
        assert any(isinstance(e, AssistantDelta) for e in events)
        assert AssistantTextEnded(request_id="r1", text="hi there") in events
        assert any(isinstance(e, TurnComplete) for e in events)
        assert len(history.rows) == 2
        assert history.rows[0].role == "user"
        assert history.rows[1].role == "assistant"
        assert history.rows[1].content[0] == Text(text="hi there")

    async def test_dispatches_tool_and_returns_result(self) -> None:
        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        tool_results: list[ToolResponse] = []
        events = await _collect_events(
            run_realtime_turn(
                "read it",
                "",
                [RealtimeToolCall(call_id="c1", name="read_file", args={"path": "x"})],
                ctx,
                history=history,
                tool_executor=executor,
                tool_results_out=tool_results,
            )
        )
        assert any(isinstance(e, ToolCallStarted) for e in events)
        assert any(isinstance(e, ToolCallResult) for e in events)
        assert len(tool_results) == 1
        assert tool_results[0].tool_name == "read_file"
        assert len(executor.calls) == 1
        assert executor.calls[0].name == "read_file"
        assert len(history.rows) == 3
        assert history.rows[1].role == "assistant"
        assert isinstance(history.rows[1].content[0], ToolRequest)
        assert history.rows[2].role == "user"
        assert isinstance(history.rows[2].content[0], ToolResponse)

    async def test_empty_assistant_text_and_no_tools(self) -> None:
        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        _ = await _collect_events(
            run_realtime_turn(
                "hello",
                "",
                [],
                ctx,
                history=history,
                tool_executor=executor,
            )
        )
        assert len(history.rows) == 1
        assert history.rows[0].role == "user"

    async def test_inject_texts_out_collects_pre_tool_hook_text(self) -> None:
        from monkeybot.core.hooks import HookEvent, HookManager, HookPayload

        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        inject_texts: list[str] = []

        async def _inject(payload: HookPayload) -> None:
            if payload.event == HookEvent.PRE_TOOL:
                payload.inject_text = "remember this"

        mgr = HookManager()
        mgr.register(HookEvent.PRE_TOOL, _inject)
        await _collect_events(
            run_realtime_turn(
                "read it",
                "",
                [RealtimeToolCall(call_id="c1", name="read_file", args={"path": "x"})],
                ctx,
                history=history,
                tool_executor=executor,
                hook_manager=mgr,
                inject_texts_out=inject_texts,
            )
        )
        assert inject_texts == ["remember this"]

    async def test_parse_error_short_circuits_execution(self) -> None:
        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        tool_results: list[ToolResponse] = []
        events = await _collect_events(
            run_realtime_turn(
                "broken call",
                "",
                [
                    RealtimeToolCall(
                        call_id="c1",
                        name="read_file",
                        args={},
                        parse_error="Failed to parse tool args: not-json",
                    )
                ],
                ctx,
                history=history,
                tool_executor=executor,
                tool_results_out=tool_results,
            )
        )
        assert executor.calls == []
        started = next(e for e in events if isinstance(e, ToolCallStarted))
        assert started.parse_error == "Failed to parse tool args: not-json"
        result = next(e for e in events if isinstance(e, ToolCallResult))
        assert result.error == "Failed to parse tool args: not-json"
        assert len(tool_results) == 1
        assert tool_results[0].is_error is True

    async def test_all_parse_error_batch_rejects_without_executing(self) -> None:
        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        events = await _collect_events(
            run_realtime_turn(
                "broken batch",
                "",
                [
                    RealtimeToolCall(
                        call_id="c1",
                        name="read_file",
                        args={},
                        parse_error="Failed to parse tool args: {",
                    ),
                    RealtimeToolCall(
                        call_id="c2",
                        name="write_file",
                        args={},
                        parse_error="Failed to parse tool args: [",
                    ),
                ],
                ctx,
                history=history,
                tool_executor=executor,
            )
        )
        assert executor.calls == []
        results = [e for e in events if isinstance(e, ToolCallResult)]
        assert len(results) == 2
        assert all(r.error is not None for r in results)
        assert results[0].error == "Failed to parse tool args: {"
        assert results[1].error == "Failed to parse tool args: ["

    async def test_skips_empty_user_content(self) -> None:
        history = FakeHistory()
        executor = RecordingExecutor()
        ctx = _ctx()
        await _collect_events(
            run_realtime_turn(
                "",
                "assistant only",
                [],
                ctx,
                history=history,
                tool_executor=executor,
            )
        )
        assert len(history.rows) == 1
        assert history.rows[0].role == "assistant"

    async def test_refreshes_tools_after_successful_enable_mcp(self) -> None:
        from monkeybot.core.runtime.realtime_loop import _REALTIME_MCP_NEW_SESSION_NOTE

        class _Mcp:
            def known_server_names(self) -> list[str]:
                return ["browser"]

            def is_connected(self, name: str) -> bool:
                return name == "browser"

            def all_tools(self) -> list[ToolDef]:
                return [ToolDef("browser__goto", "Go", {})]

        class _Exec(RecordingExecutor):
            def __init__(self) -> None:
                super().__init__(
                    ToolExecutionResult.ok_text('{"ok": true, "server": "browser", "tools": []}')
                )
                self.mcp = _Mcp()

        history = FakeHistory()
        executor = _Exec()
        ctx = _ctx()
        inject_texts: list[str] = []
        await _collect_events(
            run_realtime_turn(
                "browse",
                "",
                [RealtimeToolCall(call_id="c1", name="enable_mcp", args={"name": "browser"})],
                ctx,
                history=history,
                tool_executor=executor,
                inject_texts_out=inject_texts,
            )
        )
        assert any(t.name == "browser__goto" for t in ctx.tools)
        assert any(t.name == "list_mcp_resources" for t in ctx.tools)
        assert any(t.name == "read_mcp_resource" for t in ctx.tools)
        assert any(t.name == "list_mcp_prompts" for t in ctx.tools)
        assert any(t.name == "get_mcp_prompt" for t in ctx.tools)
        assert _REALTIME_MCP_NEW_SESSION_NOTE in inject_texts

    async def test_failed_enable_mcp_does_not_refresh_tools(self) -> None:
        class _Mcp:
            def known_server_names(self) -> list[str]:
                return ["browser"]

            def is_connected(self, name: str) -> bool:
                return False

            def all_tools(self) -> list[ToolDef]:
                return [ToolDef("browser__goto", "Go", {})]

        class _Exec(RecordingExecutor):
            def __init__(self) -> None:
                super().__init__(ToolExecutionResult.err("Unknown MCP server 'missing'"))
                self.mcp = _Mcp()

        history = FakeHistory()
        executor = _Exec()
        ctx = _ctx()
        before = list(ctx.tools)
        inject_texts: list[str] = []
        await _collect_events(
            run_realtime_turn(
                "browse",
                "",
                [RealtimeToolCall(call_id="c1", name="enable_mcp", args={"name": "missing"})],
                ctx,
                history=history,
                tool_executor=executor,
                inject_texts_out=inject_texts,
            )
        )
        assert [t.name for t in ctx.tools] == [t.name for t in before]
        assert inject_texts == []

    async def test_tool_elicitation_block_awaits_user_response(self) -> None:
        import asyncio

        from monkeybot.core.runtime.events import ActionRequiredEvent
        from monkeybot.core.types.content_blocks import ActionRequired, ElicitationAction

        class ElicitingExecutor:
            async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
                del call, ctx
                return ToolExecutionResult.ok_blocks(
                    [
                        ActionRequired(
                            data=ElicitationAction(
                                id="el-1",
                                message="What is your name?",
                                requested_schema={"type": "object"},
                            )
                        )
                    ]
                )

        class FakeBus:
            def __init__(self) -> None:
                self._futs: dict[str, asyncio.Future[object]] = {}

            def register_pending(self, pending_key: str) -> asyncio.Future[object]:
                fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
                self._futs[pending_key] = fut
                return fut

            def resolve(self, pending_key: str, payload: dict[str, object]) -> None:
                self._futs[pending_key].set_result(payload)

        history = FakeHistory()
        bus = FakeBus()
        ctx = _ctx()

        async def _drive() -> list[object]:
            gen = run_realtime_turn(
                "hi",
                "calling tool",
                [RealtimeToolCall(call_id="c1", name="ask", args={})],
                ctx,
                history=history,
                tool_executor=ElicitingExecutor(),
                pending_bus=bus,
            )
            events: list[object] = []
            while True:
                try:
                    ev = await gen.__anext__()
                except StopAsyncIteration:
                    break
                events.append(ev)
                if isinstance(ev, ActionRequiredEvent):
                    bus.resolve(
                        ev.id,
                        {"user_data": {"name": "Ada"}, "cancelled": False, "approved": True},
                    )
            return events

        events = await _drive()
        elicit = next(e for e in events if isinstance(e, ActionRequiredEvent))
        assert elicit.id == "el-1"
        assert elicit.action_type == "elicitation"
        result = next(e for e in events if isinstance(e, ToolCallResult))
        assert result.error is None
        assert "Ada" in (result.result or "")

    async def test_tool_confirm_always_routes_to_grants_persist(self) -> None:
        import asyncio
        import dataclasses

        from monkeybot.core.tools.inspector import Decision

        class GrantConfirmInspector:
            async def check(self, call, ctx):  # type: ignore[no-untyped-def]
                del ctx
                if call.name == "run_command":
                    return Decision(
                        kind="confirm",
                        message="`ffmpeg` isn't allowed yet.",
                        grant_key="ffmpeg",
                        grant_kind="command",
                    )
                return Decision(kind="allow")

        class PresetBus:
            def register_pending(self, pending_key: str):  # type: ignore[no-untyped-def]
                del pending_key
                fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
                fut.set_result({"approved": True, "always": True})
                return fut

        history = FakeHistory()
        executor = RecordingExecutor()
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
            approvals_persist=_approvals_persist,
            grants_persist=_grants_persist,
        )
        events = await _collect_events(
            run_realtime_turn(
                "run ffmpeg",
                "",
                [
                    RealtimeToolCall(
                        call_id="c1", name="run_command", args={"command": "ffmpeg -version"}
                    )
                ],
                ctx,
                history=history,
                tool_executor=executor,
                inspectors=[GrantConfirmInspector()],
                pending_bus=PresetBus(),
            )
        )
        assert any(isinstance(e, ToolCallResult) for e in events)
        assert executor.calls
        assert grants_persist_calls == [("run_command", "ffmpeg")]
        assert approvals_persist_calls == []
        assert ctx.turn_command_grants == {"ffmpeg"}

    async def test_tool_confirm_future_cancel_settles(self) -> None:
        import asyncio
        import dataclasses
        from collections import deque
        from typing import Literal

        from monkeybot.core.runtime.events import (
            Error,
            ToolCallResult,
            ToolConfirmationRequestEvent,
        )
        from monkeybot.core.tools.inspector import Decision
        from monkeybot.core.types.content_blocks import ToolResponse

        class ConfirmInspector:
            async def check(self, call, ctx):  # type: ignore[no-untyped-def]
                del call, ctx
                return Decision(kind="confirm", message="Allow?")

        class CancelOnConfirmBus:
            def __init__(self) -> None:
                self.pending_responses: dict[str, asyncio.Future[object]] = {}
                self.terminated_pending_keys: deque[str] = deque(maxlen=256)

            def register_pending(self, pending_key: str) -> asyncio.Future[object]:
                fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
                self.pending_responses[pending_key] = fut
                return fut

            def is_pending_or_terminal(
                self, key: str
            ) -> Literal["pending", "terminated", "unknown"]:
                if key in self.pending_responses:
                    return "pending"
                if key in self.terminated_pending_keys:
                    return "terminated"
                return "unknown"

            def resolve_pending(self, key: str, payload: object) -> bool:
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
        history = FakeHistory()
        cancel = asyncio.Event()
        ctx = dataclasses.replace(_ctx(), cancelled=cancel)
        agen = run_realtime_turn(
            "hi",
            "calling",
            [RealtimeToolCall(call_id="c1", name="shell", args={"cmd": "ls"})],
            ctx,
            history=history,
            tool_executor=RecordingExecutor(),
            inspectors=[ConfirmInspector()],
            pending_bus=bus,
        )

        while True:
            ev = await agen.__anext__()
            if isinstance(ev, ToolConfirmationRequestEvent):
                break

        fut = bus.pending_responses.get("c1")
        assert fut is not None and not fut.done()
        cancel.set()
        bus.abandon_pending_cancel_all()

        events = [ev]
        async for trailing in agen:
            events.append(trailing)

        assert any(isinstance(e, Error) and "cancel" in e.error.lower() for e in events)
        cancel_results = [e for e in events if isinstance(e, ToolCallResult) and e.error]
        assert cancel_results, "confirm-cancel must emit cancel tool results"
        tool_msgs = [
            m
            for m in history.rows
            if m.role == "user" and any(isinstance(b, ToolResponse) for b in m.content)
        ]
        assert tool_msgs, "confirm-cancel must settle tool responses into history"
        assert not cancel.is_set(), "settle path must clear sticky interrupt flag"

    async def test_tool_confirm_task_cancel_propagates(self) -> None:
        import asyncio
        from collections import deque
        from typing import Literal

        from monkeybot.core.runtime.events import ToolConfirmationRequestEvent
        from monkeybot.core.tools.inspector import Decision

        class ConfirmInspector:
            async def check(self, call, ctx):  # type: ignore[no-untyped-def]
                del call, ctx
                return Decision(kind="confirm", message="Allow?")

        class WaitOnConfirmBus:
            def __init__(self) -> None:
                self.pending_responses: dict[str, asyncio.Future[object]] = {}
                self.terminated_pending_keys: deque[str] = deque(maxlen=256)
                self.confirm_event = asyncio.Event()

            def register_pending(self, pending_key: str) -> asyncio.Future[object]:
                fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
                self.pending_responses[pending_key] = fut
                self.confirm_event.set()
                return fut

            def is_pending_or_terminal(
                self, key: str
            ) -> Literal["pending", "terminated", "unknown"]:
                if key in self.pending_responses:
                    return "pending"
                if key in self.terminated_pending_keys:
                    return "terminated"
                return "unknown"

            def resolve_pending(self, key: str, payload: object) -> bool:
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
        history = FakeHistory()
        ctx = _ctx()
        agen = run_realtime_turn(
            "hi",
            "calling",
            [RealtimeToolCall(call_id="c1", name="shell", args={"cmd": "ls"})],
            ctx,
            history=history,
            tool_executor=RecordingExecutor(),
            inspectors=[ConfirmInspector()],
            pending_bus=bus,
        )

        async def _consume() -> None:
            async for _ in agen:
                pass

        task = asyncio.create_task(_consume())
        await bus.confirm_event.wait()
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert task.cancelled()

    async def test_tool_confirm_teardown_abandon_does_not_settle(self) -> None:
        import asyncio
        import dataclasses
        from collections import deque
        from typing import Literal

        from monkeybot.core.runtime.events import ToolConfirmationRequestEvent
        from monkeybot.core.tools.inspector import Decision

        class ConfirmInspector:
            async def check(self, call, ctx):  # type: ignore[no-untyped-def]
                del call, ctx
                return Decision(kind="confirm", message="Allow?")

        class WaitOnConfirmBus:
            def __init__(self) -> None:
                self.pending_responses: dict[str, asyncio.Future[object]] = {}
                self.terminated_pending_keys: deque[str] = deque(maxlen=256)
                self.confirm_event = asyncio.Event()

            def register_pending(self, pending_key: str) -> asyncio.Future[object]:
                fut: asyncio.Future[object] = asyncio.get_running_loop().create_future()
                self.pending_responses[pending_key] = fut
                self.confirm_event.set()
                return fut

            def is_pending_or_terminal(
                self, key: str
            ) -> Literal["pending", "terminated", "unknown"]:
                if key in self.pending_responses:
                    return "pending"
                if key in self.terminated_pending_keys:
                    return "terminated"
                return "unknown"

            def resolve_pending(self, key: str, payload: object) -> bool:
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
        history = FakeHistory()
        cancel = asyncio.Event()
        ctx = dataclasses.replace(_ctx(), cancelled=cancel)
        agen = run_realtime_turn(
            "hi",
            "calling",
            [RealtimeToolCall(call_id="c1", name="shell", args={"cmd": "ls"})],
            ctx,
            history=history,
            tool_executor=RecordingExecutor(),
            inspectors=[ConfirmInspector()],
            pending_bus=bus,
        )

        async def _consume() -> None:
            async for _ in agen:
                pass

        task = asyncio.create_task(_consume())
        await bus.confirm_event.wait()
        await asyncio.sleep(0.05)
        cancel.set()
        cancel.clear()
        bus.abandon_pending_cancel_all()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not any(isinstance(b, ToolResponse) for m in history.rows for b in m.content)

    async def test_parallel_safe_tools_execute_concurrently_and_preserve_order(self) -> None:
        import asyncio
        import dataclasses

        entered = 0
        both_started = asyncio.Event()
        release_first = asyncio.Event()

        class ConcurrentExecutor:
            async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
                nonlocal entered
                del ctx
                entered += 1
                if entered == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=1.0)
                if call.call_id == "c1":
                    await asyncio.wait_for(release_first.wait(), timeout=1.0)
                else:
                    release_first.set()
                return ToolExecutionResult.ok_text(f"res:{call.call_id}")

        ctx = dataclasses.replace(
            _ctx(),
            tools=[ToolDef("read_file", "Read", {}, parallel_safe=True)],
        )
        history = FakeHistory()
        tool_results: list[ToolResponse] = []
        events = await _collect_events(
            run_realtime_turn(
                "read both",
                "",
                [
                    RealtimeToolCall(call_id="c1", name="read_file", args={"path": "a"}),
                    RealtimeToolCall(call_id="c2", name="read_file", args={"path": "b"}),
                ],
                ctx,
                history=history,
                tool_executor=ConcurrentExecutor(),
                tool_results_out=tool_results,
            )
        )
        result_events = [e for e in events if isinstance(e, ToolCallResult)]
        assert [e.call_id for e in result_events] == ["c1", "c2"]
        assert [e.result for e in result_events] == ["res:c1", "res:c2"]
        assert [r.id for r in tool_results] == ["c1", "c2"]

    async def test_parallel_safe_tools_respect_bounded_concurrency(self, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        import asyncio
        import dataclasses

        monkeypatch.setenv("MONKEYBOT_PARALLEL_TOOL_CONCURRENCY", "2")
        in_flight = 0
        peak = 0

        class CountingExecutor:
            async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
                nonlocal in_flight, peak
                del ctx
                in_flight += 1
                peak = max(peak, in_flight)
                try:
                    await asyncio.sleep(0.02)
                finally:
                    in_flight -= 1
                return ToolExecutionResult.ok_text(call.call_id)

        ctx = dataclasses.replace(
            _ctx(),
            tools=[ToolDef("read_file", "Read", {}, parallel_safe=True)],
        )
        calls = [
            RealtimeToolCall(call_id=f"c{i}", name="read_file", args={"i": i}) for i in range(6)
        ]
        tool_results: list[ToolResponse] = []
        await _collect_events(
            run_realtime_turn(
                "read many",
                "",
                calls,
                ctx,
                history=FakeHistory(),
                tool_executor=CountingExecutor(),
                tool_results_out=tool_results,
            )
        )
        assert peak == 2
        assert [r.id for r in tool_results] == [f"c{i}" for i in range(6)]
        assert all(not r.is_error for r in tool_results)

    async def test_non_parallel_safe_tool_acts_as_serial_barrier(self) -> None:
        import asyncio
        import dataclasses

        log: list[str] = []

        class TracingExecutor:
            async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
                del ctx
                log.append(f"start:{call.call_id}")
                await asyncio.sleep(0.01)
                log.append(f"end:{call.call_id}")
                return ToolExecutionResult.ok_text(call.call_id)

        ctx = dataclasses.replace(
            _ctx(),
            tools=[
                ToolDef("read_file", "Read", {}, parallel_safe=True),
                ToolDef("write_file", "Write", {}, parallel_safe=False),
            ],
        )
        await _collect_events(
            run_realtime_turn(
                "mixed",
                "",
                [
                    RealtimeToolCall(call_id="r1", name="read_file", args={}),
                    RealtimeToolCall(call_id="w1", name="write_file", args={}),
                    RealtimeToolCall(call_id="r2", name="read_file", args={}),
                ],
                ctx,
                history=FakeHistory(),
                tool_executor=TracingExecutor(),
            )
        )
        assert log == [
            "start:r1",
            "end:r1",
            "start:w1",
            "end:w1",
            "start:r2",
            "end:r2",
        ]

    async def test_task_calls_execute_in_parallel_chunk(self) -> None:
        import asyncio

        entered = 0
        both_started = asyncio.Event()

        class ParallelTaskExecutor:
            async def execute(self, *, call: ToolCall, ctx: TurnContext) -> ToolExecutionResult:
                nonlocal entered
                del ctx
                entered += 1
                if entered == 2:
                    both_started.set()
                await asyncio.wait_for(both_started.wait(), timeout=1.0)
                return ToolExecutionResult.ok_text(f"task:{call.call_id}")

        tool_results: list[ToolResponse] = []
        await _collect_events(
            run_realtime_turn(
                "delegate",
                "",
                [
                    RealtimeToolCall(call_id="t1", name="task", args={"task": "a"}),
                    RealtimeToolCall(call_id="t2", name="task", args={"task": "b"}),
                ],
                _ctx(),
                history=FakeHistory(),
                tool_executor=ParallelTaskExecutor(),
                tool_results_out=tool_results,
            )
        )
        assert [r.id for r in tool_results] == ["t1", "t2"]
        assert all(not r.is_error for r in tool_results)
