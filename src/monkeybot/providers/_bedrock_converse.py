from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any, Literal

from monkeybot.core.attachments.text import filename_from_metadata
from monkeybot.core.llm.provider import (
    Done,
    Message,
    ProviderEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolInputDelta,
    UsageEvent,
)
from monkeybot.core.logging_utils import kv
from monkeybot.core.prompts.headings import is_system_context_update
from monkeybot.core.types.content_blocks import (
    ContentBlock,
    File,
    Image,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.providers._utils import (
    estimate_anthropic_input_tokens,
    iter_stream_with_param_retry,
    safe_parse_tool_args,
    split_leading_system,
    split_system_prompt_for_cache,
)
from monkeybot.providers.model_capabilities import (
    BEDROCK_GEO_PREFIXES,
    normalize_model,
    supports_param,
)
from monkeybot.providers.rejected_sampling import was_rejected
from monkeybot.providers.sampling import normalize_reasoning_effort

_log = logging.getLogger(__name__)

_EMPTY_TOOL_RESULT = "(no output)"
_UNSUPPORTED_FIELD_RE = re.compile(r"doesn't support the (\w+) field", re.IGNORECASE)
_CACHE_BLAME_RE = re.compile(r"cache\s*point|caching", re.IGNORECASE)
_SENTINEL = object()
_MAX_CONVERSE_CACHE_POINTS = 4
_CACHE_POINT_BLOCK: dict[str, Any] = {"cachePoint": {"type": "default"}}
_CACHEPOINT_UNSUPPORTED: set[str] = set()
_DOC_FORMATS = {
    "pdf": "pdf",
    "csv": "csv",
    "html": "html",
    "md": "md",
    "markdown": "md",
    "plain": "txt",
    "txt": "txt",
    "doc": "doc",
    "docx": "docx",
    "xls": "xls",
    "xlsx": "xlsx",
}


def _strip_bedrock_prefix(model: str) -> str:
    name = model.strip()
    if name.lower().startswith("bedrock/"):
        return name.split("/", 1)[1]
    return name


def bedrock_vendor(model: str) -> str:
    name = _strip_bedrock_prefix(model)
    if not name:
        return ""
    lower = name.lower()
    if lower.startswith("claude-") or lower.startswith("claude."):
        return "anthropic"
    if "/" in name:
        return name.split("/", 1)[0].lower()
    parts = name.split(".")
    if len(parts) >= 2 and parts[0].lower() in BEDROCK_GEO_PREFIXES:
        return parts[1].lower()
    return parts[0].lower()


def uses_anthropic_bedrock(model: str) -> bool:
    return bedrock_vendor(model) == "anthropic"


def converse_tools(tools: Sequence[ToolDef]) -> dict[str, Any] | None:
    if not tools:
        return None
    return {
        "tools": [
            {
                "toolSpec": {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": {"json": t.input_schema},
                }
            }
            for t in tools
        ]
    }


def _image_format(mime_type: str) -> str:
    subtype = mime_type.rsplit("/", 1)[-1].lower()
    if subtype in {"jpg", "jpeg"}:
        return "jpeg"
    if subtype in {"png", "gif", "webp"}:
        return subtype
    return "png"


def _document_format(mime_type: str) -> str:
    return _DOC_FORMATS.get(mime_type.rsplit("/", 1)[-1].lower(), "txt")


_CONVERSE_DOC_NAME_RE = re.compile(r"[^A-Za-z0-9 \-\(\)\[\]]")
_MAX_DOC_NAME_LEN = 200
_DEDUPE_SUFFIX_RESERVE = 10


def _sanitize_document_stem(raw: str) -> str:
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    cleaned = _CONVERSE_DOC_NAME_RE.sub("", stem).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "document"


class _DocumentNames:
    __slots__ = ("_used",)

    def __init__(self) -> None:
        self._used: set[str] = set()

    def next(self, block: File) -> str:
        meta = block.metadata or {}
        att_id = meta.get("attachment_id") or meta.get("attachmentId")
        fallback = att_id.strip() if isinstance(att_id, str) and att_id.strip() else "document"
        raw = filename_from_metadata(block.metadata, fallback=fallback)
        base = _sanitize_document_stem(raw)[: _MAX_DOC_NAME_LEN - _DEDUPE_SUFFIX_RESERVE]
        name = base
        suffix = 2
        while name in self._used:
            name = f"{base}-{suffix}"
            suffix += 1
        name = name[:_MAX_DOC_NAME_LEN]
        self._used.add(name)
        return name


def _document_block(block: File, *, names: _DocumentNames) -> dict[str, Any]:
    return {
        "document": {
            "format": _document_format(block.mime_type),
            "name": names.next(block),
            "source": {"bytes": base64.b64decode(block.data)},
        }
    }


def _image_block(block: Image) -> dict[str, Any]:
    return {
        "image": {
            "format": _image_format(block.mime_type),
            "source": {"bytes": base64.b64decode(block.data)},
        }
    }


def _tool_result_content(result: list[Any], *, names: _DocumentNames) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block in result:
        if isinstance(block, Text):
            out.append({"text": block.text})
        elif isinstance(block, Image):
            out.append(_image_block(block))
        elif isinstance(block, File):
            out.append(_document_block(block, names=names))
        else:
            raise ValueError(f"unsupported ToolResponse block for Converse: {type(block).__name__}")
    return out or [{"text": _EMPTY_TOOL_RESULT}]


def _converse_block(block: Any, *, names: _DocumentNames) -> dict[str, Any] | None:
    if isinstance(block, Thinking):
        inner: dict[str, Any] = {"text": block.thinking}
        if block.signature:
            inner["signature"] = block.signature
        return {"reasoningContent": {"reasoningText": inner}}
    if isinstance(block, RedactedThinking):
        _log.warning(
            "RedactedThinking omitted on Bedrock Converse path %s",
            kv(provider="bedrock"),
        )
        return None
    if isinstance(block, Text):
        return {"text": block.text}
    if isinstance(block, Image):
        return _image_block(block)
    if isinstance(block, File):
        return _document_block(block, names=names)
    if isinstance(block, ToolRequest):
        return {
            "toolUse": {
                "toolUseId": block.id,
                "name": block.name,
                "input": dict(block.args),
            }
        }
    if isinstance(block, ToolResponse):
        result: dict[str, Any] = {
            "toolUseId": block.id,
            "content": _tool_result_content(block.result, names=names),
        }
        if block.is_error:
            result["status"] = "error"
        return {"toolResult": result}
    raise ValueError(f"unsupported content block for Converse: {type(block).__name__}")


def messages_to_converse(messages: Sequence[Message]) -> tuple[str, list[dict[str, Any]]]:
    system, rest = split_leading_system(messages)
    doc_names = _DocumentNames()
    out: list[dict[str, Any]] = []
    for m in rest:
        if m.role not in ("user", "assistant"):
            raise ValueError(f"unsupported role for Converse messages: {m.role!r}")
        content: list[dict[str, Any]] = []
        for block in m.content:
            mapped = _converse_block(block, names=doc_names)
            if mapped is not None:
                content.append(mapped)
        if not content:
            continue
        if out and out[-1]["role"] == m.role:
            out[-1]["content"].extend(content)
        else:
            out.append({"role": m.role, "content": content})
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"text": "(continued)"}]})
    return system, out


