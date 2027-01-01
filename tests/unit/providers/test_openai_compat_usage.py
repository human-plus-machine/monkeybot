from __future__ import annotations

import asyncio
import gc
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from weakref import WeakKeyDictionary

import pytest

import monkeybot.providers._openai_compat as openai_compat
from monkeybot.core.llm.provider import TextDelta, ThinkingDelta, ToolCall, UsageEvent
from monkeybot.providers._openai_compat import (
    ProviderRateLimitError,
    ProviderServerError,
    is_rate_limit_error,
    is_server_error,
    iter_openai_compat_stream,
    stream_chat_completions_with_tool_fallback,
)
from monkeybot.providers.nvidia import is_nvidia_rate_limit_error, is_nvidia_server_error


def _usage_chunk(
    prompt: int,
    completion: int,
    *,
    cached: int | None = None,
    omit_details: bool = False,
    details_without_cached: bool = False,
) -> SimpleNamespace:
    if omit_details:
        usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion)
    elif details_without_cached:
        usage = SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=completion,
            prompt_tokens_details=SimpleNamespace(),
        )
    else:
        details = SimpleNamespace(cached_tokens=cached)
        usage = SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=completion,
            prompt_tokens_details=details,
        )
    return SimpleNamespace(usage=usage, choices=[])


def _text_chunk(content: str = "hi", *, reasoning: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=content, reasoning=reasoning, tool_calls=None)
            )
        ],
    )


def _fake_client(chunks: list[SimpleNamespace]) -> Any:
    async def _stream() -> Any:
        for chunk in chunks:
            yield chunk

    async def _create(**_kwargs: Any) -> Any:
        return _stream()

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))


def _failing_client(exc: Exception) -> Any:
    async def _create(**_kwargs: Any) -> Any:
        raise exc

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))


def _flaky_client(exc: Exception, *, fail_times: int, chunks: list[SimpleNamespace]) -> Any:
    calls = {"n": 0}

    async def _create(**_kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] <= fail_times:
            raise exc

        async def _stream() -> Any:
            for chunk in chunks:
                yield chunk

        return _stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    client.calls = calls
    return client


def _usage_from_events(events: list[Any]) -> UsageEvent:
    return next(e for e in events if isinstance(e, UsageEvent))


@pytest.mark.asyncio
async def test_usage_event_splits_cached_tokens() -> None:
    client = _fake_client([_usage_chunk(prompt=1000, completion=50, cached=900)])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.input_tokens == 100
    assert usage.output_tokens == 50
    assert usage.cache_read_tokens == 900
    assert usage.cache_creation_tokens == 0
    assert usage.cached_tokens == 900


@pytest.mark.asyncio
async def test_usage_event_no_prompt_tokens_details() -> None:
    client = _fake_client([_usage_chunk(prompt=1000, completion=10, omit_details=True)])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.input_tokens == 1000
    assert usage.output_tokens == 10
    assert usage.cache_read_tokens == 0
    assert usage.cache_creation_tokens == 0
    assert usage.cached_tokens == 0


@pytest.mark.asyncio
async def test_usage_event_details_present_but_no_cached_tokens() -> None:
    client = _fake_client([_usage_chunk(prompt=500, completion=0, details_without_cached=True)])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.input_tokens == 500
    assert usage.cached_tokens == 0
    assert usage.cache_read_tokens == 0


@pytest.mark.asyncio
async def test_usage_event_cached_tokens_none() -> None:
    client = _fake_client([_usage_chunk(prompt=200, completion=0, cached=None)])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.input_tokens == 200
    assert usage.cached_tokens == 0


@pytest.mark.asyncio
async def test_usage_event_no_usage_chunk() -> None:
    client = _fake_client([_text_chunk()])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.input_tokens == 0
    assert usage.output_tokens == 0
    assert usage.cached_tokens == 0
    assert usage.cache_read_tokens == 0


