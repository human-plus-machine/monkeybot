from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from monkeybot.core.persistence.sqlite import TaskReentrantLock, apply_schema, open_connection
from monkeybot.core.swarm.models import SwarmPermissionError, SwarmValidationError
from monkeybot.core.swarm.runtime import SwarmRuntime
from monkeybot.core.swarm.store import SQLiteSwarmStore


@pytest.mark.asyncio
async def test_swarm_runtime_lifecycle_park_wake_and_permissions(tmp_path: Path) -> None:
    conn = await open_connection("sqlite:///:memory:")
    wakes: list[tuple[str, str]] = []
    events: list[dict[str, Any]] = []

    async def wake(swarm: Any, member: Any, msg: str) -> None:
        del swarm
        wakes.append((member.name, msg))

    async def publish(swarm_id: str, event: dict[str, Any]) -> None:
        del swarm_id
        events.append(event)

    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        rt = SwarmRuntime(
            store=store,
            default_workspace_root=tmp_path,
            wake_session=wake,
            publish_event=publish,
            resolve_model=lambda spec: (
                tuple(spec.split("/", 1)) if "/" in spec else ("openai", spec)  # type: ignore[return-value]
            ),
            stall_tick_s=999.0,
        )

        swarm = await rt.ensure_swarm(
            coordinator_session_id="coord-s1",
            workspace_root=tmp_path,
            title="Build Feature",
            coordinator_provider="anthropic",
            coordinator_model="claude-sonnet-4-6",
        )
        added = await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="worker",
            brief="Implement slice",
            tasks=["Slice A", "Slice B"],
        )
        assert [m.name for m in added] == ["worker-1", "worker-2"]
        assert len(wakes) == 2

        parked = await rt.swarm_wait(swarm.swarm_id, member_name="worker-1", since=2)
        assert parked["parked"] is True

        await rt.post_message(swarm.swarm_id, sender="coordinator", text="@worker check in")
        assert wakes[-2][0] == "worker-1"
        assert wakes[-1][0] == "worker-2"

        immediate = await rt.swarm_wait(swarm.swarm_id, member_name="worker-1", since=2)
        assert immediate["parked"] is False
        assert len(immediate["messages"]) == 1

        with pytest.raises(SwarmPermissionError):
            await rt.kill_member(swarm.swarm_id, caller="worker-1", name="worker-2")

        await store.set_member_state(swarm.swarm_id, "coordinator", "waiting")
        await rt.on_member_turn_finished(swarm.swarm_id, "worker-1", error="quota exceeded")
        m1 = await store.get_member(swarm.swarm_id, "worker-1")
        assert m1 is not None and m1.quota_error == "quota exceeded"
        assert wakes[-1][0] == "coordinator"

        switched = await rt.switch_model(
            swarm.swarm_id,
            caller="coordinator",
            target_name="worker-1",
            model_spec="openai/gpt-5",
        )
        assert switched[0].model_name == "gpt-5"
        assert switched[0].quota_error is None
        assert wakes[-1][0] == "worker-1"

        await rt.on_member_turn_started(swarm.swarm_id, "worker-2")
        await rt.post_message(
            swarm.swarm_id, sender="coordinator", text="@worker-2 follow up while working"
        )
        wakes_before = len(wakes)
        await rt.on_member_turn_finished(swarm.swarm_id, "worker-2", error=None)
        assert len(wakes) == wakes_before + 1
        assert wakes[-1][0] == "worker-2"

        with pytest.raises(SwarmValidationError):
            await rt.kill_member(swarm.swarm_id, caller="coordinator", name="missing")

        killed = await rt.kill_member(swarm.swarm_id, caller="coordinator", name="worker")
        assert set(killed) == {"worker-1", "worker-2"}
        await rt.shutdown()
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_swarm_runtime_external_agents_and_allowed_enforcement(tmp_path: Path) -> None:
    conn = await open_connection("sqlite:///:memory:")
    external_wakes: list[dict[str, Any]] = []
    external_cancels: list[tuple[str, str, bool]] = []
    transcripts: list[dict[str, Any]] = []

    async def list_external() -> list[dict[str, Any]]:
        return [
            {
                "id": "coding-agent:codex",
                "kind": "coding-agent",
                "name": "Codex",
                "provider": "codex",
            },
            {
                "id": "sec-review",
                "kind": "configured",
                "name": "Security Reviewer",
                "provider": None,
            },
        ]

    async def resolve_external(
        agent_id: str,
        model: str | None,
        thinking_level: str | None,
        cwd: str | None,
    ) -> dict[str, Any]:
        if agent_id == "coding-agent:codex":
            return {
                "agent_kind": "coding-agent",
                "agent_id": "coding-agent:codex",
                "agent_label": "Codex",
                "model_provider": "codex",
                "model_name": model or "gpt-5-codex",
                "thinking_level": thinking_level,
                "resolved_cwd": cwd,
            }
        if agent_id == "sec-review":
            if thinking_level:
                raise SwarmValidationError("thinking_level is only supported for coding agents.")
            return {
                "agent_kind": "configured",
                "agent_id": "sec-review",
                "agent_label": "Security Reviewer",
                "model_provider": None,
                "model_name": model,
                "thinking_level": None,
                "resolved_cwd": cwd,
            }
        raise SwarmValidationError(f"Unknown agent {agent_id!r}.")

    async def wake_external(
        swarm: Any, member: Any, message: str, peers: list[Any], head_seq: int
    ) -> None:
        del swarm
        external_wakes.append(
            {
                "member": member.name,
                "agent_kind": member.agent_kind,
                "message": message,
                "peer_count": len(peers),
                "head_seq": head_seq,
            }
        )

    async def cancel_external(swarm_id: str, member_name: str, kill: bool) -> None:
        external_cancels.append((swarm_id, member_name, kill))

    async def record_transcript(swarm_id: str, member: Any, payload: dict[str, Any]) -> None:
        del swarm_id
        transcripts.append({"member": member.name, **payload})

    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        rt = SwarmRuntime(
            store=store,
            default_workspace_root=tmp_path,
            list_external_agents=list_external,
            resolve_external_agent=resolve_external,
            wake_external_member=wake_external,
            cancel_external_member=cancel_external,
            record_external_transcript=record_transcript,
            stall_tick_s=999.0,
        )
        swarm = await rt.ensure_swarm(
            coordinator_session_id="coord-ext",
            workspace_root=tmp_path,
            title="Mixed Swarm",
            allowed_agents=["coding-agent:codex", "sec-review"],
        )

        agents_payload = await rt.list_agents(swarm.swarm_id)
        assert [a["id"] for a in agents_payload["agents"]] == ["coding-agent:codex", "sec-review"]

        with pytest.raises(SwarmValidationError, match="not enabled"):
            await rt.add_members(
                swarm.swarm_id,
                caller="coordinator",
                name="local",
                brief="Do work",
            )

        with pytest.raises(SwarmValidationError, match="fork is only supported"):
            await rt.add_members(
                swarm.swarm_id,
                caller="coordinator",
                name="coder",
                agent="coding-agent:codex",
                fork="coordinator",
                brief="Code it",
            )

        added = await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="coder",
            agent="coding-agent:codex",
            thinking_level="high",
            brief="Implement parser",
        )
        assert added[0].agent_kind == "coding-agent"
        assert added[0].thinking_level == "high"
        assert external_wakes[0]["member"] == "coder"

        reviewer = await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="reviewer",
            agent="sec-review",
            brief="Audit parser",
        )
        assert reviewer[0].agent_kind == "configured"

        await rt.handle_external_turn_event(swarm.swarm_id, "coder", {"event": "started"})
        working = await store.get_member(swarm.swarm_id, "coder")
        assert working is not None and working.state == "working"

        await rt.handle_external_turn_event(
            swarm.swarm_id,
            "coder",
            {"event": "delta", "delta": "working..."},
        )
        assert transcripts[-1]["delta"] == "working..."

        await rt.handle_external_turn_event(
            swarm.swarm_id,
            "coder",
            {"event": "finished", "model_name": "gpt-5.1-codex"},
        )
        done = await store.get_member(swarm.swarm_id, "coder")
        assert done is not None and done.state == "waiting"
        assert done.model_name == "gpt-5.1-codex"

        switched = await rt.switch_model(
            swarm.swarm_id,
            caller="coordinator",
            target_name="coder",
            model_spec="gpt-5-codex",
            thinking_level="medium",
        )
        assert switched[0].thinking_level == "medium"

        with pytest.raises(SwarmValidationError, match="thinking_level"):
            await rt.switch_model(
                swarm.swarm_id,
                caller="coordinator",
                target_name="reviewer",
                model_spec="gpt-5",
                thinking_level="low",
            )

        await rt.post_message(swarm.swarm_id, sender="reviewer", text="@coder check auth")
        assert external_wakes[-1]["member"] == "coder"

        await rt.stop_swarm(swarm.swarm_id)
        assert (swarm.swarm_id, "coder", False) in external_cancels

        await rt.kill_member(swarm.swarm_id, caller="coordinator", name="coder")
        assert (swarm.swarm_id, "coder", True) in external_cancels

        standalone = SwarmRuntime(
            store=store,
            default_workspace_root=tmp_path,
            stall_tick_s=999.0,
        )
        s2 = await standalone.ensure_swarm(
            coordinator_session_id="coord-standalone",
            workspace_root=tmp_path,
            title="Standalone",
        )
        with pytest.raises(SwarmValidationError, match="swarm host bridge"):
            await standalone.add_members(
                s2.swarm_id,
                caller="coordinator",
                name="coder",
                agent="coding-agent:codex",
                brief="Code",
            )
        await rt.shutdown()
        await standalone.shutdown()
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_external_worker_second_wake_and_in_flight_catchup_do_not_loop(
    tmp_path: Path,
) -> None:
    conn = await open_connection("sqlite:///:memory:")
    external_wakes: list[dict[str, Any]] = []

    async def resolve_external(
        agent_id: str,
        model: str | None,
        thinking_level: str | None,
        cwd: str | None,
    ) -> dict[str, Any]:
        return {
            "agent_kind": "coding-agent",
            "agent_id": agent_id,
            "agent_label": "Grok Build",
            "model_provider": "grok-build",
            "model_name": model or "grok-code",
            "thinking_level": thinking_level,
            "resolved_cwd": cwd,
        }

    async def wake_external(
        swarm: Any, member: Any, message: str, peers: list[Any], head_seq: int
    ) -> None:
        del swarm, peers
        external_wakes.append(
            {
                "member": member.name,
                "message": message,
                "head_seq": head_seq,
            }
        )

    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        rt = SwarmRuntime(
            store=store,
            default_workspace_root=tmp_path,
            resolve_external_agent=resolve_external,
            wake_external_member=wake_external,
            stall_tick_s=999.0,
        )
        swarm = await rt.ensure_swarm(
            coordinator_session_id="coord-loop",
            workspace_root=tmp_path,
            title="External Wake Cursor Test",
            allowed_agents=["coding-agent:grok-build"],
        )

        await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="test-dev",
            agent="coding-agent:grok-build",
            brief="Write T3 tests",
        )
        assert len(external_wakes) == 1

        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "started"})
        await rt.post_message(
            swarm.swarm_id, sender="test-dev", text="@coordinator [done] wrote T3"
        )
        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "finished"})
        assert len(external_wakes) == 1

        second_mention = await rt.post_message(
            swarm.swarm_id, sender="coordinator", text="@test-dev run your tests now"
        )
        assert len(external_wakes) == 2
        assert "run your tests now" in external_wakes[-1]["message"]
        after_second_wake = await store.get_member(swarm.swarm_id, "test-dev")
        assert after_second_wake is not None
        assert after_second_wake.last_read_seq == second_mention.seq

        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "started"})
        await rt.post_message(
            swarm.swarm_id, sender="test-dev", text="@coordinator [done] 63 tests passed"
        )
        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "finished"})
        assert len(external_wakes) == 2

        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "started"})
        in_flight_1 = await rt.post_message(
            swarm.swarm_id, sender="coordinator", text="@test-dev also check edge case A"
        )
        in_flight_2 = await rt.post_message(
            swarm.swarm_id, sender="coordinator", text="@test-dev and edge case B"
        )
        assert len(external_wakes) == 2

        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "finished"})
        assert len(external_wakes) == 3
        catchup_msg = external_wakes[-1]["message"]
        assert "read_board" not in catchup_msg
        assert f"#{in_flight_1.seq}" in catchup_msg
        assert "also check edge case A" in catchup_msg
        assert f"#{in_flight_2.seq}" in catchup_msg
        assert "and edge case B" in catchup_msg

        after_catchup = await store.get_member(swarm.swarm_id, "test-dev")
        assert after_catchup is not None
        assert after_catchup.last_read_seq == in_flight_2.seq

        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "started"})
        await rt.post_message(
            swarm.swarm_id, sender="test-dev", text="@coordinator [done] checked A and B"
        )
        await rt.handle_external_turn_event(swarm.swarm_id, "test-dev", {"event": "finished"})
        assert len(external_wakes) == 3

        await rt.shutdown()
    finally:
        await conn.close()
