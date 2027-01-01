from __future__ import annotations

import os
from collections.abc import AsyncIterator, Sequence

from monkeybot.core.llm.provider import (
    Message,
    ProviderCallHints,
    ProviderEvent,
)
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.providers._openai_compat import (
    configured_max_concurrency,
    count_input_tokens_tiktoken,
    stream_chat_completions_with_tool_fallback,
    warm_openai_compat_connection,
)
from monkeybot.providers.request_budget import configured_request_byte_budget
from monkeybot.providers.sampling import resolve_model_sampling

_DEFAULT_BASE_URL = "https://api.fireworks.ai/inference/v1"


class FireworksProvider:
    @property
    def name(self) -> str:
        return "fireworks"

    @property
    def supports_streaming(self) -> bool:
        return True

    def __init__(
        self,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        api_key = os.environ.get("FIREWORKS_API_KEY", "")
        if not api_key:
            raise ValueError(
                "FIREWORKS_API_KEY is not set. Create a key at https://fireworks.ai/account/api-keys "
                "and add it to your .env."
            )
        self._api_key = api_key
        self._base_url = (os.environ.get("FIREWORKS_BASE_URL") or _DEFAULT_BASE_URL).rstrip("/")
        sampling = resolve_model_sampling(
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        self._temperature = sampling.temperature
        self._max_tokens = sampling.max_tokens
        self._reasoning_effort = sampling.reasoning_effort

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: ProviderCallHints | None = None,
    ) -> int:
        return await count_input_tokens_tiktoken(
            messages,
            tools,
            model=model,
            provider=self.name,
            max_request_bytes=configured_request_byte_budget(provider=self.name),
            thinking_budget=thinking_budget,
            hints=hints,
        )

    async def warm_connection(self) -> None:
        await warm_openai_compat_connection(
            base_url=self._base_url,
            api_key=self._api_key,
            provider=self.name,
        )

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: ProviderCallHints | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        del thinking_budget
        async for event in stream_chat_completions_with_tool_fallback(
            base_url=self._base_url,
            api_key=self._api_key,
            provider="fireworks",
            messages=messages,
            tools=tools,
            model=model,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            reasoning_effort=self._reasoning_effort,
            max_request_bytes=configured_request_byte_budget(provider=self.name),
            max_concurrency=configured_max_concurrency(),
            hints=hints,
        ):
            yield event