@pytest.mark.asyncio
async def test_usage_event_zero_cached() -> None:
    client = _fake_client([_usage_chunk(prompt=300, completion=0, cached=0)])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.input_tokens == 300
    assert usage.cached_tokens == 0
    assert usage.cache_read_tokens == 0


@pytest.mark.asyncio
async def test_invariant_cached_equals_read_plus_creation() -> None:
    client = _fake_client([_usage_chunk(prompt=1000, completion=0, cached=900)])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    usage = _usage_from_events(events)
    assert usage.cached_tokens == 900
    assert usage.cache_read_tokens == 900
    assert usage.cache_creation_tokens == 0
    assert usage.cached_tokens == usage.cache_read_tokens + usage.cache_creation_tokens


@pytest.mark.asyncio
async def test_iter_openai_compat_stream_yields_reasoning_delta() -> None:
    client = _fake_client([_text_chunk(reasoning="plan step")])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    thinking = [ev for ev in events if isinstance(ev, ThinkingDelta)]
    assert len(thinking) == 1
    assert thinking[0].text == "plan step"


@pytest.mark.asyncio
async def test_iter_openai_compat_stream_reads_thinking_from_model_extra() -> None:
    delta = SimpleNamespace(
        content=None,
        reasoning=None,
        tool_calls=None,
        model_extra={"thinking": "hidden plan"},
    )
    chunk = SimpleNamespace(
        usage=None,
        choices=[SimpleNamespace(delta=delta)],
    )
    client = _fake_client([chunk])
    events = [ev async for ev in iter_openai_compat_stream(client, {})]
    thinking = [ev for ev in events if isinstance(ev, ThinkingDelta)]
    assert len(thinking) == 1
    assert thinking[0].text == "hidden plan"


@pytest.mark.asyncio
async def test_stream_chat_completions_forwards_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    async def _create(**kwargs: Any) -> Any:
        captured.append(kwargs)

        async def _stream() -> Any:
            if False:  # pragma: no cover
                yield

        return _stream()

    def _fake_openai(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=_create)),
        )

    fake_openai = ModuleType("openai")
    fake_openai.AsyncOpenAI = _fake_openai
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    _ = [
        ev
        async for ev in stream_chat_completions_with_tool_fallback(
            base_url="http://localhost:11434/v1",
            api_key="ollama",
            provider="ollama",
            messages=[],
            tools=[],
            model="gemma4",
            temperature=0.7,
            max_tokens=100,
            reasoning_effort="none",
        )
    ]
    assert captured[0]["reasoning_effort"] == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "effort", "expected"),
    [
        ("fireworks", "high", None),
        ("fireworks", "none", "none"),
        ("ollama-local", "high", "none"),
    ],
)
async def test_stream_chat_completions_auxiliary_call_sends_only_off_effort(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    effort: str,
    expected: str | None,
) -> None:
    from monkeybot.core.llm.provider import Message
    from monkeybot.core.types.content_blocks import Text

    captured: list[dict[str, Any]] = []

    async def _create(**kwargs: Any) -> Any:
        captured.append(kwargs)

        async def _stream() -> Any:
            if False:  # pragma: no cover
                yield

        return _stream()

    def _fake_openai(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=_create)),
        )

    fake_openai = ModuleType("openai")
    fake_openai.AsyncOpenAI = _fake_openai
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    curator = [
        Message(role="system", content=[Text(text="You narrow context for another assistant.")]),
        Message.text("user", "history"),
    ]
    _ = [
        ev
        async for ev in stream_chat_completions_with_tool_fallback(
            base_url="https://api.fireworks.ai/inference/v1",
            api_key="k",
            provider=provider,
            messages=curator,
            tools=[],
            model="accounts/fireworks/models/gpt-oss-120b",
            temperature=0.7,
            max_tokens=100,
            reasoning_effort=effort,
        )
    ]
    assert captured[0].get("reasoning_effort") == expected


