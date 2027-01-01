from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from monkeybot.core.config.settings import ProviderConfig
from monkeybot.core.context.slash_skills import SWARM_WAKE_PREFIX
from monkeybot.core.llm.provider import Done, Message, ProviderEvent, TextDelta, ToolCall
from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
from monkeybot.core.runtime.input_admission import FollowUpItem
from monkeybot.core.subagents.supervisor import SubagentSupervisor
from monkeybot.core.swarm.runtime import SwarmRuntime
from monkeybot.core.testing.mocks_provider import fake_provider_prompt_tokens
from monkeybot.core.tools.writable_paths_inspector import WritablePathsInspector
from monkeybot.core.types.content_blocks import Text
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.gateway.sse import app as gateway_app
from monkeybot.gateway.sse.app import GatewayLoopPort, _resolve_swarm_bus_provider
from monkeybot.gateway.sse.routes import (
    _drain_follow_up,
    _harness_wake_still_needed,
    _schedule_turn,
    _try_acquire_turn,
)
from monkeybot.gateway.sse.routes import (
    create_app as build_sse_app,
)
from monkeybot.gateway.sse.session_bus import SessionRegistry


class _MinimalMCP:
    async def wait_until_ready(self) -> None:
        return

    def catalog_names(self) -> list[str]:
        return []

    def known_server_names(self) -> list[str]:
        return []

    def all_tools(self) -> list[ToolDef]:
        return []

    def tool_defs(self) -> list[ToolDef]:
        return []

    def is_connected(self, name: str) -> bool:
        del name
        return False

    def visible_tool_defs(self, visibility: Any = None) -> list[ToolDef]:
        del visibility
        return []

    def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None:
        del prefixed_name
        return None


class _SwarmScenarioProvider:
    def __init__(self, *, name: str = "ollama-cloud") -> None:
        self._name = name
        self._coord_calls = 0
        self._worker_calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def supports_streaming(self) -> bool:
        return True

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: Any = None,
    ) -> int:
        del model, thinking_budget, hints
        return fake_provider_prompt_tokens(messages, tools)

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: Any = None,
    ) -> AsyncIterator[ProviderEvent]:
        del model, thinking_budget, hints
        system_text = ""
        for msg in messages:
            if msg.role == "system":
                system_text = "\n".join(b.text for b in msg.content if isinstance(b, Text))
                break
        tool_names = {t.name for t in tools}
        if "You are `author`" in system_text:
            self._worker_calls += 1
            if self._worker_calls == 1:
                assert "post_message" in tool_names
                assert "swarm_wait" in tool_names
                yield ToolCall(
                    call_id="w-post-1",
                    name="post_message",
                    args={"text": "@coordinator [done] wrote artifact"},
                )
                yield Done()
                return
            yield ToolCall(call_id="w-wait-1", name="swarm_wait", args={"since": 2})
            yield Done()
            return

        self._coord_calls += 1
        if self._coord_calls == 1:
            yield ToolCall(
                call_id="c-add-1",
                name="swarm",
                args={"action": "add", "name": "author", "brief": "Write artifact"},
            )
            yield Done()
            return
        if self._coord_calls == 2:
            yield ToolCall(call_id="c-wait-1", name="swarm_wait", args={"since": 1})
            yield Done()
            return
        if self._coord_calls == 3:
            yield ToolCall(
                call_id="c-done-1",
                name="post_message",
                args={"text": "[done] all complete"},
            )
            yield Done()
            return
        yield TextDelta(text="All done.")
        yield Done()


def test_harness_wake_keeps_swarm_wake_with_supervisor() -> None:
    supervisor = SubagentSupervisor(
        session_id="s1",
        run_store=None,
        max_background=2,
        lease_ms=1000,
        run_inline=MagicMock(),
    )
    swarm_item = FollowUpItem(
        request_id="r-swarm",
        content=[Text(text=f"{SWARM_WAKE_PREFIX}\nNew board post #2")],
        provenance="harness",
    )
    assert _harness_wake_still_needed(swarm_item, supervisor, None) is True

    empty_item = FollowUpItem(
        request_id="r-empty",
        content=[Text(text="[harness] background finished")],
        provenance="harness",
    )
    assert _harness_wake_still_needed(empty_item, supervisor, None) is False


