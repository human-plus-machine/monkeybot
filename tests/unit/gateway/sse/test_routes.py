from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from monkeybot.core.llm.usage import UsageGranularity
from monkeybot.core.types.content_blocks import Text
from monkeybot.gateway.sse.loop_port import UsagePort
from monkeybot.gateway.sse.models import SessionUsageResponse
from monkeybot.gateway.sse.routes import create_app
from monkeybot.gateway.sse.session_bus import SessionRegistry
from testkit.gateway_ports import FakeLoopPort


class HoldingLoopPort:
    def __init__(self) -> None:
        self._hold = asyncio.Event()

    async def start_turn(
        self,
        session_id: str,
        request_id: str,
        user_content: list[Text],
        *,
        provenance: str = "human",
    ) -> None:
        _ = (session_id, request_id, user_content)
        await self._hold.wait()


@pytest.fixture
def registry() -> SessionRegistry:
    return SessionRegistry()


@pytest.fixture
def app(registry: SessionRegistry):
    return create_app(loop_port=FakeLoopPort(registry), registry=registry)


@pytest.fixture
async def client(app) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_post_session_returns_201(
    client: AsyncClient,
) -> None:
    r = await client.post("/sessions", json={})
    assert r.status_code == 201
    body = r.json()
    assert "session_id" in body
    assert isinstance(body["created_at"], int)


@pytest.mark.asyncio
async def test_duplicate_session_returns_409(
    client: AsyncClient,
) -> None:
    r1 = await client.post("/sessions", json={"session_id": "fixed-id"})
    assert r1.status_code == 201
    r2 = await client.post("/sessions", json={"session_id": "fixed-id"})
    assert r2.status_code == 409
    err = r2.json()["error"]
    assert err["code"] == "SESSION_ALREADY_EXISTS"


@pytest.mark.asyncio
async def test_post_session_rejects_subagent_prefixed_id(
    client: AsyncClient,
) -> None:
    r = await client.post("/sessions", json={"session_id": "subagent:foo"})
    assert r.status_code == 400
    err = r.json()["error"]
    assert err["code"] == "BAD_REQUEST"
    assert "reserved prefix" in err["message"]


@pytest.mark.asyncio
async def test_delete_session_returns_200_and_removes_it(
    client: AsyncClient,
    registry: SessionRegistry,
) -> None:
    cr = await client.post("/sessions", json={})
    sid = cr.json()["session_id"]
    assert registry.get(sid) is not None

    r = await client.delete(f"/sessions/{sid}")
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] is True
    assert body["transcript_dir"] is None
    assert registry.get(sid) is None


@pytest.mark.asyncio
async def test_delete_unknown_session_is_idempotent_200(
    client: AsyncClient,
) -> None:
    r = await client.delete("/sessions/does-not-exist")
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] is False
    assert body["transcript_dir"] is None


@pytest.mark.asyncio
async def test_delete_session_returns_transcript_dir(
    client: AsyncClient,
    registry: SessionRegistry,
    tmp_path,
) -> None:
    from pathlib import Path

    from monkeybot.core.persistence.transcript import TranscriptWriter

    cr = await client.post("/sessions", json={})
    sid = cr.json()["session_id"]
    bus = registry.get(sid)
    assert bus is not None
    writer = TranscriptWriter(sid, workspace_root=Path(tmp_path))
    await writer.ensure_manifest(model="gpt-test", provider="fake")
    await writer.write_user_message(request_id="r1", content="hello")
    bus.transcript_writer = writer

    r = await client.delete(f"/sessions/{sid}")
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] is True
    assert body["transcript_dir"] is not None
    report_dir = Path(body["transcript_dir"])
    assert (report_dir / "transcript.ndjson").is_file()
    assert not (report_dir / "brief.md").exists()
    assert not (report_dir / "report.json").exists()
    assert not (report_dir / "meta.json").exists()