@pytest.mark.asyncio
async def test_iter_openai_compat_stream_sets_include_usage() -> None:
    captured: list[dict[str, Any]] = []

    async def _create(**kwargs: Any) -> Any:
        captured.append(kwargs)

        async def _stream() -> Any:
            if False:  # pragma: no cover — make this an async generator
                yield

        return _stream()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create)),
    )
    _ = [ev async for ev in iter_openai_compat_stream(client, {"model": "m", "stream": True})]
    assert captured[0]["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_iter_openai_compat_stream_preserves_explicit_stream_options() -> None:
    captured: list[dict[str, Any]] = []

    async def _create(**kwargs: Any) -> Any:
        captured.append(kwargs)

        async def _stream() -> Any:
            if False:  # pragma: no cover
                yield

        return _stream()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create)),
    )
    custom = {"include_usage": False}
    _ = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "stream": True, "stream_options": custom},
        )
    ]
    assert captured[0]["stream_options"] is custom


@pytest.mark.asyncio
async def test_stream_error_logs_structured_context(caplog: pytest.LogCaptureFixture) -> None:
    client = _failing_client(RuntimeError("boom"))
    with (
        caplog.at_level("WARNING", logger="monkeybot.providers._openai_compat"),
        pytest.raises(RuntimeError, match="boom"),
    ):
        [
            ev
            async for ev in iter_openai_compat_stream(
                client,
                {"model": "m"},
                provider="openai",
                n_messages=2,
                n_tools=3,
            )
        ]

    assert "OpenAI-compat stream error" in caplog.text
    assert "provider=openai" in caplog.text
    assert "model=m" in caplog.text
    assert "n_messages=2" in caplog.text
    assert "n_tools=3" in caplog.text


