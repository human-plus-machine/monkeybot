from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from monkeybot.core.mcp.mcp_client import MCPClient, MCPServerNotConnectedError
from monkeybot.core.mcp.ui_ext import (
    MCP_APP_HTML_MIME,
    MCP_UI_EXTENSION_ID,
    MCPToolUIMeta,
    compact_mcp_app_event_payload,
    extract_resource_ui_payload,
    extract_tool_ui_meta,
    serialize_call_tool_result_raw,
    tool_visible_to_app,
    tool_visible_to_model,
)
from monkeybot.core.runtime.events import ToolCallResult, event_from_json, event_to_json
from monkeybot.gateway.sse.mcp_app_routes import build_mcp_apps_router
from monkeybot.gateway.sse.models import APIError, error_payload_dict
from monkeybot.gateway.sse.session_bus import SessionRegistry


@dataclass
class _FakeTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    meta: dict[str, Any] | None = None
    title: str | None = None


@dataclass
class _FakeListToolsResult:
    tools: list[_FakeTool]


@dataclass
class _FakeTextBlock:
    type: str
    text: str


@dataclass
class _FakeCallToolResult:
    content: list[Any]
    structured_content: dict[str, Any] | None = None
    is_error: bool = False
    meta: dict[str, Any] | None = None


@dataclass
class _FakeResourceBlock:
    uri: str
    mime_type: str
    text: str
    meta: dict[str, Any] | None = None


@dataclass
class _FakeReadResourceResult:
    contents: list[Any]


class _FakeSession:
    def __init__(self) -> None:
        self.server_capabilities = type(
            "Caps",
            (),
            {"tools": {}, "resources": {}, "prompts": None, "extensions": {}},
        )()

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> _FakeListToolsResult:
        return _FakeListToolsResult(
            tools=[
                _FakeTool(
                    name="cad_open",
                    title="CAD",
                    description="Open CAD viewer",
                    input_schema={"type": "object", "properties": {"source": {"type": "string"}}},
                    meta={"ui": {"resourceUri": "ui://cad/0.11.32/abc/app.html"}},
                ),
                _FakeTool(
                    name="cad_sync",
                    description="App sync",
                    input_schema={"type": "object", "properties": {}},
                    meta={"ui": {"visibility": ["app"]}},
                ),
                _FakeTool(
                    name="cad_model_only",
                    description="Model only",
                    input_schema={"type": "object", "properties": {}},
                    meta={"ui": {"visibility": ["model"]}},
                ),
            ]
        )

    async def call_tool(
        self, name: str, arguments: dict[str, Any], **_kwargs: Any
    ) -> _FakeCallToolResult:
        return _FakeCallToolResult(
            content=[_FakeTextBlock(type="text", text=f"called {name}")],
            structured_content={"source": arguments.get("source")},
            is_error=False,
            meta={"dev.texttocad/httpToken": "secret-token-123"},
        )

    async def read_resource(self, uri: str) -> _FakeReadResourceResult:
        return _FakeReadResourceResult(
            contents=[
                _FakeResourceBlock(
                    uri=uri,
                    mime_type=MCP_APP_HTML_MIME,
                    text="<!doctype html><html><body>CAD</body></html>",
                    meta={
                        "ui": {
                            "prefersBorder": False,
                            "csp": {
                                "connectDomains": ["data:", "blob:"],
                                "resourceDomains": ["data:", "blob:"],
                            },
                        }
                    },
                )
            ]
        )


class _FakeHooks:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def stdio_server_parameters(
        self, command: str, args: list[str], env: dict[str, str] | None
    ) -> dict[str, Any]:
        return {"command": command, "args": args, "env": env}

    @asynccontextmanager
    async def stdio_client(self, _params: Any):
        yield (object(), object())

    @asynccontextmanager
    async def client_session(self, _read_stream: Any, _write_stream: Any):
        yield self._session


def test_extract_tool_ui_meta_standard_and_legacy() -> None:
    modern = extract_tool_ui_meta(
        {
            "name": "cad_open",
            "title": "CAD",
            "_meta": {"ui": {"resourceUri": "ui://cad/app.html", "visibility": ["model", "app"]}},
        }
    )
    assert modern is not None
    assert modern.resource_uri == "ui://cad/app.html"
    assert modern.title == "CAD"
    assert tool_visible_to_model(modern) is True
    assert tool_visible_to_app(modern) is True

    legacy = extract_tool_ui_meta(
        {"name": "legacy_view", "_meta": {"ui/resourceUri": "ui://legacy/index.html"}}
    )
    assert legacy is not None
    assert legacy.resource_uri == "ui://legacy/index.html"

    app_only = extract_tool_ui_meta({"name": "cad_sync", "_meta": {"ui": {"visibility": ["app"]}}})
    assert app_only is not None
    assert tool_visible_to_model(app_only) is False
    assert tool_visible_to_app(app_only) is True


def test_tool_call_result_mcp_app_event_roundtrip() -> None:
    ui_meta = MCPToolUIMeta(resource_uri="ui://cad/app.html", title="CAD")
    raw = serialize_call_tool_result_raw(
        _FakeCallToolResult(
            content=[_FakeTextBlock(type="text", text="opened")],
            structured_content={"page": "viewer"},
            meta={"dev.texttocad/httpToken": "tok-1"},
        )
    )
    payload = compact_mcp_app_event_payload(
        server="cad",
        tool="cad_open",
        ui_meta=ui_meta,
        args={"source": "/tmp/part.step"},
        raw_result=raw,
    )
    event = ToolCallResult(
        request_id="req-1",
        tool="cad__cad_open",
        result="opened",
        call_id="call-1",
        mcp_app=payload,
    )
    decoded = event_from_json(event_to_json(event))
    assert isinstance(decoded, ToolCallResult)
    assert decoded.mcp_app is not None
    assert decoded.mcp_app["server"] == "cad"
    assert decoded.mcp_app["resourceUri"] == "ui://cad/app.html"
    assert decoded.mcp_app["result"]["_meta"]["dev.texttocad/httpToken"] == "tok-1"