def test_put_session_model_returns_string_provider_and_sets_provider_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = SessionRegistry()
    registry.create("s-model", agent_md=None, created_at_ms=0)
    fake_provider = _SwarmScenarioProvider(name="ollama-cloud")

    monkeypatch.setattr(
        "monkeybot.core.config.settings.get_provider_config",
        lambda **_kw: ProviderConfig(fake_provider, "gpt-5"),
    )

    test_app = build_sse_app(registry=registry)
    with TestClient(test_app) as client:
        resp = client.put(
            "/sessions/s-model/model",
            json={"provider": "ollama-cloud", "model_name": "gpt-5"},
        )
    assert resp.status_code == 200
    assert resp.json() == {"provider": "ollama-cloud", "model_name": "gpt-5"}
    bus = registry.get("s-model")
    assert bus is not None
    assert bus.provider is fake_provider
    assert bus.model_name == "gpt-5"


@pytest.mark.asyncio
async def test_swarm_coordinator_worker_coordinator_e2e(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    storage = SQLiteStorageBackend("sqlite:///:memory:")
    await storage.open()
    registry = SessionRegistry(workspace_root=tmp_path)
    loop_port = GatewayLoopPort(registry)
    test_app = build_sse_app(registry=registry, loop_port=loop_port)
    loop_port.bind_app(test_app)
    test_app.state.storage = storage

    agent_md = tmp_path / "AGENT.md"
    agent_md.write_text("# test agent\n", encoding="utf-8")
    (tmp_path / "skills").mkdir(exist_ok=True)
    provider = _SwarmScenarioProvider(name="ollama-cloud")

    orig_mcp = gateway_app.gateway_runtime.mcp
    orig_provider = gateway_app.gateway_runtime.provider
    orig_inspectors = gateway_app.gateway_runtime.inspectors
    orig_hook_manager = gateway_app.gateway_runtime.hook_manager
    orig_web_search = gateway_app.gateway_runtime.web_search_tool
    orig_computer = gateway_app.gateway_runtime.computer_tools
    orig_swarm_rt = gateway_app.gateway_runtime.swarm_runtime

    gateway_app.gateway_runtime.mcp = _MinimalMCP()  # type: ignore[assignment]
    gateway_app.gateway_runtime.provider = provider  # type: ignore[assignment]
    gateway_app.gateway_runtime.inspectors = []
    gateway_app.gateway_runtime.hook_manager = None
    gateway_app.gateway_runtime.web_search_tool = None
    gateway_app.gateway_runtime.computer_tools = []

    monkeypatch.setattr(gateway_app, "_default_agent_path", lambda _bus: agent_md)
    monkeypatch.setattr(
        gateway_app,
        "_resolved_workspace_paths",
        lambda *_a, **_k: (tmp_path, tmp_path / "skills", None),
    )
    monkeypatch.setattr(gateway_app, "transcript_enabled_from_config", lambda: False)
    monkeypatch.setattr(gateway_app, "resolve_todo_list_enabled", lambda _cfg: False)

    assert _resolve_swarm_bus_provider("ollama-cloud", "deepseek-v4.1-flash:1214", None) is None

    swarm_store = storage.swarms()
    assert swarm_store is not None
    rt_holder: dict[str, SwarmRuntime] = {}

    async def _wake_swarm_member(swarm: Any, member: Any, message: str) -> None:
        target_sid = member.session_id if member is not None else swarm.coordinator_session_id
        target_bus = registry.get(target_sid)
        if target_bus is None and member is not None:
            ws = Path(member.workspace_path) if member.workspace_path else None
            bus_provider = _resolve_swarm_bus_provider(
                member.model_provider, member.model_name, None
            )
            target_bus = registry.create(
                target_sid,
                agent_md=None,
                created_at_ms=int(time.time() * 1000),
                provider=bus_provider,
                model_name=member.model_name,
                workspace_root=ws,
                swarm_id=swarm.swarm_id,
                swarm_member=member.name,
                swarm_role=member.role,
            )
        if target_bus is None:
            return
        req_id = uuid.uuid4().hex
        blocks = [Text(text=message)]
        acquired = await _try_acquire_turn(
            bus=target_bus,
            storage=storage,
            session_id=target_sid,
            request_id=req_id,
            busy_is_error=False,
        )
        if acquired:
            target_bus.current_request_id = req_id
            _schedule_turn(
                bus=target_bus,
                loop_ref=loop_port,
                storage=storage,
                session_id=target_sid,
                request_id=req_id,
                user_content=blocks,
                provenance="harness",
            )
            if member is not None:
                await rt_holder["rt"].on_member_turn_started(swarm.swarm_id, member.name)
        else:
            target_bus.admission.enqueue_follow_up(req_id, blocks, provenance="harness")
            if target_bus.current_request_id is None:
                await _drain_follow_up(
                    bus=target_bus,
                    loop_ref=loop_port,
                    storage=storage,
                    session_id=target_sid,
                )

    rt = SwarmRuntime(
        store=swarm_store,
        default_workspace_root=tmp_path,
        wake_session=_wake_swarm_member,
        stall_tick_s=999.0,
    )
    rt_holder["rt"] = rt
    gateway_app.gateway_runtime.swarm_runtime = rt
    test_app.state.swarm_runtime = rt

    try:
        registry.create(
            "coord-e2e",
            agent_md=None,
            created_at_ms=int(time.time() * 1000),
            model_name="deepseek-v4.1-flash:1214",
            workspace_root=tmp_path,
        )
        coord_bus = registry.get("coord-e2e")
        assert coord_bus is not None
        await _try_acquire_turn(
            bus=coord_bus,
            storage=storage,
            session_id="coord-e2e",
            request_id="req-coord-1",
            busy_is_error=True,
        )
        coord_bus.current_request_id = "req-coord-1"
        _schedule_turn(
            bus=coord_bus,
            loop_ref=loop_port,
            storage=storage,
            session_id="coord-e2e",
            request_id="req-coord-1",
            user_content=[Text(text="/swarm demo")],
            provenance="human",
        )

        deadline = time.monotonic() + 5.0
        swarm_record = None
        while time.monotonic() < deadline:
            swarm_record = await rt.get_swarm_for_session("coord-e2e")
            if swarm_record is not None and swarm_record.status == "done":
                break
            await asyncio.sleep(0.05)

        assert swarm_record is not None
        assert swarm_record.status == "done"

        worker_member = await swarm_store.get_member(swarm_record.swarm_id, "author")
        assert worker_member is not None
        assert worker_member.quota_error is None
        worker_bus = registry.get(worker_member.session_id)
        assert worker_bus is not None
        assert not isinstance(worker_bus.provider, str)

        board = await rt.get_board_messages(swarm_record.swarm_id)
        assert any(m["sender"] == "author" and m["is_done"] is True for m in board)
        assert any(m["sender"] == "coordinator" and m["is_done"] is True for m in board)
        assert not any(m["sender"] == "system" for m in board)
        assert provider._worker_calls >= 1
        assert provider._coord_calls >= 3
        await rt.shutdown()
    finally:
        await rt.shutdown()
        gateway_app.gateway_runtime.mcp = orig_mcp
        gateway_app.gateway_runtime.provider = orig_provider
        gateway_app.gateway_runtime.inspectors = orig_inspectors
        gateway_app.gateway_runtime.hook_manager = orig_hook_manager
        gateway_app.gateway_runtime.web_search_tool = orig_web_search
        gateway_app.gateway_runtime.computer_tools = orig_computer
        gateway_app.gateway_runtime.swarm_runtime = orig_swarm_rt
        await storage.close()


class _NarratorProvider:
    def __init__(self, rel_swarm_dir: str) -> None:
        self._rel_swarm_dir = rel_swarm_dir
        self._calls = 0
        self.tool_names_seen: set[str] = set()
        self.system_text_seen = ""

    @property
    def name(self) -> str:
        return "ollama-cloud"

    @property
    def supports_streaming(self) -> bool:
        return True

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: Any = None,
    ) -> int:
        del model, thinking_budget, hints
        return fake_provider_prompt_tokens(messages, tools)

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: Any = None,
    ) -> AsyncIterator[ProviderEvent]:
        del model, thinking_budget, hints
        self._calls += 1
        self.tool_names_seen = {t.name for t in tools}
        for msg in messages:
            if msg.role == "system":
                self.system_text_seen = "\n".join(
                    b.text for b in msg.content if isinstance(b, Text)
                )
                break
        if self._calls == 1:
            view_payload = {
                "version": 1,
                "headline": "Narrator live summary",
                "goal": {"title": "Demo goal", "line": "Track progress"},
                "running_summary": "One task posted.",
                "attention": [],
                "workstreams": [],
                "threads": [],
                "milestones": [],
                "risks": [],
                "now": {},
            }
            yield ToolCall(call_id="n-read-1", name="read_board", args={"since": 0})
            yield ToolCall(
                call_id="n-deny-1",
                name="write_file",
                args={"path": "outside.txt", "content": "nope"},
            )
            yield ToolCall(
                call_id="n-write-1",
                name="write_file",
                args={
                    "path": f"{self._rel_swarm_dir}/view.json",
                    "content": json.dumps(view_payload),
                },
            )
            yield Done()
            return
        yield ToolCall(
            call_id="n-wait-1",
            name="swarm_wait",
            args={"since": 1, "mentions_only": False},
        )
        yield Done()


