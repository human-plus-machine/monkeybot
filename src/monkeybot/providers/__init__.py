"""Optional LLM providers (lazy-imported on access and inside ``stream()``)."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from monkeybot.providers.claude import ClaudeProvider
    from monkeybot.providers.fireworks import FireworksProvider
    from monkeybot.providers.gemini import GeminiProvider
    from monkeybot.providers.huggingface import HuggingFaceProvider
    from monkeybot.providers.nvidia import NvidiaProvider
    from monkeybot.providers.ollama import OllamaProvider
    from monkeybot.providers.openai import OpenAIProvider
    from monkeybot.providers.openrouter import OpenRouterProvider
    from monkeybot.providers.vertex_claude import VertexClaudeProvider

_EXPORTS: dict[str, tuple[str, str]] = {
    "ClaudeProvider": ("monkeybot.providers.claude", "ClaudeProvider"),
    "FireworksProvider": ("monkeybot.providers.fireworks", "FireworksProvider"),
    "GeminiProvider": ("monkeybot.providers.gemini", "GeminiProvider"),
    "HuggingFaceProvider": ("monkeybot.providers.huggingface", "HuggingFaceProvider"),
    "NvidiaProvider": ("monkeybot.providers.nvidia", "NvidiaProvider"),
    "OllamaProvider": ("monkeybot.providers.ollama", "OllamaProvider"),
    "OpenAIProvider": ("monkeybot.providers.openai", "OpenAIProvider"),
    "OpenRouterProvider": ("monkeybot.providers.openrouter", "OpenRouterProvider"),
    "VertexClaudeProvider": ("monkeybot.providers.vertex_claude", "VertexClaudeProvider"),
}

__all__ = [
    "ClaudeProvider",
    "FireworksProvider",
    "GeminiProvider",
    "HuggingFaceProvider",
    "NvidiaProvider",
    "OllamaProvider",
    "OpenAIProvider",
    "OpenRouterProvider",
    "VertexClaudeProvider",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
