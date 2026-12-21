"""Ollama provider URL resolution and credential-free construction."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from monkeybot.providers.ollama import (
    _DUMMY_API_KEY,
    OllamaProvider,
    _ollama_max_request_bytes,
    ollama_reasoning_effort,
    reasoning_effort_for_thinking_budget,
)


def test_reasoning_effort_for_thinking_budget() -> None:
    assert reasoning_effort_for_thinking_budget(-1) is None
    assert reasoning_effort_for_thinking_budget(0) == "none"
    assert reasoning_effort_for_thinking_budget(1024) == "low"
    assert reasoning_effort_for_thinking_budget(2048) == "low"
    assert reasoning_effort_for_thinking_budget(4096) == "medium"
    assert reasoning_effort_for_thinking_budget(16384) == "high"


def test_ollama_reasoning_effort_prefers_explicit_and_maps_off_words() -> None:
    assert ollama_reasoning_effort(None, -1) is None
    assert ollama_reasoning_effort(None, 0) == "none"
    assert ollama_reasoning_effort(None, 1024) == "low"
    assert ollama_reasoning_effort("high", 0) == "high"
    assert ollama_reasoning_effort("high", -1, budget_override=1024) == "low"
    assert ollama_reasoning_effort("high", -1, budget_override=0) == "none"
    assert ollama_reasoning_effort("off", -1) == "none"
    assert ollama_reasoning_effort("disabled", 0) == "none"
    assert ollama_reasoning_effort("none", 8) == "none"


def test_resolve_base_url_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    p = OllamaProvider()
    assert p._resolve_base_url("any-model") == "http://localhost:11434/v1"


def test_resolve_base_url_custom_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://my-server:11434")
    p = OllamaProvider()
    assert p._resolve_base_url("m") == "http://my-server:11434/v1"


def test_resolve_base_url_with_v1_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://my-server:11434/v1")
    p = OllamaProvider()
    assert p._resolve_base_url("m") == "http://my-server:11434/v1"


def test_ollama_provider_requires_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    provider = OllamaProvider()
    assert provider.name == "ollama"
    assert provider.supports_streaming is True
    assert provider._api_key == _DUMMY_API_KEY


def test_ollama_uses_custom_api_key_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "proxy-secret")
    provider = OllamaProvider()
    assert provider._api_key == "proxy-secret"


def test_api_key_without_url_targets_ollama_cloud(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    with caplog.at_level(logging.WARNING, logger="monkeybot.providers.ollama"):
        provider = OllamaProvider()
    assert provider._api_key == "ollama-cloud-key"
    assert provider._resolve_base_url("gpt-oss:120b") == "https://ollama.com/v1"
    assert "host=https://ollama.com" in caplog.text
    assert "local reverse proxy" in caplog.text


def test_explicit_url_wins_over_cloud_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Key + explicit URL keeps local/proxy routing (pre-cloud behavior)."""
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.setenv("OLLAMA_API_KEY", "proxy-secret")
    provider = OllamaProvider()
    assert provider._api_key == "proxy-secret"
    assert provider._resolve_base_url("m") == "http://localhost:11434/v1"


def test_cloud_mode_ignores_local_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    with caplog.at_level(logging.WARNING, logger="monkeybot.providers.ollama"):
        provider = OllamaProvider(mode="cloud")
    assert provider.name == "ollama-cloud"
    assert provider._api_key == "ollama-cloud-key"
    assert provider._resolve_base_url("glm-5.3-flash") == "https://ollama.com/v1"
    assert "ignoring non-cloud OLLAMA_BASE_URL" in caplog.text
    assert "ignored=http://127.0.0.1:11434" in caplog.text


def test_cloud_mode_keeps_explicit_cloud_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://ollama.com/v1")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    provider = OllamaProvider(mode="cloud")
    assert provider._resolve_base_url("m") == "https://ollama.com/v1"


def test_cloud_mode_normalizes_schemeless_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "ollama.com")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    provider = OllamaProvider(mode="cloud")
    assert provider._resolve_base_url("m") == "https://ollama.com/v1"


def test_cloud_mode_upgrades_http_to_https(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.com")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    with caplog.at_level(logging.WARNING, logger="monkeybot.providers.ollama"):
        provider = OllamaProvider(mode="cloud")
    assert provider._resolve_base_url("m") == "https://ollama.com/v1"
    assert "upgrading plaintext OLLAMA_BASE_URL" in caplog.text
    assert "ignored=http://ollama.com" in caplog.text
    assert "host=https://ollama.com" in caplog.text


def test_cloud_mode_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    with pytest.raises(ValueError, match="OLLAMA_API_KEY is not set"):
        OllamaProvider(mode="cloud")


def test_local_mode_ignores_cloud_url_and_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "https://ollama.com")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    with caplog.at_level(logging.WARNING, logger="monkeybot.providers.ollama"):
        provider = OllamaProvider(mode="local")
    assert provider.name == "ollama-local"
    assert provider._api_key == _DUMMY_API_KEY
    assert provider._resolve_base_url("llama3.1") == "http://localhost:11434/v1"
    assert "ignoring cloud OLLAMA_BASE_URL" in caplog.text


