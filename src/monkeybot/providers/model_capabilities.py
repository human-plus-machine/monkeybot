from __future__ import annotations

import re

UNSUPPORTED_SAMPLING_PARAMS: dict[str, frozenset[str]] = {
    "claude-haiku-5": frozenset({"temperature", "thinking"}),
    "claude-sonnet-5": frozenset({"temperature", "thinking"}),
    "claude-opus-4-7": frozenset({"temperature", "thinking"}),
    "claude-opus-4-8": frozenset({"temperature", "thinking"}),
    "xai": frozenset({"temperature"}),
    "amazon.ergo-1.0": frozenset({"temperature"}),
}

BEDROCK_GEO_PREFIXES: frozenset[str] = frozenset(
    {"us", "eu", "apac", "ap", "global", "au", "jp", "ca", "us-gov"}
)
GLOBAL_VERTEX_MODEL_IDS: frozenset[str] = frozenset({"gemini-3-flash-preview"})
REALTIME_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"google_vertexai", "google_genai"})


def supports_realtime(provider: str) -> bool:
    return provider.strip().lower() in REALTIME_SUPPORTED_PROVIDERS


def requires_global_vertex_location(model: str) -> bool:
    tail = model.split("/")[-1].strip().lower()
    return tail in GLOBAL_VERTEX_MODEL_IDS


_BEDROCK_SLASH = re.compile(r"^bedrock/", re.IGNORECASE)
_BEDROCK_GEO = re.compile(
    r"^(?:"
    + "|".join(re.escape(p) for p in sorted(BEDROCK_GEO_PREFIXES, key=len, reverse=True))
    + r")\."
)
_ANTHROPIC_NS = re.compile(r"^anthropic\.")


def normalize_model(model: str) -> str:
    name = _BEDROCK_SLASH.sub("", model.strip())
    name = _BEDROCK_GEO.sub("", name)
    return _ANTHROPIC_NS.sub("", name)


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
    name = normalize_model(model)
    best_key: str | None = None
    best: int | None = None
    for key, limit in MAX_OUTPUT_TOKENS.items():
        if name.startswith(key) and (best_key is None or len(key) > len(best_key)):
            best_key = key
            best = limit
    return best


def supports_param(model: str, param: str) -> bool:
    name = normalize_model(model)
    best_key: str | None = None
    for key in UNSUPPORTED_SAMPLING_PARAMS:
        if name.startswith(key) and (best_key is None or len(key) > len(best_key)):
            best_key = key
    if best_key is None:
        return True
    return param not in UNSUPPORTED_SAMPLING_PARAMS[best_key]


TEXT_ONLY_MODEL_PREFIXES: tuple[str, ...] = (
    "deepseek-chat",
    "deepseek-reasoner",
    "deepseek-r1",
    "deepseek-v3",
    "deepseek-coder",
    "o1-mini",
    "o1-preview",
    "o3-mini",
    "gpt-3.5",
    "gpt-oss",
    "codestral",
    "llama-3.1",
    "llama-3.3",
    "llama-3.2-1b",
    "llama-3.2-3b",
    "qwen-2.5-coder",
    "qwen2.5-coder",
)

_VISION_MODEL_TOKENS: tuple[str, ...] = ("-vl", "vision", "pixtral", "multimodal")


def _normalize_model_tail(model: str) -> str:
    return normalize_model(model).rsplit("/", 1)[-1].split(":", 1)[0].strip().lower()


def supports_vision(model: str) -> bool:
    tail = _normalize_model_tail(model)
    if not tail:
        return True
    if any(token in tail for token in _VISION_MODEL_TOKENS):
        return True
    return not any(tail.startswith(prefix) for prefix in TEXT_ONLY_MODEL_PREFIXES)