def _install_fake_openai(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    fake_openai = ModuleType("openai")
    fake_openai.AsyncOpenAI = lambda *_a, **_kw: client
    monkeypatch.setitem(sys.modules, "openai", fake_openai)


_NVIDIA_RESOURCE_EXHAUSTED = RuntimeError(
    "ResourceExhausted: Worker local total request limit reached (17/16)"
)


@pytest.mark.asyncio
async def test_rate_limit_retries_with_backoff_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _flaky_client(_NVIDIA_RESOURCE_EXHAUSTED, fail_times=1, chunks=[_text_chunk("hi")])
    _install_fake_openai(monkeypatch, client)

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    events = [
        ev
        async for ev in stream_chat_completions_with_tool_fallback(
            base_url="https://integrate.api.nvidia.com/v1",
            api_key="nvapi-test",
            provider="nvidia",
            messages=[],
            tools=[],
            model="meta/llama-3.3-70b-instruct",
            temperature=0.7,
            max_tokens=100,
            rate_limit_classifier=is_nvidia_rate_limit_error,
        )
    ]

    assert client.calls["n"] == 2
    assert len(sleeps) == 1
    assert any(isinstance(ev, UsageEvent) for ev in events)


@pytest.mark.asyncio
async def test_rate_limit_exhausted_raises_friendly_error_not_raw_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _failing_client(_NVIDIA_RESOURCE_EXHAUSTED)
    _install_fake_openai(monkeypatch, client)

    async def _fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    with pytest.raises(ProviderRateLimitError) as exc_info:
        [
            ev
            async for ev in stream_chat_completions_with_tool_fallback(
                base_url="https://integrate.api.nvidia.com/v1",
                api_key="nvapi-test",
                provider="nvidia",
                messages=[],
                tools=[],
                model="meta/llama-3.3-70b-instruct",
                temperature=0.7,
                max_tokens=100,
                rate_limit_classifier=is_nvidia_rate_limit_error,
            )
        ]

    surfaced = str(exc_info.value)
    assert "Worker local total request limit" not in surfaced
    assert "17/16" not in surfaced
    assert "nvidia" in surfaced.lower()
    assert "Worker local total request limit" in str(exc_info.value.original)


@pytest.mark.asyncio
async def test_rate_limit_backoff_sleeps_after_releasing_semaphore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _flaky_client(_NVIDIA_RESOURCE_EXHAUSTED, fail_times=1, chunks=[_text_chunk("hi")])
    _install_fake_openai(monkeypatch, client)

    events: list[str] = []

    class _SpySemaphore:
        async def __aenter__(self) -> None:
            events.append("acquire")

        async def __aexit__(self, *_exc: object) -> None:
            events.append("release")

    monkeypatch.setattr(
        "monkeybot.providers._openai_compat._provider_semaphore",
        lambda _provider, _max_concurrency=None: _SpySemaphore(),
    )

    async def _fake_sleep(_delay: float) -> None:
        events.append("sleep")

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    _ = [
        ev
        async for ev in stream_chat_completions_with_tool_fallback(
            base_url="https://integrate.api.nvidia.com/v1",
            api_key="nvapi-test",
            provider="nvidia",
            messages=[],
            tools=[],
            model="meta/llama-3.3-70b-instruct",
            temperature=0.7,
            max_tokens=100,
            max_concurrency=4,
            rate_limit_classifier=is_nvidia_rate_limit_error,
        )
    ]

    assert events == ["acquire", "release", "sleep", "acquire", "release"]


@pytest.mark.asyncio
async def test_mid_stream_rate_limit_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:

    async def _create(**_kwargs: Any) -> Any:
        async def _stream() -> Any:
            yield _text_chunk("partial")
            raise _NVIDIA_RESOURCE_EXHAUSTED

        return _stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    _install_fake_openai(monkeypatch, client)

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    with pytest.raises(ProviderRateLimitError):
        [
            ev
            async for ev in stream_chat_completions_with_tool_fallback(
                base_url="https://integrate.api.nvidia.com/v1",
                api_key="nvapi-test",
                provider="nvidia",
                messages=[],
                tools=[],
                model="meta/llama-3.3-70b-instruct",
                temperature=0.7,
                max_tokens=100,
                rate_limit_classifier=is_nvidia_rate_limit_error,
            )
        ]

    assert sleeps == []


def test_is_rate_limit_error_classifies_real_openai_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    class FakeRateLimitError(Exception):
        pass

    class FakeAPIStatusError(Exception):
        def __init__(self, status_code: int) -> None:
            super().__init__(f"status {status_code}")
            self.status_code = status_code

    fake_openai = ModuleType("openai")
    fake_openai.RateLimitError = FakeRateLimitError
    fake_openai.APIStatusError = FakeAPIStatusError
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    assert is_rate_limit_error(FakeRateLimitError("too many requests"))
    assert is_rate_limit_error(FakeAPIStatusError(429))
    assert not is_rate_limit_error(FakeAPIStatusError(500))


class _FakeAPIError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _FakeAPIStatusError(_FakeAPIError):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def _install_fake_openai_with_status_error(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    fake_openai = ModuleType("openai")
    fake_openai.AsyncOpenAI = lambda *_a, **_kw: client
    fake_openai.APIError = _FakeAPIError
    fake_openai.APIStatusError = _FakeAPIStatusError
    monkeypatch.setitem(sys.modules, "openai", fake_openai)


def test_is_server_error_classifies_5xx_not_4xx(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_openai = ModuleType("openai")
    fake_openai.APIError = _FakeAPIError
    fake_openai.APIStatusError = _FakeAPIStatusError
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    assert is_server_error(_FakeAPIStatusError(500))
    assert is_server_error(_FakeAPIStatusError(503))
    assert not is_server_error(_FakeAPIStatusError(429))
    assert not is_server_error(_FakeAPIStatusError(400))
    assert not is_server_error(RuntimeError("Internal server error"))


def test_is_server_error_classifies_mid_stream_api_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_openai = ModuleType("openai")
    fake_openai.APIError = _FakeAPIError
    fake_openai.APIStatusError = _FakeAPIStatusError
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    assert not is_server_error(_FakeAPIError("Internal server error"))
    assert is_nvidia_server_error(_FakeAPIError("Internal server error"))
    assert not is_nvidia_server_error(_FakeAPIError("Invalid request: missing required field"))


@pytest.mark.asyncio
async def test_server_error_retries_with_backoff_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _flaky_client(_FakeAPIStatusError(500), fail_times=1, chunks=[_text_chunk("hi")])
    _install_fake_openai_with_status_error(monkeypatch, client)

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    events = [
        ev
        async for ev in stream_chat_completions_with_tool_fallback(
            base_url="https://integrate.api.nvidia.com/v1",
            api_key="nvapi-test",
            provider="nvidia",
            messages=[],
            tools=[],
            model="meta/llama-3.3-70b-instruct",
            temperature=0.7,
            max_tokens=100,
            rate_limit_classifier=is_nvidia_rate_limit_error,
        )
    ]

    assert client.calls["n"] == 2
    assert len(sleeps) == 1
    assert any(isinstance(ev, UsageEvent) for ev in events)


@pytest.mark.asyncio
async def test_server_error_exhausted_raises_provider_server_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _failing_client(_FakeAPIStatusError(500))
    _install_fake_openai_with_status_error(monkeypatch, client)

    async def _fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    with pytest.raises(ProviderServerError) as exc_info:
        [
            ev
            async for ev in stream_chat_completions_with_tool_fallback(
                base_url="https://integrate.api.nvidia.com/v1",
                api_key="nvapi-test",
                provider="nvidia",
                messages=[],
                tools=[],
                model="meta/llama-3.3-70b-instruct",
                temperature=0.7,
                max_tokens=100,
            )
        ]

    assert "nvidia" in str(exc_info.value).lower()
    assert "status 500" in str(exc_info.value.original)


@pytest.mark.asyncio
async def test_mid_stream_server_error_surfaces_friendly_message_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    async def _create(**_kwargs: Any) -> Any:
        async def _stream() -> Any:
            yield _text_chunk("Searching Dice for")
            raise _FakeAPIError("Internal server error")

        return _stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
    _install_fake_openai_with_status_error(monkeypatch, client)

    async def _fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("monkeybot.providers._openai_compat.asyncio.sleep", _fake_sleep)

    with pytest.raises(ProviderServerError) as exc_info:
        [
            ev
            async for ev in stream_chat_completions_with_tool_fallback(
                base_url="https://integrate.api.nvidia.com/v1",
                api_key="nvapi-test",
                provider="nvidia",
                messages=[],
                tools=[],
                model="nvidia/nemotron-3-ultra-550b-a55b",
                temperature=0.7,
                max_tokens=100,
                server_error_classifier=is_nvidia_server_error,
            )
        ]

    assert "Internal server error" not in str(exc_info.value)
    assert "nvidia" in str(exc_info.value).lower()
    assert "Internal server error" in str(exc_info.value.original)


def _tool_call_text_chunk(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(delta=SimpleNamespace(content=text, reasoning=None, tool_calls=None))
        ],
    )


@pytest.mark.asyncio
async def test_recovers_literal_tool_call_text_when_no_structured_call() -> None:
    client = _fake_client(
        [
            _tool_call_text_chunk(
                '<tool_call>\n{"name": "write_file", '
                '"arguments": {"path": "pipeline/jobs.json", "content": "{}"}}\n</tool_call>'
            )
        ]
    )

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "write_file"}}]},
            provider="nvidia",
            n_tools=1,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 1
    assert tool_calls[0].name == "write_file"
    assert tool_calls[0].args == {"path": "pipeline/jobs.json", "content": "{}"}
    assert tool_calls[0].call_id == "anon:write_file:0"

    text_deltas = [ev for ev in events if isinstance(ev, TextDelta)]
    assert not any("<tool_call>" in d.text for d in text_deltas)


