from __future__ import annotations

import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, Literal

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
from monkeybot.core.prompts.headings import VOLATILE_SECTION_MARKERS, is_system_context_update
from monkeybot.core.types.content_blocks import (
    IMAGE_TOKEN_ESTIMATE,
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
from monkeybot.providers.model_capabilities import supports_param
from monkeybot.providers.pricing import estimate_cost
from monkeybot.providers.rejected_sampling import (
    blames_sampling_param,
    is_status_400,
    omit_known_rejected,
    remember_rejected_sampling,
    was_rejected,
)
from monkeybot.providers.sampling import REASONING_EFFORT_NONE, normalize_reasoning_effort

_log = logging.getLogger(__name__)


def safe_parse_tool_args(
    raw: str,
    *,
    call_id: str,
    tool_name: str,
    provider: str,
) -> tuple[dict[str, object], str | None]:
    text = (raw or "").strip()
    if not text:
        return {}, None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        action = "malformed_tool_args"
        error = f"malformed tool args JSON: {exc}"
    else:
        if isinstance(parsed, dict):
            return parsed, None
        action = "non_object_tool_args"
        error = f"tool args must be a JSON object, got {type(parsed).__name__}"
    _log.warning(
        "stream_parse_repair %s",
        kv(
            action=action,
            call_id=call_id,
            tool_name=tool_name,
            provider=provider,
        ),
    )
    return {}, error


def anthropic_tool_defs(tools: Sequence[Any]) -> list[dict[str, Any]]:
    return [t.to_model_schema() for t in tools]


def split_leading_system(messages: Sequence[Message]) -> tuple[str, list[Message]]:
    msgs = list(messages)
    if not msgs or msgs[0].role != "system":
        return "", msgs
    system = "\n\n".join(b.text for b in msgs[0].content if isinstance(b, Text))
    return system, msgs[1:]


async def count_anthropic_input_tokens(
    client: Any,
    *,
    anthropic_module: Any,
    model: str,
    system: str,
    messages: Sequence[dict[str, Any]],
    tools: Sequence[dict[str, Any]] | None,
) -> int:
    resp = await client.messages.count_tokens(
        model=model,
        system=system or anthropic_module.NOT_GIVEN,
        messages=messages,
        tools=tools if tools else anthropic_module.NOT_GIVEN,
    )
    return int(resp.input_tokens)


_STRIPPABLE_PARAMS = ("temperature", "thinking", "output_config")


def suppress_thinking_for_auxiliary_call(
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
) -> bool:
    if tools:
        return False
    if len(messages) != 2 or messages[0].role != "system":
        return False
    sys_txt = "".join(b.text for b in messages[0].content if isinstance(b, Text))
    markers = (
        "You narrow context for another assistant",
        "You compress prior agent conversation turns",
        "Output exactly the Markdown structure shown inside <template>",
    )
    return any(marker in sys_txt for marker in markers)


def anthropic_sampling_kwargs(
    *,
    model: str,
    temperature: float,
    thinking_budget: int | None,
    reasoning_effort: str | None,
    provider: str = "",
) -> dict[str, Any]:
    effort = normalize_reasoning_effort(reasoning_effort) or ""
    explicitly_off = effort == REASONING_EFFORT_NONE
    visible_thinking = {"type": "adaptive", "display": "summarized"}
    if explicitly_off:
        effort = ""
        thinking_budget = None
    if effort and (
        was_rejected(provider, model, "output_config", {"effort": effort})
        or was_rejected(provider, model, "thinking", visible_thinking)
        or was_rejected(provider, model, "thinking", {"type": "adaptive"})
    ):
        effort = ""
    if effort:
        return {
            "thinking": visible_thinking,
            "output_config": {"effort": effort},
        }
    kwargs: dict[str, Any] = {}
    if supports_param(model, "temperature"):
        kwargs["temperature"] = temperature
    if thinking_budget is not None and thinking_budget > 0 and supports_param(model, "thinking"):
        kwargs["thinking"] = {
            "type": "enabled",
            "budget_tokens": thinking_budget,
        }
        if supports_param(model, "temperature"):
            kwargs["temperature"] = 1
    elif (
        not explicitly_off
        and not supports_param(model, "thinking")
        and not (
            was_rejected(provider, model, "thinking", visible_thinking)
            or was_rejected(provider, model, "thinking", {"type": "adaptive"})
        )
    ):
        kwargs["thinking"] = visible_thinking
    return kwargs


_UNEXPECTED_KWARG = re.compile(r"unexpected keyword argument '([^']+)'")


def _kwargs_accepted_by(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return kwargs
    accepted = sig.parameters
    return {k: v for k, v in kwargs.items() if k in accepted}


def _strip_rejected_params(kwargs: dict[str, Any], exc: Exception) -> list[str]:
    if isinstance(exc, TypeError):
        match = _UNEXPECTED_KWARG.search(str(exc))
        if match:
            param = match.group(1)
            if param in kwargs:
                del kwargs[param]
                return [param]
            return []
    if not is_status_400(exc):
        return []
    msg = str(exc)
    dropped = [p for p in _STRIPPABLE_PARAMS if p in kwargs and blames_sampling_param(msg, p)]
    for p in dropped:
        del kwargs[p]
    return dropped


async def iter_stream_with_param_retry(
    stream_once: Callable[[dict[str, Any]], AsyncIterator[ProviderEvent]],
    kwargs: dict[str, Any],
    *,
    strip_rejected: Callable[[dict[str, Any], Exception], list[str]],
    max_attempts: int,
    provider: str,
    error_message: str,
    model: object,
    n_messages: int | None = None,
    n_tools: int | None = None,
    retry_message: str,
) -> AsyncIterator[ProviderEvent]:
    last_exc: Exception | None = None
    for _attempt in range(max_attempts):
        started = False
        try:
            async for event in stream_once(kwargs):
                started = True
                yield event
            return
        except Exception as exc:
            last_exc = exc
            if not started:
                sent = dict(kwargs)
                dropped = strip_rejected(kwargs, exc)
                if dropped:
                    remember_rejected_sampling(
                        provider,
                        str(model or ""),
                        {name: sent.get(name) for name in dropped},
                    )
                    _log.warning(
                        retry_message,
                        kv(provider=provider, model=model, dropped=dropped),
                    )
                    continue
            _log.warning(
                error_message,
                kv(
                    provider=provider,
                    model=model,
                    n_messages=n_messages,
                    n_tools=n_tools,
                ),
                exc_info=True,
            )
            raise
    raise RuntimeError(
        f"{provider} stream exhausted {max_attempts} attempts without emitting events"
    ) from last_exc


async def iter_anthropic_sdk_stream(
    client: Any,
    stream_kwargs: dict[str, Any],
    *,
    provider: str,
    error_message: str,
    n_messages: int | None = None,
    n_tools: int | None = None,
    fallback_temperature: float | None = None,
) -> AsyncIterator[ProviderEvent]:
    kwargs = dict(stream_kwargs)
    model = str(kwargs.get("model") or "")
    omit_known_rejected(provider, model, kwargs)

    def strip_rejected(kw: dict[str, Any], exc: Exception) -> list[str]:
        dropped = _strip_rejected_params(kw, exc)
        if (
            fallback_temperature is not None
            and {"thinking", "output_config"} & set(dropped)
            and not {"thinking", "output_config", "temperature"} & kw.keys()
            and supports_param(model, "temperature")
            and not was_rejected(provider, model, "temperature", fallback_temperature)
        ):
            kw["temperature"] = fallback_temperature
        return dropped

    async for event in iter_stream_with_param_retry(
        lambda kw: _stream_anthropic_once(client, kw, provider=provider),
        kwargs,
        strip_rejected=strip_rejected,
        max_attempts=len(_STRIPPABLE_PARAMS) + 1,
        provider=provider,
        error_message=error_message,
        model=kwargs.get("model"),
        n_messages=n_messages,
        n_tools=n_tools,
        retry_message="anthropic stream rejected params, retrying without them %s",
    ):
        yield event


async def _stream_anthropic_once(
    client: Any,
    stream_kwargs: dict[str, Any],
    *,
    provider: str,
) -> AsyncIterator[ProviderEvent]:
    tool_input_buf = ""
    tool_id = ""
    tool_name = ""
    input_tokens = 0
    output_tokens = 0
    cache_read = 0
    cache_creation = 0
    stop_reason: str | None = None

    stream_kwargs = _kwargs_accepted_by(client.messages.stream, stream_kwargs)
    async with client.messages.stream(**stream_kwargs) as stream:
        async for event in stream:
            match event.type:
                case "content_block_start":
                    if event.content_block.type == "tool_use":
                        tool_id = event.content_block.id
                        tool_name = event.content_block.name
                        tool_input_buf = ""
                case "content_block_delta":
                    if event.delta.type == "text_delta":
                        yield TextDelta(text=event.delta.text)
                    elif event.delta.type == "thinking_delta":
                        thought = getattr(event.delta, "thinking", None) or ""
                        if thought:
                            yield ThinkingDelta(text=thought)
                    elif event.delta.type == "signature_delta":
                        sig = getattr(event.delta, "signature", None) or ""
                        if sig:
                            yield ThinkingDelta(text="", signature=sig)
                    elif event.delta.type == "input_json_delta":
                        partial = event.delta.partial_json
                        tool_input_buf += partial
                        if tool_id and partial:
                            yield ToolInputDelta(
                                call_id=tool_id,
                                name=tool_name,
                                delta=partial,
                            )
                case "content_block_stop":
                    if tool_id:
                        args, parse_error = safe_parse_tool_args(
                            tool_input_buf,
                            call_id=tool_id,
                            tool_name=tool_name,
                            provider=provider,
                        )
                        yield ToolCall(
                            call_id=tool_id,
                            name=tool_name,
                            args=args,
                            parse_error=parse_error,
                        )
                        tool_id = tool_name = tool_input_buf = ""
                case "message_delta":
                    delta = getattr(event, "delta", None)
                    sr = getattr(delta, "stop_reason", None) if delta is not None else None
                    if sr:
                        stop_reason = str(sr)
                    if hasattr(event, "usage"):
                        output_tokens = int(getattr(event.usage, "output_tokens", 0) or 0)
                        read = int(getattr(event.usage, "cache_read_input_tokens", 0) or 0)
                        created = int(getattr(event.usage, "cache_creation_input_tokens", 0) or 0)
                        if read:
                            cache_read = read
                        if created:
                            cache_creation = created
                case "message_start":
                    if hasattr(event, "message") and event.message.usage:
                        usage = event.message.usage
                        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
                        cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
                        cache_creation = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)

    yield UsageEvent(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        cached_tokens=cache_read + cache_creation,
    )
    yield Done(truncated=stop_reason == "max_tokens")


def _anthropic_tool_result_content(result: list[ContentBlock]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block in result:
        if isinstance(block, Text):
            out.append({"type": "text", "text": block.text})
        elif isinstance(block, Image):
            out.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": block.mime_type,
                        "data": block.data,
                    },
                }
            )
        elif isinstance(block, File):
            out.append(
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": block.mime_type,
                        "data": block.data,
                    },
                }
            )
        else:
            raise ValueError(
                f"unsupported ToolResponse block for Anthropic: {type(block).__name__}"
            )
    return out


