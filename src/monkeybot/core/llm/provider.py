from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol, TypeAlias, cast

from monkeybot.core.config.store import env_value
from monkeybot.core.types.content_blocks import ContentBlock, Text, ToolRequest, ToolResponse
from monkeybot.core.types.types_tools import ToolDef

Role: TypeAlias = Literal["user", "assistant", "system"]


@dataclass(frozen=True, kw_only=True, slots=True)
class Message:
    role: Role
    content: list[ContentBlock]
    row_id: str | None = field(default=None, compare=False)
    """Stable id of the stored history row; ``None`` until persisted. Kept when the
    row is rewritten in place or copied to another thread, so derive edited rows
    with ``dataclasses.replace`` rather than building a new ``Message``."""

    def __post_init__(self) -> None:
        if self.role not in ("user", "assistant", "system"):
            raise ValueError(f"invalid role: {self.role!r}")
        for i, block in enumerate(self.content):
            if not isinstance(block, ContentBlock):
                raise ValueError(f"content[{i}] must be ContentBlock, got {type(block).__name__}")

    def to_dict(self) -> dict[str, object]:
        return {"role": self.role, "content": [b.to_dict() for b in self.content]}

    @classmethod
    def from_dict(cls, d: Mapping[str, object]) -> Message:
        role = d.get("role")
        if role not in ("user", "assistant", "system"):
            raise ValueError(f"invalid role: {role!r}")
        raw_blocks = d.get("content", [])
        if raw_blocks is None:
            raw_blocks = []
        if not isinstance(raw_blocks, list):
            raise ValueError("content must be a list")
        blocks: list[ContentBlock] = []
        for item in raw_blocks:
            if not isinstance(item, dict):
                raise ValueError("content list elements must be JSON objects")
            blocks.append(ContentBlock.from_dict(item))
        return cls(role=role, content=blocks)

    @classmethod
    def text(cls, role: Role, text: str) -> Message:
        return cls(role=role, content=[Text(text=text)])


@dataclass(frozen=True, kw_only=True, slots=True)
class TextDelta:
    kind: Literal["text_delta"] = "text_delta"
    text: str


@dataclass(frozen=True, kw_only=True, slots=True)
class ThinkingDelta:
    kind: Literal["thinking_delta"] = "thinking_delta"
    text: str
    signature: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class ToolCall:
    kind: Literal["tool_call"] = "tool_call"
    call_id: str
    name: str
    args: dict[str, object]
    parse_error: str | None = None
    metadata: dict[str, object] | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class ToolInputDelta:
    kind: Literal["tool_input_delta"] = "tool_input_delta"
    call_id: str
    name: str
    delta: str


@dataclass(frozen=True, kw_only=True, slots=True)
class GroundingEvent:
    kind: Literal["grounding"] = "grounding"
    sources: list[dict[str, str]]
    search_queries: list[str]


@dataclass(frozen=True, kw_only=True, slots=True)
class ProviderCallHints:
    session_id: str | None = None
    cache_retention: Literal["none", "short", "long"] = "short"
    workspace_root: Path | None = None
    """Workspace for spill files. OpenAI-compat PDF extraction writes here."""
    context_window_tokens: int | None = None
    """Model context window. OpenAI-compat PDF extraction sizes spill budgets from this."""
    max_tokens: int | None = None
    """Per-call output cap. ``None`` keeps the provider's configured cap."""
    purpose: Literal["chat", "compaction_summary"] = "chat"


def cache_retention_from_env(cfg: Any | None = None) -> Literal["none", "short", "long"]:
    raw = env_value(cfg, "MODEL_CACHE_RETENTION", "short").strip().lower()
    if raw in ("none", "short", "long"):
        return raw  # type: ignore[return-value]
    return "short"


def gemini_extra_kwargs(provider: Provider, *, vertex_google_search: bool) -> dict[str, bool]:
    if vertex_google_search and getattr(provider, "name", None) == "gemini":
        return {"vertex_google_search": True}
    return {}


_HINT_PROVIDERS = frozenset(
    {
        "claude",
        "vertex-claude",
        "bedrock",
        "openai",
        "ollama",
        "ollama-cloud",
        "ollama-local",
        "openrouter",
        "nvidia",
        "huggingface",
        "fireworks",
    }
)

_OUTPUT_CAP_PROVIDERS = frozenset({"bedrock", "claude", "vertex-claude"})


def supports_output_cap_override(provider: Provider) -> bool:
    return provider.name in _OUTPUT_CAP_PROVIDERS


def provider_call_hints_kwargs(
    provider: Provider,
    hints: ProviderCallHints | None,
) -> dict[str, Any]:
    if hints is None:
        return {}
    if getattr(provider, "name", None) in _HINT_PROVIDERS:
        return {"hints": hints}
    return {}