def _copy_content_blocks(blocks: list[Any]) -> list[Any]:
    return [dict(b) if isinstance(b, dict) else b for b in blocks]


def _converse_system_blocks(
    system: str,
    *,
    cache_retention: Literal["none", "short", "long"],
) -> list[dict[str, Any]]:
    if cache_retention == "none":
        return [{"text": system}]
    stable, volatile = split_system_prompt_for_cache(system)
    if not stable.strip() or not volatile.strip():
        return [{"text": system}]
    return [{"text": stable}, {"text": volatile}]


def _cache_point_after_first_system_block(system: list[dict[str, Any]]) -> list[dict[str, Any]]:
    copied = _copy_content_blocks(system)
    if not copied:
        return copied
    return [copied[0], dict(_CACHE_POINT_BLOCK), *copied[1:]]


def _append_cache_point_to_tools(tool_config: dict[str, Any]) -> dict[str, Any]:
    tools = tool_config.get("tools")
    if not isinstance(tools, list) or not tools:
        return dict(tool_config)
    return {
        **tool_config,
        "tools": _copy_content_blocks(tools) + [dict(_CACHE_POINT_BLOCK)],
    }


def _converse_block_is_context_tail(block: object) -> bool:
    if not isinstance(block, dict):
        return False
    text = block.get("text")
    return isinstance(text, str) and is_system_context_update(text)


