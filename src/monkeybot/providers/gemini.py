"""Vertex Gemini streaming via the official ``google-genai`` SDK (no LangChain in this module)."""

from __future__ import annotations

import base64
import binascii
import json
import logging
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
# Prefix marks signatures stored as base64 by :func:`_normalize_signature` so
# replay can distinguish them from legacy plain UTF-8 strings that happen to
# be valid base64 alphabet (would otherwise silently mis-decode).
_SIGNATURE_B64_PREFIX = "b64:"

_log = logging.getLogger(__name__)

# Whole-request cap, in milliseconds. google-genai maps this to
# ``aiohttp.ClientTimeout(total=...)``, so it bounds a call that never returns.
# A silent stream that is still open is bounded by the loop's idle timeout.
_GEMINI_HTTP_TIMEOUT_MS = 900_000

# Keep this in sync when onboarding another Vertex Gemini model that must use "global".
_GLOBAL_VERTEX_MODEL_IDS = frozenset({"gemini-3-flash-preview"})


def _normalize_vertex_model(model: str) -> str:
    """Return a ``model`` value accepted by ``google.genai`` for Vertex (see SDK docstring).

    Accepts bare ids (``gemini-2.5-flash``), ``models/...``, ``publishers/...``, ``google/...``,
    or a full ``projects/.../locations/.../publishers/google/models/...`` resource name.
    Strips a mistaken ``models/`` prefix when using the Vertex client (Vertex uses bare ids
    or publisher paths, not the AI Studio ``models/`` prefix).
    """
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
    """If ``model`` is a full Vertex resource, return the ``locations/{loc}`` segment."""
    if not model.startswith("projects/") or "/locations/" not in model:
        return None
    try:
        idx = model.index("/locations/") + len("/locations/")
        return model[idx:].split("/", 1)[0].strip() or None
    except (ValueError, IndexError):
        return None


def _vertex_project_and_location(model_param: str) -> tuple[str, str]:
    """Resolve project id and API location for ``genai.Client(vertexai=True, ...)``.

    Some preview model ids are not published under regional
    endpoints like ``us-central1``; Vertex serves them from ``global`` unless you override
    ``VERTEX_AI_LOCATION`` / ``GOOGLE_CLOUD_LOCATION``.
    """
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

    tail = model_param.split("/")[-1]
    if tail.lower() in _GLOBAL_VERTEX_MODEL_IDS:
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
    """Return a real ``ThinkingLevel`` member, or None when the SDK does not list it.

    The SDK's enum accepts unknown strings with only a warning and then sends them.
    Callers must not pass those through.
    """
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
    """True when a 400 names Gemini's ``include_thoughts`` field."""
    if not is_status_400(exc):
        return False
    compact = str(exc).lower().replace("_", "")
    return "includethoughts" in compact


def _gemini_blames_thinking(exc: BaseException) -> bool:
    """True when a 400 names Gemini's thinking config as the rejected field."""
    if not is_status_400(exc):
        return False
    compact = str(exc).lower().replace("_", "")
    # Thinking-only models reject budget 0 with "Budget 0 is invalid. This model
    # only works in thinking mode." without naming the field.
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
    """Set ``thinking_config``. Effort wins over a token budget; they must not both be sent.

    ``off`` / ``none`` / ``disabled`` disable thinking with budget 0. A level the
    installed SDK lists is sent as ``thinking_level``. Anything else, including any
    level on an SDK without ``ThinkingLevel``, falls back to the token budget so an
    unsupported string cannot fail the request. A level, budget 0, or
    ``include_thoughts`` that ``model`` already rejected is not sent again.

    When ``include_thoughts`` is True and thinking is enabled (by effort or a
    positive budget), ``include_thoughts=True`` is added so Vertex returns thought
    summaries instead of omitting them.

    Returns the level, budget 0, or ``include_thoughts`` flag that was sent, so a
    400 against it can be remembered and retried without it. Empty otherwise.
    """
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
        # This model only works in thinking mode, so use its default.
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
    """Remember ``sent`` when a 400 blames the thinking config. True when worth retrying.

    Only True once the memory holds what is being remembered, so the retry cannot
    resend it.
    """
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
    # A media-only result (e.g. load_file on an image) must not surface as a
    # nameless empty functionResponse — the pixels arrive as sibling
    # inline_data parts (see _media_parts_from_blocks), but the model still
    # needs the functionResponse itself to say something happened.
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
    """A pure user turn (no tool results) opens an active thought-signature loop.

    Gemini's turn boundary is the most recent user message that is *not* a
    ``functionResponse`` turn. Mid-conversation system-context updates are often
    folded into the trailing tool-result user message as extra ``Text`` blocks;
    those must not reset the loop or we strip ``thoughtSignature`` from earlier
    ``functionCall`` parts that Gemini still validates → 400 missing signature.
    """
    if message.role != "user":
        return False
    if any(isinstance(b, ToolResponse) for b in message.content):
        return False
    return bool(message.content)