def test_local_mode_uses_custom_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://my-server:11434")
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    provider = OllamaProvider(mode="local")
    assert provider._api_key == _DUMMY_API_KEY
    assert provider._resolve_base_url("m") == "http://my-server:11434/v1"


def test_provider_logs_resolved_host(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    with caplog.at_level(logging.INFO, logger="monkeybot.providers.ollama"):
        OllamaProvider(mode="local")
    assert "ollama host resolved" in caplog.text
    assert "mode=local" in caplog.text
    assert "host=http://localhost:11434" in caplog.text


def test_ollama_stores_thinking_budget() -> None:
    provider = OllamaProvider(thinking_budget=0)
    assert provider._thinking_budget == 0


def test_ollama_thinking_budget_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_THINKING_BUDGET", "0")
    provider = OllamaProvider()
    assert provider._thinking_budget == 0


def test_ollama_request_budget_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_MAX_REQUEST_BYTES", "123456")
    assert _ollama_max_request_bytes("cloud", "https://ollama.com") == 123456
    assert _ollama_max_request_bytes("local", "http://localhost:11434") == 123456


@pytest.mark.asyncio
async def test_ollama_stream_passes_reasoning_effort_none(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    async def _fake_stream(**kwargs: Any):
        captured.append(kwargs)
        if False:  # pragma: no cover — async generator stub
            yield

    monkeypatch.setattr(
        "monkeybot.providers.ollama.stream_chat_completions_with_tool_fallback",
        _fake_stream,
    )
    provider = OllamaProvider(thinking_budget=0)
    _ = [ev async for ev in provider.stream([], [], model="gemma4:12b")]
    assert captured[0]["reasoning_effort"] == "none"
    assert captured[0]["provider"] == "ollama"


@pytest.mark.asyncio
async def test_ollama_stream_omits_reasoning_effort_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    async def _fake_stream(**kwargs: Any):
        captured.append(kwargs)
        if False:  # pragma: no cover
            yield

    monkeypatch.setattr(
        "monkeybot.providers.ollama.stream_chat_completions_with_tool_fallback",
        _fake_stream,
    )
    provider = OllamaProvider(thinking_budget=-1)
    _ = [ev async for ev in provider.stream([], [], model="gemma4:12b")]
    assert captured[0].get("reasoning_effort") is None
    assert captured[0]["provider"] == "ollama"


@pytest.mark.asyncio
async def test_cloud_stream_passes_provider_name(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, Any]] = []

    async def _fake_stream(**kwargs: Any):
        captured.append(kwargs)
        if False:  # pragma: no cover
            yield

    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    monkeypatch.setattr(
        "monkeybot.providers.ollama.stream_chat_completions_with_tool_fallback",
        _fake_stream,
    )
    provider = OllamaProvider(mode="cloud")
    _ = [ev async for ev in provider.stream([], [], model="glm-5.3-flash")]
    assert captured[0]["provider"] == "ollama-cloud"
    assert not captured[0].get("extra_body")


def test_local_constructor_rejects_non_positive_num_ctx() -> None:
    with pytest.raises(ValueError, match="positive integer"):
        OllamaProvider(mode="local", num_ctx=-1)
    with pytest.raises(ValueError, match="positive integer"):
        OllamaProvider(mode="local", num_ctx=0)


def _capture_stream(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []

    async def _fake_stream(**kwargs: Any):
        captured.append(kwargs)
        if False:  # pragma: no cover
            yield

    monkeypatch.setattr(
        "monkeybot.providers.ollama.stream_chat_completions_with_tool_fallback",
        _fake_stream,
    )
    return captured


@pytest.mark.asyncio
async def test_local_stream_sends_keep_alive_24h(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="local")
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    extra = captured[0]["extra_body"]
    assert extra["keep_alive"] == "24h"
    assert "options" not in extra


@pytest.mark.asyncio
async def test_local_stream_keep_alive_override(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="local", keep_alive="60m")
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    extra = captured[0]["extra_body"]
    assert extra["keep_alive"] == "60m"
    assert "options" not in extra


@pytest.mark.asyncio
async def test_local_stream_omits_keep_alive_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="local", keep_alive="0")
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    assert not captured[0].get("extra_body")


@pytest.mark.asyncio
async def test_local_stream_omits_keep_alive_when_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="local", keep_alive="")
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    assert not captured[0].get("extra_body")


@pytest.mark.asyncio
async def test_legacy_auto_local_sends_keep_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider()
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    assert captured[0]["extra_body"]["keep_alive"] == "24h"


@pytest.mark.asyncio
async def test_cloud_stream_omits_keep_alive_and_num_ctx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="cloud", keep_alive="24h", num_ctx=8192)
    _ = [ev async for ev in provider.stream([], [], model="glm-5.3-flash")]
    assert not captured[0].get("extra_body")