class _MonitorProvider:
    def __init__(self) -> None:
        self._calls = 0
        self.tool_names_seen: set[str] = set()

    @property
    def name(self) -> str:
        return "ollama-cloud"

    @property
    def supports_streaming(self) -> bool:
        return True

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: Any = None,
    ) -> int:
        del model, thinking_budget, hints
        return fake_provider_prompt_tokens(messages, tools)

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: Any = None,
    ) -> AsyncIterator[ProviderEvent]:
        del model, thinking_budget, hints
        self._calls += 1
        self.tool_names_seen = {t.name for t in tools}
        if self._calls == 1:
            yield ToolCall(call_id="m-read-1", name="read_board", args={"status": True})
            yield Done()
            return
        yield ToolCall(call_id="m-wait-1", name="swarm_wait", args={"since": 1})
        yield Done()


@pytest.mark.asyncio
async def test_swarm_narrator_tool_scope_reads_board_and_writes_view_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    storage = SQLiteStorageBackend("sqlite:///:memory:")
    await storage.open()
    registry = SessionRegistry(workspace_root=tmp_path)
    loop_port = GatewayLoopPort(registry)
    test_app = build_sse_app(registry=registry, loop_port=loop_port)
    loop_port.bind_app(test_app)
    test_app.state.storage = storage

    agent_md = tmp_path / "AGENT.md"
    agent_md.write_text("# test agent\n", encoding="utf-8")
    (tmp_path / "skills").mkdir(exist_ok=True)

    orig_mcp = gateway_app.gateway_runtime.mcp
    orig_provider = gateway_app.gateway_runtime.provider
    orig_inspectors = gateway_app.gateway_runtime.inspectors
    orig_hook_manager = gateway_app.gateway_runtime.hook_manager
    orig_web_search = gateway_app.gateway_runtime.web_search_tool
    orig_computer = gateway_app.gateway_runtime.computer_tools
    orig_swarm_rt = gateway_app.gateway_runtime.swarm_runtime

    swarm_store = storage.swarms()
    assert swarm_store is not None
    events: list[dict[str, Any]] = []

    async def _publish(swarm_id: str, event: dict[str, Any]) -> None:
        del swarm_id
        events.append(event)

    rt = SwarmRuntime(
        store=swarm_store,
        default_workspace_root=tmp_path,
        publish_event=_publish,
        stall_tick_s=999.0,
    )
    gateway_app.gateway_runtime.mcp = _MinimalMCP()  # type: ignore[assignment]
    gateway_app.gateway_runtime.inspectors = [WritablePathsInspector()]
    gateway_app.gateway_runtime.hook_manager = None
    gateway_app.gateway_runtime.web_search_tool = None
    gateway_app.gateway_runtime.computer_tools = []
    gateway_app.gateway_runtime.swarm_runtime = rt
    test_app.state.swarm_runtime = rt

    monkeypatch.setattr(gateway_app, "_default_agent_path", lambda _bus: agent_md)
    monkeypatch.setattr(
        gateway_app,
        "_resolved_workspace_paths",
        lambda *_a, **_k: (tmp_path, tmp_path / "skills", None),
    )
    monkeypatch.setattr(gateway_app, "transcript_enabled_from_config", lambda: False)
    monkeypatch.setattr(gateway_app, "resolve_todo_list_enabled", lambda _cfg: False)

    try:
        swarm = await rt.ensure_swarm(
            coordinator_session_id="coord-narr",
            workspace_root=tmp_path,
            title="Narrator Test",
        )
        rel_swarm_dir = f".monkeybot/swarms/{swarm.swarm_id}"
        provider = _NarratorProvider(rel_swarm_dir)
        gateway_app.gateway_runtime.provider = provider  # type: ignore[assignment]

        members = await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="narrator",
            role="narrator",
            brief="Maintain view.json",
        )
        narrator = members[0]
        registry.create(
            narrator.session_id,
            agent_md=None,
            created_at_ms=int(time.time() * 1000),
            model_name="deepseek-v4.1-flash:1214",
            workspace_root=tmp_path,
            swarm_id=swarm.swarm_id,
            swarm_member=narrator.name,
            swarm_role=narrator.role,
        )
        events.clear()

        await loop_port.start_turn(
            narrator.session_id,
            "req-narr-1",
            [Text(text="Update view.json from the board")],
            provenance="harness",
        )

        assert {"read_board", "swarm_wait", "swarm", "write_file", "replace_in_file"}.issubset(
            provider.tool_names_seen
        )
        assert "post_message" not in provider.tool_names_seen
        assert "run_command" not in provider.tool_names_seen
        assert "apply_patch" not in provider.tool_names_seen
        assert f"SWARM_DIR: `{rel_swarm_dir}`" in provider.system_text_seen

        assert not (tmp_path / "outside.txt").exists()
        view_path = tmp_path / rel_swarm_dir / "view.json"
        assert view_path.is_file()

        overview = await rt.get_overview(swarm.swarm_id)
        assert overview is not None
        assert overview["source"] == "narrator"
        assert overview["headline"] == "Narrator live summary"
        assert any(e.get("type") == "SwarmOverviewUpdated" for e in events)
        updated_narrator = await swarm_store.get_member(swarm.swarm_id, "narrator")
        assert updated_narrator is not None
        assert updated_narrator.quota_error is None
        await rt.shutdown()
    finally:
        await rt.shutdown()
        gateway_app.gateway_runtime.mcp = orig_mcp
        gateway_app.gateway_runtime.provider = orig_provider
        gateway_app.gateway_runtime.inspectors = orig_inspectors
        gateway_app.gateway_runtime.hook_manager = orig_hook_manager
        gateway_app.gateway_runtime.web_search_tool = orig_web_search
        gateway_app.gateway_runtime.computer_tools = orig_computer
        gateway_app.gateway_runtime.swarm_runtime = orig_swarm_rt
        await storage.close()


