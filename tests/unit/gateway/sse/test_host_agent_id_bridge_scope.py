from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from monkeybot.core.config import reset_runtime_env_state_for_tests
from monkeybot.core.config.runtime_env import ENV_MAP
from monkeybot.core.llm.provider import Message
from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
from monkeybot.core.swarm.bridge import SwarmBridgeClient
from monkeybot.core.types.content_blocks import Text
from monkeybot.gateway.sse.app import _startup, _teardown_runtime
from monkeybot.gateway.sse.routes import create_app


@pytest.fixture(autouse=True)
def _clean_gateway_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    reset_runtime_env_state_for_tests()
    managed_keys = set(ENV_MAP.values()) | {
        "MONKEYBOT_CONFIG",
        "MONKEYBOT_AGENT_ID",
        "MONKEYBOT_HOST_AGENT_ID",
        "MONKEYBOT_WORKSPACE_ID",
        "MONKEYBOT_SWARM_BRIDGE_URL",
        "MONKEYBOT_SWARM_BRIDGE_TOKEN",
        "MONKEYBOT_GATEWAY_BASE_URL",
        "DB_URL",
    }
    before = {key: os.environ.get(key) for key in managed_keys}
    for key in managed_keys:
        monkeypatch.delenv(key, raising=False)
    yield
    reset_runtime_env_state_for_tests()
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _write_minimal_agent_dir(root: Path, db_path: Path) -> None:
    cfg_dir = root / "monkeybot_config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "monkeybot.yaml").write_text(
        "\n".join(
            [
                "model:",
                "  provider: fake",
                "  name: fake-model",
                "paths:",
                f"  db_url: sqlite:///{db_path}",
                "memory:",
                "  enabled: false",
                "scheduler:",
                "  enabled: false",
                "web_search:",
                "  backend: none",
                "",
            ]
        ),
        encoding="utf-8",
    )


async def _seed_prior_session(db_path: Path, scope: str, session_id: str, text: str) -> None:
    backend = SQLiteStorageBackend(f"sqlite:///{db_path}", agent_scope=scope)
    await backend.open(run_schema=True)
    try:
        await backend.history().append(session_id, Message(role="user", content=[Text(text=text)]))
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_host_agent_id_excludes_bridge_host_without_overriding_history_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_root = tmp_path.resolve()
    db_path = agent_root / "data" / "monkeybot.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _write_minimal_agent_dir(agent_root, db_path)
    await _seed_prior_session(
        db_path,
        scope=str(agent_root),
        session_id="prior-personal-session",
        text="prior-personal-message",
    )

    captured_calls: list[tuple[str | None, str | None]] = []

    async def fake_list_agents(
        self: SwarmBridgeClient,
        *,
        workspace_id: str | None = None,
        exclude_agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del self
        captured_calls.append((workspace_id, exclude_agent_id))
        return []

    monkeypatch.setattr(SwarmBridgeClient, "list_agents", fake_list_agents)
    monkeypatch.chdir(agent_root)
    monkeypatch.setenv("MONKEYBOT_HOST_AGENT_ID", "default")
    monkeypatch.setenv("MONKEYBOT_WORKSPACE_ID", "ws-personal")
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_URL", "http://127.0.0.1:49152")
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_TOKEN", "bridge-token")

    app = create_app()
    await _startup(app)
    try:
        swarm_runtime = app.state.swarm_runtime
        assert swarm_runtime is not None
        swarm = await swarm_runtime.ensure_swarm(
            coordinator_session_id="coord-session",
            workspace_root=agent_root,
        )
        await swarm_runtime.list_agents(swarm.swarm_id)
        assert captured_calls == [("ws-personal", "default")]

        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 0)),
            base_url="http://test",
        ) as client:
            threads_resp = await client.get("/api/chat-history")
            assert threads_resp.status_code == 200
            thread_ids = [item["session_id"] for item in threads_resp.json()["threads"]]
            assert "prior-personal-session" in thread_ids

            detail_resp = await client.get("/api/chat-history/prior-personal-session")
            assert detail_resp.status_code == 200
            texts = [msg["text"] for msg in detail_resp.json()["messages"]]
            assert "prior-personal-message" in texts
    finally:
        await _teardown_runtime(app)