@pytest.mark.asyncio
async def test_mcp_client_filters_app_only_tools_and_preserves_meta() -> None:
    session = _FakeSession()
    client = MCPClient(hooks=_FakeHooks(session))
    defs = await client.connect("cad", "uv", ["tool", "run", "cad", "mcp"], {})
    try:
        names = [d.name for d in defs]
        assert "cad__cad_open" in names
        assert "cad__cad_model_only" in names
        assert "cad__cad_sync" not in names

        open_meta = client.get_tool_ui_meta("cad", "cad_open")
        assert open_meta is not None
        assert open_meta.resource_uri == "ui://cad/0.11.32/abc/app.html"

        sync_meta = client.get_tool_ui_meta("cad", "cad_sync")
        assert sync_meta is not None
        assert tool_visible_to_app(sync_meta) is True
        assert tool_visible_to_model(sync_meta) is False

        text, raw = await client.call_tool_raw("cad", "cad_open", {"source": "/tmp/a.step"})
        assert "called cad_open" in text
        assert raw["_meta"]["dev.texttocad/httpToken"] == "secret-token-123"

        res = await client.read_resource("cad", "ui://cad/0.11.32/abc/app.html")
        ui_payload = extract_resource_ui_payload(res, "ui://cad/0.11.32/abc/app.html")
        assert ui_payload["mimeType"] == MCP_APP_HTML_MIME
        assert "<body>CAD</body>" in ui_payload["html"]
        assert ui_payload["meta"]["ui"]["csp"]["connectDomains"] == ["data:", "blob:"]
    finally:
        await client.disconnect_all()


class _FakeRouteMCP:
    def __init__(self) -> None:
        self.tool_ui = {
            ("cad", "cad_sync"): MCPToolUIMeta(visibility=("app",)),
            ("cad", "cad_model_only"): MCPToolUIMeta(visibility=("model",)),
        }

    def get_tool_ui_meta(self, server: str, tool: str) -> MCPToolUIMeta | None:
        return self.tool_ui.get((server, tool))

    async def read_resource(self, server: str, uri: str) -> dict[str, Any]:
        if server != "cad":
            raise MCPServerNotConnectedError(server)
        return {
            "server": server,
            "uri": uri,
            "text": "<html></html>",
            "contents": [
                {
                    "uri": uri,
                    "mimeType": MCP_APP_HTML_MIME,
                    "text": "<html>app</html>",
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            ],
        }

    async def call_tool_raw(
        self, server: str, tool: str, args: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        if server != "cad":
            raise MCPServerNotConnectedError(server)
        return "ok", {"content": [{"type": "text", "text": f"{tool}:{args.get('x')}"}]}

    async def list_skills(self, server: str) -> list[dict[str, Any]]:
        if server != "cad":
            raise MCPServerNotConnectedError(server)
        return [{"name": "cad", "server": "cad", "uri": "skill://cad/cad", "description": "CAD"}]

    async def read_skill(self, server: str, skill_name: str) -> dict[str, Any]:
        if server != "cad":
            raise MCPServerNotConnectedError(server)
        return {"name": skill_name, "server": "cad", "text": "# CAD Skill"}


def test_mcp_app_gateway_routes() -> None:
    app = FastAPI()

    @app.exception_handler(APIError)
    async def _handle_api_error(_request: Any, exc: APIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload_dict(exc.code, exc.message, exc.request_id),
        )

    registry = SessionRegistry()
    bus = registry.create("sess-1", created_at_ms=1000, agent_md=None)
    app.state.registry = registry
    app.state.mcp_client = _FakeRouteMCP()
    app.include_router(build_mcp_apps_router())
    http = TestClient(app)

    bad = http.get("/v1/mcp/servers/cad/resources", params={"uri": "file:///etc/passwd"})
    assert bad.status_code == 400

    res = http.get("/v1/mcp/servers/cad/resources", params={"uri": "ui://cad/app.html"})
    assert res.status_code == 200
    assert res.json()["html"] == "<html>app</html>"
    assert res.json()["meta"]["ui"]["prefersBorder"] is False

    ok_tool = http.post("/v1/mcp/servers/cad/tools/cad_sync", json={"arguments": {"x": 42}})
    assert ok_tool.status_code == 200
    assert ok_tool.json()["content"][0]["text"] == "cad_sync:42"

    denied = http.post("/v1/mcp/servers/cad/tools/cad_model_only", json={"arguments": {}})
    assert denied.status_code == 403

    skills = http.get("/v1/mcp/servers/cad/skills")
    assert skills.status_code == 200
    assert skills.json()["skills"][0]["name"] == "cad"

    skill = http.get("/v1/mcp/servers/cad/skills/cad")
    assert skill.status_code == 200
    assert skill.json()["text"] == "# CAD Skill"

    ctx_resp = http.post(
        "/v1/sessions/sess-1/mcp-app/context",
        json={"app_id": "cad-1", "content": [{"type": "text", "text": "Selected Face 14"}]},
    )
    assert ctx_resp.status_code == 200
    assert bus.mcp_app_contexts["cad-1"] == "Selected Face 14"
    assert MCP_UI_EXTENSION_ID == "io.modelcontextprotocol/ui"
