from __future__ import annotations

import logging
import uuid
from typing import Any, cast

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from monkeybot.core.mcp.mcp_client import (
    MCPClient,
    MCPDiagnosticError,
    MCPServerNotConnectedError,
)
from monkeybot.core.mcp.ui_ext import (
    extract_resource_ui_payload,
    tool_visible_to_app,
)
from monkeybot.gateway.sse.models import APIError
from monkeybot.gateway.sse.session_bus import SessionRegistry

logger = logging.getLogger(__name__)


class MCPAppToolCallRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class MCPAppContextRequest(BaseModel):
    app_id: str = Field(..., min_length=1, max_length=256)
    content: list[dict[str, Any]] = Field(default_factory=list)
    structured_content: dict[str, Any] | None = None


def _get_registry(request: Request) -> SessionRegistry:
    return cast(SessionRegistry, request.app.state.registry)


def _require_mcp(request: Request) -> MCPClient:
    runtime = getattr(request.app.state, "gateway_runtime", None)
    mcp = getattr(runtime, "mcp", None) if runtime is not None else None
    if mcp is None:
        mcp = getattr(request.app.state, "mcp_client", None)
    if mcp is None:
        raise APIError(
            503,
            "MCP_UNAVAILABLE",
            "MCP runtime is not initialized",
            uuid.uuid4().hex,
        )
    return cast(MCPClient, mcp)


def _format_context_entry(body: MCPAppContextRequest) -> str:
    parts: list[str] = []
    for block in body.content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    if body.structured_content:
        import json

        parts.append(json.dumps(body.structured_content, ensure_ascii=False))
    return "\n".join(parts).strip()


