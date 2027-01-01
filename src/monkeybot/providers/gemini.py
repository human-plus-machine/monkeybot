from __future__ import annotations

import base64
import binascii
import json
import logging
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from monkeybot.core.llm.provider import (
    Done,
    GroundingEvent,
    Message,
    ProviderEvent,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    UsageEvent,
)
from monkeybot.core.logging_utils import kv
from monkeybot.core.loop_yield import LoopYield
from monkeybot.core.types.content_blocks import (
    File,
    Image,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.types.interfaces import LLMError
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.providers._utils import safe_parse_tool_args, suppress_thinking_for_auxiliary_call
from monkeybot.providers.model_capabilities import requires_global_vertex_location
from monkeybot.providers.rejected_sampling import (
    is_status_400,
    remember_rejected_sampling,
    was_rejected,
)
from monkeybot.providers.request_budget import (
    request_bytes_sliced,
    trim_message_media_for_byte_budget,
)
from monkeybot.providers.sampling import (
    REASONING_EFFORT_NONE,
    normalize_reasoning_effort,
    resolve_model_sampling,
)

THOUGHT_SIGNATURE_KEY = "thoughtSignature"
SYNTHETIC_THOUGHT_SIGNATURE = "skip_thought_signature_validator"
_SIGNATURE_B64_PREFIX = "b64:"

_log = logging.getLogger(__name__)

_GEMINI_HTTP_TIMEOUT_MS = 900_000


def _normalize_vertex_model(model: str) -> str:
    m = (model or "").strip()
    if not m:
        raise LLMError("MODEL_NAME (model parameter) is empty.")
    if m.startswith("projects/"):
        return m
    if m.startswith("publishers/") or m.startswith("google/"):
        return m
    if m.startswith("models/"):
        return m[len("models/") :].strip()
    return m


def _location_from_full_vertex_model(model: str) -> str | None:
    if not model.startswith("projects/") or "/locations/" not in model:
        return None
    try:
        idx = model.index("/locations/") + len("/locations/")
        return model[idx:].split("/", 1)[0].strip() or None
    except (ValueError, IndexError):
        return None


def _vertex_project_and_location(model_param: str) -> tuple[str, str]:
    from monkeybot.core.config.snapshot import current_env

    project = (
        current_env("GCP_PROJECT_ID")
        or current_env("VERTEX_AI_PROJECT_ID")
        or current_env("GOOGLE_CLOUD_PROJECT")
    )
    if not project or not str(project).strip():
        raise LLMError(
            "Set VERTEX_AI_PROJECT_ID, GCP_PROJECT_ID, or GOOGLE_CLOUD_PROJECT for Vertex Gemini."
        )
    explicit = current_env("VERTEX_AI_LOCATION") or current_env("GOOGLE_CLOUD_LOCATION")
    if explicit and str(explicit).strip():
        return str(project).strip(), str(explicit).strip()

    embedded = _location_from_full_vertex_model(model_param)
    if embedded:
        return str(project).strip(), embedded

    if requires_global_vertex_location(model_param):
        return str(project).strip(), "global"

    return str(project).strip(), "us-central1"


_THINKING_DISABLED = 0
"""Sentinel passed as ``thinking_budget`` to explicitly disable Gemini extended thinking.

Distinct from ``-1`` (the "omit ThinkingConfig" default) so auxiliary calls can
send ``ThinkingConfig(thinking_budget=0)`` to the API, which instructs the server
not to think rather than leaving it to the server's default for the model.
"""


def _resolve_thinking_budget(
    configured: int | None,
    *,
    override: int | None,
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
) -> int:
    if override is not None:
        thinking_budget = int(override)
    elif configured is not None:
        thinking_budget = int(configured)
    else:
        from monkeybot.core.config.snapshot import current_env

        thinking_budget = int(current_env("MODEL_THINKING_BUDGET", "-1"))
    if suppress_thinking_for_auxiliary_call(messages, tools):
        return _THINKING_DISABLED
    return thinking_budget


_UNKNOWN_GEMINI_LEVELS: set[str] = set()


def _known_thinking_level(types: Any, effort: str) -> Any | None:
    level_enum = getattr(types, "ThinkingLevel", None)
    members = getattr(level_enum, "__members__", None)
    if not isinstance(members, Mapping):
        return None
    member = members.get(effort.strip().upper())
    if member is None:
        return None
    name = getattr(member, "name", str(member))
    if name == "THINKING_LEVEL_UNSPECIFIED":
        return None
    return member


def _warn_unknown_gemini_level(effort: str) -> None:
    if effort in _UNKNOWN_GEMINI_LEVELS:
        return
    _UNKNOWN_GEMINI_LEVELS.add(effort)
    _log.warning(
        "reasoning_effort %r is not a Gemini thinking level "
        "(minimal, low, medium, high); using thinking_budget",
        effort,
    )


def _gemini_blames_include_thoughts(exc: BaseException) -> bool:
    if not is_status_400(exc):
        return False
    compact = str(exc).lower().replace("_", "")
    return "includethoughts" in compact


def _gemini_blames_thinking(exc: BaseException) -> bool:
    if not is_status_400(exc):
        return False
    compact = str(exc).lower().replace("_", "")
    return any(
        token in compact
        for token in (
            "thinkinglevel",
            "thinkingconfig",
            "thinkingbudget",
            "thinking mode",
            "includethoughts",
        )
    )


def _apply_thinking_config(
    types: Any,
    cfg_kwargs: dict[str, Any],
    *,
    effort: str | None,
    budget: int,
    model: str = "",
    include_thoughts: bool = False,
) -> dict[str, object]:
    want_thoughts = include_thoughts and not was_rejected("gemini", model, "include_thoughts", True)
    effort = normalize_reasoning_effort(effort)
    if effort == REASONING_EFFORT_NONE:
        if not was_rejected("gemini", model, "thinking_budget", _THINKING_DISABLED):
            budget = _THINKING_DISABLED
    elif effort and not was_rejected("gemini", model, "thinking_level", effort):
        level = _known_thinking_level(types, effort)
        if level is None:
            _warn_unknown_gemini_level(effort)
        else:
            thinking_kwargs: dict[str, Any] = {"thinking_level": level}
            sent: dict[str, object] = {"thinking_level": effort}
            if want_thoughts:
                thinking_kwargs["include_thoughts"] = True
                sent["include_thoughts"] = True
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_kwargs)
            return sent
    if budget == _THINKING_DISABLED and was_rejected(
        "gemini", model, "thinking_budget", _THINKING_DISABLED
    ):
        budget = -1
    if budget == _THINKING_DISABLED:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=budget)
        return {"thinking_budget": _THINKING_DISABLED}
    if budget != -1:
        thinking_kwargs = {"thinking_budget": budget}
        if want_thoughts:
            thinking_kwargs["include_thoughts"] = True
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_kwargs)
        return {"include_thoughts": True} if want_thoughts else {}
    return {}


