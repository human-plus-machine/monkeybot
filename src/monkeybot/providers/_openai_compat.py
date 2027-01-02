from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import hashlib
import io
import json
import logging
import random
import re
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from monkeybot.core.config.store import current_env
from monkeybot.core.llm.provider import (
    Done,
    Message,
    ProviderCallHints,
    ProviderEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    UsageEvent,
)
from monkeybot.core.logging_utils import kv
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
from monkeybot.providers._stream_marks import mark_content, mark_tool_args
from monkeybot.providers._utils import safe_parse_tool_args, suppress_thinking_for_auxiliary_call
from monkeybot.providers.model_capabilities import supports_param, supports_vision
from monkeybot.providers.rejected_sampling import (
    blames_sampling_param,
    is_status_400,
    omit_known_rejected,
    remember_rejected_sampling,
)
from monkeybot.providers.request_budget import (
    RequestByteBudgetError,
    request_bytes_sliced,
    trim_message_media_for_byte_budget,
)
from monkeybot.providers.sampling import REASONING_EFFORT_NONE

if TYPE_CHECKING:
    from monkeybot.core.tools.spill_inventory import SpillBudgets

_log = logging.getLogger(__name__)

_MAX_CONNECTIONS = 1000
_MAX_KEEPALIVE_CONNECTIONS = 100
_KEEPALIVE_EXPIRY_S = 120.0
_WARM_TIMEOUT_S = 5.0


def _delta_reasoning_text(delta: Any) -> str:
    for key in ("reasoning", "thinking", "reasoning_content"):
        value = getattr(delta, key, None)
        if isinstance(value, str) and value:
            return value
    extra = getattr(delta, "model_extra", None)
    if isinstance(extra, dict):
        for key in ("reasoning", "thinking", "reasoning_content"):
            value = extra.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _system_prompt_from_message(message: Message) -> str:
    texts = [b.text for b in message.content if isinstance(b, Text)]
    return "\n\n".join(texts)


def _file_label(block: Image | File) -> str:
    meta = block.metadata or {}
    label = meta.get("path") or meta.get("filename")
    return str(label) if label else ""


def _image_tool_result_stub(block: Image) -> str:
    label = _file_label(block)
    label_bit = f", path={label}" if label else ""
    return f"[image loaded: mime={block.mime_type}{label_bit}; see the image below.]"


def _media_tool_placeholder(kind: str, block: Image | File) -> str:
    label = _file_label(block)
    label_bit = f", path={label}" if label else ""
    return (
        f"[{kind} loaded: mime={block.mime_type}{label_bit}, "
        f"~{len(block.data or '')} base64 chars — pixels omitted for this provider; "
        "already shown in the UI. Describe this media from the user request or "
        "generation prompt used this turn; do not invent a different subject from "
        "memory or prior sessions.]"
    )


def _user_file_placeholder(block: File) -> str:
    label = _file_label(block)
    label_bit = f" ({label})" if label else ""
    return (
        f"[File attachment{label_bit}, mime={block.mime_type}: this provider cannot "
        "read file contents over the chat API. Tell the user this attachment type "
        "isn't supported here instead of guessing at its contents.]"
    )


_PDF_FALLBACK_WINDOW_TOKENS = 1_000_000
_PDF_DEFAULT_WINDOW_TOKENS = 200_000
_PDF_TEXT_CACHE_MAX = 32
_PDF_RELOAD_NOTE = (
    "\n\n[PDF text extract stopped here. This is the full extract this provider "
    "will return; reloading the PDF will not yield more.]"
)
_PDF_TEXT_CACHE: OrderedDict[tuple[str, int], tuple[str, bool] | None] = OrderedDict()


def _pdf_content_digest(data_b64: str) -> str:
    return hashlib.sha256(data_b64.encode("ascii", errors="ignore")).hexdigest()


def _pdf_budgets(hints: ProviderCallHints | None) -> SpillBudgets:
    from monkeybot.core.tools.spill_inventory import spill_budgets_from_window  # noqa: PLC0415

    if hints is not None and hints.context_window_tokens:
        return spill_budgets_from_window(max(1, hints.context_window_tokens))
    if hints is None or hints.workspace_root is None:
        return spill_budgets_from_window(_PDF_FALLBACK_WINDOW_TOKENS)
    return spill_budgets_from_window(_PDF_DEFAULT_WINDOW_TOKENS)


def _remember_pdf_extract(
    cache_key: tuple[str, int], value: tuple[str, bool] | None
) -> tuple[str, bool] | None:
    _PDF_TEXT_CACHE[cache_key] = value
    _PDF_TEXT_CACHE.move_to_end(cache_key)
    while len(_PDF_TEXT_CACHE) > _PDF_TEXT_CACHE_MAX:
        _PDF_TEXT_CACHE.popitem(last=False)
    return value