@pytest.mark.asyncio
async def test_local_stream_pins_num_ctx_stably(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="local", num_ctx=8192)
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    assert len(captured) == 2
    extra = captured[0]["extra_body"]
    assert extra["keep_alive"] == "24h"
    assert extra["options"] == {"num_ctx": 8192}
    assert captured[1]["extra_body"]["options"]["num_ctx"] == 8192


@pytest.mark.asyncio
async def test_local_stream_ignores_env_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_REQUEST_KEEP_ALIVE", "0")
    monkeypatch.setenv("OLLAMA_NUM_CTX", "4096")
    captured = _capture_stream(monkeypatch)
    provider = OllamaProvider(mode="local")
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    extra = captured[0]["extra_body"]
    assert extra["keep_alive"] == "24h"
    assert "options" not in extra


@pytest.mark.asyncio
async def test_cloud_stream_uses_8mb_request_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_stream(monkeypatch)
    monkeypatch.delenv("MODEL_MAX_REQUEST_BYTES", raising=False)
    monkeypatch.setenv("OLLAMA_API_KEY", "k")
    provider = OllamaProvider(mode="cloud")
    _ = [ev async for ev in provider.stream([], [], model="gpt-oss:20b")]
    assert captured[0]["max_request_bytes"] == 8 * 1024 * 1024


@pytest.mark.asyncio
async def test_local_stream_uses_32mb_request_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture_stream(monkeypatch)
    monkeypatch.delenv("MODEL_MAX_REQUEST_BYTES", raising=False)
    provider = OllamaProvider(mode="local")
    _ = [ev async for ev in provider.stream([], [], model="llama3.1")]
    assert captured[0]["max_request_bytes"] == 32 * 1024 * 1024


@pytest.mark.asyncio
async def test_warm_prefix_noop_for_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_API_KEY", "ollama-cloud-key")
    called: list[dict[str, Any]] = []

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            called.append(kwargs)
            return object()

    class _FakeClient:
        chat = type("Chat", (), {"completions": _FakeCompletions()})()

    monkeypatch.setattr(
        "monkeybot.providers.ollama.cached_async_openai",
        lambda *_a, **_kw: _FakeClient(),
    )
    provider = OllamaProvider(mode="cloud")
    assert provider.is_local() is False
    assert await provider.warm_prefix(system="sys", tools=[], model="glm-5.3-flash") is False
    assert called == []


@pytest.mark.asyncio
async def test_warm_prefix_sends_and_deduplicates_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.types.types_tools import ToolDef

    called: list[dict[str, Any]] = []

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            called.append(kwargs)
            return object()

    class _FakeClient:
        chat = type("Chat", (), {"completions": _FakeCompletions()})()

    monkeypatch.setattr(
        "monkeybot.providers.ollama.cached_async_openai",
        lambda *_a, **_kw: _FakeClient(),
    )
    provider = OllamaProvider(mode="local", num_ctx=16384, keep_alive="24h")
    assert provider.is_local() is True
    tools = [
        ToolDef(
            name="read_file",
            description="Read a file",
            input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        )
    ]

    first = await provider.warm_prefix(system="stable sys", tools=tools, model="inkling-2-mini")
    second = await provider.warm_prefix(system="stable sys", tools=tools, model="inkling-2-mini")
    third = await provider.warm_prefix(system="changed sys", tools=tools, model="inkling-2-mini")

    assert first is True
    assert second is False
    assert third is True
    assert len(called) == 2
    assert called[0]["model"] == "inkling-2-mini"
    assert called[0]["max_tokens"] == 1
    assert called[0]["stream"] is False
    assert called[0]["messages"] == [
        {"role": "system", "content": "stable sys"},
        {"role": "user", "content": "."},
    ]
    assert called[0]["extra_body"] == {"keep_alive": "24h", "options": {"num_ctx": 16384}}
    assert len(called[0]["tools"]) == 1


@pytest.mark.asyncio
async def test_warm_prefix_swallows_errors_and_propagates_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    class _FailingCompletions:
        async def create(self, **kwargs: Any) -> Any:
            raise RuntimeError("connection refused")

    class _FailingClient:
        chat = type("Chat", (), {"completions": _FailingCompletions()})()

    monkeypatch.setattr(
        "monkeybot.providers.ollama.cached_async_openai",
        lambda *_a, **_kw: _FailingClient(),
    )
    provider = OllamaProvider(mode="local")
    assert await provider.warm_prefix(system="sys", tools=[], model="inkling-2-mini") is False

    class _CancelCompletions:
        async def create(self, **kwargs: Any) -> Any:
            raise asyncio.CancelledError

    class _CancelClient:
        chat = type("Chat", (), {"completions": _CancelCompletions()})()

    monkeypatch.setattr(
        "monkeybot.providers.ollama.cached_async_openai",
        lambda *_a, **_kw: _CancelClient(),
    )
    with pytest.raises(asyncio.CancelledError):
        await provider.warm_prefix(system="sys", tools=[], model="inkling-2-mini")
