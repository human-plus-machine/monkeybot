from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from monkeybot.core.attachments.config import IMAGE_MIME_TYPES
from monkeybot.core.attachments.store import attachment_workspace_path
from monkeybot.core.llm.provider import Message
from monkeybot.core.logging_utils import kv
from monkeybot.core.tools.path_args import FILE_PATH_ARGS
from monkeybot.core.tools.tool_hint import (
    tool_collapsed_title,
    truncate_detail,
    truncate_wire_args,
)
from monkeybot.core.types.content_blocks import (
    AttachmentRef,
    ContentBlock,
    File,
    FrozenAttachmentMetadata,
    Image,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.types.thread_ids import (
    _RESERVED_THREAD_PREFIXES as _RESERVED_THREAD_PREFIXES,
)
from monkeybot.core.types.thread_ids import (
    BRANCH_THREAD_ID_PREFIX as BRANCH_THREAD_ID_PREFIX,
)
from monkeybot.core.types.thread_ids import (
    SUBAGENT_THREAD_ID_PREFIX as SUBAGENT_THREAD_ID_PREFIX,
)
from monkeybot.core.types.thread_ids import (
    SWARM_WORKER_THREAD_ID_PREFIX as SWARM_WORKER_THREAD_ID_PREFIX,
)
from monkeybot.core.types.thread_ids import (
    is_hidden_thread_id as is_hidden_thread_id,
)
from monkeybot.core.types.thread_ids import (
    reserved_thread_id_error as reserved_thread_id_error,
)

logger = logging.getLogger(__name__)

_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

_IMAGE_CAPABLE_TOOLS = frozenset({"load_file"})

_TASK_LINKAGE_KEYS: tuple[str, ...] = ("run_id", "child_thread_id", "subagent_type")

CONTEXT_SUMMARY_PREFIX = "[Context Summary]:"


def is_user_text_row(message: Message) -> bool:
    return message.role == "user" and any(
        isinstance(block, Text) and block.text.strip() for block in message.content
    )


def is_context_summary_row(message: Message) -> bool:
    return message.role == "assistant" and any(
        isinstance(block, Text) and block.text.startswith(CONTEXT_SUMMARY_PREFIX)
        for block in message.content
    )


def last_summary_index(messages: list[Message]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        if is_context_summary_row(messages[index]):
            return index
    return None


@dataclass(frozen=True)
class ChatThreadSummary:
    thread_id: str
    last_message_at: int
    message_count: int
    preview: str


def preview_from_content_blob(content_blob: str, *, max_len: int = 120) -> str:
    try:
        raw = json.loads(content_blob)
    except json.JSONDecodeError:
        return ""
    if not isinstance(raw, list):
        return ""
    parts: list[str] = []
    for item in raw:
        if isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    joined = " ".join(parts).replace("\n", " ").strip()
    if len(joined) <= max_len:
        return joined
    return joined[: max_len - 1].rstrip() + "…"


def text_from_message(message: Message) -> str:
    parts: list[str] = []
    for block in message.content:
        if isinstance(block, Text) and block.text.strip():
            parts.append(block.text.strip())
    return "\n".join(parts).strip()


def _text_from_blocks(blocks: list[ContentBlock], *, call_id: str) -> str:
    parts: list[str] = []
    dropped = 0
    for block in blocks:
        if isinstance(block, Text):
            if block.text.strip():
                parts.append(block.text.strip())
        elif isinstance(block, (Image, File, AttachmentRef, FrozenAttachmentMetadata)):
            continue
        else:
            dropped += 1
    if dropped:
        logger.warning(
            "tool result has unsupported blocks dropped from chat-history wire %s",
            kv(call_id=call_id, dropped_blocks=dropped),
        )
    return "\n".join(parts).strip()


def _image_row(
    *,
    path: str,
    mime_type: str,
    label: str | None = None,
) -> dict[str, Any]:
    return {
        "role": "image",
        "text": label or path,
        "mime_type": mime_type,
        "path": path,
        "filename": PurePosixPath(path).name,
    }


def _file_row(
    *,
    mime_type: str,
    path: str | None = None,
    label: str | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    resolved_name = filename or (PurePosixPath(path).name if path else mime_type)
    row: dict[str, Any] = {
        "role": "file",
        "text": label or path or resolved_name,
        "mime_type": mime_type,
        "filename": resolved_name,
    }
    if path:
        row["path"] = path
    return row


def _mime_for_path(path: str) -> str:
    return _MIME_BY_SUFFIX.get(PurePosixPath(path).suffix.lower(), "image/png")


def _path_from_tool_args(args: dict[str, Any]) -> str | None:
    for key in FILE_PATH_ARGS:
        raw = args.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _resolve_media_path(
    *,
    path: object,
    attachment_id: object,
    thread_id: str | None,
) -> str | None:
    if isinstance(path, str) and path.strip():
        return path.strip()
    if isinstance(attachment_id, str) and attachment_id.strip() and thread_id and thread_id.strip():
        return attachment_workspace_path(thread_id.strip(), attachment_id.strip())
    return None


def _media_label(filename: object, fallback: str | None) -> str | None:
    if isinstance(filename, str) and filename.strip():
        return filename.strip()
    return fallback


def _media_rows_for_tool_response(
    req: ToolRequest,
    resp: ToolResponse,
    *,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    arg_path = _path_from_tool_args(dict(req.args or {}))
    for block in resp.result:
        if isinstance(block, AttachmentRef):
            meta = block.metadata or {}
            resolved = _resolve_media_path(
                path=meta.get("path"),
                attachment_id=block.attachment_id,
                thread_id=thread_id,
            )
            filename = _media_label(meta.get("filename"), None)
            if block.mime_type in IMAGE_MIME_TYPES:
                if not resolved:
                    logger.warning(
                        "skipping image wire row without durable path %s",
                        kv(attachment_id=block.attachment_id, filename=filename),
                    )
                    continue
                rows.append(
                    _image_row(
                        path=resolved,
                        mime_type=block.mime_type,
                        label=filename or resolved,
                    )
                )
            else:
                rows.append(
                    _file_row(
                        mime_type=block.mime_type,
                        path=resolved,
                        label=filename or resolved,
                        filename=filename,
                    )
                )
            continue
        if isinstance(block, Image):
            meta = block.metadata or {}
            resolved = _resolve_media_path(
                path=meta.get("path"),
                attachment_id=meta.get("attachment_id"),
                thread_id=thread_id,
            )
            filename = _media_label(meta.get("filename"), None)
            if not resolved:
                logger.warning(
                    "skipping image wire row without durable path %s",
                    kv(has_data=bool(block.data), filename=filename),
                )
                continue
            rows.append(
                _image_row(
                    path=resolved,
                    mime_type=block.mime_type,
                    label=filename or resolved,
                )
            )
            continue
        if isinstance(block, File):
            meta = block.metadata or {}
            resolved = _resolve_media_path(
                path=meta.get("path"),
                attachment_id=meta.get("attachment_id"),
                thread_id=thread_id,
            )
            filename = _media_label(meta.get("filename") or meta.get("name"), None)
            rows.append(
                _file_row(
                    mime_type=block.mime_type,
                    path=resolved,
                    label=filename or resolved,
                    filename=filename,
                )
            )
            continue
        if isinstance(block, FrozenAttachmentMetadata):
            resolved = _resolve_media_path(
                path=block.path or arg_path,
                attachment_id=block.attachment_id,
                thread_id=thread_id,
            )
            is_image = block.kind == "image" or (
                block.mime_type is not None and block.mime_type in IMAGE_MIME_TYPES
            )
            if is_image:
                if not resolved:
                    continue
                mime = block.mime_type or _mime_for_path(resolved)
                rows.append(
                    _image_row(
                        path=resolved,
                        mime_type=mime,
                        label=block.filename or resolved,
                    )
                )
            else:
                mime = block.mime_type or (
                    "application/pdf" if block.kind == "pdf" else "application/octet-stream"
                )
                rows.append(
                    _file_row(
                        mime_type=mime,
                        path=resolved,
                        label=block.filename or resolved,
                        filename=block.filename,
                    )
                )
    if rows:
        return rows

    if req.name not in _IMAGE_CAPABLE_TOOLS:
        return []

    if not arg_path or PurePosixPath(arg_path).suffix.lower() not in _MIME_BY_SUFFIX:
        return []
    return [_image_row(path=arg_path, mime_type=_mime_for_path(arg_path))]


def _tool_responses_by_id(messages: list[Message]) -> dict[str, ToolResponse]:
    out: dict[str, ToolResponse] = {}
    for msg in messages:
        for block in msg.content:
            if isinstance(block, ToolResponse) and block.id:
                out[block.id] = block
    return out


def _task_linkage_from_result(result_text: str) -> dict[str, str]:
    try:
        raw = json.loads(result_text)
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in _TASK_LINKAGE_KEYS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


def messages_to_wire(
    messages: list[Message],
    *,
    thread_id: str | None = None,
    include_anchors: bool = False,
) -> list[dict[str, Any]]:
    responses = _tool_responses_by_id(messages)
    summary_at = last_summary_index(messages) if include_anchors else None
    next_turn_at = _next_turn_indexes(messages) if include_anchors else []
    turn_at: int | None = None
    out: list[dict[str, Any]] = []

    def keeps_summary(end: int) -> bool:
        return summary_at is None or end > summary_at

    for index, msg in enumerate(messages):
        user_text = is_user_text_row(msg)
        if user_text:
            turn_at = index
        start = len(out)
        _append_wire_rows(out, msg, responses, thread_id=thread_id)
        if include_anchors and msg.row_id is not None:
            editable = user_text and keeps_summary(index)
            rewind_end = index + 1 if user_text else next_turn_at[index]
            flags = {
                "editable": editable,
                "restorable": editable and index > 0,
                "rewritable": turn_at is not None and keeps_summary(turn_at),
                "rewindable": keeps_summary(rewind_end),
            }
            for row in out[start:]:
                row["anchor"] = {"row_id": msg.row_id}
                row.update(flags)
    return out


def _next_turn_indexes(messages: list[Message]) -> list[int]:
    out = [len(messages)] * len(messages)
    for index in range(len(messages) - 2, -1, -1):
        following = messages[index + 1]
        out[index] = index + 1 if is_user_text_row(following) else out[index + 1]
    return out


def _append_wire_rows(
    out: list[dict[str, Any]],
    msg: Message,
    responses: dict[str, ToolResponse],
    *,
    thread_id: str | None,
) -> None:
    if msg.role == "user":
        text = text_from_message(msg)
        if text:
            out.append({"role": "user", "text": text})
        return
    if msg.role != "assistant":
        return

    thinking_parts: list[str] = []
    text_parts: list[str] = []
    tool_requests: list[ToolRequest] = []
    for block in msg.content:
        if isinstance(block, Thinking) and block.thinking.strip():
            thinking_parts.append(block.thinking.strip())
        elif isinstance(block, RedactedThinking):
            thinking_parts.append("(redacted thinking)")
        elif isinstance(block, Text) and block.text.strip():
            text_parts.append(block.text.strip())
        elif isinstance(block, ToolRequest):
            tool_requests.append(block)

    for thinking in thinking_parts:
        out.append({"role": "thinking", "text": thinking})

    text = "\n".join(text_parts).strip()
    if text:
        out.append({"role": "assistant", "text": text})

    for req in tool_requests:
        resp = responses.get(req.id)
        result_text = _text_from_blocks(resp.result, call_id=req.id) if resp is not None else ""
        error: str | None = None
        if resp is not None and resp.is_error:
            error = result_text or "tool error"
            result_text = ""
        row: dict[str, Any] = {
            "role": "tool",
            "text": tool_collapsed_title(req.name, req.name, dict(req.args)),
            "tool": req.name,
            "call_id": req.id,
            "args": truncate_wire_args(dict(req.args)),
        }
        if req.name == "task" and result_text:
            row.update(_task_linkage_from_result(result_text))
        if result_text:
            row["result"] = truncate_detail(result_text)
        if error:
            row["error"] = truncate_detail(error)
        out.append(row)
        if resp is not None and not resp.is_error:
            out.extend(_media_rows_for_tool_response(req, resp, thread_id=thread_id))