@pytest.mark.asyncio
async def test_recovers_tool_call_split_across_chunks_with_surrounding_text() -> None:
    chunks = [
        "Let me search for that. ",
        "<tool_",
        'call>\n{"name": "search_jobs", "argum',
        'ents": {"keyword": "python"}}\n</tool_c',
        "all>",
        " Done.",
    ]
    client = _fake_client([_tool_call_text_chunk(c) for c in chunks])

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "search_jobs"}}]},
            provider="nvidia",
            n_tools=1,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 1
    assert tool_calls[0].name == "search_jobs"
    assert tool_calls[0].args == {"keyword": "python"}

    text_deltas = [ev for ev in events if isinstance(ev, TextDelta)]
    assert not any("<tool_call>" in d.text or "tool_call>" in d.text for d in text_deltas)
    assert "".join(d.text for d in text_deltas) == "Let me search for that.  Done."


@pytest.mark.asyncio
async def test_recovers_multiple_tool_call_spans_with_unique_ids() -> None:
    text = (
        '<tool_call>\n{"name": "read_file", "arguments": {"path": "a.md"}}\n</tool_call>'
        '<tool_call>\n{"name": "read_file", "arguments": {"path": "b.md"}}\n</tool_call>'
    )
    client = _fake_client([_tool_call_text_chunk(text)])

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "read_file"}}]},
            provider="nvidia",
            n_tools=1,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 2
    assert {tc.call_id for tc in tool_calls} == {"anon:read_file:0", "anon:read_file:1"}
    assert [tc.args["path"] for tc in tool_calls] == ["a.md", "b.md"]