def build_mcp_apps_router() -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["mcp-apps"])

    @router.get("/mcp/servers/{server}/resources")
    async def read_mcp_app_resource(
        server: str,
        request: Request,
        uri: str = Query(..., min_length=1),
    ) -> dict[str, Any]:
        if not uri.startswith("ui://"):
            raise APIError(
                400,
                "INVALID_RESOURCE_URI",
                "MCP App resource URI must use the ui:// scheme",
                uuid.uuid4().hex,
            )
        mcp = _require_mcp(request)
        try:
            normalized = await mcp.read_resource(server, uri)
        except MCPServerNotConnectedError as exc:
            raise APIError(404, "MCP_SERVER_NOT_CONNECTED", str(exc), uuid.uuid4().hex) from None
        except MCPDiagnosticError as exc:
            raise APIError(400, "MCP_RESOURCE_ERROR", str(exc), uuid.uuid4().hex) from None
        except Exception as exc:
            logger.warning("mcp app resource read failed for %s %s: %s", server, uri, exc)
            raise APIError(502, "MCP_RESOURCE_READ_FAILED", str(exc), uuid.uuid4().hex) from None
        return extract_resource_ui_payload(normalized, uri)

    @router.get("/mcp/servers/{server}/tools")
    async def list_mcp_app_tools(server: str, request: Request) -> dict[str, Any]:
        mcp = _require_mcp(request)
        try:
            await mcp.wait_until_ready()
            rec = mcp._require_connected(server)
        except MCPServerNotConnectedError as exc:
            raise APIError(404, "MCP_SERVER_NOT_CONNECTED", str(exc), uuid.uuid4().hex) from None
        tools: list[dict[str, Any]] = []
        seen: set[str] = set()
        for tool_def in rec.tools:
            prefix = f"{server}__"
            raw_name = (
                tool_def.name[len(prefix) :] if tool_def.name.startswith(prefix) else tool_def.name
            )
            seen.add(raw_name)
            ui_meta = rec.tool_ui.get(raw_name)
            entry: dict[str, Any] = {
                "name": raw_name,
                "description": tool_def.description,
                "inputSchema": tool_def.input_schema,
            }
            if ui_meta and ui_meta.title:
                entry["title"] = ui_meta.title
            if ui_meta and ui_meta.raw_meta:
                entry["_meta"] = dict(ui_meta.raw_meta)
            tools.append(entry)
        for raw_name, ui_meta in rec.tool_ui.items():
            if raw_name in seen or not tool_visible_to_app(ui_meta):
                continue
            entry = {
                "name": raw_name,
                "description": "",
                "inputSchema": {"type": "object", "properties": {}},
            }
            if ui_meta.title:
                entry["title"] = ui_meta.title
            if ui_meta.raw_meta:
                entry["_meta"] = dict(ui_meta.raw_meta)
            tools.append(entry)
        return {"tools": tools}

    @router.post("/mcp/servers/{server}/tools/{tool}")
    async def call_mcp_app_tool(
        server: str,
        tool: str,
        body: MCPAppToolCallRequest,
        request: Request,
    ) -> dict[str, Any]:
        mcp = _require_mcp(request)
        get_ui_meta = getattr(mcp, "get_tool_ui_meta", None)
        ui_meta = get_ui_meta(server, tool) if callable(get_ui_meta) else None
        if not tool_visible_to_app(ui_meta):
            raise APIError(
                403,
                "MCP_TOOL_NOT_APP_VISIBLE",
                f"Tool {tool!r} on server {server!r} is not callable by MCP Apps",
                uuid.uuid4().hex,
            )
        try:
            _text, raw = await mcp.call_tool_raw(server, tool, body.arguments)
        except MCPServerNotConnectedError as exc:
            raise APIError(404, "MCP_SERVER_NOT_CONNECTED", str(exc), uuid.uuid4().hex) from None
        except Exception as exc:
            logger.warning("mcp app tool call failed for %s.%s: %s", server, tool, exc)
            raise APIError(502, "MCP_TOOL_CALL_FAILED", str(exc), uuid.uuid4().hex) from None
        return raw

    @router.get("/mcp/servers/{server}/skills")
    async def list_mcp_server_skills(server: str, request: Request) -> dict[str, Any]:
        mcp = _require_mcp(request)
        try:
            skills = await mcp.list_skills(server)
        except MCPServerNotConnectedError as exc:
            raise APIError(404, "MCP_SERVER_NOT_CONNECTED", str(exc), uuid.uuid4().hex) from None
        except Exception as exc:
            logger.warning("mcp list_skills failed for %s: %s", server, exc)
            raise APIError(502, "MCP_SKILLS_FAILED", str(exc), uuid.uuid4().hex) from None
        return {"server": server, "skills": skills}

    @router.get("/mcp/servers/{server}/skills/{skill_name}")
    async def read_mcp_server_skill(
        server: str,
        skill_name: str,
        request: Request,
    ) -> dict[str, Any]:
        mcp = _require_mcp(request)
        try:
            detail = await mcp.read_skill(server, skill_name)
        except MCPServerNotConnectedError as exc:
            raise APIError(404, "MCP_SERVER_NOT_CONNECTED", str(exc), uuid.uuid4().hex) from None
        except MCPDiagnosticError as exc:
            raise APIError(404, "MCP_SKILL_NOT_FOUND", str(exc), uuid.uuid4().hex) from None
        except Exception as exc:
            logger.warning("mcp read_skill failed for %s/%s: %s", server, skill_name, exc)
            raise APIError(502, "MCP_SKILL_READ_FAILED", str(exc), uuid.uuid4().hex) from None
        return detail

    @router.post("/sessions/{session_id}/mcp-app/context")
    async def update_mcp_app_context(
        session_id: str,
        body: MCPAppContextRequest,
        request: Request,
    ) -> dict[str, Any]:
        reg = _get_registry(request)
        bus = reg.get(session_id)
        if bus is None:
            raise APIError(
                404,
                "SESSION_NOT_FOUND",
                f"Session {session_id!r} not found",
                uuid.uuid4().hex,
            )
        rendered = _format_context_entry(body)
        if rendered:
            bus.mcp_app_contexts[body.app_id] = rendered
        else:
            bus.mcp_app_contexts.pop(body.app_id, None)
        return {"ok": True, "app_id": body.app_id, "active_count": len(bus.mcp_app_contexts)}

    return router