@pytest.mark.asyncio
async def test_swarm_monitor_tool_scope_exposes_board_and_post_without_file_writes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    storage = SQLiteStorageBackend("sqlite:///:memory:")
    await storage.open()
    registry = SessionRegistry(workspace_root=tmp_path)
    loop_port = GatewayLoopPort(registry)
    test_app = build_sse_app(registry=registry, loop_port=loop_port)
    loop_port.bind_app(test_app)
    test_app.state.storage = storage

    agent_md = tmp_path / "AGENT.md"
    agent_md.write_text("# test agent\n", encoding="utf-8")
    (tmp_path / "skills").mkdir(exist_ok=True)
    provider = _MonitorProvider()

    orig_mcp = gateway_app.gateway_runtime.mcp
    orig_provider = gateway_app.gateway_runtime.provider
    orig_inspectors = gateway_app.gateway_runtime.inspectors
    orig_hook_manager = gateway_app.gateway_runtime.hook_manager
    orig_web_search = gateway_app.gateway_runtime.web_search_tool
    orig_computer = gateway_app.gateway_runtime.computer_tools
    orig_swarm_rt = gateway_app.gateway_runtime.swarm_runtime

    swarm_store = storage.swarms()
    assert swarm_store is not None
    rt = SwarmRuntime(
        store=swarm_store,
        default_workspace_root=tmp_path,
        stall_tick_s=999.0,
    )
    gateway_app.gateway_runtime.mcp = _MinimalMCP()  # type: ignore[assignment]
    gateway_app.gateway_runtime.provider = provider  # type: ignore[assignment]
    gateway_app.gateway_runtime.inspectors = [WritablePathsInspector()]
    gateway_app.gateway_runtime.hook_manager = None
    gateway_app.gateway_runtime.web_search_tool = None
    gateway_app.gateway_runtime.computer_tools = []
    gateway_app.gateway_runtime.swarm_runtime = rt
    test_app.state.swarm_runtime = rt

    monkeypatch.setattr(gateway_app, "_default_agent_path", lambda _bus: agent_md)
    monkeypatch.setattr(
        gateway_app,
        "_resolved_workspace_paths",
        lambda *_a, **_k: (tmp_path, tmp_path / "skills", None),
    )
    monkeypatch.setattr(gateway_app, "transcript_enabled_from_config", lambda: False)
    monkeypatch.setattr(gateway_app, "resolve_todo_list_enabled", lambda _cfg: False)

    try:
        swarm = await rt.ensure_swarm(
            coordinator_session_id="coord-mon",
            workspace_root=tmp_path,
            title="Monitor Test",
        )
        members = await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="monitor",
            role="monitor",
            brief="Watch for stalls",
        )
        monitor = members[0]
        registry.create(
            monitor.session_id,
            agent_md=None,
            created_at_ms=int(time.time() * 1000),
            model_name="deepseek-v4.1-flash:1214",
            workspace_root=tmp_path,
            swarm_id=swarm.swarm_id,
            swarm_member=monitor.name,
            swarm_role=monitor.role,
        )

        await loop_port.start_turn(
            monitor.session_id,
            "req-mon-1",
            [Text(text="Check swarm status")],
            provenance="harness",
        )

        assert {"read_board", "swarm_wait", "post_message", "swarm"}.issubset(
            provider.tool_names_seen
        )
        assert "write_file" not in provider.tool_names_seen
        assert "replace_in_file" not in provider.tool_names_seen
        assert "run_command" not in provider.tool_names_seen
        assert "apply_patch" not in provider.tool_names_seen
        updated_monitor = await swarm_store.get_member(swarm.swarm_id, "monitor")
        assert updated_monitor is not None
        assert updated_monitor.quota_error is None
        await rt.shutdown()
    finally:
        await rt.shutdown()
        gateway_app.gateway_runtime.mcp = orig_mcp
        gateway_app.gateway_runtime.provider = orig_provider
        gateway_app.gateway_runtime.inspectors = orig_inspectors
        gateway_app.gateway_runtime.hook_manager = orig_hook_manager
        gateway_app.gateway_runtime.web_search_tool = orig_web_search
        gateway_app.gateway_runtime.computer_tools = orig_computer
        gateway_app.gateway_runtime.swarm_runtime = orig_swarm_rt
        await storage.close()
