from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from monkeybot.core.persistence.sqlite import TaskReentrantLock, apply_schema, open_connection
from monkeybot.core.swarm.runtime import SwarmRuntime
from monkeybot.core.swarm.store import SQLiteSwarmStore
from monkeybot.gateway.sse.swarm_routes import build_swarms_router


class _FakeHistory:
    async def load(self, thread_id: str) -> list[Any]:
        del thread_id
        return []


class _FakeStorage:
    def history(self) -> _FakeHistory:
        return _FakeHistory()


@pytest.mark.asyncio
async def test_swarms_router_endpoints(tmp_path: Path) -> None:
    conn = await open_connection("sqlite:///:memory:")
    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        rt = SwarmRuntime(store=store, default_workspace_root=tmp_path, stall_tick_s=999.0)
        swarm = await rt.ensure_swarm(
            coordinator_session_id="sess-1", workspace_root=tmp_path, title="API Test"
        )
        await rt.add_members(swarm.swarm_id, caller="coordinator", name="parser", brief="Parse")

        app = FastAPI()
        app.state.swarm_runtime = rt
        app.state.storage = _FakeStorage()
        app.include_router(build_swarms_router())

        with TestClient(app) as client:
            r = client.get("/sessions/sess-1/swarm")
            assert r.status_code == 200
            assert r.json()["swarm"]["swarm_id"] == swarm.swarm_id

            board = client.get(f"/swarms/{swarm.swarm_id}/board")
            assert board.status_code == 200
            assert len(board.json()["messages"]) == 1

            overview = client.get(f"/swarms/{swarm.swarm_id}/overview")
            assert overview.status_code == 200
            assert overview.json()["source"] == "deterministic"

            tr = client.get(f"/swarms/{swarm.swarm_id}/members/parser/transcript")
            assert tr.status_code == 200
            assert tr.json()["member"]["name"] == "parser"

            settings = client.put(
                f"/swarms/{swarm.swarm_id}/settings",
                json={"llm_narrator_enabled": True, "llm_monitor_enabled": False},
            )
            assert settings.status_code == 200
            assert settings.json()["swarm"]["llm_narrator_enabled"] is True

            fb = client.post(
                f"/swarms/{swarm.swarm_id}/feedback",
                json={"text": "Group by feature", "apply_default": True},
            )
            assert fb.status_code == 200
            assert (
                "@narrator user feedback (default): Group by feature"
                in fb.json()["message"]["text"]
            )

            stopped = client.post(f"/swarms/{swarm.swarm_id}/stop")
            assert stopped.status_code == 200
            assert stopped.json()["swarm"]["status"] == "stopped"
        await rt.shutdown()
    finally:
        await conn.close()