@pytest.mark.asyncio
async def test_reply_returns_409_when_busy(
    registry: SessionRegistry,
) -> None:
    app = create_app(loop_port=HoldingLoopPort(), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cr = await client.post("/sessions", json={})
        sid = cr.json()["session_id"]
        r1 = await client.post(
            f"/sessions/{sid}/reply",
            json={"request_id": "a", "message": "one"},
        )
        assert r1.status_code == 200
        r2 = await client.post(
            f"/sessions/{sid}/reply",
            json={"request_id": "b", "message": "two"},
        )
        assert r2.status_code == 409
        assert r2.json()["error"]["code"] == "SESSION_BUSY"


@pytest.mark.asyncio
async def test_oversized_reply_message_returns_400(
    client: AsyncClient,
) -> None:
    cr = await client.post("/sessions", json={})
    sid = cr.json()["session_id"]
    huge = "x" * 32001
    r = await client.post(
        f"/sessions/{sid}/reply",
        json={"request_id": "rid", "message": huge},
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_health_returns_200(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["version"] == "2.0.0"
        assert body["memory"] == "unknown"


@pytest.mark.asyncio
async def test_health_reports_memory_status(app) -> None:
    app.state.memory_status = "unavailable"
    app.state.memory_detail = "outbox requires sqlite:// DB_URL; got postgresql"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["memory"] == "unavailable"
        assert body["memory_detail"] == "outbox requires sqlite:// DB_URL; got postgresql"


def test_get_events_returns_404_for_unknown_session(registry: SessionRegistry) -> None:
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    with TestClient(app) as client:
        r = client.get("/sessions/does-not-exist/events")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "SESSION_NOT_FOUND"


def test_session_usage_response_defaults_cache_fields() -> None:
    raw = {
        "session_id": "s1",
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "cost_usd": 0.0,
        "period_start": 0,
        "period_end": 0,
        "last_prompt_tokens": 0,
        "estimated_prompt_tokens": 0,
        "summarization_threshold_tokens": 170_000,
        "context_window_tokens": 200_000,
    }
    resp = SessionUsageResponse.model_validate(raw)
    assert resp.cache_read_tokens == 0
    assert resp.cache_creation_tokens == 0


def test_session_usage_response_includes_cache_fields() -> None:
    raw = {
        "session_id": "s1",
        "turns": 2,
        "input_tokens": 10,
        "output_tokens": 5,
        "cached_tokens": 14,
        "cache_read_tokens": 10,
        "cache_creation_tokens": 4,
        "cost_usd": 0.01,
        "period_start": 1,
        "period_end": 2,
        "last_prompt_tokens": 3,
        "estimated_prompt_tokens": 4,
        "summarization_threshold_tokens": 170_000,
        "context_window_tokens": 200_000,
    }
    resp = SessionUsageResponse.model_validate(raw)
    assert resp.cache_read_tokens == 10
    assert resp.cache_creation_tokens == 4


class _PopulatedUsagePort:
    async def session_usage(
        self,
        session_id: str,
        *,
        since: str | None,
    ) -> dict[str, object]:
        _ = since
        return {
            "session_id": session_id,
            "turns": 2,
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 28,
            "cache_read_tokens": 20,
            "cache_creation_tokens": 8,
            "cost_usd": 0.05,
            "period_start": 1000,
            "period_end": 2000,
            "last_prompt_tokens": 3,
            "estimated_prompt_tokens": 4,
            "summarization_threshold_tokens": 170_000,
            "context_window_tokens": 200_000,
        }

    async def agent_usage(
        self, *, since: str | None, bucket: UsageGranularity | None = None
    ) -> dict[str, object]:
        _ = since, bucket
        return {
            "turns": 2,
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 28,
            "cache_read_tokens": 20,
            "cache_creation_tokens": 8,
            "cost_usd": 0.05,
            "period_start": 1000,
            "period_end": 2000,
            "by_model": [
                {
                    "key": "gemini-2.5-flash",
                    "turns": 2,
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cost_usd": 0.05,
                }
            ],
            "by_day": [
                {
                    "key": "2026-07-26",
                    "turns": 2,
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cost_usd": 0.05,
                }
            ],
            "by_bucket_model": [
                {
                    "bucket": "2026-07-26",
                    "model": "gemini-2.5-flash",
                    "turns": 2,
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cost_usd": 0.05,
                }
            ],
        }


@pytest.mark.asyncio
async def test_get_usage_zero_payload_has_cache_keys(
    registry: SessionRegistry,
) -> None:
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cr = await client.post("/sessions", json={})
        sid = cr.json()["session_id"]
        r = await client.get(f"/sessions/{sid}/usage")
    assert r.status_code == 200
    body = r.json()
    assert body["cache_read_tokens"] == 0
    assert body["cache_creation_tokens"] == 0


@pytest.mark.asyncio
async def test_get_usage_populated_payload_has_cache_split(
    registry: SessionRegistry,
) -> None:
    usage_port: UsagePort = _PopulatedUsagePort()
    app = create_app(
        loop_port=FakeLoopPort(registry),
        usage_port=usage_port,
        registry=registry,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        cr = await client.post("/sessions", json={})
        sid = cr.json()["session_id"]
        r = await client.get(f"/sessions/{sid}/usage")
    assert r.status_code == 200
    body = r.json()
    assert body["cache_read_tokens"] == 20
    assert body["cache_creation_tokens"] == 8


@pytest.mark.asyncio
async def test_get_usage_returns_json_for_existing_session(
    client: AsyncClient,
) -> None:
    cr = await client.post("/sessions", json={})
    sid = cr.json()["session_id"]
    r = await client.get(f"/sessions/{sid}/usage")
    assert r.status_code == 200
    body = r.json()
    assert body["session_id"] == sid
    assert body["turns"] == 0
    assert body["last_prompt_tokens"] == 0
    assert body["estimated_prompt_tokens"] == 0
    assert isinstance(body["summarization_threshold_tokens"], int)
    assert body["summarization_threshold_tokens"] >= 1
    assert isinstance(body["context_window_tokens"], int)
    assert body["context_window_tokens"] >= 1


@pytest.mark.asyncio
async def test_get_usage_404_for_unknown_session(client: AsyncClient) -> None:
    r = await client.get("/sessions/missing-session/usage")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "SESSION_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_usage_rejects_malformed_since(client: AsyncClient) -> None:
    cr = await client.post("/sessions", json={})
    sid = cr.json()["session_id"]
    r = await client.get(f"/sessions/{sid}/usage", params={"since": "not-a-number"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_get_agent_usage_returns_totals(client: AsyncClient) -> None:
    r = await client.get("/usage")
    assert r.status_code == 200
    body = r.json()
    assert body["turns"] == 0
    assert body["cost_usd"] == 0.0
    assert body["by_model"] == []
    assert body["by_day"] == []
    assert body["by_bucket_model"] == []
    assert "input_tokens" in body
    assert "cache_read_tokens" in body


@pytest.mark.asyncio
async def test_get_agent_usage_populated(
    registry: SessionRegistry,
) -> None:
    usage_port: UsagePort = _PopulatedUsagePort()
    app = create_app(
        loop_port=FakeLoopPort(registry),
        usage_port=usage_port,
        registry=registry,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/usage")
    assert r.status_code == 200
    body = r.json()
    assert body["cost_usd"] == 0.05
    assert body["by_model"][0]["key"] == "gemini-2.5-flash"
    assert body["by_day"][0]["key"] == "2026-07-26"
    assert body["by_bucket_model"][0]["model"] == "gemini-2.5-flash"
    assert body["by_bucket_model"][0]["bucket"] == "2026-07-26"
    assert "cached_tokens" not in body["by_model"][0]


@pytest.mark.asyncio
async def test_get_agent_usage_rejects_malformed_since(client: AsyncClient) -> None:
    r = await client.get("/usage", params={"since": "-1"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_get_agent_usage_rejects_unknown_bucket(client: AsyncClient) -> None:
    r = await client.get("/usage", params={"bucket": "month"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_get_agent_usage_rejects_hour_bucket_without_since(client: AsyncClient) -> None:
    r = await client.get("/usage", params={"bucket": "hour"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_get_agent_usage_rejects_hour_bucket_window_over_7_days(client: AsyncClient) -> None:
    eight_days_ms = str(int((datetime.now(tz=UTC).timestamp() - 8 * 24 * 3600) * 1000))
    r = await client.get("/usage", params={"bucket": "hour", "since": eight_days_ms})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_workspace_tree_and_file(
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("MONKEYBOT_AGENT_ROOT", str(tmp_path))
    monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(workspace))
    (workspace / "hello.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    sub = workspace / "nested"
    sub.mkdir()
    (sub / "inner.txt").write_text("inside", encoding="utf-8")

    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/workspace/tree")
        assert r.status_code == 200
        root = r.json()
        assert root["path"] == "."
        names = {e["name"] for e in root["entries"]}
        assert "hello.txt" in names
        assert "nested" in names

        r2 = await client.get("/api/workspace/tree", params={"path": "nested"})
        assert r2.status_code == 200
        assert {e["name"] for e in r2.json()["entries"]} == {"inner.txt"}

        rf = await client.get("/api/workspace/file", params={"path": "hello.txt"})
        assert rf.status_code == 200
        body = rf.json()
        assert body["path"] == "hello.txt"
        assert body["total_lines"] == 2
        assert "alpha" in body["content"]

        r404 = await client.get("/api/workspace/tree", params={"path": "missing-dir"})
        assert r404.status_code == 404

        r_bad = await client.get("/api/workspace/tree", params={"path": ".."})
        assert r_bad.status_code == 400


@pytest.mark.asyncio
async def test_workspace_prefers_workspace_subdirectory(
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "monkeybot_config").mkdir()
    (tmp_path / "monkeybot_config" / "secret.yaml").write_text("nope", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("MONKEYBOT_AGENT_ROOT", str(tmp_path))
    monkeypatch.setenv("MONKEYBOT_WORKSPACE_ROOT", str(ws))
    (ws / "hello.txt").write_text("in-workspace", encoding="utf-8")

    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/workspace/tree")
        assert r.status_code == 200
        names = {e["name"] for e in r.json()["entries"]}
        assert "hello.txt" in names
        assert "monkeybot_config" not in names


@pytest.mark.asyncio
async def test_workspace_disabled_returns_404(
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MONKEYBOT_WORKSPACE_API", "0")
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/workspace/tree")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_workspace_file_requires_path(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.chdir(tmp_path)
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/workspace/file", params={"path": "  "})
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_chat_history_list_and_detail(registry: SessionRegistry) -> None:
    from monkeybot.core.llm.provider import Message
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
    from monkeybot.core.types.content_blocks import Text

    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        hist = backend.history()
        for session_id in ("main-agent-session", "project-agent-session"):
            await hist.append(
                session_id,
                Message(role="user", content=[Text(text=f"hello {session_id}")]),
            )
            await hist.append(
                session_id,
                Message(role="assistant", content=[Text(text="hi there")]),
            )

        app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
        app.state.storage = backend
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/api/chat-history")
            assert r.status_code == 200
            threads = r.json()["threads"]
            assert {t["session_id"] for t in threads} == {
                "main-agent-session",
                "project-agent-session",
            }

            rd = await client.get("/api/chat-history/main-agent-session")
            assert rd.status_code == 200
            body = rd.json()
            assert body["session_id"] == "main-agent-session"
            assert body["messages"][0]["role"] == "user"
            assert "hello main-agent-session" in body["messages"][0]["text"]
            assert body["messages"][1]["role"] == "assistant"

            deleted = await client.delete("/api/chat-history/main-agent-session")
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True}
            assert await hist.load("main-agent-session") == []
            assert len(await hist.load("project-agent-session")) == 2

            deleted = await client.delete("/api/chat-history/project-agent-session")
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True}
            assert await hist.load("project-agent-session") == []

            remaining = await client.get("/api/chat-history")
            assert remaining.json()["threads"] == []
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_chat_history_detail_includes_thinking(registry: SessionRegistry) -> None:
    from monkeybot.core.llm.provider import Message
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
    from monkeybot.core.types.content_blocks import Text, Thinking

    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        hist = backend.history()
        await hist.append(
            "think-session",
            Message(role="user", content=[Text(text="why?")]),
        )
        await hist.append(
            "think-session",
            Message(
                role="assistant",
                content=[
                    Thinking(thinking="weigh options", signature="sig"),
                    Text(text="because"),
                ],
            ),
        )

        app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
        app.state.storage = backend
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            rd = await client.get("/api/chat-history/think-session")
            assert rd.status_code == 200
            body = rd.json()
            rows = body["messages"]
            assert [{k: r[k] for k in ("role", "text")} for r in rows] == [
                {"role": "user", "text": "why?"},
                {"role": "thinking", "text": "weigh options"},
                {"role": "assistant", "text": "because"},
            ]
            assert [r["editable"] for r in rows] == [True, False, False]
            assert [r["rewritable"] for r in rows] == [True, True, True]
            assert [r["rewindable"] for r in rows] == [True, True, True]
            assert [r["restorable"] for r in rows] == [False, False, False]
            assert rows[1]["anchor"] == rows[2]["anchor"] != rows[0]["anchor"]
            assert body["branch_id"] == "root"
            assert body["branch_points"] == []
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_chat_history_disabled_returns_404(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MONKEYBOT_CHAT_HISTORY_API", "0")
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for method, path in (
            (client.get, "/api/chat-history"),
            (client.delete, "/api/chat-history/session-a"),
        ):
            r = await method(path)
            assert r.status_code == 404
            assert r.json()["error"]["code"] == "NOT_FOUND"


def _pin_workspace(monkeypatch: pytest.MonkeyPatch, root) -> None:
    monkeypatch.setattr("monkeybot.gateway.sse.routes._api_workspace_root", lambda: root)


def _record_create(root, session_id: str, name: str, content: str, request_id: str) -> str:
    from monkeybot.core.tools.change_recorder import capture_preimages, commit_file_changes
    from monkeybot.core.tools.workspace_service import WorkspaceFileService

    workspace = WorkspaceFileService(root)
    pre = capture_preimages(workspace, "write_file", {"path": name, "content": content})
    workspace.write_file(name, content)
    records = commit_file_changes(
        workspace, pre, session_id=session_id, request_id=request_id, call_id="c1"
    )
    return records[0].change_id


@pytest.mark.asyncio
async def test_change_routes_list_content_and_revert(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _pin_workspace(monkeypatch, tmp_path)
    change_id = _record_create(tmp_path, "sess-1", "notes.txt", "hello\n", "req-1")
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/sessions/sess-1/changes")
        assert listed.status_code == 200
        body = listed.json()["changes"]
        assert len(body) == 1
        assert body[0]["change_id"] == change_id
        assert body[0]["path"] == "notes.txt"
        assert body[0]["reverted"] is False

        content = await client.get(f"/sessions/sess-1/changes/{change_id}/content")
        assert content.status_code == 200
        assert content.json()["before"] is None
        assert content.json()["after"] == "hello\n"

        missing = await client.get("/sessions/sess-1/changes/missing/content")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"

        empty = await client.post("/sessions/sess-1/changes/revert", json={})
        assert empty.status_code == 400
        assert empty.json()["error"]["code"] == "BAD_REQUEST"

        reverted = await client.post(
            "/sessions/sess-1/changes/revert", json={"request_id": "req-1"}
        )
        assert reverted.status_code == 200
        assert reverted.json()["paths"] == ["notes.txt"]
        assert not (tmp_path / "notes.txt").exists()


@pytest.mark.asyncio
async def test_change_revert_conflict_and_too_large(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _pin_workspace(monkeypatch, tmp_path)
    _record_create(tmp_path, "sess-1", "notes.txt", "hello\n", "req-1")
    (tmp_path / "notes.txt").write_text("edited by hand\n", encoding="utf-8")
    monkeypatch.setattr("monkeybot.core.tools.change_recorder.BLOB_CAP_BYTES", 8)
    _record_create(tmp_path, "sess-1", "big.txt", "x" * 32, "req-big")
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        conflict = await client.post(
            "/sessions/sess-1/changes/revert", json={"request_id": "req-1"}
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "CHANGE_CONFLICT"
        assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "edited by hand\n"

        too_large = await client.post(
            "/sessions/sess-1/changes/revert", json={"request_id": "req-big"}
        )
        assert too_large.status_code == 409
        assert too_large.json()["error"]["code"] == "CHANGE_TOO_LARGE"


@pytest.mark.asyncio
async def test_change_routes_reject_an_unsafe_session_id(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _pin_workspace(monkeypatch, tmp_path)
    app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/sessions/bad%20id/changes")
        assert listed.status_code == 200
        assert listed.json()["changes"] == []
        content = await client.get("/sessions/bad%20id/changes/anything/content")
        assert content.status_code == 400
        assert content.json()["error"]["code"] == "BAD_REQUEST"
        reverted = await client.post(
            "/sessions/bad%20id/changes/revert", json={"request_id": "req-1"}
        )
        assert reverted.status_code == 400
        assert reverted.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_delete_session_removes_change_records(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _pin_workspace(monkeypatch, tmp_path)
    created = await client.post("/sessions", json={"session_id": "sess-1"})
    assert created.status_code == 201
    _record_create(tmp_path, "sess-1", "notes.txt", "hello\n", "req-1")
    deleted = await client.delete("/sessions/sess-1")
    assert deleted.status_code == 200
    assert not (tmp_path / ".monkeybot" / "changes" / "sess-1").exists()


@pytest.mark.asyncio
async def test_revert_while_a_turn_is_running_is_busy(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _pin_workspace(monkeypatch, tmp_path)
    app = create_app(loop_port=HoldingLoopPort(), registry=registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/sessions", json={"session_id": "sess-1"})
        assert created.status_code == 201
        _record_create(tmp_path, "sess-1", "notes.txt", "hello\n", "req-1")
        started = await client.post(
            "/sessions/sess-1/reply",
            json={"request_id": "running", "message": "hold"},
        )
        assert started.status_code == 200
        reverted = await client.post(
            "/sessions/sess-1/changes/revert", json={"request_id": "req-1"}
        )
        assert reverted.status_code == 409
        assert reverted.json()["error"]["code"] == "SESSION_BUSY"
        assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "hello\n"


@pytest.mark.asyncio
async def test_chat_history_delete_removes_change_records(
    registry: SessionRegistry, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from monkeybot.core.llm.provider import Message
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
    from monkeybot.core.types.content_blocks import Text

    _pin_workspace(monkeypatch, tmp_path)
    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        await backend.history().append(
            "sess-1",
            Message(role="user", content=[Text(text="hello")]),
        )
        _record_create(tmp_path, "sess-1", "notes.txt", "hello\n", "req-1")
        app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
        app.state.storage = backend
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            deleted = await client.delete("/api/chat-history/sess-1")
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True}
        assert not (tmp_path / ".monkeybot" / "changes" / "sess-1").exists()
    finally:
        await backend.close()


def _todos_mirror(root, session_id: str) -> dict:
    import json

    matches = sorted((root / ".monkeybot" / "transcripts").glob(f"*_{session_id}/todos.json"))
    assert matches, f"todos.json missing for {session_id}"
    return json.loads(matches[-1].read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_delete_todos_clears_live_store_and_keeps_ids(
    client: AsyncClient,
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from monkeybot.todo_list.store import TodoListStore

    _pin_workspace(monkeypatch, tmp_path)
    created = await client.post("/sessions", json={"session_id": "todo-live"})
    assert created.status_code == 201
    bus = registry.get("todo-live")
    assert bus is not None
    store = TodoListStore("todo-live", workspace_root=tmp_path, mirror_to_disk=True)
    added = await store.add("Write notes")
    assert not isinstance(added, str)
    assert added.id == "t1"
    bus.todo_store = store

    cleared = await client.delete("/sessions/todo-live/todos")
    assert cleared.status_code == 200
    assert cleared.json() == {"ok": True}
    assert store.items == ()
    mirror = _todos_mirror(tmp_path, "todo-live")
    assert mirror["items"] == []
    assert mirror["next_n"] == 2

    again = await client.delete("/sessions/todo-live/todos")
    assert again.status_code == 200
    nxt = await store.add("Fresh task")
    assert not isinstance(nxt, str)
    assert nxt.id == "t2"


@pytest.mark.asyncio
async def test_delete_todos_hydrates_disk_before_a_turn(
    client: AsyncClient,
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from monkeybot.todo_list.store import TodoListStore

    _pin_workspace(monkeypatch, tmp_path)
    created = await client.post("/sessions", json={"session_id": "todo-disk"})
    assert created.status_code == 201
    bus = registry.get("todo-disk")
    assert bus is not None
    assert bus.todo_store is None
    seeded = TodoListStore("todo-disk", workspace_root=tmp_path, mirror_to_disk=True)
    added = await seeded.add("Write notes")
    assert not isinstance(added, str)

    cleared = await client.delete("/sessions/todo-disk/todos")
    assert cleared.status_code == 200
    assert bus.todo_store is not None
    assert bus.todo_store is not seeded
    assert bus.todo_store.items == ()
    mirror = _todos_mirror(tmp_path, "todo-disk")
    assert mirror["items"] == []
    assert mirror["next_n"] == 2
    nxt = await bus.todo_store.add("Fresh task")
    assert not isinstance(nxt, str)
    assert nxt.id == "t2"


@pytest.mark.asyncio
async def test_delete_todos_unknown_session_clears_disk_and_is_idempotent(
    client: AsyncClient,
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from monkeybot.todo_list.store import TodoListStore

    _pin_workspace(monkeypatch, tmp_path)
    seeded = TodoListStore("todo-missing", workspace_root=tmp_path, mirror_to_disk=True)
    added = await seeded.add("Write notes")
    assert not isinstance(added, str)

    cleared = await client.delete("/sessions/todo-missing/todos")
    assert cleared.status_code == 200
    assert cleared.json() == {"ok": True}
    assert registry.get("todo-missing") is None
    mirror = _todos_mirror(tmp_path, "todo-missing")
    assert mirror["items"] == []
    assert mirror["next_n"] == 2

    empty = await client.delete("/sessions/nobody/todos")
    assert empty.status_code == 200
    assert empty.json() == {"ok": True}


@pytest.mark.asyncio
async def test_delete_todos_clears_realtime_cache(
    client: AsyncClient,
    app,
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from monkeybot.core.config.realtime_config import RealtimeConfig
    from monkeybot.gateway.realtime.manager import RealtimeSessionManager
    from monkeybot.todo_list.store import TodoListStore

    _pin_workspace(monkeypatch, tmp_path)
    created = await client.post("/sessions", json={"session_id": "todo-voice"})
    assert created.status_code == 201
    bus = registry.get("todo-voice")
    assert bus is not None
    chat = TodoListStore("todo-voice", workspace_root=tmp_path, mirror_to_disk=True)
    added = await chat.add("Chat task")
    assert not isinstance(added, str)
    bus.todo_store = chat
    manager = RealtimeSessionManager(config=RealtimeConfig())
    voice = TodoListStore("todo-voice", workspace_root=tmp_path, mirror_to_disk=True)
    voiced = await voice.add("Voice task")
    assert not isinstance(voiced, str)
    manager._todo_stores["todo-voice"] = voice
    app.state.realtime_manager = manager

    cleared = await client.delete("/sessions/todo-voice/todos")
    assert cleared.status_code == 200
    assert chat.items == ()
    assert voice.items == ()
    nxt = await chat.add("Next chat task")
    assert not isinstance(nxt, str)
    assert nxt.id == "t2"
    voice_next = await voice.add("Next voice task")
    assert not isinstance(voice_next, str)
    assert voice_next.id == "t2"


@pytest.mark.asyncio
async def test_reply_validation_errors_do_not_hold_turn_lock(
    registry: SessionRegistry,
    tmp_path,
) -> None:
    from monkeybot.core.attachments.store import FilesystemAttachmentStore
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend

    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
        app.state.storage = backend
        app.state.attachment_store = FilesystemAttachmentStore(tmp_path)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/sessions", json={"session_id": "s-err-lock"})
            assert created.status_code == 201

            bad_bodies = (
                (
                    {
                        "request_id": "r-inline",
                        "content": [{"type": "image", "mimeType": "image/png", "data": "aaaa"}],
                    },
                    400,
                    "INLINE_ATTACHMENT_NOT_ALLOWED",
                ),
                (
                    {
                        "request_id": "r-both",
                        "message": "hi",
                        "content": [{"type": "text", "text": "hi"}],
                    },
                    400,
                    "AMBIGUOUS_REPLY_BODY",
                ),
                (
                    {
                        "request_id": "r-missing",
                        "content": [
                            {
                                "type": "attachmentRef",
                                "attachmentId": "missing",
                                "mimeType": "text/plain",
                            }
                        ],
                    },
                    404,
                    "ATTACHMENT_NOT_FOUND",
                ),
            )
            for body, status, code in bad_bodies:
                resp = await client.post("/sessions/s-err-lock/reply", json=body)
                assert resp.status_code == status
                assert resp.json()["error"]["code"] == code
                assert await backend.session_turns().is_busy("s-err-lock") is False

            ok = await client.post(
                "/sessions/s-err-lock/reply",
                json={"request_id": "r-valid", "message": "hello"},
            )
            assert ok.status_code == 200
            await asyncio.sleep(0)
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_reply_post_acquire_failure_releases_turn_lock(
    registry: SessionRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend

    backend = SQLiteStorageBackend("sqlite:///:memory:")
    await backend.open()
    try:
        app = create_app(loop_port=FakeLoopPort(registry), registry=registry)
        app.state.storage = backend
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            created = await client.post("/sessions", json={"session_id": "s-boom"})
            assert created.status_code == 201
            bus = registry.get("s-boom")
            assert bus is not None

            def _boom(**_kwargs):
                raise RuntimeError("schedule failed")

            monkeypatch.setattr("monkeybot.gateway.sse.routes._schedule_turn", _boom)
            failed = await client.post(
                "/sessions/s-boom/reply",
                json={"request_id": "r-boom", "message": "hello"},
            )
            assert failed.status_code == 500
            assert bus.current_request_id is None
            assert await backend.session_turns().is_busy("s-boom") is False

            monkeypatch.undo()
            ok = await client.post(
                "/sessions/s-boom/reply",
                json={"request_id": "r-ok", "message": "hello again"},
            )
            assert ok.status_code == 200
            await asyncio.sleep(0)
    finally:
        await backend.close()