def _anthropic_user_block(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, Text):
        return {"type": "text", "text": block.text}
    if isinstance(block, Image):
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": block.mime_type,
                "data": block.data,
            },
        }
    if isinstance(block, File):
        return {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": block.mime_type,
                "data": block.data,
            },
        }
    if isinstance(block, ToolResponse):
        return {
            "type": "tool_result",
            "tool_use_id": block.id,
            "content": _anthropic_tool_result_content(block.result),
        }
    raise ValueError(f"unsupported user content block for Anthropic: {type(block).__name__}")


def _anthropic_assistant_block(block: ContentBlock) -> dict[str, Any]:
    if isinstance(block, Text):
        return {"type": "text", "text": block.text}
    if isinstance(block, ToolRequest):
        return {
            "type": "tool_use",
            "id": block.id,
            "name": block.name,
            "input": dict(block.args),
        }
    if isinstance(block, Thinking):
        return {
            "type": "thinking",
            "thinking": block.thinking,
            "signature": block.signature,
        }
    if isinstance(block, RedactedThinking):
        return {"type": "redacted_thinking", "data": block.data}
    raise ValueError(f"unsupported assistant content block for Anthropic: {type(block).__name__}")


_VOLATILE_SYSTEM_MARKERS = VOLATILE_SECTION_MARKERS