def _cache_point_before_tail(content: list[Any]) -> list[Any] | None:
    split = len(content)
    while split > 0 and _converse_block_is_context_tail(content[split - 1]):
        split -= 1
    if split == 0 and content:
        return None
    return [*content[:split], dict(_CACHE_POINT_BLOCK), *content[split:]]


def _append_cache_points_to_last_user_messages(
    messages: list[dict[str, Any]],
    *,
    max_points: int,
) -> list[dict[str, Any]]:
    if max_points < 1:
        return [
            dict(m, content=_copy_content_blocks(list(m.get("content") or []))) for m in messages
        ]
    pending: list[int] = []
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") != "user":
            continue
        content = list(messages[index].get("content") or [])
        if content and all(_converse_block_is_context_tail(block) for block in content):
            continue
        pending.append(index)
        if len(pending) >= max_points:
            break
    targets = set(pending)
    out: list[dict[str, Any]] = []
    for index, msg in enumerate(messages):
        content = _copy_content_blocks(list(msg.get("content") or []))
        if index in targets:
            placed = _cache_point_before_tail(content)
            content = content if placed is None else placed
        out.append({"role": msg["role"], "content": content})
    return out


def _apply_cache_points(kwargs: dict[str, Any]) -> dict[str, Any]:
    out = dict(kwargs)
    budget = _MAX_CONVERSE_CACHE_POINTS

    system = out.get("system")
    if isinstance(system, list) and system and budget > 0:
        out["system"] = _cache_point_after_first_system_block(system)
        budget -= 1

    tool_config = out.get("toolConfig")
    if isinstance(tool_config, dict) and budget > 0:
        tools = tool_config.get("tools")
        if isinstance(tools, list) and tools:
            out["toolConfig"] = _append_cache_point_to_tools(tool_config)
            budget -= 1

    messages = out.get("messages")
    if isinstance(messages, list) and budget > 0:
        out["messages"] = _append_cache_points_to_last_user_messages(messages, max_points=budget)

    return out


def _strip_cache_points(kwargs: dict[str, Any]) -> bool:
    removed = False

    system = kwargs.get("system")
    if isinstance(system, list):
        filtered = [b for b in system if not (isinstance(b, dict) and "cachePoint" in b)]
        if len(filtered) != len(system):
            removed = True
            kwargs["system"] = filtered

    tool_config = kwargs.get("toolConfig")
    if isinstance(tool_config, dict):
        tools = tool_config.get("tools")
        if isinstance(tools, list):
            filtered_tools = [t for t in tools if not (isinstance(t, dict) and "cachePoint" in t)]
            if len(filtered_tools) != len(tools):
                removed = True
                kwargs["toolConfig"] = {**tool_config, "tools": filtered_tools}

    messages = kwargs.get("messages")
    if isinstance(messages, list):
        new_messages: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                new_messages.append(msg)
                continue
            content = msg.get("content")
            if isinstance(content, list):
                filtered_content = [
                    b for b in content if not (isinstance(b, dict) and "cachePoint" in b)
                ]
                if len(filtered_content) != len(content):
                    removed = True
                    new_messages.append({**msg, "content": filtered_content})
                    continue
            new_messages.append(dict(msg))
        kwargs["messages"] = new_messages

    return removed


