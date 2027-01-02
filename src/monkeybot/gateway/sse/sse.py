import json
from dataclasses import fields as dc_fields
from typing import Any, cast

from monkeybot.core.runtime.events import AgentEvent


def format_data_event(seq: int, data: str) -> str:
    return f"id: {seq}\ndata: {data}\n\n"


def format_ping(n: int) -> str:
    return f": ping {n}\n\n"


def format_active_requests(request_ids: list[str]) -> str:
    payload = json_dumps_wire({"type": "ActiveRequests", "request_ids": request_ids})
    return f"data: {payload}\n\n"


def agent_event_to_wire_dict(event: AgentEvent) -> dict[str, Any]:
    kind = str(getattr(event, "kind"))
    payload = {
        f.name: getattr(event, f.name) for f in dc_fields(cast(Any, event)) if f.name != "kind"
    }
    rid = str(payload.get("request_id", ""))
    out: dict[str, Any] = {"type": kind, "request_id": rid, "chat_request_id": rid}
    for key, val in payload.items():
        if key != "request_id":
            out[key] = val
    return out


def json_dumps_wire(obj: dict[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"))