async def provider_count_input_tokens(
    provider: Provider,
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
    *,
    model: str,
    thinking_budget: int | None = None,
    vertex_google_search: bool = False,
    hints: ProviderCallHints | None = None,
) -> int:
    kwargs: dict[str, Any] = {"model": model, "thinking_budget": thinking_budget}
    kwargs.update(gemini_extra_kwargs(provider, vertex_google_search=vertex_google_search))
    kwargs.update(provider_call_hints_kwargs(provider, hints))
    if kwargs.keys() - {"model", "thinking_budget"}:
        return int(await cast(Any, provider).count_input_tokens(messages, tools, **kwargs))
    return await provider.count_input_tokens(messages, tools, **kwargs)


def _schema_accepts_array(prop: object) -> bool:
    if not isinstance(prop, Mapping):
        return False
    prop_type = prop.get("type")
    if prop_type == "array":
        return True
    if isinstance(prop_type, list) and "array" in prop_type:
        return True
    for branch_key in ("anyOf", "oneOf"):
        branches = prop.get(branch_key)
        if isinstance(branches, list) and any(_schema_accepts_array(b) for b in branches):
            return True
    return False


def normalize_tool_call_args(
    args: Mapping[str, object],
    input_schema: Mapping[str, object] | None,
) -> dict[str, object]:
    raw_props = input_schema.get("properties") if isinstance(input_schema, Mapping) else None
    if not isinstance(raw_props, Mapping):
        return dict(args)
    out = dict(args)
    for key, value in args.items():
        if not isinstance(value, str) or not _schema_accepts_array(raw_props.get(key)):
            continue
        stripped = value.strip()
        if not (stripped.startswith("[") and stripped.endswith("]")):
            continue
        try:
            parsed: object = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            out[key] = parsed
    return out


async def _normalize_stream_tool_calls(
    stream: AsyncIterator[ProviderEvent],
    tools: Sequence[ToolDef],
) -> AsyncIterator[ProviderEvent]:
    schemas: dict[str, dict[str, object]] = {
        t.name: t.input_schema for t in tools if isinstance(t.input_schema, Mapping)
    }
    async with aclosing(stream):  # type: ignore[type-var]
        async for event in stream:
            if isinstance(event, ToolCall) and event.parse_error is None:
                schema = schemas.get(event.name)
                if schema is not None:
                    normalized = normalize_tool_call_args(event.args, schema)
                    if normalized != event.args:
                        yield replace(event, args=normalized)
                        continue
            yield event


def provider_stream(
    provider: Provider,
    messages: Sequence[Message],
    tools: Sequence[ToolDef],
    *,
    model: str,
    thinking_budget: int | None = None,
    vertex_google_search: bool = False,
    hints: ProviderCallHints | None = None,
) -> AsyncIterator[ProviderEvent]:
    kwargs: dict[str, Any] = {"model": model, "thinking_budget": thinking_budget}
    kwargs.update(gemini_extra_kwargs(provider, vertex_google_search=vertex_google_search))
    kwargs.update(provider_call_hints_kwargs(provider, hints))
    if kwargs.keys() - {"model", "thinking_budget"}:
        raw = cast(
            AsyncIterator[ProviderEvent],
            cast(Any, provider).stream(messages, tools, **kwargs),
        )
    else:
        raw = provider.stream(messages, tools, **kwargs)
    if not tools:
        return raw
    return _normalize_stream_tool_calls(raw, tools)


@dataclass(frozen=True, kw_only=True, slots=True)
class UsageEvent:
    kind: Literal["usage"] = "usage"
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


@dataclass(frozen=True, slots=True)
class Done:
    kind: Literal["done"] = "done"
    truncated: bool = False


ProviderEvent: TypeAlias = (
    TextDelta | ThinkingDelta | ToolCall | ToolInputDelta | GroundingEvent | UsageEvent | Done
)


class Provider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def supports_streaming(self) -> bool: ...

    def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
    ) -> AsyncIterator[ProviderEvent]: ...

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
    ) -> int: ...


__all__ = [
    "Done",
    "GroundingEvent",
    "Message",
    "Provider",
    "ProviderCallHints",
    "ProviderEvent",
    "Role",
    "Text",
    "TextDelta",
    "ThinkingDelta",
    "ToolCall",
    "ToolDef",
    "ToolRequest",
    "ToolResponse",
    "UsageEvent",
    "cache_retention_from_env",
    "gemini_extra_kwargs",
    "provider_call_hints_kwargs",
    "provider_count_input_tokens",
    "provider_stream",
]
