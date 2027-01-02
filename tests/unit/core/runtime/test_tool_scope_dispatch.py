from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from monkeybot.core.context import TurnContext, refresh_tools_after_mcp_change
from monkeybot.core.llm.provider import Done, TextDelta, ToolCall
from monkeybot.core.mcp.session_visibility import MCPSessionVisibility
from monkeybot.core.runtime.events import ToolCallResult, TurnComplete
from monkeybot.core.runtime.loop import run
from monkeybot.core.tools.inspector import Decision, InspectorToolCall
from monkeybot.core.tools.scope import ALL_TOOLS, READ_ONLY_TOOLS, ToolScope
from monkeybot.core.types.types_tools import ToolDef
from testkit.context import _ctx
from testkit.executors import RecordingExecutor
from testkit.history import FakeHistory
from testkit.provider import FakeProvider


class _RecordingInspector:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        self.calls.append(call.name)
        return Decision(kind="allow")


class _FakeMCPClient:
    def __init__(self, tools: list[ToolDef], servers: list[str]) -> None:
        self._tools = tools
        self._servers = servers

    def known_server_names(self) -> list[str]:
        return list(self._servers)

    def is_connected(self, name: str) -> bool:
        return name in self._servers

    def all_tools(self) -> list[ToolDef]:
        return list(self._tools)


@pytest.mark.case("T1-SUB-02")
@pytest.mark.asyncio
async def test_scoped_dispatch_rejects_tool_not_in_ctx_tools() -> None:
    read_def = ToolDef("read_file", "Read", {}, parallel_safe=True, read_only=True)
    ctx = dataclasses.replace(
        _ctx(),
        tools=[read_def],
        tool_scope=READ_ONLY_TOOLS,
    )
    prov = FakeProvider(
        [
            [
                ToolCall(call_id="c1", name="write_file", args={"path": "x.py", "content": "hi"}),
                ToolCall(call_id="c2", name="read_file", args={"path": "a.py"}),
                Done(),
            ],
            [TextDelta(text="done"), Done()],
        ]
    )
    inspector = _RecordingInspector()
    executor = RecordingExecutor()
    events = [
        evt
        async for evt in run(
            "check",
            ctx,
            provider=prov,
            history=FakeHistory(),
            inspectors=[inspector],
            tool_executor=executor,
            max_turns=3,
        )
    ]

    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(results) == 2

    denied = next(r for r in results if r.call_id == "c1")
    assert denied.error is not None
    denied_payload = json.loads(denied.error)
    assert denied_payload["ok"] is False
    assert denied_payload["error_kind"] == "policy"
    assert denied_payload["details"]["code"] == "tool_not_in_scope"

    allowed = next(r for r in results if r.call_id == "c2")
    assert allowed.error is None

    assert inspector.calls == ["read_file"]
    assert [call.name for call in executor.calls] == ["read_file"]
    assert any(isinstance(e, TurnComplete) for e in events)


@pytest.mark.case("T1-SUB-02")
def test_refresh_tools_after_mcp_change_preserves_tool_scope() -> None:
    read_def = ToolDef("read_file", "Read", {}, read_only=True)
    ctx = dataclasses.replace(
        _ctx(),
        tools=[read_def],
        tool_scope=ToolScope(mode="allowlist", allowlist=("read_file", "docs__*")),
        mcp_visibility=MCPSessionVisibility(),
    )
    mcp = _FakeMCPClient(
        tools=[
            ToolDef("docs__search", "Search docs", {}),
            ToolDef("github__create_issue", "Mutate issue", {}),
        ],
        servers=["docs", "github"],
    )
    refresh_tools_after_mcp_change(ctx, mcp)
    names = [t.name for t in ctx.tools]
    assert names == ["read_file", "docs__search"]
    assert "github__create_issue" not in names
    assert "list_mcp_resources" not in names