def _extract_pdf_text_sync(data_b64: str, max_chars: int) -> tuple[str, bool] | None:
    from pypdf import PdfReader  # noqa: PLC0415

    digest = _pdf_content_digest(data_b64)
    cache_key = (digest, max_chars)
    if cache_key in _PDF_TEXT_CACHE:
        _PDF_TEXT_CACHE.move_to_end(cache_key)
        return _PDF_TEXT_CACHE[cache_key]

    try:
        reader = PdfReader(io.BytesIO(base64.b64decode(data_b64)))
    except Exception:
        _log.warning("PDF extraction failed to open document", exc_info=True)
        return _remember_pdf_extract(cache_key, None)

    pages = list(reader.pages)
    parts: list[str] = []
    total = 0
    hit_cap = False
    for index, page in enumerate(pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            _log.warning("PDF extraction failed on one page, skipping it", exc_info=True)
            continue
        if text:
            parts.append(text)
            total += len(text)
        if total >= max_chars and index < len(pages) - 1:
            hit_cap = True
            break
    text = "\n\n".join(parts).strip()
    if not text:
        return _remember_pdf_extract(cache_key, None)
    if len(text) > max_chars:
        text = text[:max_chars].rstrip()
        hit_cap = True
    return _remember_pdf_extract(cache_key, (text, hit_cap))


def _format_pdf_extract(
    text: str,
    *,
    hit_cap: bool,
    hints: ProviderCallHints | None,
    digest: str,
) -> str:
    from monkeybot.core.tools.spill_inventory import write_spill_with_inventory  # noqa: PLC0415

    budgets = _pdf_budgets(hints)
    if len(text) <= budgets.inline_budget:
        if hit_cap:
            return text.rstrip() + _PDF_RELOAD_NOTE
        return text
    if hints is None or hints.workspace_root is None:
        return text[: budgets.inline_budget].rstrip() + _PDF_RELOAD_NOTE
    session_id = (hints.session_id or "").strip() or "pdf"
    spilled = write_spill_with_inventory(
        text,
        hints.workspace_root,
        session_id,
        f"pdf-{digest[:16]}",
        tool_name="pdf_extract",
        inline_budget=budgets.inline_budget,
        reuse_existing=True,
    )
    if hit_cap:
        return spilled + _PDF_RELOAD_NOTE
    return spilled


async def _extract_pdf_text(block: File, hints: ProviderCallHints | None = None) -> str | None:
    if block.mime_type != "application/pdf":
        return None
    budgets = _pdf_budgets(hints)
    extracted = await asyncio.to_thread(
        _extract_pdf_text_sync, block.data, budgets.spill_read_budget
    )
    if extracted is None:
        return None
    text, hit_cap = extracted
    return _format_pdf_extract(
        text,
        hit_cap=hit_cap,
        hints=hints,
        digest=_pdf_content_digest(block.data),
    )


def _extracted_file_text(block: File, text: str) -> str:
    label = _file_label(block)
    label_bit = f" ({label})" if label else ""
    return f"[File attachment{label_bit}, extracted text follows:]\n{text}"


async def _user_file_content(block: File, hints: ProviderCallHints | None = None) -> str:
    extracted = await _extract_pdf_text(block, hints)
    if extracted:
        return _extracted_file_text(block, extracted)
    return _user_file_placeholder(block)


def _user_image_placeholder(block: Image) -> str:
    label = _file_label(block)
    label_bit = f" ({label})" if label else ""
    return (
        f"[Image attachment{label_bit}, mime={block.mime_type}: this model does not "
        "support image inputs. Tell the user you cannot inspect the image instead "
        "of guessing at its contents.]"
    )


async def _flatten_tool_response_text(
    block: ToolResponse,
    hints: ProviderCallHints | None = None,
    *,
    supports_vision: bool = True,
) -> str:
    parts: list[str] = []
    for b in block.result:
        if isinstance(b, Text):
            parts.append(b.text)
        elif isinstance(b, Image):
            parts.append(
                _image_tool_result_stub(b)
                if supports_vision
                else _media_tool_placeholder("image", b)
            )
        elif isinstance(b, File):
            extracted = await _extract_pdf_text(b, hints)
            parts.append(
                _extracted_file_text(b, extracted)
                if extracted
                else _media_tool_placeholder("file", b)
            )
        else:
            raise ValueError(
                f"unsupported ToolResponse block for OpenAI-compat: {type(b).__name__}"
            )
    return "".join(parts)


async def messages_to_openai(
    messages: Sequence[Message],
    *,
    hints: ProviderCallHints | None = None,
    supports_vision: bool = True,
) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []

    async def flush_user_blocks(buf: list[ContentBlock]) -> None:
        if not buf:
            return
        if len(buf) == 1 and isinstance(buf[0], Text):
            out.append({"role": "user", "content": buf[0].text})
            return
        content: list[dict[str, Any]] = []
        for item in buf:
            if isinstance(item, Text):
                content.append({"type": "text", "text": item.text})
            elif isinstance(item, Image):
                if supports_vision:
                    content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{item.mime_type};base64,{item.data}"},
                        }
                    )
                else:
                    content.append({"type": "text", "text": _user_image_placeholder(item)})
            elif isinstance(item, File):
                content.append({"type": "text", "text": await _user_file_content(item, hints)})
            else:
                raise ValueError(
                    f"unsupported user content block for OpenAI-compat: {type(item).__name__}"
                )
        out.append({"role": "user", "content": content})

    for m in messages:
        if m.role == "system":
            sys_txt = _system_prompt_from_message(m)
            if sys_txt.strip():
                system_parts.append(sys_txt)
            continue

        if m.role == "assistant":
            text_chunks: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in m.content:
                if isinstance(block, Text):
                    text_chunks.append(block.text)
                elif isinstance(block, ToolRequest):
                    tool_calls.append(
                        {
                            "id": block.id,
                            "type": "function",
                            "function": {
                                "name": block.name,
                                "arguments": json.dumps(dict(block.args), ensure_ascii=False),
                            },
                        }
                    )
                elif isinstance(block, (Thinking, RedactedThinking)):
                    continue
                else:
                    raise ValueError(
                        f"unsupported assistant block for OpenAI-compat: {type(block).__name__}"
                    )
            row: dict[str, Any] = {"role": "assistant"}
            if len(text_chunks) == 1:
                row["content"] = text_chunks[0]
            elif len(text_chunks) > 1:
                row["content"] = "\n\n".join(text_chunks)
            elif not tool_calls:
                row["content"] = None
            else:
                row["content"] = None
            if tool_calls:
                row["tool_calls"] = tool_calls
            out.append(row)
            continue

        if m.role != "user":
            raise ValueError(f"unsupported role for OpenAI-compat: {m.role!r}")

        buf: list[ContentBlock] = []
        promoted_images: list[tuple[str, Image]] = []
        for block in m.content:
            if isinstance(block, ToolResponse):
                await flush_user_blocks(buf)
                buf.clear()
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": block.id,
                        "content": await _flatten_tool_response_text(
                            block, hints, supports_vision=supports_vision
                        ),
                    }
                )
                if supports_vision:
                    promoted_images.extend(
                        (block.id, b) for b in block.result if isinstance(b, Image)
                    )
            else:
                buf.append(block)
        await flush_user_blocks(buf)
        if promoted_images:
            out.append(_promoted_media_row(promoted_images))

    joined_system = "\n\n".join(system_parts).strip()
    return (joined_system or None, out)