def _remember_rejected_thinking(
    model: str,
    sent: Mapping[str, object],
    exc: BaseException,
) -> bool:
    if not sent or not _gemini_blames_thinking(exc):
        return False
    blames_include = _gemini_blames_include_thoughts(exc)
    other_sent = {k: v for k, v in sent.items() if k != "include_thoughts"}
    if blames_include and "include_thoughts" in sent:
        compact = str(exc).lower().replace("_", "")
        blames_other = any(
            token in compact for token in ("thinkinglevel", "thinkingbudget", "thinking mode")
        )
        to_remember: Mapping[str, object] = sent if blames_other else {"include_thoughts": True}
    elif other_sent:
        to_remember = other_sent
    else:
        return False
    remember_rejected_sampling("gemini", model, to_remember)
    return all(was_rejected("gemini", model, name, value) for name, value in to_remember.items())


def _split_system_and_rest(messages: Sequence[Message]) -> tuple[str, list[Message]]:
    systems: list[str] = []
    rest: list[Message] = []
    for m in messages:
        if m.role == "system":
            texts = [b.text for b in m.content if isinstance(b, Text)]
            systems.append("\n\n".join(texts))
        else:
            rest.append(m)
    joined = "\n\n".join(s for s in systems if s).strip()
    return joined, rest


def _flatten_tool_response_result(block: ToolResponse) -> str:
    parts: list[str] = []
    has_media = False
    for b in block.result:
        if isinstance(b, Text):
            parts.append(b.text)
        elif isinstance(b, (Image, File)):
            has_media = True
            continue
        else:
            raise LLMError(
                f"Cannot replay tool result to Vertex: unsupported result block {type(b).__name__}"
            )
    text = "".join(parts)
    if text:
        return text
    return "(see attached image)" if has_media else "(no output)"