@pytest.mark.asyncio
async def test_bridge_falls_back_to_agent_id_when_host_agent_id_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_root = tmp_path.resolve()
    db_path = agent_root / "data" / "monkeybot.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _write_minimal_agent_dir(agent_root, db_path)
    await _seed_prior_session(
        db_path,
        scope=str(agent_root),
        session_id="unscoped-session",
        text="unscoped-message",
    )

    captured_calls: list[tuple[str | None, str | None]] = []

    async def fake_list_agents(
        self: SwarmBridgeClient,
        *,
        workspace_id: str | None = None,
        exclude_agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del self
        captured_calls.append((workspace_id, exclude_agent_id))
        return []

    monkeypatch.setattr(SwarmBridgeClient, "list_agents", fake_list_agents)
    monkeypatch.chdir(agent_root)
    monkeypatch.setenv("MONKEYBOT_AGENT_ID", "explicit-scoped-agent")
    monkeypatch.setenv("MONKEYBOT_WORKSPACE_ID", "ws-project")
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_URL", "http://127.0.0.1:49152")
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_TOKEN", "bridge-token")

    app = create_app()
    await _startup(app)
    try:
        swarm_runtime = app.state.swarm_runtime
        assert swarm_runtime is not None
        swarm = await swarm_runtime.ensure_swarm(
            coordinator_session_id="coord-session-2",
            workspace_root=agent_root,
        )
        await swarm_runtime.list_agents(swarm.swarm_id)
        assert captured_calls == [("ws-project", "explicit-scoped-agent")]

        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 0)),
            base_url="http://test",
        ) as client:
            threads_resp = await client.get("/api/chat-history")
            assert threads_resp.status_code == 200
            thread_ids = [item["session_id"] for item in threads_resp.json()["threads"]]
            assert "unscoped-session" not in thread_ids
    finally:
        await _teardown_runtime(app)


@pytest.mark.asyncio
async def test_host_agent_id_takes_precedence_over_agent_id_for_bridge_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_root = tmp_path.resolve()
    db_path = agent_root / "data" / "monkeybot.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    _write_minimal_agent_dir(agent_root, db_path)
    await _seed_prior_session(
        db_path,
        scope="explicit-scope",
        session_id="scoped-session",
        text="scoped-message",
    )

    captured_calls: list[tuple[str | None, str | None]] = []

    async def fake_list_agents(
        self: SwarmBridgeClient,
        *,
        workspace_id: str | None = None,
        exclude_agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        del self
        captured_calls.append((workspace_id, exclude_agent_id))
        return []

    monkeypatch.setattr(SwarmBridgeClient, "list_agents", fake_list_agents)
    monkeypatch.chdir(agent_root)
    monkeypatch.setenv("MONKEYBOT_HOST_AGENT_ID", "bridge-host-id")
    monkeypatch.setenv("MONKEYBOT_AGENT_ID", "explicit-scope")
    monkeypatch.setenv("MONKEYBOT_WORKSPACE_ID", "ws-dual")
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_URL", "http://127.0.0.1:49152")
    monkeypatch.setenv("MONKEYBOT_SWARM_BRIDGE_TOKEN", "bridge-token")

    app = create_app()
    await _startup(app)
    try:
        swarm_runtime = app.state.swarm_runtime
        assert swarm_runtime is not None
        swarm = await swarm_runtime.ensure_swarm(
            coordinator_session_id="coord-session-3",
            workspace_root=agent_root,
        )
        await swarm_runtime.list_agents(swarm.swarm_id)
        assert captured_calls == [("ws-dual", "bridge-host-id")]

        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 0)),
            base_url="http://test",
        ) as client:
            threads_resp = await client.get("/api/chat-history")
            assert threads_resp.status_code == 200
            thread_ids = [item["session_id"] for item in threads_resp.json()["threads"]]
            assert "scoped-session" in thread_ids
    finally:
        await _teardown_runtime(app)
