from __future__ import annotations

import asyncio
import hmac
import json
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from monkeybot.core.persistence.thread_summary import messages_to_wire
from monkeybot.core.swarm.models import SwarmPermissionError, SwarmValidationError
from monkeybot.core.swarm.runtime import SwarmRuntime
from monkeybot.gateway.sse.models import APIError
from monkeybot.gateway.sse.request_storage import require_storage_backend


class SwitchModelRequest(BaseModel):
    provider: str | None = None
    model_name: str
    thinking_level: str | None = None


class SwarmSettingsRequest(BaseModel):
    llm_narrator_enabled: bool | None = None
    llm_monitor_enabled: bool | None = None
    allowed_agents: list[str] | None = None


class SwarmFeedbackRequest(BaseModel):
    text: str
    apply_default: bool = False


class ExternalPostRequest(BaseModel):
    text: str
    channel: str | None = None


class ExternalTurnEventRequest(BaseModel):
    event: str
    error: str | None = None
    model_name: str | None = None
    delta: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    args: dict[str, Any] | None = None
    result: str | None = None
    is_error: bool = False
    text: str | None = None


def _require_bridge_auth(request: Request) -> None:
    expected = os.environ.get("MONKEYBOT_SWARM_BRIDGE_TOKEN", "").strip()
    if not expected:
        return
    header = request.headers.get("authorization", "")
    prefix = "Bearer "
    presented = header[len(prefix) :] if header.startswith(prefix) else ""
    if not presented or not hmac.compare_digest(presented, expected):
        raise APIError(401, "UNAUTHORIZED", "Invalid swarm bridge token", uuid.uuid4().hex)


def _runtime(request: Request) -> SwarmRuntime:
    rt = getattr(request.app.state, "swarm_runtime", None)
    if rt is None:
        from monkeybot.gateway.sse.app import gateway_runtime

        rt = gateway_runtime.swarm_runtime
    if not isinstance(rt, SwarmRuntime):
        raise APIError(503, "SWARM_UNAVAILABLE", "Swarm runtime is not ready", uuid.uuid4().hex)
    return rt


def _map_swarm_error(exc: Exception) -> APIError:
    if isinstance(exc, SwarmPermissionError):
        return APIError(403, "FORBIDDEN", str(exc), uuid.uuid4().hex)
    if isinstance(exc, SwarmValidationError):
        return APIError(400, "BAD_REQUEST", str(exc), uuid.uuid4().hex)
    return APIError(500, "INTERNAL_ERROR", str(exc), uuid.uuid4().hex)