def _media_parts_from_blocks(blocks: Sequence[object]) -> list[Any]:
    import base64

    from google.genai import types

    parts: list[Any] = []
    for b in blocks:
        if isinstance(b, (Image, File)):
            parts.append(
                types.Part(
                    inline_data=types.Blob(
                        mime_type=b.mime_type,
                        data=base64.b64decode(b.data),
                    )
                )
            )
    return parts


def _is_user_loop_boundary(message: Message) -> bool:
    if message.role != "user":
        return False
    if any(isinstance(b, ToolResponse) for b in message.content):
        return False
    return bool(message.content)


def _active_loop_start_index(messages: Sequence[Message]) -> int | None:
    for i in range(len(messages) - 1, -1, -1):
        if _is_user_loop_boundary(messages[i]):
            return i
    return None


def _signature_from_metadata(metadata: dict[str, object] | None) -> str | None:
    if not metadata:
        return None
    sig = metadata.get(THOUGHT_SIGNATURE_KEY)
    return sig if isinstance(sig, str) and sig else None


def _normalize_signature(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        if not value:
            return None
        return _SIGNATURE_B64_PREFIX + base64.b64encode(value).decode("ascii")
    if isinstance(value, str):
        return value or None
    return None


def _signature_wire_bytes(sig: str) -> bytes:
    if sig == SYNTHETIC_THOUGHT_SIGNATURE:
        return sig.encode("utf-8")
    if sig.startswith(_SIGNATURE_B64_PREFIX):
        payload = sig[len(_SIGNATURE_B64_PREFIX) :]
        try:
            return base64.b64decode(payload, validate=True)
        except binascii.Error:
            _log.debug(
                "Gemini thought signature has b64: prefix but failed to decode; "
                "using UTF-8 bytes %s",
                kv(sig_len=len(sig)),
            )
            return sig.encode("utf-8")
    try:
        return base64.b64decode(sig, validate=True)
    except binascii.Error:
        _log.debug(
            "Gemini thought signature is not base64; using UTF-8 bytes (legacy/plain) %s",
            kv(sig_len=len(sig)),
        )
        return sig.encode("utf-8")


def _gemini_active_start(rest: Sequence[Message]) -> int | None:
    for message in rest:
        if message.role != "user":
            continue
        for block in message.content:
            if isinstance(block, ToolResponse) and not str(block.tool_name or "").strip():
                raise LLMError(
                    "Cannot replay tool result to Vertex: empty tool_name "
                    f"(tool_call_id={block.id!r})."
                )

    active_start = _active_loop_start_index(rest)
    if active_start is None and rest:
        _log.debug(
            "Gemini history has no user-loop boundary; treating full history as active loop %s",
            kv(n_messages=len(rest)),
        )
        return 0
    return active_start


def _content_for_message(message: Message, *, in_active_loop: bool, types: Any) -> Any:
    gemini_role = "user" if message.role == "user" else "model"
    needs_synthetic_for_first_model_tool_call = in_active_loop and message.role != "user"
    parts: list[Any] = []
    for block in message.content:
        if isinstance(block, Text):
            parts.append(types.Part(text=block.text))
        elif isinstance(block, (Image, File)):
            parts.extend(_media_parts_from_blocks([block]))
        elif isinstance(block, Thinking):
            if not in_active_loop:
                continue
            kwargs: dict[str, Any] = {"text": block.thinking, "thought": True}
            if block.signature:
                kwargs["thought_signature"] = _signature_wire_bytes(block.signature)
            parts.append(types.Part(**kwargs))
        elif isinstance(block, RedactedThinking):
            continue
        elif isinstance(block, ToolRequest):
            fc_kwargs: dict[str, Any] = {
                "name": block.name,
                "args": dict(block.args),
                "id": block.id,
            }
            part_kwargs: dict[str, Any] = {
                "function_call": types.FunctionCall(**fc_kwargs),
            }
            if in_active_loop:
                sig = _signature_from_metadata(block.metadata)
                if sig is None and needs_synthetic_for_first_model_tool_call:
                    sig = SYNTHETIC_THOUGHT_SIGNATURE
                if sig is not None:
                    part_kwargs["thought_signature"] = _signature_wire_bytes(sig)
            needs_synthetic_for_first_model_tool_call = False
            parts.append(types.Part(**part_kwargs))
        elif isinstance(block, ToolResponse):
            parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=block.id or None,
                        name=block.tool_name,
                        response={"result": _flatten_tool_response_result(block)},
                    )
                )
            )
            parts.extend(_media_parts_from_blocks(block.result))
        else:
            raise LLMError(
                f"Cannot replay message to Vertex Gemini: unsupported block {type(block).__name__}"
            )
    if not parts:
        parts.append(types.Part(text=""))
    return types.Content(role=gemini_role, parts=parts)