def _promoted_media_row(promoted: list[tuple[str, Image]]) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    for call_id, img in promoted:
        content.append({"type": "text", "text": f"Image result from tool call {call_id}:"})
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{img.mime_type};base64,{img.data}"},
            }
        )
    return {"role": "user", "content": content}


def openai_tools(tools: Sequence[ToolDef]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tools:
        schema = t.to_model_schema()
        out.append(
            {
                "type": "function",
                "function": {
                    "name": schema["name"],
                    "description": schema["description"],
                    "parameters": schema["input_schema"],
                },
            }
        )
    return out


_IMAGE_URL_TOKEN_ESTIMATE = 1000


def _content_list_token_count(encoding: Any, content: list[Any]) -> int:
    total = 0
    for item in content:
        if isinstance(item, dict) and item.get("type") == "image_url":
            total += _IMAGE_URL_TOKEN_ESTIMATE
        else:
            total += len(encoding.encode(json.dumps(item, ensure_ascii=False, default=str)))
    return total


def openai_messages_token_count(encoding: Any, oai_messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in oai_messages:
        total += 4
        for key, val in m.items():
            if val is None:
                continue
            if key == "tool_calls" and isinstance(val, list):
                for tc in val:
                    total += len(encoding.encode(json.dumps(tc, ensure_ascii=False, default=str)))
            elif key == "content" and isinstance(val, list):
                total += _content_list_token_count(encoding, val)
            elif isinstance(val, str):
                total += len(encoding.encode(val))
            else:
                total += len(encoding.encode(json.dumps(val, ensure_ascii=False, default=str)))
    total += 2
    return total


def openai_tools_token_count(encoding: Any, tools: list[dict[str, Any]]) -> int:
    if not tools:
        return 0
    return len(encoding.encode(json.dumps(tools, ensure_ascii=False, default=str)))


def _count_tokens_sync(
    encoding: Any,
    oai_messages: list[dict[str, Any]],
    tool_defs: list[dict[str, Any]],
) -> int:
    return openai_messages_token_count(encoding, oai_messages) + openai_tools_token_count(
        encoding, tool_defs
    )


async def count_openai_compat_input_tokens(
    encoding: Any,
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
    *,
    hints: ProviderCallHints | None = None,
    supports_vision: bool = True,
) -> int:
    system, oai_messages = await messages_to_openai(
        messages, hints=hints, supports_vision=supports_vision
    )
    if system:
        oai_messages = [{"role": "system", "content": system}, *oai_messages]
    tool_defs = openai_tools(tools) if tools else []
    return await asyncio.to_thread(_count_tokens_sync, encoding, oai_messages, tool_defs)


_STREAM_USAGE_OPTIONS: dict[str, bool] = {"include_usage": True}

_RATE_LIMIT_MAX_ATTEMPTS = 3
_RATE_LIMIT_BASE_DELAY_S = 1.0


def _rate_limit_retry_delay(attempt: int) -> float:
    base: float = _RATE_LIMIT_BASE_DELAY_S * (2 ** (attempt - 1))
    jitter: float = random.uniform(0, 0.5)
    return base + jitter


_provider_semaphores: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, int], asyncio.Semaphore]
] = WeakKeyDictionary()