def split_system_prompt_for_cache(system: str) -> tuple[str, str]:
    split_at = len(system)
    for marker in _VOLATILE_SYSTEM_MARKERS:
        idx = system.find(marker)
        if idx != -1:
            split_at = min(split_at, idx)
    if split_at >= len(system):
        return system, ""
    return system[:split_at], system[split_at:]


def anthropic_cache_control(
    cache_retention: Literal["none", "short", "long"],
) -> dict[str, Any] | None:
    if cache_retention == "none":
        return None
    if cache_retention == "long":
        return {"type": "ephemeral", "ttl": "1h"}
    return {"type": "ephemeral"}


def build_cached_system_blocks(
    system: str,
    *,
    cache_retention: Literal["none", "short", "long"] = "short",
) -> list[dict[str, Any]]:
    stable, volatile = split_system_prompt_for_cache(system)
    control = anthropic_cache_control(cache_retention)
    if control is None:
        if not volatile.strip():
            return [{"type": "text", "text": system}]
        blocks: list[dict[str, Any]] = [{"type": "text", "text": stable}]
        if volatile:
            blocks.append({"type": "text", "text": volatile})
        return blocks
    if not volatile.strip():
        return [{"type": "text", "text": system, "cache_control": control}]
    blocks = [
        {"type": "text", "text": stable, "cache_control": control},
    ]
    if volatile:
        blocks.append({"type": "text", "text": volatile})
    return blocks