@pytest.mark.asyncio
async def test_recovers_hermes_string_arguments() -> None:
    text = (
        '<tool_call>\n{"name": "write_file", '
        '"arguments": "{\\"path\\": \\"x.md\\", \\"content\\": \\"hi\\"}"}\n</tool_call>'
    )
    client = _fake_client([_tool_call_text_chunk(text)])

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "write_file"}}]},
            provider="nvidia",
            n_tools=1,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 1
    assert tool_calls[0].args == {"path": "x.md", "content": "hi"}


@pytest.mark.asyncio
async def test_malformed_recovered_span_flushes_as_text_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = "<tool_call>\nnot valid json at all\n</tool_call>"
    client = _fake_client([_tool_call_text_chunk(text)])

    with caplog.at_level("WARNING", logger="monkeybot.providers._openai_compat"):
        events = [
            ev
            async for ev in iter_openai_compat_stream(
                client,
                {"model": "m", "tools": [{"type": "function", "function": {"name": "x"}}]},
                provider="nvidia",
                n_tools=1,
            )
        ]

    assert not [ev for ev in events if isinstance(ev, ToolCall)]
    text_deltas = [ev for ev in events if isinstance(ev, TextDelta)]
    assert "".join(d.text for d in text_deltas) == text
    assert "failed to parse" in caplog.text


@pytest.mark.asyncio
async def test_unterminated_tool_call_span_flushes_as_text_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = '<tool_call>\n{"name": "search_jobs", "arguments": {}'
    client = _fake_client([_tool_call_text_chunk(text)])

    with caplog.at_level("WARNING", logger="monkeybot.providers._openai_compat"):
        events = [
            ev
            async for ev in iter_openai_compat_stream(
                client,
                {"model": "m", "tools": [{"type": "function", "function": {"name": "x"}}]},
                provider="nvidia",
                n_tools=1,
            )
        ]

    assert not [ev for ev in events if isinstance(ev, ToolCall)]
    text_deltas = [ev for ev in events if isinstance(ev, TextDelta)]
    assert "".join(d.text for d in text_deltas) == text
    assert "unterminated" in caplog.text