def _messages_to_contents(rest: Sequence[Message]) -> list[Any]:
    from google.genai import types

    active_start = _gemini_active_start(rest)
    contents: list[Any] = []
    for idx, message in enumerate(rest):
        in_active_loop = active_start is not None and idx >= active_start
        contents.append(_content_for_message(message, in_active_loop=in_active_loop, types=types))
    return contents


async def _messages_to_contents_sliced(rest: Sequence[Message]) -> list[Any]:
    from google.genai import types

    active_start = _gemini_active_start(rest)
    pace = LoopYield()
    contents: list[Any] = []
    for idx, message in enumerate(rest):
        in_active_loop = active_start is not None and idx >= active_start
        contents.append(_content_for_message(message, in_active_loop=in_active_loop, types=types))
        await pace.tick()
    return contents


def _tool_defs_to_declarations(tools: Sequence[ToolDef]) -> list[Any]:
    from google.genai import types

    out: list[Any] = []
    for t in tools:
        model_schema = t.to_model_schema()
        params = (
            dict(model_schema["input_schema"])
            if model_schema["input_schema"]
            else {"type": "object"}
        )
        out.append(
            types.FunctionDeclaration(
                name=model_schema["name"],
                description=model_schema["description"] or "",
                parameters_json_schema=params,
            )
        )
    return out


_CHARS_PER_TOKEN = 4


