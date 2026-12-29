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

        from fastapi.responses import JSONResponse

        from monkeybot.gateway.sse.models import APIError

        app = FastAPI()

        @app.exception_handler(APIError)
        async def _handle_api_error(_request: Any, exc: APIError) -> JSONResponse:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})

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


@pytest.mark.asyncio
async def test_swarms_router_external_agent_endpoints_and_bridge_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = await open_connection("sqlite:///:memory:")
    recorded: list[dict[str, Any]] = []
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_TOKEN", "secret-bridge-token")

    async def list_external() -> list[dict[str, Any]]:
        return [{"id": "coding-agent:codex", "kind": "coding-agent", "name": "Codex"}]

    async def resolve_external(
        agent_id: str, model: str | None, thinking_level: str | None, cwd: str | None
    ) -> dict[str, Any]:
        return {
            "agent_kind": "coding-agent",
            "agent_id": agent_id,
            "agent_label": "Codex",
            "model_provider": "codex",
            "model_name": model or "gpt-5-codex",
            "thinking_level": thinking_level,
            "resolved_cwd": cwd,
        }

    async def record_transcript(swarm_id: str, member: Any, payload: dict[str, Any]) -> None:
        del swarm_id
        recorded.append({"member": member.name, **payload})

    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        rt = SwarmRuntime(
            store=store,
            default_workspace_root=tmp_path,
            list_external_agents=list_external,
            resolve_external_agent=resolve_external,
            record_external_transcript=record_transcript,
            stall_tick_s=999.0,
        )
        swarm = await rt.ensure_swarm(
            coordinator_session_id="sess-ext", workspace_root=tmp_path, title="Ext API"
        )
        await rt.add_members(
            swarm.swarm_id,
            caller="coordinator",
            name="coder",
            agent="coding-agent:codex",
            brief="Write code",
        )

        from fastapi.responses import JSONResponse

        from monkeybot.gateway.sse.models import APIError

        app = FastAPI()

        @app.exception_handler(APIError)
        async def _handle_api_error(_request: Any, exc: APIError) -> JSONResponse:
            return JSONResponse(status_code=exc.status_code, content={"error": exc.message})

        app.state.swarm_runtime = rt
        app.state.storage = _FakeStorage()
        app.include_router(build_swarms_router())

        with TestClient(app) as client:
            agents_res = client.get(f"/swarms/{swarm.swarm_id}/agents")
            assert agents_res.status_code == 200
            assert [a["id"] for a in agents_res.json()["agents"]] == [
                "native",
                "coding-agent:codex",
            ]

            unauth = client.post(
                f"/swarms/{swarm.swarm_id}/members/coder/post",
                json={"text": "@coordinator [done] nope"},
            )
            assert unauth.status_code == 401

            auth_headers = {"Authorization": "Bearer secret-bridge-token"}
            post_res = client.post(
                f"/swarms/{swarm.swarm_id}/members/coder/post",
                headers=auth_headers,
                json={"text": "@coordinator [done] implemented"},
            )
            assert post_res.status_code == 200
            assert post_res.json()["message"]["sender"] == "coder"

            ev_res = client.post(
                f"/swarms/{swarm.swarm_id}/members/coder/turn-event",
                headers=auth_headers,
                json={"event": "delta", "delta": "chunk"},
            )
            assert ev_res.status_code == 200
            assert recorded[-1]["delta"] == "chunk"

            model_res = client.put(
                f"/swarms/{swarm.swarm_id}/members/coder/model",
                json={"provider": "codex", "model_name": "gpt-5.1-codex", "thinking_level": "high"},
            )
            assert model_res.status_code == 200
            assert model_res.json()["updated"][0]["thinking_level"] == "high"

            settings_res = client.put(
                f"/swarms/{swarm.swarm_id}/settings",
                json={"allowed_agents": ["coding-agent:codex"]},
            )
            assert settings_res.status_code == 200
            assert settings_res.json()["swarm"]["allowed_agents"] == ["coding-agent:codex"]
        await rt.shutdown()
    finally:
        await conn.close()