@pytest.mark.asyncio
async def test_does_not_recover_text_tool_call_when_structured_call_present() -> None:

    def _structured_tool_call_chunk() -> SimpleNamespace:
        return SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(
                                    name="search_jobs", arguments='{"keyword": "python"}'
                                ),
                            )
                        ],
                    )
                )
            ],
        )

    client = _fake_client([_structured_tool_call_chunk()])

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "search_jobs"}}]},
            provider="nvidia",
            n_tools=1,
        )
    ]
    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 1
    assert tool_calls[0].name == "search_jobs"


def _tool_call_delta_chunk(
    *, id: str | None = None, name: str | None = None, arguments: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=None,
                    reasoning=None,
                    tool_calls=[
                        SimpleNamespace(
                            index=None,
                            id=id,
                            function=SimpleNamespace(name=name, arguments=arguments),
                        )
                    ],
                )
            )
        ],
    )


@pytest.mark.asyncio
async def test_parallel_tool_calls_without_index_do_not_collapse() -> None:
    chunks = [
        _tool_call_delta_chunk(id="call_a", name="search_jobs"),
        _tool_call_delta_chunk(arguments='{"keyword"'),
        _tool_call_delta_chunk(arguments=': "python"}'),
        _tool_call_delta_chunk(id="call_b", name="get_weather"),
        _tool_call_delta_chunk(arguments='{"city": "Boston"}'),
    ]
    client = _fake_client(chunks)

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {
                "model": "m",
                "tools": [
                    {"type": "function", "function": {"name": "search_jobs"}},
                    {"type": "function", "function": {"name": "get_weather"}},
                ],
            },
            provider="openrouter",
            n_tools=2,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 2

    search_call = next(tc for tc in tool_calls if tc.name == "search_jobs")
    weather_call = next(tc for tc in tool_calls if tc.name == "get_weather")

    assert search_call.call_id == "call_a"
    assert search_call.args == {"keyword": "python"}
    assert search_call.parse_error is None

    assert weather_call.call_id == "call_b"
    assert weather_call.args == {"city": "Boston"}
    assert weather_call.parse_error is None


@pytest.mark.asyncio
async def test_parallel_tool_calls_without_index_or_id_get_unique_call_ids() -> None:
    chunks = [
        _tool_call_delta_chunk(name="get_weather", arguments='{"city": "Boston"}'),
        _tool_call_delta_chunk(name="get_weather", arguments='{"city": "Austin"}'),
    ]
    client = _fake_client(chunks)

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "get_weather"}}]},
            provider="openrouter",
            n_tools=1,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 2
    assert len({tc.call_id for tc in tool_calls}) == 2
    assert {tc.args["city"] for tc in tool_calls} == {"Boston", "Austin"}


@pytest.mark.asyncio
async def test_parallel_tool_calls_without_index_repeated_id_do_not_collapse() -> None:
    chunks = [
        _tool_call_delta_chunk(id="call_a", name="search_jobs"),
        _tool_call_delta_chunk(id="call_a", arguments='{"keyword"'),
        _tool_call_delta_chunk(id="call_a", arguments=': "python"}'),
        _tool_call_delta_chunk(id="call_b", name="get_weather"),
        _tool_call_delta_chunk(id="call_b", arguments='{"city": "Boston"}'),
    ]
    client = _fake_client(chunks)

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {
                "model": "m",
                "tools": [
                    {"type": "function", "function": {"name": "search_jobs"}},
                    {"type": "function", "function": {"name": "get_weather"}},
                ],
            },
            provider="openrouter",
            n_tools=2,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 2

    search_call = next(tc for tc in tool_calls if tc.name == "search_jobs")
    weather_call = next(tc for tc in tool_calls if tc.name == "get_weather")
    assert search_call.call_id == "call_a"
    assert search_call.args == {"keyword": "python"}
    assert weather_call.call_id == "call_b"
    assert weather_call.args == {"city": "Boston"}


