from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

MCP_UI_EXTENSION_ID = "io.modelcontextprotocol/ui"
MCP_APP_HTML_MIME = "text/html;profile=mcp-app"
MCP_UI_CLIENT_CAPABILITY: dict[str, Any] = {"mimeTypes": [MCP_APP_HTML_MIME]}

_DEFAULT_VISIBILITY: tuple[str, ...] = ("model", "app")
_VALID_VISIBILITY = frozenset({"model", "app"})
_MAX_SERIALIZED_RESULT_BYTES = 256 * 1024


@dataclass(frozen=True)
class MCPToolUIMeta:
    resource_uri: str | None = None
    visibility: tuple[str, ...] = _DEFAULT_VISIBILITY
    title: str | None = None
    raw_meta: dict[str, Any] = field(default_factory=dict)


def _mapping_from_obj(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, Mapping):
        return {str(k): v for k, v in obj.items()}
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json", by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    return {}


def _extract_meta_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, Mapping):
        raw = obj.get("_meta") or obj.get("meta")
        return dict(raw) if isinstance(raw, Mapping) else {}
    raw = getattr(obj, "meta", None)
    if raw is None:
        raw = getattr(obj, "_meta", None)
    if isinstance(raw, Mapping):
        return dict(raw)
    dumped = _mapping_from_obj(obj)
    nested = dumped.get("_meta") or dumped.get("meta")
    return dict(nested) if isinstance(nested, Mapping) else {}


def _normalize_visibility(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return _DEFAULT_VISIBILITY
    filtered = tuple(item for item in raw if isinstance(item, str) and item in _VALID_VISIBILITY)
    return filtered if filtered else _DEFAULT_VISIBILITY


def extract_tool_ui_meta(tool: Any) -> MCPToolUIMeta | None:
    meta = _extract_meta_dict(tool)
    if not meta:
        return None
    ui_block = meta.get("ui")
    resource_uri: str | None = None
    visibility: tuple[str, ...] = _DEFAULT_VISIBILITY
    if isinstance(ui_block, Mapping):
        uri_raw = ui_block.get("resourceUri")
        if isinstance(uri_raw, str) and uri_raw.strip():
            resource_uri = uri_raw.strip()
        if "visibility" in ui_block:
            visibility = _normalize_visibility(ui_block.get("visibility"))
    if resource_uri is None:
        legacy = meta.get("ui/resourceUri")
        if isinstance(legacy, str) and legacy.strip():
            resource_uri = legacy.strip()
    if resource_uri is None and visibility == _DEFAULT_VISIBILITY:
        return None
    title_raw = tool.get("title") if isinstance(tool, Mapping) else getattr(tool, "title", None)
    title = title_raw.strip() if isinstance(title_raw, str) and title_raw.strip() else None
    return MCPToolUIMeta(
        resource_uri=resource_uri,
        visibility=visibility,
        title=title,
        raw_meta=meta,
    )


def tool_visible_to_model(meta: MCPToolUIMeta | None) -> bool:
    if meta is None:
        return True
    return "model" in meta.visibility


def tool_visible_to_app(meta: MCPToolUIMeta | None) -> bool:
    if meta is None:
        return True
    return "app" in meta.visibility


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    dumped = _mapping_from_obj(value)
    if dumped:
        return _json_safe(dumped)
    return str(value)


def serialize_call_tool_result_raw(result: Any) -> dict[str, Any]:
    if result is None:
        return {"content": []}
    dumped = _mapping_from_obj(result)
    if dumped:
        out = _json_safe(dumped)
        if isinstance(out, dict):
            meta = _extract_meta_dict(result)
            if meta and "_meta" not in out:
                out["_meta"] = _json_safe(meta)
            out.setdefault("content", [])
            return out
    out_dict: dict[str, Any] = {}
    content = getattr(result, "content", None)
    out_dict["content"] = _json_safe(content) if isinstance(content, list) else []
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if structured is not None:
        out_dict["structuredContent"] = _json_safe(structured)
    is_error = getattr(result, "isError", None)
    if is_error is None:
        is_error = getattr(result, "is_error", None)
    if isinstance(is_error, bool):
        out_dict["isError"] = is_error
    meta = _extract_meta_dict(result)
    if meta:
        out_dict["_meta"] = _json_safe(meta)
    return out_dict


def compact_mcp_app_event_payload(
    *,
    server: str,
    tool: str,
    ui_meta: MCPToolUIMeta,
    args: Mapping[str, object],
    raw_result: Mapping[str, Any],
) -> dict[str, Any]:
    serialized_result: dict[str, Any] = dict(raw_result)
    try:
        encoded = json.dumps(serialized_result, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        encoded = b""
    if len(encoded) > _MAX_SERIALIZED_RESULT_BYTES:
        trimmed: dict[str, Any] = {"content": []}
        if "_meta" in serialized_result:
            trimmed["_meta"] = serialized_result["_meta"]
        if "structuredContent" in serialized_result:
            trimmed["structuredContent"] = serialized_result["structuredContent"]
        if "isError" in serialized_result:
            trimmed["isError"] = serialized_result["isError"]
        serialized_result = trimmed
    payload: dict[str, Any] = {
        "server": server,
        "tool": tool,
        "resourceUri": ui_meta.resource_uri,
        "args": _json_safe(dict(args)),
        "result": serialized_result,
        "visibility": list(ui_meta.visibility),
    }
    if ui_meta.title:
        payload["title"] = ui_meta.title
    if ui_meta.raw_meta:
        payload["toolMeta"] = _json_safe(ui_meta.raw_meta)
    return payload


def extract_resource_ui_payload(normalized: Mapping[str, Any], uri: str) -> dict[str, Any]:
    contents = normalized.get("contents")
    chosen: dict[str, Any] | None = None
    if isinstance(contents, list):
        for entry in contents:
            if not isinstance(entry, Mapping):
                continue
            if chosen is None:
                chosen = dict(entry)
            mime = str(entry.get("mimeType") or entry.get("mime_type") or "")
            if mime == MCP_APP_HTML_MIME or mime.startswith("text/html"):
                chosen = dict(entry)
                break
    if chosen is None:
        return {
            "uri": uri,
            "mimeType": MCP_APP_HTML_MIME,
            "html": str(normalized.get("text") or ""),
            "meta": {},
        }
    mime = str(chosen.get("mimeType") or chosen.get("mime_type") or MCP_APP_HTML_MIME)
    html = str(chosen.get("text") or "")
    raw_meta = chosen.get("_meta") or chosen.get("meta")
    meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    return {
        "uri": str(chosen.get("uri") or uri),
        "mimeType": mime,
        "html": html,
        "meta": meta,
    }