def build_swarms_router() -> APIRouter:
    router = APIRouter(tags=["swarms"])

    @router.get("/sessions/{session_id}/swarm")
    async def get_session_swarm(session_id: str, request: Request) -> dict[str, Any]:
        rt = _runtime(request)
        swarm = await rt.get_swarm_for_session(session_id)
        if swarm is None:
            return {"swarm": None}
        snapshot = await rt.get_swarm_snapshot(swarm.swarm_id)
        return {"swarm": snapshot}

    @router.get("/swarms/{swarm_id}")
    async def get_swarm(swarm_id: str, request: Request) -> dict[str, Any]:
        rt = _runtime(request)
        snapshot = await rt.get_swarm_snapshot(swarm_id)
        if snapshot is None:
            raise APIError(404, "SWARM_NOT_FOUND", f"Unknown swarm {swarm_id}", uuid.uuid4().hex)
        return snapshot

    @router.get("/swarms/{swarm_id}/agents")
    async def get_swarm_agents(swarm_id: str, request: Request) -> dict[str, Any]:
        rt = _runtime(request)
        try:
            return await rt.list_agents(swarm_id)
        except Exception as exc:
            raise _map_swarm_error(exc) from exc

    @router.get("/swarms/{swarm_id}/board")
    async def get_swarm_board(
        swarm_id: str,
        request: Request,
        since: int = Query(default=0, ge=0),
        channel: str = Query(default="*"),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        rt = _runtime(request)
        snapshot = await rt.get_swarm_snapshot(swarm_id)
        if snapshot is None:
            raise APIError(404, "SWARM_NOT_FOUND", f"Unknown swarm {swarm_id}", uuid.uuid4().hex)
        messages = await rt.get_board_messages(swarm_id, since=since, channel=channel, limit=limit)
        return {"head_seq": snapshot["head_seq"], "messages": messages}

    @router.get("/swarms/{swarm_id}/overview")
    async def get_swarm_overview(swarm_id: str, request: Request) -> dict[str, Any]:
        rt = _runtime(request)
        overview = await rt.get_overview(swarm_id)
        if overview is None:
            raise APIError(404, "SWARM_NOT_FOUND", f"Unknown swarm {swarm_id}", uuid.uuid4().hex)
        return overview

    @router.get("/swarms/{swarm_id}/overview/html")
    async def get_swarm_overview_html(swarm_id: str, request: Request) -> PlainTextResponse:
        rt = _runtime(request)
        html = rt.get_custom_html(swarm_id)
        if html is None:
            raise APIError(404, "NOT_FOUND", "No custom narrator HTML found", uuid.uuid4().hex)
        return PlainTextResponse(content=html, media_type="text/html; charset=utf-8")

    @router.get("/swarms/{swarm_id}/events")
    async def stream_swarm_events(swarm_id: str, request: Request) -> StreamingResponse:
        rt = _runtime(request)
        snapshot = await rt.get_swarm_snapshot(swarm_id)
        if snapshot is None:
            raise APIError(404, "SWARM_NOT_FOUND", f"Unknown swarm {swarm_id}", uuid.uuid4().hex)
        queue = rt.subscribe(swarm_id)

        async def _gen() -> AsyncIterator[str]:
            try:
                yield f"data: {json.dumps({'type': 'SwarmSnapshot', 'swarm': snapshot})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(event)}\n\n"
                    except TimeoutError:
                        yield ": ping\n\n"
            finally:
                rt.unsubscribe(swarm_id, queue)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @router.get("/swarms/{swarm_id}/members/{member_name}/transcript")
    async def get_member_transcript(
        swarm_id: str, member_name: str, request: Request
    ) -> dict[str, Any]:
        rt = _runtime(request)
        snapshot = await rt.get_swarm_snapshot(swarm_id)
        if snapshot is None:
            raise APIError(404, "SWARM_NOT_FOUND", f"Unknown swarm {swarm_id}", uuid.uuid4().hex)
        member = next((m for m in snapshot["members"] if m["name"] == member_name), None)
        if member is None:
            raise APIError(
                404, "MEMBER_NOT_FOUND", f"Unknown member {member_name}", uuid.uuid4().hex
            )
        if member.get("agent_kind") != "native":
            reg = getattr(request.app.state, "registry", None)
            if reg is not None and reg.get(member["session_id"]) is None:
                from pathlib import Path

                ws_raw = member.get("workspace_path")
                reg.create(
                    member["session_id"],
                    agent_md=None,
                    created_at_ms=int(member.get("created_at_ms") or 0),
                    provider=None,
                    model_name=member.get("model_name"),
                    active_mode=None,
                    workspace_root=Path(ws_raw) if isinstance(ws_raw, str) and ws_raw else None,
                    swarm_id=swarm_id,
                    swarm_member=member_name,
                    swarm_role=member.get("role"),
                )
        storage = require_storage_backend(request)
        rows = await storage.history().load(member["session_id"])
        wire = messages_to_wire(rows)
        return {"member": member, "messages": wire}

    @router.post("/swarms/{swarm_id}/members/{member_name}/kill")
    async def kill_swarm_member(
        swarm_id: str, member_name: str, request: Request
    ) -> dict[str, Any]:
        rt = _runtime(request)
        try:
            killed = await rt.kill_member(swarm_id, caller="coordinator", name=member_name)
        except Exception as exc:
            raise _map_swarm_error(exc) from exc
        return {"killed": killed}

    @router.post("/swarms/{swarm_id}/members/{member_name}/post")
    async def post_external_swarm_message(
        swarm_id: str, member_name: str, body: ExternalPostRequest, request: Request
    ) -> dict[str, Any]:
        _require_bridge_auth(request)
        rt = _runtime(request)
        try:
            msg = await rt.post_message(
                swarm_id, sender=member_name, text=body.text, channel=body.channel
            )
        except Exception as exc:
            raise _map_swarm_error(exc) from exc
        return {"message": msg.to_dict()}

    @router.post("/swarms/{swarm_id}/members/{member_name}/turn-event")
    async def post_external_swarm_turn_event(
        swarm_id: str, member_name: str, body: ExternalTurnEventRequest, request: Request
    ) -> dict[str, Any]:
        _require_bridge_auth(request)
        rt = _runtime(request)
        try:
            return await rt.handle_external_turn_event(swarm_id, member_name, body.model_dump())
        except Exception as exc:
            raise _map_swarm_error(exc) from exc

    @router.put("/swarms/{swarm_id}/members/{member_name}/model")
    async def switch_swarm_member_model(
        swarm_id: str, member_name: str, body: SwitchModelRequest, request: Request
    ) -> dict[str, Any]:
        rt = _runtime(request)
        spec = f"{body.provider}/{body.model_name}" if body.provider else body.model_name
        try:
            updated = await rt.switch_model(
                swarm_id,
                caller="coordinator",
                target_name=member_name,
                model_spec=spec,
                thinking_level=body.thinking_level,
            )
        except Exception as exc:
            raise _map_swarm_error(exc) from exc
        return {"updated": [m.to_dict() for m in updated]}

    @router.put("/swarms/{swarm_id}/settings")
    async def update_swarm_settings(
        swarm_id: str, body: SwarmSettingsRequest, request: Request
    ) -> dict[str, Any]:
        rt = _runtime(request)
        try:
            updated = await rt.update_settings(
                swarm_id,
                llm_narrator_enabled=body.llm_narrator_enabled,
                llm_monitor_enabled=body.llm_monitor_enabled,
                allowed_agents=body.allowed_agents,
                update_allowed_agents="allowed_agents" in body.model_fields_set,
            )
        except Exception as exc:
            raise _map_swarm_error(exc) from exc
        return {"swarm": updated.to_dict()}

    @router.post("/swarms/{swarm_id}/feedback")
    async def post_swarm_feedback(
        swarm_id: str, body: SwarmFeedbackRequest, request: Request
    ) -> dict[str, Any]:
        rt = _runtime(request)
        try:
            msg = await rt.send_feedback(swarm_id, text=body.text, apply_default=body.apply_default)
        except Exception as exc:
            raise _map_swarm_error(exc) from exc
        return {"message": msg.to_dict()}

    @router.post("/swarms/{swarm_id}/stop")
    async def stop_swarm(swarm_id: str, request: Request) -> dict[str, Any]:
        rt = _runtime(request)
        try:
            updated = await rt.stop_swarm(swarm_id)
        except Exception as exc:
            raise _map_swarm_error(exc) from exc
        return {"swarm": updated.to_dict()}

    return router