def mark_last_tool_cached(
    tools: list[dict[str, Any]],
    *,
    cache_retention: Literal["none", "short", "long"] = "short",
) -> list[dict[str, Any]]:
    control = anthropic_cache_control(cache_retention)
    if not tools or control is None:
        return tools
    marked_last = {**tools[-1], "cache_control": control}
    return [*tools[:-1], marked_last]


def _block_is_context_tail(block: object) -> bool:
    if isinstance(block, str):
        return is_system_context_update(block)
    if not isinstance(block, dict):
        return False
    text = block.get("text")
    if not isinstance(text, str):
        return False
    kind = block.get("type")
    if kind not in (None, "text"):
        return False
    return is_system_context_update(text)


def _mark_message_before_tail(
    message: dict[str, Any],
    *,
    control: dict[str, Any],
) -> dict[str, Any] | None:
    content = message.get("content")
    if isinstance(content, str):
        if _block_is_context_tail(content):
            return None
        return {
            **message,
            "content": [{"type": "text", "text": content, "cache_control": control}],
        }
    if not isinstance(content, list) or not content:
        return dict(message)
    blocks = [dict(b) if isinstance(b, dict) else b for b in content]
    target: int | None = None
    for index in range(len(blocks) - 1, -1, -1):
        if not _block_is_context_tail(blocks[index]):
            target = index
            break
    if target is None:
        return None
    chosen = blocks[target]
    if isinstance(chosen, dict):
        blocks[target] = {**chosen, "cache_control": control}
    return {**message, "content": blocks}


def mark_conversation_cache_breakpoints(
    messages: list[dict[str, Any]],
    *,
    cache_retention: Literal["none", "short", "long"] = "short",
    max_breakpoints: int = 2,
) -> list[dict[str, Any]]:
    if not messages or cache_retention == "none" or max_breakpoints < 1:
        return list(messages)
    control = anthropic_cache_control(cache_retention)
    if control is None:
        return list(messages)

    out = [dict(m) for m in messages]
    marked = 0
    for idx in range(len(out) - 1, -1, -1):
        if marked >= max_breakpoints:
            break
        updated = _mark_message_before_tail(out[idx], control=control)
        if updated is None:
            continue
        out[idx] = updated
        marked += 1
    return out