@pytest.mark.case("T1-SUB-02")
@pytest.mark.asyncio
async def test_unrestricted_scope_preserves_synthetic_test_context_behavior() -> None:
    ctx = dataclasses.replace(_ctx(), tools=[], tool_scope=ALL_TOOLS)
    prov = FakeProvider(
        [
            [ToolCall(call_id="c1", name="read_file", args={"path": "a.txt"}), Done()],
            [TextDelta(text="ok"), Done()],
        ]
    )
    executor = RecordingExecutor()
    events = [
        evt
        async for evt in run(
            "u",
            ctx,
            provider=prov,
            history=FakeHistory(),
            inspectors=[],
            tool_executor=executor,
            max_turns=2,
        )
    ]
    assert [call.name for call in executor.calls] == ["read_file"]
    assert any(isinstance(e, TurnComplete) for e in events)


@pytest.mark.asyncio
async def test_inspector_chain_deduplicates_matching_confirm_stamps() -> None:
    from monkeybot.core.runtime.events import ToolConfirmationRequestEvent
    from monkeybot.core.runtime.tool_dispatch import (
        _InspectorGateOutcome,
        _resolve_inspector_decision,
    )
    from monkeybot.core.tools.inspector import Decision
    from testkit.pending_bus import PresetPendingBus

    class _ConfirmInspector:
        def __init__(self, *, grant_kind: str | None = None, grant_key: str | None = None) -> None:
            self._grant_kind = grant_kind
            self._grant_key = grant_key
            self.calls = 0

        async def check(self, call: object, ctx: object) -> Decision:
            del call, ctx
            self.calls += 1
            return Decision(
                kind="confirm",
                message="approve?",
                grant_kind=self._grant_kind,
                grant_key=self._grant_key,
            )

    class _DenyInspector:
        async def check(self, call: object, ctx: object) -> Decision:
            del call, ctx
            return Decision(kind="deny", message="blocked")

    call = ToolCall(call_id="c-dedup", name="computer_trash", args={"path": "/tmp/a"})
    bus = PresetPendingBus()
    ctx = dataclasses.replace(_ctx(), sse_bus=bus)

    first = _ConfirmInspector()
    second = _ConfirmInspector()
    outcome = _InspectorGateOutcome()
    prompts: list[ToolConfirmationRequestEvent] = []
    async for ev in _resolve_inspector_decision(
        call=call, ctx=ctx, inspectors=[first, second], outcome=outcome
    ):
        if isinstance(ev, ToolConfirmationRequestEvent):
            prompts.append(ev)
            bus.resolve_pending(ev.tool_call_id, {"approved": True})

    assert outcome.allowed is True
    assert len(prompts) == 1
    assert first.calls == 2
    assert second.calls == 1

    distinct_a = _ConfirmInspector(grant_kind="command", grant_key="git")
    distinct_b = _ConfirmInspector(grant_kind="path", grant_key="/tmp/out")
    distinct_outcome = _InspectorGateOutcome()
    distinct_prompts: list[ToolConfirmationRequestEvent] = []
    async for ev in _resolve_inspector_decision(
        call=call, ctx=ctx, inspectors=[distinct_a, distinct_b], outcome=distinct_outcome
    ):
        if isinstance(ev, ToolConfirmationRequestEvent):
            distinct_prompts.append(ev)
            bus.resolve_pending(ev.tool_call_id, {"approved": True})

    assert distinct_outcome.allowed is True
    assert len(distinct_prompts) == 2

    deny_outcome = _InspectorGateOutcome()
    async for ev in _resolve_inspector_decision(
        call=call, ctx=ctx, inspectors=[_ConfirmInspector(), _DenyInspector()], outcome=deny_outcome
    ):
        if isinstance(ev, ToolConfirmationRequestEvent):
            bus.resolve_pending(ev.tool_call_id, {"approved": True})

    assert deny_outcome.allowed is False
    assert deny_outcome.decision == "deny"
