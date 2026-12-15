"""Per-model sampling capability table.

Newer Claude models (Sonnet 5, Opus 4.7+) reject non-default ``temperature``
and manual extended-thinking ``budget_tokens`` with HTTP 400. xAI Grok on
Bedrock rejects ``temperature``. This table is the fast path: known prefixes
are gated here so no failed request is needed. For models not yet listed,
the retry-and-strip fallback in :func:`iter_stream_with_param_retry
<monkeybot.providers._utils.iter_stream_with_param_retry>` is the safety net —
this table does not need to be exhaustive to stay correct, only to stay fast.

Param names match the request kwargs the providers build (``temperature``,
``thinking``) so the table and the fallback speak one vocabulary.
"""

from __future__ import annotations

import re

# Sampling/thinking kwargs each model prefix is known to reject with HTTP 400.
# Default for an unlisted prefix: supports everything (matches every Claude
# model before Sonnet 5 / Opus 4.7).
UNSUPPORTED_SAMPLING_PARAMS: dict[str, frozenset[str]] = {
    "claude-haiku-5": frozenset({"temperature", "thinking"}),
    "claude-sonnet-5": frozenset({"temperature", "thinking"}),
    "claude-opus-4-7": frozenset({"temperature", "thinking"}),
    "claude-opus-4-8": frozenset({"temperature", "thinking"}),
    "xai": frozenset({"temperature"}),
    "amazon.ergo-1.0": frozenset({"temperature"}),
}

# Bedrock ids: optional ``bedrock/``, geo inference-profile prefix, then
# ``anthropic.`` for Claude. Vertex ids are already bare (``claude-sonnet-5@…``).
BEDROCK_GEO_PREFIXES: frozenset[str] = frozenset(
    {"us", "eu", "apac", "ap", "global", "au", "jp", "ca", "us-gov"}
)
_BEDROCK_SLASH = re.compile(r"^bedrock/", re.IGNORECASE)
_BEDROCK_GEO = re.compile(
    r"^(?:"
    + "|".join(re.escape(p) for p in sorted(BEDROCK_GEO_PREFIXES, key=len, reverse=True))
    + r")\."
)
_ANTHROPIC_NS = re.compile(r"^anthropic\.")


def normalize_model(model: str) -> str:
    """Strip provider-specific namespacing so prefix keys match everywhere."""
    name = _BEDROCK_SLASH.sub("", model.strip())
    name = _BEDROCK_GEO.sub("", name)
    return _ANTHROPIC_NS.sub("", name)


# Published maximum output tokens. Longest prefix wins, same as supports_param.
# An unlisted model returns None: the harness does not raise that model's cap.
MAX_OUTPUT_TOKENS: dict[str, int] = {
    "claude-fable-5": 128_000,
    "claude-opus-5": 128_000,
    "claude-sonnet-5": 128_000,
    "claude-haiku-5": 128_000,
    "claude-opus-4-8": 128_000,
    "claude-opus-4-7": 128_000,
    "claude-opus-4-6": 128_000,
    "claude-sonnet-4-6": 128_000,
    "claude-haiku-4-5": 64_000,
    "zai.glm-5.3": 128_000,
    "amazon.ergo-1.0": 131_072,
}


def max_output_tokens(model: str) -> int | None:
    """Published output-token limit for ``model``, or None when it is unknown."""
    name = normalize_model(model)
    best_key: str | None = None
    best: int | None = None
    for key, limit in MAX_OUTPUT_TOKENS.items():
        if name.startswith(key) and (best_key is None or len(key) > len(best_key)):
            best_key = key
            best = limit
    return best


def supports_param(model: str, param: str) -> bool:
    """True unless ``model`` is a known prefix match that rejects ``param``.

    Exact-prefix, longest-match wins — same lookup shape as
    :func:`monkeybot.providers.pricing.pricing_for`.
    """
    name = normalize_model(model)
    best_key: str | None = None
    for key in UNSUPPORTED_SAMPLING_PARAMS:
        if name.startswith(key) and (best_key is None or len(key) > len(best_key)):
            best_key = key
    if best_key is None:
        return True
    return param not in UNSUPPORTED_SAMPLING_PARAMS[best_key]