def prepare_anthropic_cached_payload(
    *,
    system: str,
    messages: Sequence[Message],
    tools: Sequence[Any],
    cache_retention: Literal["none", "short", "long"],
    not_given: Any,
    conversation_breakpoints: int = 2,
) -> tuple[Any, list[dict[str, Any]], Any]:
    converted_messages = mark_conversation_cache_breakpoints(
        build_anthropic_messages(messages),
        cache_retention=cache_retention,
        max_breakpoints=conversation_breakpoints,
    )
    converted_tools = anthropic_tool_defs(tools) if tools else None
    system_param: Any = (
        build_cached_system_blocks(system, cache_retention=cache_retention) if system else not_given
    )
    tools_param: Any = (
        mark_last_tool_cached(converted_tools, cache_retention=cache_retention)
        if converted_tools
        else not_given
    )
    return system_param, converted_messages, tools_param


def build_anthropic_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        role = getattr(m, "role", None)
        if role == "tool":
            raise ValueError('disallowed role "tool"; use user messages with ToolResponse blocks')
        if role not in ("user", "assistant"):
            raise ValueError(f"unsupported role for Anthropic messages: {role!r}")

        blocks = list(m.content)

        if role == "user":
            if len(blocks) == 1 and isinstance(blocks[0], Text):
                out.append({"role": "user", "content": blocks[0].text})
                continue
            out.append(
                {
                    "role": "user",
                    "content": [_anthropic_user_block(b) for b in blocks],
                }
            )
            continue

        if len(blocks) == 1 and isinstance(blocks[0], Text):
            out.append({"role": "assistant", "content": blocks[0].text})
            continue
        out.append(
            {
                "role": "assistant",
                "content": [_anthropic_assistant_block(b) for b in blocks],
            }
        )
    return out


_ESTIMATE_CHARS_PER_TOKEN = 3.0
_estimate_correction: float = 1.0


def note_anthropic_token_estimate_observation(*, estimated: int, actual: int) -> None:
    global _estimate_correction
    if estimated < 1 or actual < 1:
        return
    ratio = actual / estimated
    ratio = max(0.5, min(ratio, 4.0))
    _estimate_correction = (0.7 * _estimate_correction) + (0.3 * ratio)


def reset_anthropic_token_estimate_correction() -> None:
    global _estimate_correction
    _estimate_correction = 1.0


def _without_image_payloads(value: object) -> tuple[object, int]:
    if isinstance(value, dict):
        if value.get("type") == "image":
            return {"type": "image"}, 1
        count = 0
        stripped: dict[object, object] = {}
        for key, item in value.items():
            child, found = _without_image_payloads(item)
            count += found
            stripped[key] = child
        return stripped, count
    if isinstance(value, list):
        count = 0
        items: list[object] = []
        for item in value:
            child, found = _without_image_payloads(item)
            count += found
            items.append(child)
        return items, count
    return value, 0


def estimate_anthropic_input_tokens(
    *,
    system: str,
    messages: Sequence[dict[str, Any]],
    tools: Sequence[dict[str, Any]] | None,
) -> int:
    image_count = 0
    parts: list[str] = [system]
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            stripped, found = _without_image_payloads(content)
            image_count += found
            parts.append(json.dumps(stripped if found else content, ensure_ascii=False))
        else:
            parts.append(str(content))
    if tools:
        parts.append(json.dumps(list(tools), ensure_ascii=False))
    char_count = sum(len(p) for p in parts)
    base = max(1, int(char_count / _ESTIMATE_CHARS_PER_TOKEN))
    text_tokens = max(1, int(base * _estimate_correction))
    return text_tokens + image_count * IMAGE_TOKEN_ESTIMATE


__all__ = [
    "anthropic_cache_control",
    "anthropic_tool_defs",
    "build_anthropic_messages",
    "build_cached_system_blocks",
    "count_anthropic_input_tokens",
    "estimate_anthropic_input_tokens",
    "estimate_cost",
    "iter_anthropic_sdk_stream",
    "iter_stream_with_param_retry",
    "mark_conversation_cache_breakpoints",
    "mark_last_tool_cached",
    "note_anthropic_token_estimate_observation",
    "prepare_anthropic_cached_payload",
    "reset_anthropic_token_estimate_correction",
    "safe_parse_tool_args",
    "split_leading_system",
    "split_system_prompt_for_cache",
]