@pytest.mark.asyncio
async def test_parallel_tool_calls_without_index_args_before_name_not_orphaned() -> None:
    chunks = [
        _tool_call_delta_chunk(arguments='{"keyword"'),
        _tool_call_delta_chunk(id="call_a", name="search_jobs"),
        _tool_call_delta_chunk(arguments=': "python"}'),
    ]
    client = _fake_client(chunks)

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {"model": "m", "tools": [{"type": "function", "function": {"name": "search_jobs"}}]},
            provider="openrouter",
            n_tools=1,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 1
    assert tool_calls[0].name == "search_jobs"
    assert tool_calls[0].call_id == "call_a"
    assert tool_calls[0].args == {"keyword": "python"}
    assert tool_calls[0].parse_error is None


@pytest.mark.asyncio
async def test_parallel_tool_calls_without_index_both_in_one_delta() -> None:

    def _chunk(tool_calls: list[SimpleNamespace]) -> SimpleNamespace:
        return SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=None, reasoning=None, tool_calls=tool_calls)
                )
            ],
        )

    chunks = [
        _chunk(
            [
                SimpleNamespace(
                    index=None,
                    id="call_a",
                    function=SimpleNamespace(name="search_jobs", arguments='{"keyword": "python"}'),
                ),
                SimpleNamespace(
                    index=None,
                    id="call_b",
                    function=SimpleNamespace(name="get_weather", arguments='{"city": "Boston"}'),
                ),
            ]
        )
    ]
    client = _fake_client(chunks)

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {
                "model": "m",
                "tools": [
                    {"type": "function", "function": {"name": "search_jobs"}},
                    {"type": "function", "function": {"name": "get_weather"}},
                ],
            },
            provider="openrouter",
            n_tools=2,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 2
    assert {tc.call_id for tc in tool_calls} == {"call_a", "call_b"}
    assert {tc.name for tc in tool_calls} == {"search_jobs", "get_weather"}


@pytest.mark.asyncio
async def test_indexed_parallel_tool_calls_still_disjoint() -> None:

    def _chunk(index: int, *, id: str | None = None, name: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        reasoning=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=index,
                                id=id,
                                function=SimpleNamespace(name=name, arguments=None),
                            )
                        ],
                    )
                )
            ],
        )

    chunks = [
        _chunk(0, id="call_a", name="search_jobs"),
        _chunk(1, id="call_b", name="get_weather"),
    ]
    client = _fake_client(chunks)

    events = [
        ev
        async for ev in iter_openai_compat_stream(
            client,
            {
                "model": "m",
                "tools": [
                    {"type": "function", "function": {"name": "search_jobs"}},
                    {"type": "function", "function": {"name": "get_weather"}},
                ],
            },
            provider="openai",
            n_tools=2,
        )
    ]

    tool_calls = [ev for ev in events if isinstance(ev, ToolCall)]
    assert len(tool_calls) == 2
    assert {tc.call_id for tc in tool_calls} == {"call_a", "call_b"}


def test_provider_semaphore_evicts_closed_loops_and_scopes_per_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sems: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int], asyncio.Semaphore]] = (
        WeakKeyDictionary()
    )
    monkeypatch.setattr(openai_compat, "_provider_semaphores", sems)

    async def _get_sem() -> asyncio.Semaphore | None:
        return openai_compat._provider_semaphore("nvidia", 4)

    loop_a = asyncio.new_event_loop()
    loop_b = asyncio.new_event_loop()
    try:
        sem_a1 = loop_a.run_until_complete(_get_sem())
        sem_a2 = loop_a.run_until_complete(_get_sem())
        sem_b = loop_b.run_until_complete(_get_sem())
        assert sem_a1 is not None
        assert sem_a1 is sem_a2
        assert sem_b is not None
        assert sem_a1 is not sem_b
        assert len(sems) == 2
    finally:
        loop_a.close()
        loop_b.close()

    del loop_a
    gc.collect()
    assert len(sems) == 1
    assert list(sems.keys()) == [loop_b]

    del loop_b
    gc.collect()
    assert len(sems) == 0