def _active_loop_start_index(messages: Sequence[Message]) -> int | None:
    """Return the index of the most recent user-loop boundary, or ``None``.

    Goose's contract: only messages from this index onward must replay
    ``thoughtSignature`` to satisfy Vertex Gemini's strict validation.
    """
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
    """Coerce SDK ``thought_signature`` (bytes or str) to a JSON-safe string.

    The google-genai SDK exposes signatures as ``bytes``. Real Gemini thought
    signatures are opaque binary, so we always store ``bytes`` as prefixed
    standard base64 (``b64:…``). Passing a base64 *string* into
    ``Part(thought_signature=...)`` makes the SDK base64-decode it; passing
    ``bytes`` uses them as-is — so replay must restore the original byte
    sequence (see :func:`_signature_wire_bytes`).
    """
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
    """Convert a stored signature string to bytes for ``types.Part``.

    - Synthetic skip tokens must be sent as literal UTF-8 bytes (the SDK
      base64-decodes *strings*, which would corrupt the sentinel).
    - Prefixed (``b64:``) values from :func:`_normalize_signature` decode as
      base64 payload.
    - Unprefixed values: try strict base64 (pre-prefix storage / older PR
      builds), else legacy/test plain UTF-8 text.
    """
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
    """Index of the active tool loop, after rejecting an empty tool name.

    ``None`` when ``rest`` is empty. A history with no user-text boundary is
    treated as one active loop so signatures are still attached.
    """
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
    # No clear user-text boundary (e.g. repaired tool-only history): treat the
    # whole transcript as the active loop so we still attach signatures / synthetic.
    if active_start is None and rest:
        _log.debug(
            "Gemini history has no user-loop boundary; treating full history as active loop %s",
            kv(n_messages=len(rest)),
        )
        return 0
    return active_start


def _content_for_message(message: Message, *, in_active_loop: bool, types: Any) -> Any:
    """One ``Content`` for ``message``.

    ``in_active_loop`` decides whether thought signatures and thinking blocks
    are attached. The synthetic signature, when needed, goes on this message's
    first tool call only.
    """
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
            # Vertex has no redacted-thinking wire type. Drop so a
            # credential-egress redaction does not fail the next Gemini turn
            # (mirrors Bedrock Converse omitting RedactedThinking).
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
    """Build ``google.genai.types.Content`` list from harness messages (no system rows).

    Vertex Gemini 2.5+ enforces ``thoughtSignature`` round-trip on the active
    conversation loop. This builder mirrors Goose's contract:

    - Signatures are re-attached to ``functionCall`` and reasoning parts in the
      active loop (from the last user-loop boundary onward).
    - Earlier turns drop signatures (Vertex would reject them as stale).
    - If the active loop's first model tool call has no captured signature, a
      synthetic placeholder (``skip_thought_signature_validator``) is inserted
      so Vertex skips strict validation rather than 400-ing.
    - ``Thinking`` blocks are round-tripped as ``Part(text, thought=True,
      thought_signature=...)`` only inside the active loop.
    """
    from google.genai import types

    active_start = _gemini_active_start(rest)
    contents: list[Any] = []
    for idx, message in enumerate(rest):
        in_active_loop = active_start is not None and idx >= active_start
        contents.append(_content_for_message(message, in_active_loop=in_active_loop, types=types))
    return contents


