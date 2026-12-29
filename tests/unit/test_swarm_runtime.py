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