def _exc_blames_cache(exc: BaseException) -> bool:
    if "validation" not in type(exc).__name__.lower():
        return False
    return _CACHE_BLAME_RE.search(str(exc)) is not None


_EFFORT_TO_ANTHROPIC_BUDGET: dict[str, int] = {
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "max": 32768,
}


def _effort_for_thinking_budget(thinking_budget: int | None) -> str | None:
    if thinking_budget is None or thinking_budget < 0:
        return None
    if thinking_budget == 0:
        return "none"
    if thinking_budget <= 2048:
        return "low"
    if thinking_budget <= 8192:
        return "medium"
    return "high"


def _normalize_standard_effort(effort: str | None) -> str | None:
    if effort is None:
        return None
    if effort == "minimal":
        return "low"
    if effort == "max":
        return "high"
    if effort in {"low", "medium", "high"}:
        return effort
    return None


def _converse_reasoning_fields(
    *,
    model: str,
    max_tokens: int,
    thinking_budget: int | None,
    reasoning_effort: str | None,
) -> tuple[dict[str, Any], bool]:
    effort = normalize_reasoning_effort(reasoning_effort)
    if effort is None and thinking_budget is None:
        return {}, False
    effective_effort = (
        effort if effort is not None else _effort_for_thinking_budget(thinking_budget)
    )
    vendor = bedrock_vendor(model)
    norm = normalize_model(model).lower()

    if vendor == "anthropic":
        if effective_effort == "none" or thinking_budget == 0:
            return {"thinking": {"type": "disabled"}}, False
        if (
            thinking_budget is not None
            and thinking_budget > 0
            and supports_param(model, "thinking")
        ):
            if max_tokens <= 1024:
                return {}, False
            budget = max(1024, min(thinking_budget, max_tokens - 1))
            return {"thinking": {"type": "enabled", "budget_tokens": budget}}, True
        if effective_effort in {"low", "medium", "high", "max"}:
            if not supports_param(model, "thinking"):
                return {
                    "thinking": {"type": "adaptive"},
                    "output_config": {"effort": effective_effort},
                }, True
            if max_tokens <= 1024:
                return {}, False
            budget = max(1024, min(_EFFORT_TO_ANTHROPIC_BUDGET[effective_effort], max_tokens - 1))
            return {"thinking": {"type": "enabled", "budget_tokens": budget}}, True
        return {}, False

    if vendor == "amazon" and "nova-2" in norm:
        if effective_effort == "none":
            return {"reasoningConfig": {"type": "disabled"}}, False
        mapped = _normalize_standard_effort(effective_effort)
        if mapped is not None:
            return {
                "reasoningConfig": {"type": "enabled", "maxReasoningEffort": mapped}
            }, mapped == "high"
        return {}, False

    if vendor == "openai":
        mapped = _normalize_standard_effort(effective_effort)
        if mapped is not None:
            return {"reasoning_effort": mapped}, False
        return {}, False

    if (vendor == "qwen" and "qwen3" in norm) or (vendor == "deepseek" and "v3" in norm):
        mapped = _normalize_standard_effort(effective_effort)
        if mapped is not None:
            return {"reasoning_config": mapped}, False
        return {}, False

    return {}, False