def _estimate_developer_api_tool_tokens(
    tools: Sequence[ToolDef],
    *,
    vertex_google_search: bool = False,
) -> int:
    payloads: list[dict[str, Any]] = [t.to_model_schema() for t in tools]
    if vertex_google_search:
        payloads.append({"google_search": {}})
    if not payloads:
        return 0
    text = json.dumps(payloads, ensure_ascii=False, default=str)
    return max(1, len(text) // _CHARS_PER_TOKEN)


def _grounding_metadata_to_dict(gm: Any) -> dict[str, Any] | None:
    if gm is None:
        return None
    chunks: list[dict[str, str]] = []
    for chunk in getattr(gm, "grounding_chunks", None) or []:
        web = getattr(chunk, "web", None)
        if web is None:
            continue
        title = str(getattr(web, "title", "") or "")
        uri = str(getattr(web, "uri", "") or "")
        if title or uri:
            chunks.append({"title": title, "uri": uri})
    queries = [str(q) for q in (getattr(gm, "web_search_queries", None) or [])]
    if not chunks and not queries:
        return None
    out: dict[str, Any] = {}
    if chunks:
        out["sources"] = chunks
    if queries:
        out["search_queries"] = queries
    return out


_PARTIAL_ARGS_KEY = "\x00partial_args"


def _merge_function_call_args(existing: dict[str, Any], fc: Any) -> dict[str, Any]:
    raw = existing.get(_PARTIAL_ARGS_KEY, "")
    if not isinstance(raw, str):
        raw = ""
    merged = {key: value for key, value in existing.items() if key != _PARTIAL_ARGS_KEY}
    if isinstance(getattr(fc, "args", None), dict):
        merged.update(fc.args)
    partial = getattr(fc, "partial_args", None)
    if isinstance(partial, dict):
        merged.update(partial)
    elif isinstance(partial, str) and (raw or partial.strip()):
        raw = f"{raw}{partial}"
    if raw:
        merged[_PARTIAL_ARGS_KEY] = raw
    return merged


def _finalize_function_call_args(
    merged: dict[str, Any],
    *,
    call_id: str,
    tool_name: str,
) -> tuple[dict[str, Any], str | None]:
    raw = merged.get(_PARTIAL_ARGS_KEY, "")
    public = {key: value for key, value in merged.items() if key != _PARTIAL_ARGS_KEY}
    if not isinstance(raw, str) or not raw.strip():
        return public, None
    parsed, error = safe_parse_tool_args(
        raw, call_id=call_id, tool_name=tool_name, provider="gemini"
    )
    if error is not None:
        return {}, error
    public.update(parsed)
    return public, None


def _usage_from_response(um: Any) -> UsageEvent | None:
    if um is None:
        return None
    inp = int(getattr(um, "prompt_token_count", 0) or 0)
    out = int(getattr(um, "candidates_token_count", 0) or 0)
    cache_read = int(getattr(um, "cached_content_token_count", 0) or 0)
    return UsageEvent(
        input_tokens=inp,
        output_tokens=out,
        cached_tokens=cache_read,
        cache_read_tokens=cache_read,
        cache_creation_tokens=0,
    )


class GeminiProvider:
    def __init__(
        self,
        *,
        supports_streaming: bool = True,
        temperature: float | None = None,
        max_tokens: int | None = None,
        max_output_tokens: int | None = None,
        thinking_budget: int | None = None,
        reasoning_effort: str | None = None,
        api_key: str | None = None,
    ) -> None:
        if (
            max_output_tokens is not None
            and max_tokens is not None
            and max_output_tokens != max_tokens
        ):
            raise ValueError("pass only one of max_tokens or max_output_tokens")
        effective_max_tokens = max_tokens if max_tokens is not None else max_output_tokens
        self._supports_streaming = supports_streaming
        sampling = resolve_model_sampling(
            temperature=temperature,
            max_tokens=effective_max_tokens,
            reasoning_effort=reasoning_effort,
        )
        self._temperature = sampling.temperature
        self._max_tokens = sampling.max_tokens
        self._thinking_budget = thinking_budget
        self._reasoning_effort = sampling.reasoning_effort
        self._api_key = api_key

    def _client(self, model_param: str) -> Any:
        from google import genai

        from monkeybot.providers._sdk_client import cached_sdk_client, sdk_env

        if self._api_key:
            api_key = self._api_key
            if os.environ.get("GOOGLE_GENAI_API_VERSION"):
                return cached_sdk_client(
                    ("gemini-api",),
                    lambda: genai.Client(
                        api_key=api_key,
                        http_options={"timeout": _GEMINI_HTTP_TIMEOUT_MS},
                    ),
                    fingerprint=(api_key, sdk_env("GOOGLE_", "GEMINI_"), _GEMINI_HTTP_TIMEOUT_MS),
                )
            return cached_sdk_client(
                ("gemini-api",),
                lambda: genai.Client(
                    api_key=api_key,
                    http_options={"timeout": _GEMINI_HTTP_TIMEOUT_MS, "api_version": "v1beta"},
                ),
                fingerprint=(api_key, sdk_env("GOOGLE_", "GEMINI_"), _GEMINI_HTTP_TIMEOUT_MS),
            )
        project, location = _vertex_project_and_location(model_param)
        return cached_sdk_client(
            ("gemini-vertex", project, location),
            lambda: genai.Client(
                vertexai=True,
                project=project,
                location=location,
                http_options={"timeout": _GEMINI_HTTP_TIMEOUT_MS},
            ),
            fingerprint=(sdk_env("GOOGLE_", "GEMINI_"), _GEMINI_HTTP_TIMEOUT_MS),
        )

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def supports_streaming(self) -> bool:
        return self._supports_streaming

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        vertex_google_search: bool = False,
    ) -> int:
        model_param = _normalize_vertex_model(model)
        try:
            from google.genai import types
        except ImportError as exc:
            raise LLMError(
                "google-genai is required for GeminiProvider. Install with: uv sync (monkeybot dependencies)."
            ) from exc

        size = await request_bytes_sliced(messages, tools)
        messages = trim_message_media_for_byte_budget(
            messages,
            tools,
            provider=self.name,
            raise_if_oversized=False,
            known_bytes=size,
        )
        system_instruction, rest = _split_system_and_rest(messages)
        contents = await _messages_to_contents_sliced(rest)
        count_cfg_kwargs: dict[str, Any] = {}
        gen_cfg_kwargs: dict[str, Any] | None = None
        effort: str | None = None
        budget = -1
        if self._api_key:
            if system_instruction:
                contents = [
                    types.Content(role="user", parts=[types.Part(text=system_instruction)]),
                    *contents,
                ]
        else:
            if system_instruction:
                count_cfg_kwargs["system_instruction"] = system_instruction
            decls = _tool_defs_to_declarations(tools)
            count_tools: list[Any] = []
            if decls:
                count_tools.append(types.Tool(function_declarations=decls))
            if vertex_google_search:
                count_tools.append(types.Tool(google_search=types.GoogleSearch()))
            if count_tools:
                count_cfg_kwargs["tools"] = count_tools
            budget = _resolve_thinking_budget(
                self._thinking_budget,
                override=thinking_budget,
                messages=messages,
                tools=tools,
            )
            gen_cfg_kwargs = {
                "temperature": float(self._temperature),
                "max_output_tokens": int(self._max_tokens),
            }
            effort = (
                None
                if suppress_thinking_for_auxiliary_call(messages, tools)
                else self._reasoning_effort
            )

        client = self._client(model_param)
        with_thinking = True
        while True:
            sent: dict[str, object] = {}
            if gen_cfg_kwargs is not None:
                thinking_kwargs = dict(gen_cfg_kwargs)
                if with_thinking:
                    sent = _apply_thinking_config(
                        types,
                        thinking_kwargs,
                        effort=effort,
                        budget=budget,
                        model=model_param,
                    )
                count_cfg_kwargs["generation_config"] = types.GenerationConfig(**thinking_kwargs)
            ct_cfg = types.CountTokensConfig(**count_cfg_kwargs) if count_cfg_kwargs else None
            try:
                resp = await client.aio.models.count_tokens(
                    model=model_param,
                    contents=contents,
                    config=ct_cfg,
                )
            except LLMError:
                raise
            except Exception as exc:
                if sent and _gemini_blames_thinking(exc):
                    with_thinking = False
                    _log.warning(
                        "gemini count_tokens rejected thinking config, retrying without it %s",
                        kv(provider="gemini", model=model, dropped=sorted(sent)),
                    )
                    continue
                _log.warning(
                    "Gemini count_tokens error %s",
                    kv(
                        provider="gemini",
                        model=model,
                        n_messages=len(messages),
                        n_tools=len(tools),
                    ),
                    exc_info=True,
                )
                raise LLMError(str(exc)) from exc
            break
        total = int(resp.total_tokens or 0)
        if self._api_key:
            total += _estimate_developer_api_tool_tokens(
                tools, vertex_google_search=vertex_google_search
            )
        return total

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        vertex_google_search: bool = False,
    ) -> AsyncIterator[ProviderEvent]:
        model_param = _normalize_vertex_model(model)
        try:
            from google.genai import types
        except ImportError as exc:
            raise LLMError(
                "google-genai is required for GeminiProvider. Install with: uv sync (monkeybot dependencies)."
            ) from exc

        temperature = float(self._temperature)
        max_tokens = int(self._max_tokens)
        thinking_budget = _resolve_thinking_budget(
            self._thinking_budget,
            override=thinking_budget,
            messages=messages,
            tools=tools,
        )

        size = await request_bytes_sliced(messages, tools)
        messages = trim_message_media_for_byte_budget(
            messages, tools, provider=self.name, known_bytes=size
        )
        system_instruction, rest = _split_system_and_rest(messages)
        contents = await _messages_to_contents_sliced(rest)

        decls = _tool_defs_to_declarations(tools)
        stream_tools: list[Any] = []
        if decls:
            stream_tools.append(types.Tool(function_declarations=decls))
        if vertex_google_search:
            stream_tools.append(types.Tool(google_search=types.GoogleSearch()))

        client = self._client(model_param)
        effort = (
            None
            if suppress_thinking_for_auxiliary_call(messages, tools)
            else self._reasoning_effort
        )

        pending_tools: dict[str, ToolCall] = {}
        last_usage: Any = None
        last_signature: str | None = None
        grounding_meta: dict[str, Any] | None = None
        truncated = False

        while True:
            cfg_kwargs: dict[str, Any] = {
                "temperature": temperature,
                "max_output_tokens": max_tokens,
            }
            if system_instruction:
                cfg_kwargs["system_instruction"] = system_instruction
            sent = _apply_thinking_config(
                types,
                cfg_kwargs,
                effort=effort,
                budget=thinking_budget,
                model=model_param,
                include_thoughts=True,
            )
            if stream_tools:
                cfg_kwargs["tools"] = stream_tools

            config = types.GenerateContentConfig(**cfg_kwargs)
            pending_tools = {}
            last_usage = None
            last_signature = None
            grounding_meta = None
            truncated = False
            yielded = False
            try:
                stream_it = await client.aio.models.generate_content_stream(
                    model=model_param,
                    contents=contents,
                    config=config,
                )
                async for resp in stream_it:
                    if getattr(resp, "usage_metadata", None) is not None:
                        last_usage = resp.usage_metadata

                    for cand in resp.candidates or []:
                        fr = getattr(cand, "finish_reason", None)
                        if fr is not None:
                            fr_name = str(getattr(fr, "name", fr)).upper()
                            if "MAX_TOKEN" in fr_name:
                                truncated = True
                        cand_gm = _grounding_metadata_to_dict(
                            getattr(cand, "grounding_metadata", None)
                        )
                        if cand_gm is not None:
                            if grounding_meta is not None and cand_gm != grounding_meta:
                                _log.debug(
                                    "grounding metadata replaced by later candidate %s",
                                    kv(provider="gemini", model=model),
                                )
                            grounding_meta = cand_gm
                        content = getattr(cand, "content", None)
                        if content is None or not content.parts:
                            continue
                        for part in content.parts:
                            part_sig = _normalize_signature(
                                getattr(part, "thought_signature", None)
                            )
                            if part_sig:
                                last_signature = part_sig

                            is_thought = bool(getattr(part, "thought", False))
                            if is_thought:
                                txt = getattr(part, "text", None) or ""
                                if txt:
                                    yielded = True
                                    yield ThinkingDelta(
                                        text=txt,
                                        signature=last_signature,
                                    )
                                continue

                            if part.text:
                                yielded = True
                                yield TextDelta(text=part.text)

                            fc = part.function_call
                            if fc is None:
                                continue
                            name = str(getattr(fc, "name", "") or "")
                            if not name:
                                continue
                            fid = str(getattr(fc, "id", "") or "")
                            key = fid if fid else f"anon:{name}"
                            prev = pending_tools.get(key)
                            prev_args: dict[str, Any] = dict(prev.args) if prev else {}
                            merged_args = _merge_function_call_args(prev_args, fc)
                            call_id = fid if fid else key

                            effective_sig = part_sig or last_signature
                            prev_meta = dict(prev.metadata) if prev and prev.metadata else {}
                            if effective_sig:
                                prev_meta[THOUGHT_SIGNATURE_KEY] = effective_sig

                            pending_tools[key] = ToolCall(
                                call_id=call_id,
                                name=name,
                                args=merged_args,
                                metadata=prev_meta or None,
                            )
            except LLMError:
                raise
            except Exception as exc:
                if not yielded and _remember_rejected_thinking(model_param, sent, exc):
                    _log.warning(
                        "gemini rejected thinking config, retrying without it %s",
                        kv(provider="gemini", model=model, dropped=sorted(sent)),
                    )
                    continue
                _log.warning(
                    "Gemini stream error %s",
                    kv(
                        provider="gemini",
                        model=model,
                        n_messages=len(messages),
                        n_tools=len(tools),
                    ),
                    exc_info=True,
                )
                raise LLMError(str(exc)) from exc
            break

        if grounding_meta is not None:
            yield GroundingEvent(
                sources=list(grounding_meta.get("sources", [])),
                search_queries=list(grounding_meta.get("search_queries", [])),
            )

        for tool_call in pending_tools.values():
            args, parse_error = _finalize_function_call_args(
                dict(tool_call.args),
                call_id=tool_call.call_id,
                tool_name=tool_call.name,
            )
            yield ToolCall(
                call_id=tool_call.call_id,
                name=tool_call.name,
                args=args,
                parse_error=parse_error,
                metadata=tool_call.metadata,
            )

        ev = _usage_from_response(last_usage)
        if ev is not None:
            yield ev

        yield Done(truncated=truncated)