async def _messages_to_contents_sliced(rest: Sequence[Message]) -> list[Any]:
    """Same contents as :func:`_messages_to_contents`, handing the loop back between messages.

    Building one ``Content`` per message is pure Python and holds the GIL. At a
    full window that stalls every other session for the whole conversion.
    """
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


# Matches context_budget / estimate_anthropic_input_tokens (~4 chars per token).
_CHARS_PER_TOKEN = 4


def _estimate_developer_api_tool_tokens(
    tools: Sequence[ToolDef],
    *,
    vertex_google_search: bool = False,
) -> int:
    """Local tool-token estimate for AI Studio CountTokensConfig.

    The Developer API rejects ``tools`` on ``CountTokensConfig``, but ``stream``
    still sends function declarations (and optional ``google_search``). Without a
    local add-on, prompt estimates undercount and delay context compaction.
    """
    payloads: list[dict[str, Any]] = [t.to_model_schema() for t in tools]
    if vertex_google_search:
        payloads.append({"google_search": {}})
    if not payloads:
        return 0
    text = json.dumps(payloads, ensure_ascii=False, default=str)
    return max(1, len(text) // _CHARS_PER_TOKEN)


def _grounding_metadata_to_dict(gm: Any) -> dict[str, Any] | None:
    """Flatten Vertex ``GroundingMetadata`` into a small, wire-friendly dict.

    Only carries what a UI needs for citations/search-suggestion display: source
    chunks (title/uri) and web search queries. Returns ``None`` when there is
    nothing worth surfacing.
    """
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


# String fragments are buffered until the call is finished. The key is not a
# tool argument; ``_finalize_function_call_args`` strips it before the call is
# yielded.
_PARTIAL_ARGS_KEY = "\x00partial_args"


def _merge_function_call_args(existing: dict[str, Any], fc: Any) -> dict[str, Any]:
    """Merge one function-call chunk.

    Dict ``args`` and ``partial_args`` update the object. String ``partial_args``
    are concatenated and parsed once, when the call is finalized.
    """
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
    """Parse a buffered argument string into tool args and a parse error."""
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
    # Vertex Gemini implicit caching reports a single read count; there is no
    # separate cache-creation cost, so creation is 0 and the total equals the read.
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
        """Gemini streaming provider (Vertex AI or Google AI Studio).

        When ``api_key`` is provided, the provider connects to Google AI Studio
        (``generativelanguage.googleapis.com``). Otherwise it connects to Vertex AI
        using application default credentials or the project/location environment variables.

        ``max_output_tokens`` is a backward-compatible alias for ``max_tokens``.

        Native ``google_search`` grounding is opt-in per call via the
        ``vertex_google_search`` keyword on :meth:`stream` and
        :meth:`count_input_tokens` (Gemini-only; the runtime loop passes it only
        when ``provider.name == \"gemini\"``).
        """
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
        """Reuse a google-genai client for this API key or Vertex project and location.

        Location can follow the model (a global preview id versus ``us-central1``),
        so the cache key is the endpoint, not the model id.
        """
        from google import genai

        from monkeybot.providers._sdk_client import cached_sdk_client, sdk_env

        if self._api_key:
            api_key = self._api_key
            return cached_sdk_client(
                ("gemini-api",),
                lambda: genai.Client(
                    api_key=api_key,
                    http_options={"timeout": _GEMINI_HTTP_TIMEOUT_MS},
                ),
                # google-genai reads GOOGLE_* and GEMINI_* env in Client.__init__.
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
        # Developer API CountTokensConfig rejects system_instruction/tools/gen_cfg; fold system into contents.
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
                # Retry the count without thinking but do not remember the rejection:
                # count_tokens may check it more strictly than generate_content.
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
            # Developer API cannot count tool schemas; add a local estimate so
            # context-pressure / summarization gates are not systematically low.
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
        # Effort wins over the token budget. Auxiliary calls still force budget 0
        # via ``_resolve_thinking_budget`` and skip the configured effort.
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

                            # Per Goose: prefer the part's own signature, else carry forward
                            # from the most recent signed part in this stream.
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

        # Insertion order = provider stream arrival order. Do not sort by
        # call_id: Gemini thought_signature must stay on the first functionCall.
        # Tool calls come before usage so a token count is not treated as the
        # end of a reply that still has a tool request.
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