def converse_request_kwargs(
    *,
    model: str,
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
    max_tokens: int,
    temperature: float,
    cache_retention: Literal["none", "short", "long"] = "short",
    thinking_budget: int | None = None,
    reasoning_effort: str | None = None,
    provider: str = "bedrock",
) -> dict[str, Any]:
    system, converse_msgs = messages_to_converse(messages)
    extra_fields: dict[str, Any] = {}
    drop_temperature = False
    if not was_rejected(provider, model, "additionalModelRequestFields"):
        extra_fields, drop_temperature = _converse_reasoning_fields(
            model=model,
            max_tokens=max_tokens,
            thinking_budget=thinking_budget,
            reasoning_effort=reasoning_effort,
        )
    inference: dict[str, Any] = {"maxTokens": max_tokens}
    if not drop_temperature and supports_param(model, "temperature"):
        inference["temperature"] = temperature
    kwargs: dict[str, Any] = {
        "modelId": _strip_bedrock_prefix(model),
        "messages": converse_msgs,
        "inferenceConfig": inference,
    }
    if extra_fields:
        kwargs["additionalModelRequestFields"] = extra_fields
    if system:
        kwargs["system"] = _converse_system_blocks(system, cache_retention=cache_retention)
    tool_config = converse_tools(tools)
    if tool_config is not None:
        kwargs["toolConfig"] = tool_config
    if cache_retention != "none":
        kwargs = _apply_cache_points(kwargs)
    return kwargs


def _copy_stream_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    out = dict(kwargs)
    infer = out.get("inferenceConfig")
    if isinstance(infer, dict):
        out["inferenceConfig"] = dict(infer)
    extra = out.get("additionalModelRequestFields")
    if isinstance(extra, dict):
        out["additionalModelRequestFields"] = dict(extra)
    return out


def _strip_unsupported_inference(kwargs: dict[str, Any], exc: Exception) -> list[str]:
    text = str(exc)
    text_lower = text.lower()
    dropped: list[str] = []
    extra = kwargs.get("additionalModelRequestFields")
    if isinstance(extra, dict) and (
        "additionalmodelrequestfields" in text_lower
        or any(key.lower() in text_lower for key in extra)
    ):
        del kwargs["additionalModelRequestFields"]
        dropped.append("additionalModelRequestFields")
    match = _UNSUPPORTED_FIELD_RE.search(text)
    if match:
        field = match.group(1)
        infer = kwargs.get("inferenceConfig")
        if isinstance(infer, dict):
            for key in infer:
                if key.lower() == field.lower():
                    updated = dict(infer)
                    del updated[key]
                    kwargs["inferenceConfig"] = updated
                    dropped.append(key)
                    break
    return dropped