def configured_max_concurrency(*, default: int | None = None) -> int | None:
    raw = current_env("MODEL_MAX_CONCURRENCY", "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            _log.warning("invalid MODEL_MAX_CONCURRENCY %s", kv(value=raw, default=default))
            return default
        return parsed if parsed > 0 else None
    return default


class ProviderRateLimitError(Exception):
    user_facing = True

    def __init__(self, provider: str, model: str, original: BaseException) -> None:
        super().__init__(
            f"{provider} is temporarily rate-limiting requests for model {model!r}. "
            "Please wait a moment and try again."
        )
        self.provider = provider
        self.model = model
        self.original = original


_SERVER_ERROR_MAX_ATTEMPTS = 3


class ProviderServerError(Exception):
    user_facing = True

    def __init__(self, provider: str, model: str, original: BaseException) -> None:
        super().__init__(
            f"{provider} returned a server error for model {model!r}. "
            "Please wait a moment and try again."
        )
        self.provider = provider
        self.model = model
        self.original = original


def is_server_error(exc: BaseException) -> bool:
    try:
        from openai import APIStatusError  # noqa: PLC0415

        if isinstance(exc, APIStatusError):
            return exc.status_code is not None and exc.status_code >= 500
    except ImportError:
        pass
    return False


def _retry_delay_or_raise(
    *,
    exc: BaseException,
    provider: str,
    model: str,
    yielded_any: bool,
    attempts: int,
    max_attempts: int,
    label: str,
    error_cls: type[Exception],
) -> tuple[int, float]:
    if yielded_any or attempts >= max_attempts - 1:
        raise error_cls(provider, model, exc) from exc
    attempts += 1
    delay = _rate_limit_retry_delay(attempts)
    _log.warning(
        "%s %s (attempt %d/%d); retrying in %.1fs: %s",
        provider,
        label,
        attempts,
        max_attempts,
        delay,
        exc,
    )
    return attempts, delay


def is_rate_limit_error(exc: BaseException) -> bool:
    try:
        from openai import APIStatusError, RateLimitError  # noqa: PLC0415

        if isinstance(exc, RateLimitError):
            return True
        if isinstance(exc, APIStatusError) and exc.status_code == 429:
            return True
    except ImportError:
        pass
    msg = str(exc).lower()
    return "too many requests" in msg


def _provider_semaphore(
    provider: str, max_concurrency: int | None = None
) -> asyncio.Semaphore | None:
    if max_concurrency is None or max_concurrency <= 0:
        return None
    loop = asyncio.get_running_loop()
    per_loop = _provider_semaphores.setdefault(loop, {})
    key = (provider, max_concurrency)
    sem = per_loop.get(key)
    if sem is None:
        sem = asyncio.Semaphore(max_concurrency)
        per_loop[key] = sem
    return sem


_TOOL_CALL_OPEN = "<tool_call>"
_TOOL_CALL_CLOSE = "</tool_call>"


def _tag_prefix_overlap(s: str, tag: str) -> int:
    for k in range(min(len(s), len(tag) - 1), 0, -1):
        if s.endswith(tag[:k]):
            return k
    return 0


def _parse_text_tool_call(span: str) -> tuple[str, dict[str, Any]] | None:
    inner = span[len(_TOOL_CALL_OPEN) : -len(_TOOL_CALL_CLOSE)].strip()
    try:
        payload = json.loads(inner)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    name = payload.get("name")
    if not isinstance(name, str) or not name:
        return None
    args = payload.get("arguments", {})
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (json.JSONDecodeError, ValueError):
            return None
    if not isinstance(args, dict):
        return None
    return name, args


@dataclass
class _ToolCallSpanScanner:
    held: str = ""
    in_call: bool = False
    call_buf: str = ""
    spans: list[str] = field(default_factory=list)

    def feed(self, chunk: str) -> list[str]:
        out: list[str] = []
        pending = self.held + chunk
        self.held = ""
        while True:
            if not self.in_call:
                if not pending:
                    return out
                idx = pending.find(_TOOL_CALL_OPEN)
                if idx == -1:
                    overlap = _tag_prefix_overlap(pending, _TOOL_CALL_OPEN)
                    flush = pending[: len(pending) - overlap] if overlap else pending
                    if flush:
                        out.append(flush)
                    self.held = pending[len(pending) - overlap :] if overlap else ""
                    return out
                before = pending[:idx]
                if before:
                    out.append(before)
                self.in_call = True
                self.call_buf = pending[idx:]
                pending = ""
            else:
                self.call_buf += pending
                pending = ""
                close_idx = self.call_buf.find(_TOOL_CALL_CLOSE)
                if close_idx == -1:
                    return out
                end = close_idx + len(_TOOL_CALL_CLOSE)
                self.spans.append(self.call_buf[:end])
                pending = self.call_buf[end:]
                self.in_call = False
                self.call_buf = ""

    def flush_incomplete(self) -> str:
        leftover = self.held + (self.call_buf if self.in_call else "")
        self.held = ""
        self.in_call = False
        self.call_buf = ""
        return leftover


async def iter_openai_compat_stream(
    client: Any,
    kwargs: dict[str, Any],
    *,
    provider: str = "openai_compat",
    n_messages: int | None = None,
    n_tools: int | None = None,
) -> AsyncIterator[ProviderEvent]:
    req = dict(kwargs)
    if req.get("stream") and "stream_options" not in req:
        req["stream_options"] = dict(_STREAM_USAGE_OPTIONS)

    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    tool_buf: dict[int | str, dict[str, Any]] = {}
    id_to_slot: dict[str, int | str] = {}
    fallback_open_idx: int | str | None = None
    fallback_counter = 0
    finish_reason: str | None = None
    scanner = _ToolCallSpanScanner() if n_tools else None

    try:
        stream = await client.chat.completions.create(**req)
        async for chunk in stream:
            if chunk.usage is not None:
                input_tokens = int(chunk.usage.prompt_tokens or 0)
                output_tokens = int(chunk.usage.completion_tokens or 0)
                details = getattr(chunk.usage, "prompt_tokens_details", None)
                cached_tokens = int(getattr(details, "cached_tokens", 0) or 0)
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            fr = getattr(choice, "finish_reason", None)
            if fr:
                finish_reason = str(fr)
            delta = choice.delta
            if delta is None:
                continue
            if delta.content:
                mark_content("text")
                if scanner is not None:
                    for text in scanner.feed(delta.content):
                        yield TextDelta(text=text)
                else:
                    yield TextDelta(text=delta.content)
            reasoning = _delta_reasoning_text(delta)
            if reasoning:
                mark_content("thinking")
                yield ThinkingDelta(text=reasoning)
            if delta.tool_calls:
                for tc in delta.tool_calls:
                    idx: int | str
                    if tc.index is not None:
                        idx = int(tc.index)
                        fallback_open_idx = idx
                        if tc.id:
                            id_to_slot[tc.id] = idx
                    elif tc.id and tc.id in id_to_slot:
                        idx = id_to_slot[tc.id]
                        fallback_open_idx = idx
                    elif tc.id or (tc.function and tc.function.name):
                        reuse_open = fallback_open_idx
                        open_slot = tool_buf.get(reuse_open) if reuse_open is not None else None
                        if (
                            reuse_open is not None
                            and open_slot is not None
                            and not open_slot["id"]
                            and not open_slot["name"]
                        ):
                            idx = reuse_open
                        else:
                            fallback_counter += 1
                            idx = f"noidx:{fallback_counter}"
                            fallback_open_idx = idx
                        if tc.id:
                            id_to_slot[tc.id] = idx
                    elif fallback_open_idx is not None:
                        idx = fallback_open_idx
                    else:
                        fallback_counter += 1
                        idx = f"noidx:{fallback_counter}"
                        fallback_open_idx = idx
                    slot = tool_buf.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function:
                        if tc.function.name:
                            mark_content("tool")
                            slot["name"] = tc.function.name
                        if tc.function.arguments:
                            mark_tool_args(len(tc.function.arguments))
                            slot["args"] += tc.function.arguments

        if scanner is not None:
            leftover = scanner.flush_incomplete()
            if leftover:
                _log.warning(
                    "unterminated <tool_call> span at end of stream; flushing as text %s",
                    kv(provider=provider, model=kwargs.get("model")),
                )
                yield TextDelta(text=leftover)

        for slot_key, slot in tool_buf.items():
            name = str(slot.get("name") or "")
            if not name:
                continue
            tid = str(slot.get("id") or "") or f"anon:{name}:{slot_key}"
            raw_args = str(slot.get("args") or "{}")
            parsed, parse_error = safe_parse_tool_args(
                raw_args,
                call_id=tid,
                tool_name=name,
                provider="openai_compat",
            )
            yield ToolCall(call_id=tid, name=name, args=parsed, parse_error=parse_error)

        if scanner is not None and scanner.spans:
            if tool_buf:
                for span in scanner.spans:
                    yield TextDelta(text=span)
            else:
                for i, span in enumerate(scanner.spans):
                    parsed_call = _parse_text_tool_call(span)
                    if parsed_call is None:
                        _log.warning(
                            "recovered <tool_call> span failed to parse; flushing as text %s",
                            kv(
                                provider=provider,
                                model=kwargs.get("model"),
                                snippet=span[:80],
                            ),
                        )
                        yield TextDelta(text=span)
                        continue
                    name, args = parsed_call
                    _log.warning(
                        "recovered literal <tool_call> text as a real tool call %s",
                        kv(provider=provider, model=kwargs.get("model"), tool=name),
                    )
                    yield ToolCall(
                        call_id=f"anon:{name}:{i}", name=name, args=args, parse_error=None
                    )
    except Exception:
        _log.warning(
            "OpenAI-compat stream error %s",
            kv(
                provider=provider,
                model=kwargs.get("model"),
                n_messages=n_messages,
                n_tools=n_tools,
            ),
            exc_info=True,
        )
        raise

    yield UsageEvent(
        input_tokens=max(0, input_tokens - cached_tokens),
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_read_tokens=cached_tokens,
        cache_creation_tokens=0,
    )
    yield Done(truncated=finish_reason == "length")


_TIKTOKEN_FALLBACK_ENCODING = "cl100k_base"
_tiktoken_encodings: dict[str, Any] = {}


def tiktoken_encoding_for_model(model: str) -> Any:
    cached = _tiktoken_encodings.get(model)
    if cached is not None:
        return cached
    import tiktoken  # noqa: PLC0415

    try:
        enc: Any = tiktoken.encoding_for_model(model)
    except KeyError:
        enc = _cached_fallback_tiktoken_encoding()
    _tiktoken_encodings[model] = enc
    return enc


def _publish_fallback_tiktoken_encoding(enc: Any) -> Any:
    enc.encode(" ")
    _tiktoken_encodings[_TIKTOKEN_FALLBACK_ENCODING] = enc
    return enc


def _cached_fallback_tiktoken_encoding() -> Any:
    cached = _tiktoken_encodings.get(_TIKTOKEN_FALLBACK_ENCODING)
    if cached is not None:
        return cached
    import tiktoken  # noqa: PLC0415

    enc = tiktoken.get_encoding(_TIKTOKEN_FALLBACK_ENCODING)
    return _publish_fallback_tiktoken_encoding(enc)


def _load_fallback_tiktoken_encoding() -> None:
    try:
        _cached_fallback_tiktoken_encoding()
    except ImportError:
        return
    except MemoryError:
        raise
    except Exception:
        _log.warning(
            "tiktoken %s was not loaded at import; token counting will try again",
            _TIKTOKEN_FALLBACK_ENCODING,
            exc_info=True,
        )
        return


_load_fallback_tiktoken_encoding()


_TOKEN_CORRECTION_LOCK = threading.Lock()
_TOKEN_CORRECTIONS: OrderedDict[tuple[str, str], float] = OrderedDict()
_EMA_ALPHA = 0.3
_EMA_MIN_FACTOR = 0.5
_EMA_MAX_FACTOR = 4.0
_EMA_MAX_ENTRIES = 256


def openai_compat_token_correction(*, provider: str, model: str) -> float:
    key = (provider.strip().lower(), model.strip().lower())
    with _TOKEN_CORRECTION_LOCK:
        return _TOKEN_CORRECTIONS.get(key, 1.0)


def note_openai_compat_token_estimate_observation(
    *,
    provider: str,
    model: str,
    estimated: int,
    actual: int,
) -> None:
    if estimated < 1 or actual < 1:
        return
    key = (provider.strip().lower(), model.strip().lower())
    with _TOKEN_CORRECTION_LOCK:
        current = _TOKEN_CORRECTIONS.get(key, 1.0)
        observed = (actual / estimated) * current
        clamped = max(_EMA_MIN_FACTOR, min(observed, _EMA_MAX_FACTOR))
        updated = ((1.0 - _EMA_ALPHA) * current) + (_EMA_ALPHA * clamped)
        if key in _TOKEN_CORRECTIONS:
            _TOKEN_CORRECTIONS.move_to_end(key)
        elif len(_TOKEN_CORRECTIONS) >= _EMA_MAX_ENTRIES:
            _TOKEN_CORRECTIONS.popitem(last=False)
        _TOKEN_CORRECTIONS[key] = updated


def reset_openai_compat_token_estimate_correction() -> None:
    with _TOKEN_CORRECTION_LOCK:
        _TOKEN_CORRECTIONS.clear()


async def count_input_tokens_tiktoken(
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
    *,
    model: str,
    provider: str,
    max_request_bytes: int,
    thinking_budget: int | None = None,
    hints: ProviderCallHints | None = None,
) -> int:
    del thinking_budget
    size = await request_bytes_sliced(messages, tools, count_file_data=False)
    msgs = trim_message_media_for_byte_budget(
        messages,
        tools,
        max_bytes=max_request_bytes,
        provider=provider,
        raise_if_oversized=False,
        trim_files=False,
        known_bytes=size,
    )
    enc = await asyncio.to_thread(tiktoken_encoding_for_model, model)
    base = await count_openai_compat_input_tokens(
        enc, msgs, tools, hints=hints, supports_vision=supports_vision(model)
    )
    factor = openai_compat_token_correction(provider=provider, model=model)
    if factor == 1.0:
        return base
    return max(1, int(round(base * factor)))


_OMITTED_IMAGE_TEXT = (
    "[image omitted to fit the provider request size. "
    "Ask the user to reattach it if it is needed again.]"
)
_STUB_IMAGE_PART = {"type": "text", "text": _OMITTED_IMAGE_TEXT}
_STUB_IMAGE_JSON_LEN = len(json.dumps(_STUB_IMAGE_PART, ensure_ascii=False).encode("utf-8"))
_TOOL_TRIM_KEEP_CHARS = 1500
_REQUEST_BODY_RETRY_MAX = 1
_JSON_ESCAPED_RE = re.compile(r'["\\\x00-\x1f]')


def openai_chat_request_body_bytes(kwargs: dict[str, Any]) -> int:
    payload: dict[str, Any] = {}
    extra = kwargs.get("extra_body")
    if isinstance(extra, dict):
        payload.update(extra)
    for key, val in kwargs.items():
        if key == "extra_body" or val is None:
            continue
        payload[key] = val
    return _json_value_bytes(payload)


def _json_value_bytes(value: Any) -> int:
    if isinstance(value, str):
        if value.isascii() and not _JSON_ESCAPED_RE.search(value):
            return len(value) + 2
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
    if isinstance(value, list):
        return 2 + sum(_json_value_bytes(item) for item in value) + 2 * max(0, len(value) - 1)
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return (
            2
            + sum(
                _json_value_bytes(key) + 2 + _json_value_bytes(item) for key, item in value.items()
            )
            + 2 * max(0, len(value) - 1)
        )
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def _image_url_locations(messages: list[dict[str, Any]]) -> list[tuple[int, int]]:
    locs: list[tuple[int, int]] = []
    for mi, msg in enumerate(messages):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for pi, part in enumerate(content):
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image_url = part.get("image_url")
            url = ""
            if isinstance(image_url, dict):
                url = str(image_url.get("url") or "")
            elif isinstance(image_url, str):
                url = image_url
            if url.startswith("data:"):
                locs.append((mi, pi))
    return locs


def _drop_image_order(
    messages: list[dict[str, Any]], locs: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    last_keep = -1
    for i, msg in enumerate(messages):
        if msg.get("role") in {"user", "assistant"}:
            last_keep = i
    historical = [loc for loc in locs if loc[0] != last_keep]
    current = [loc for loc in locs if loc[0] == last_keep]
    return historical + current


def _trim_old_tool_text(
    messages: list[dict[str, Any]],
    current: int,
    max_bytes: int,
) -> int:
    for msg in messages:
        if current <= max_bytes:
            break
        if msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if not isinstance(content, str) or len(content) <= _TOOL_TRIM_KEEP_CHARS * 2:
            continue
        new = content[:_TOOL_TRIM_KEEP_CHARS] + "\n[truncated to fit request size]"
        current += len(new.encode("utf-8")) - len(content.encode("utf-8"))
        msg["content"] = new
        _log.warning(
            "openai-compat trimmed tool text %s",
            kv(kept=_TOOL_TRIM_KEEP_CHARS, original_chars=len(content)),
        )
    return current


def _trim_openai_messages_for_byte_budget(
    kwargs: dict[str, Any],
    max_bytes: int,
    *,
    drop_all_media: bool = False,
    current_bytes: int | None = None,
) -> tuple[dict[str, Any], int, int]:
    out = dict(kwargs)
    messages = copy.deepcopy(list(kwargs.get("messages") or []))
    out["messages"] = messages
    current = openai_chat_request_body_bytes(out) if current_bytes is None else current_bytes
    locs = _image_url_locations(messages)
    order = locs if drop_all_media else _drop_image_order(messages, locs)
    stubbed = 0
    for mi, pi in order:
        if not drop_all_media and current <= max_bytes:
            break
        content = messages[mi].get("content")
        if not isinstance(content, list):
            continue
        part = content[pi]
        if not isinstance(part, dict):
            continue
        current += _STUB_IMAGE_JSON_LEN - _json_value_bytes(part)
        content[pi] = dict(_STUB_IMAGE_PART)
        stubbed += 1
    if current > max_bytes:
        current = _trim_old_tool_text(messages, current, max_bytes)
    return out, stubbed, current


def enforce_openai_request_byte_budget(
    kwargs: dict[str, Any],
    max_bytes: int,
    *,
    provider: str,
    model: str,
) -> dict[str, Any]:
    before = openai_chat_request_body_bytes(kwargs)
    if before <= max_bytes:
        return kwargs
    out, stubbed, after = _trim_openai_messages_for_byte_budget(
        kwargs,
        max_bytes,
        current_bytes=before,
    )
    if stubbed:
        _log.warning(
            "openai-compat trimmed request media %s",
            kv(
                provider=provider,
                model=model,
                body_bytes_before=before,
                body_bytes_after=after,
                trimmed_images=stubbed,
                max_request_bytes=max_bytes,
            ),
        )
    if after > max_bytes:
        _log.error(
            "openai-compat request remains over byte cap %s",
            kv(
                provider=provider,
                model=model,
                body_bytes=after,
                max_request_bytes=max_bytes,
            ),
        )
        raise RequestByteBudgetError(
            f"{provider} request exceeds configured byte cap after trimming ({after} > {max_bytes})"
        )
    return out


def is_ollama_request_body_read_error(exc: BaseException) -> bool:
    blob = str(exc).lower()
    body = getattr(exc, "body", None)
    if body is not None:
        blob = f"{blob} {body!s}".lower()
    message = getattr(exc, "message", None)
    if message is not None:
        blob = f"{blob} {message!s}".lower()
    if "failed to read request body" not in blob:
        return False
    try:
        from openai import APIStatusError  # noqa: PLC0415
    except ImportError:
        return True
    if isinstance(exc, APIStatusError):
        return bool(exc.status_code == 400)
    return True


_OPENAI_STRIPPABLE = (
    "temperature",
    "reasoning_effort",
    "prompt_cache_key",
    "prompt_cache_retention",
)


def drop_rejected_sampling(
    kwargs: dict[str, Any],
    exc: BaseException,
    *,
    provider: str = "",
    model: str = "",
) -> list[str]:
    if not is_status_400(exc):
        return []
    msg = str(exc)
    dropped = {
        name: kwargs[name]
        for name in _OPENAI_STRIPPABLE
        if name in kwargs and blames_sampling_param(msg, name)
    }
    for name in dropped:
        del kwargs[name]
    if dropped:
        remember_rejected_sampling(provider, model, dropped)
    return list(dropped)


async def iter_openai_compat_stream_with_sampling_retry(
    client: Any,
    kwargs: dict[str, Any],
    *,
    provider: str,
    n_messages: int,
    n_tools: int,
) -> AsyncIterator[ProviderEvent]:
    model = str(kwargs.get("model") or "")
    while True:
        yielded = False
        try:
            async for event in iter_openai_compat_stream(
                client,
                kwargs,
                provider=provider,
                n_messages=n_messages,
                n_tools=n_tools,
            ):
                yielded = True
                yield event
            return
        except Exception as exc:
            if yielded:
                raise
            dropped = drop_rejected_sampling(kwargs, exc, provider=provider, model=model)
            if not dropped:
                raise
            _log.warning(
                "%s stream rejected sampling params, retrying without them %s",
                provider,
                kv(provider=provider, model=model, dropped=dropped),
            )


def openai_connection_limits() -> Any:
    import httpx  # noqa: PLC0415

    return httpx.Limits(
        max_connections=_MAX_CONNECTIONS,
        max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS,
        keepalive_expiry=_KEEPALIVE_EXPIRY_S,
    )


def _keepalive_http_client(*, base_url: str | None) -> Any | None:
    import openai  # noqa: PLC0415

    ctor = getattr(openai, "DefaultAsyncHttpxClient", None)
    if ctor is None:
        return None
    kwargs: dict[str, Any] = {"limits": openai_connection_limits()}
    if base_url is not None:
        kwargs["base_url"] = base_url
    return ctor(**kwargs)


def cached_async_openai(
    key: tuple[Any, ...],
    *,
    fingerprint: tuple[Any, ...],
    base_url: str | None = None,
    api_key: str | None = None,
) -> Any:
    from monkeybot.providers._sdk_client import cached_sdk_client  # noqa: PLC0415

    def factory() -> Any:
        from openai import AsyncOpenAI  # noqa: PLC0415

        kwargs: dict[str, Any] = {}
        if base_url is not None:
            kwargs["base_url"] = base_url
        if api_key is not None:
            kwargs["api_key"] = api_key
        http_client = _keepalive_http_client(base_url=base_url)
        if http_client is not None:
            kwargs["http_client"] = http_client
        return AsyncOpenAI(**kwargs)

    return cached_sdk_client(key, factory, fingerprint=fingerprint)


def _log_warm_failure(provider: str, exc: BaseException) -> None:
    _log.warning(
        "provider connection warm-up failed %s",
        kv(provider=provider, error=type(exc).__name__, detail=str(exc)[:200]),
    )


async def _probe_models(client: Any, *, provider: str) -> None:
    await asyncio.wait_for(
        client.models.list(timeout=_WARM_TIMEOUT_S),
        timeout=_WARM_TIMEOUT_S,
    )
    _log.debug("provider connection warmed %s", kv(provider=provider))


async def warm_openai_compat_connection(*, base_url: str, api_key: str, provider: str) -> None:
    from monkeybot.providers._sdk_client import sdk_env  # noqa: PLC0415

    try:
        client = cached_async_openai(
            ("openai-compat", base_url),
            base_url=base_url,
            api_key=api_key,
            fingerprint=(api_key, sdk_env("OPENAI_")),
        )
        await _probe_models(client, provider=provider)
    except Exception as exc:
        _log_warm_failure(provider, exc)


async def warm_openai_connection() -> None:
    from monkeybot.providers._sdk_client import sdk_env  # noqa: PLC0415

    try:
        client = cached_async_openai(("openai",), fingerprint=sdk_env("OPENAI_"))
        await _probe_models(client, provider="openai")
    except Exception as exc:
        _log_warm_failure("openai", exc)


async def warm_provider_connection(provider: Any) -> None:
    if provider is None:
        return
    method = getattr(type(provider), "warm_connection", None)
    if not callable(method):
        return
    try:
        await provider.warm_connection()
    except Exception as exc:
        _log_warm_failure(type(provider).__name__, exc)


async def stream_chat_completions_with_tool_fallback(
    *,
    base_url: str,
    api_key: str,
    provider: str,
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
    model: str,
    temperature: float,
    max_tokens: int,
    reasoning_effort: str | None = None,
    extra_body: dict[str, Any] | None = None,
    max_request_bytes: int | None = None,
    max_concurrency: int | None = None,
    rate_limit_classifier: Callable[[BaseException], bool] | None = None,
    server_error_classifier: Callable[[BaseException], bool] | None = None,
    hints: ProviderCallHints | None = None,
) -> AsyncIterator[ProviderEvent]:
    from monkeybot.providers._sdk_client import sdk_env  # noqa: PLC0415

    msgs = list(messages)
    if max_request_bytes is not None and max_request_bytes > 0:
        size = await request_bytes_sliced(msgs, tools, count_file_data=False)
        msgs = trim_message_media_for_byte_budget(
            msgs,
            tools,
            max_bytes=max_request_bytes,
            provider=provider,
            trim_files=False,
            known_bytes=size,
        )
    system, oai_messages = await messages_to_openai(
        msgs, hints=hints, supports_vision=supports_vision(model)
    )
    if system:
        oai_messages = [{"role": "system", "content": system}, *oai_messages]

    client = cached_async_openai(
        ("openai-compat", base_url),
        base_url=base_url,
        api_key=api_key,
        fingerprint=(api_key, sdk_env("OPENAI_")),
    )
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": oai_messages,
        "stream": True,
        "max_tokens": max_tokens,
    }
    if supports_param(model, "temperature"):
        kwargs["temperature"] = temperature
    if tools:
        kwargs["tools"] = openai_tools(tools)
    if reasoning_effort is not None:
        if not suppress_thinking_for_auxiliary_call(messages, tools):
            kwargs["reasoning_effort"] = reasoning_effort
        elif reasoning_effort == REASONING_EFFORT_NONE or provider.startswith("ollama"):
            kwargs["reasoning_effort"] = REASONING_EFFORT_NONE
    omit_known_rejected(provider, model, kwargs)
    if extra_body:
        kwargs["extra_body"] = extra_body
    if max_request_bytes is not None and max_request_bytes > 0:
        kwargs = enforce_openai_request_byte_budget(
            kwargs,
            max_request_bytes,
            provider=provider,
            model=model,
        )

    n_tools = len(tools)
    sem = _provider_semaphore(provider, max_concurrency)
    rate_limit_attempts = 0
    server_error_attempts = 0
    body_read_retries = 0
    while True:
        yielded_any = False
        retry_delay: float | None = None
        async with sem if sem is not None else contextlib.nullcontext():
            try:
                async for event in iter_openai_compat_stream_with_sampling_retry(
                    client,
                    kwargs,
                    provider=provider,
                    n_messages=len(messages),
                    n_tools=n_tools,
                ):
                    yielded_any = True
                    yield event
                return
            except Exception as exc:
                if n_tools and is_tool_unsupported_error(exc):
                    _log.warning(
                        "%s model %r does not support tool calling; "
                        "retrying without tools. Error: %s",
                        provider,
                        model,
                        exc,
                    )
                    kwargs.pop("tools", None)
                    n_tools = 0
                    continue
                if (
                    provider.startswith("ollama")
                    and is_ollama_request_body_read_error(exc)
                    and not yielded_any
                    and body_read_retries < _REQUEST_BODY_RETRY_MAX
                ):
                    body_read_retries += 1
                    before = openai_chat_request_body_bytes(kwargs)
                    cap = (
                        max_request_bytes
                        if max_request_bytes is not None and max_request_bytes > 0
                        else before
                    )
                    kwargs, stubbed, after = _trim_openai_messages_for_byte_budget(
                        kwargs,
                        cap,
                        drop_all_media=True,
                        current_bytes=before,
                    )
                    _log.warning(
                        "retrying after request-body 400 %s",
                        kv(
                            provider=provider,
                            model=model,
                            body_bytes_before=before,
                            body_bytes_after=after,
                            trimmed_images=stubbed,
                        ),
                    )
                    continue
                if is_rate_limit_error(exc) or (
                    rate_limit_classifier is not None and rate_limit_classifier(exc)
                ):
                    rate_limit_attempts, retry_delay = _retry_delay_or_raise(
                        exc=exc,
                        provider=provider,
                        model=model,
                        yielded_any=yielded_any,
                        attempts=rate_limit_attempts,
                        max_attempts=_RATE_LIMIT_MAX_ATTEMPTS,
                        label="rate-limited",
                        error_cls=ProviderRateLimitError,
                    )
                elif is_server_error(exc) or (
                    server_error_classifier is not None and server_error_classifier(exc)
                ):
                    server_error_attempts, retry_delay = _retry_delay_or_raise(
                        exc=exc,
                        provider=provider,
                        model=model,
                        yielded_any=yielded_any,
                        attempts=server_error_attempts,
                        max_attempts=_SERVER_ERROR_MAX_ATTEMPTS,
                        label="server error",
                        error_cls=ProviderServerError,
                    )
                else:
                    raise
        if retry_delay is not None:
            await asyncio.sleep(retry_delay)


def is_tool_unsupported_error(exc: BaseException) -> bool:
    try:
        from openai import APIStatusError  # noqa: PLC0415
    except ImportError:
        msg = str(exc).lower()
        return "tool" in msg and "unsupported" in msg

    if isinstance(exc, APIStatusError):
        if exc.status_code not in (400, 422):
            return False
        body = str(exc.body or exc.message or "").lower()
        return any(
            phrase in body
            for phrase in (
                "tool",
                "function_call",
                "functions",
                "unsupported",
            )
        )

    msg = str(exc).lower()
    return "tool" in msg and "unsupported" in msg


__all__ = [
    "ProviderRateLimitError",
    "ProviderServerError",
    "configured_max_concurrency",
    "count_input_tokens_tiktoken",
    "tiktoken_encoding_for_model",
    "drop_rejected_sampling",
    "iter_openai_compat_stream_with_sampling_retry",
    "count_openai_compat_input_tokens",
    "is_rate_limit_error",
    "is_server_error",
    "is_tool_unsupported_error",
    "iter_openai_compat_stream",
    "messages_to_openai",
    "openai_messages_token_count",
    "openai_tools",
    "openai_tools_token_count",
    "cached_async_openai",
    "openai_connection_limits",
    "stream_chat_completions_with_tool_fallback",
    "warm_openai_compat_connection",
    "warm_openai_connection",
    "warm_provider_connection",
]