def _tool_input_fragment(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    return json.dumps(raw, ensure_ascii=False)


def _reasoning_delta(delta: dict[str, Any]) -> ThinkingDelta | None:
    rc = delta.get("reasoningContent")
    if not isinstance(rc, dict):
        return None
    if rc.get("redactedContent") is not None:
        _log.warning(
            "converse redactedContent delta omitted %s",
            kv(provider="bedrock"),
        )
        return None
    text = rc.get("text") or ""
    signature = rc.get("signature")
    if not text and not signature:
        return None
    return ThinkingDelta(text=str(text) if text else "", signature=signature)


class _ToolBuf:
    __slots__ = ("call_id", "name", "buf")

    def __init__(self, call_id: str, name: str) -> None:
        self.call_id = call_id
        self.name = name
        self.buf = ""


async def _aiter_sync(sync_iterable: Any) -> AsyncIterator[Any]:
    it = iter(sync_iterable)
    while True:
        item = await asyncio.to_thread(next, it, _SENTINEL)
        if item is _SENTINEL:
            break
        yield item


async def _close_event_stream(stream: Any) -> None:
    close = getattr(stream, "close", None)
    if callable(close):
        await asyncio.to_thread(close)


def _on_content_block_delta(
    delta_ev: Any,
    tools: dict[int, _ToolBuf],
) -> Iterator[ProviderEvent]:
    if not isinstance(delta_ev, dict):
        _log.warning(
            "unexpected converse stream event %s",
            kv(kind="contentBlockDelta", type=type(delta_ev).__name__),
        )
        return
    idx = int(delta_ev.get("contentBlockIndex") or 0)
    delta = delta_ev.get("delta") or {}
    if not isinstance(delta, dict):
        _log.warning(
            "unexpected converse stream event %s",
            kv(kind="contentBlockDelta.delta", type=type(delta).__name__),
        )
        return
    text = delta.get("text")
    if text:
        yield TextDelta(text=text)
    thinking = _reasoning_delta(delta)
    if thinking is not None:
        yield thinking
    tool_delta = delta.get("toolUse")
    if isinstance(tool_delta, dict):
        buf = tools.get(idx)
        fragment = _tool_input_fragment(tool_delta.get("input"))
        if buf is not None and fragment:
            buf.buf += fragment
            yield ToolInputDelta(call_id=buf.call_id, name=buf.name, delta=fragment)


def _emit_buffered_tool(
    buf: _ToolBuf,
    *,
    provider: str,
    truncated: bool,
) -> Iterator[ProviderEvent]:
    if not buf.call_id and not buf.name and not buf.buf:
        return
    if not buf.call_id:
        _log.warning(
            "converse toolUse missing toolUseId %s",
            kv(provider=provider, name=buf.name),
        )
    args, parse_error = safe_parse_tool_args(
        buf.buf,
        call_id=buf.call_id,
        tool_name=buf.name,
        provider=provider,
    )
    if truncated and parse_error is None:
        parse_error = "truncated"
    yield ToolCall(call_id=buf.call_id, name=buf.name, args=args, parse_error=parse_error)


def _on_content_block_stop(
    stop_ev: Any,
    tools: dict[int, _ToolBuf],
    *,
    provider: str,
) -> Iterator[ProviderEvent]:
    idx = int(stop_ev.get("contentBlockIndex") or 0) if isinstance(stop_ev, dict) else 0
    buf = tools.pop(idx, None)
    if buf is None:
        return
    yield from _emit_buffered_tool(buf, provider=provider, truncated=False)


def _flush_buffered_tools(
    tools: dict[int, _ToolBuf],
    *,
    provider: str,
) -> Iterator[ProviderEvent]:
    for idx in sorted(tools):
        yield from _emit_buffered_tool(tools[idx], provider=provider, truncated=True)
    tools.clear()


def _on_content_block_start(
    start_ev: Any,
    tools: dict[int, _ToolBuf],
    *,
    provider: str,
) -> None:
    if not isinstance(start_ev, dict):
        _log.warning(
            "unexpected converse stream event %s",
            kv(kind="contentBlockStart", type=type(start_ev).__name__),
        )
        return
    start = start_ev.get("start") or {}
    tool_use = start.get("toolUse") if isinstance(start, dict) else None
    if not isinstance(tool_use, dict):
        return
    idx = int(start_ev.get("contentBlockIndex") or 0)
    call_id = str(tool_use.get("toolUseId") or "")
    name = str(tool_use.get("name") or "")
    if not call_id:
        _log.warning(
            "converse toolUse missing toolUseId %s",
            kv(provider=provider, name=name),
        )
    tools[idx] = _ToolBuf(call_id, name)


async def _iter_converse_events(
    stream: Any,
    *,
    provider: str,
) -> AsyncIterator[ProviderEvent]:
    tools: dict[int, _ToolBuf] = {}
    input_tokens = output_tokens = cache_read = cache_creation = 0
    stop_reason: str | None = None
    async for event in _aiter_sync(stream):
        if not isinstance(event, dict):
            _log.warning(
                "unexpected converse stream event %s",
                kv(kind="event", type=type(event).__name__),
            )
            continue
        if "contentBlockStart" in event:
            _on_content_block_start(event["contentBlockStart"], tools, provider=provider)
        elif "contentBlockDelta" in event:
            for item in _on_content_block_delta(event["contentBlockDelta"], tools):
                yield item
        elif "contentBlockStop" in event:
            for item in _on_content_block_stop(event["contentBlockStop"], tools, provider=provider):
                yield item
        elif "messageStop" in event:
            sr = (event["messageStop"] or {}).get("stopReason")
            if sr:
                stop_reason = str(sr)
        elif "metadata" in event:
            usage = (event["metadata"] or {}).get("usage") or {}
            input_tokens = int(usage.get("inputTokens") or 0)
            output_tokens = int(usage.get("outputTokens") or 0)
            cache_read = int(usage.get("cacheReadInputTokens") or 0)
            cache_creation = int(usage.get("cacheWriteInputTokens") or 0)
    if tools:
        _log.warning(
            "converse stream ended with buffered toolUse %s",
            kv(provider=provider, n_tools=len(tools)),
        )
        for item in _flush_buffered_tools(tools, provider=provider):
            yield item
    yield UsageEvent(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        cached_tokens=cache_read + cache_creation,
    )
    yield Done(truncated=stop_reason == "max_tokens")


async def _stream_converse_once(
    client: Any,
    kwargs: dict[str, Any],
    *,
    provider: str,
) -> AsyncIterator[ProviderEvent]:
    response = await asyncio.to_thread(client.converse_stream, **kwargs)
    stream = response["stream"]
    try:
        async for event in _iter_converse_events(stream, provider=provider):
            yield event
    finally:
        await _close_event_stream(stream)


async def iter_converse_stream(
    client: Any,
    stream_kwargs: dict[str, Any],
    *,
    provider: str,
    error_message: str,
    n_messages: int | None = None,
    n_tools: int | None = None,
) -> AsyncIterator[ProviderEvent]:
    kwargs = _copy_stream_kwargs(stream_kwargs)
    model_id = str(kwargs.get("modelId") or "")
    if model_id in _CACHEPOINT_UNSUPPORTED:
        _strip_cache_points(kwargs)

    async def _run_param_retry() -> AsyncIterator[ProviderEvent]:
        async for event in iter_stream_with_param_retry(
            lambda kw: _stream_converse_once(client, kw, provider=provider),
            kwargs,
            strip_rejected=_strip_unsupported_inference,
            max_attempts=3,
            provider=provider,
            error_message=error_message,
            model=kwargs.get("modelId"),
            n_messages=n_messages,
            n_tools=n_tools,
            retry_message="converse stream rejected params, retrying without them %s",
        ):
            yield event

    started = False
    try:
        async for event in _run_param_retry():
            started = True
            yield event
    except Exception as exc:
        if started or not _exc_blames_cache(exc):
            raise
        if not _strip_cache_points(kwargs):
            raise
        if model_id and model_id not in _CACHEPOINT_UNSUPPORTED:
            _log.warning(
                "converse cachePoint rejected, retrying without caching %s",
                kv(provider=provider, model=model_id),
            )
        if model_id:
            _CACHEPOINT_UNSUPPORTED.add(model_id)
        async for event in _run_param_retry():
            yield event


def _estimate_block(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, Text):
        return {"text": block.text}
    if isinstance(block, Thinking):
        return {"thinking": block.thinking}
    if isinstance(block, RedactedThinking):
        return {"redactedThinking": {"chars": len(block.data)}}
    if isinstance(block, Image):
        return {"type": "image"}
    if isinstance(block, File):
        return {"file": block.mime_type, "chars": len(block.data)}
    if isinstance(block, ToolRequest):
        return {"toolRequest": {"id": block.id, "name": block.name, "args": dict(block.args)}}
    if isinstance(block, ToolResponse):
        return {
            "toolResponse": {
                "id": block.id,
                "result": [_estimate_block(b) for b in block.result],
            }
        }
    return {"type": type(block).__name__}


def estimate_converse_input_tokens(
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
) -> int:
    system, rest = split_leading_system(messages)
    serializable = [
        {"role": m.role, "content": [_estimate_block(b) for b in m.content]} for m in rest
    ]
    tool_defs = [t.to_model_schema() for t in tools] if tools else None
    return estimate_anthropic_input_tokens(
        system=system,
        messages=serializable,
        tools=tool_defs,
    )
