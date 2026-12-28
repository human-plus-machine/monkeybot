"""Gemini usage telemetry."""

from __future__ import annotations

import sys
import types
from collections.abc import AsyncIterator
from types import ModuleType
from typing import Any

import pytest

from monkeybot.core.llm.provider import GroundingEvent, Message, UsageEvent
from monkeybot.core.types.interfaces import LLMError
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.providers.gemini import (
    GeminiProvider,
    _estimate_developer_api_tool_tokens,
    _grounding_metadata_to_dict,
    _usage_from_response,
)


def test_usage_maps_cached_count_to_split_fields() -> None:
    um = types.SimpleNamespace(
        prompt_token_count=1200,
        candidates_token_count=80,
        cached_content_token_count=500,
    )
    ev = _usage_from_response(um)
    assert ev == UsageEvent(
        input_tokens=1200,
        output_tokens=80,
        cached_tokens=500,
        cache_read_tokens=500,
        cache_creation_tokens=0,
    )


def test_usage_no_cached_count_zeroes_cache_fields() -> None:
    um = types.SimpleNamespace(
        prompt_token_count=300,
        candidates_token_count=40,
    )
    ev = _usage_from_response(um)
    assert ev == UsageEvent(
        input_tokens=300,
        output_tokens=40,
        cached_tokens=0,
        cache_read_tokens=0,
        cache_creation_tokens=0,
    )


def test_usage_cached_count_none_coerces_to_zero() -> None:
    um = types.SimpleNamespace(
        prompt_token_count=300,
        candidates_token_count=40,
        cached_content_token_count=None,
    )
    ev = _usage_from_response(um)
    assert ev is not None
    assert ev.cached_tokens == 0
    assert ev.cache_read_tokens == 0
    assert ev.cache_creation_tokens == 0


def test_usage_invariant_total_equals_read_plus_creation() -> None:
    um = types.SimpleNamespace(
        prompt_token_count=1200,
        candidates_token_count=80,
        cached_content_token_count=500,
    )
    ev = _usage_from_response(um)
    assert ev is not None
    assert ev.cached_tokens == ev.cache_read_tokens + ev.cache_creation_tokens


def test_usage_none_metadata_returns_none() -> None:
    assert _usage_from_response(None) is None


def test_grounding_metadata_to_dict_none_returns_none() -> None:
    assert _grounding_metadata_to_dict(None) is None


def test_grounding_metadata_to_dict_empty_returns_none() -> None:
    gm = types.SimpleNamespace(grounding_chunks=[], web_search_queries=[])
    assert _grounding_metadata_to_dict(gm) is None


def test_grounding_metadata_to_dict_extracts_sources_and_queries() -> None:
    chunk = types.SimpleNamespace(
        web=types.SimpleNamespace(title="Example", uri="https://example.com")
    )
    gm = types.SimpleNamespace(
        grounding_chunks=[chunk],
        web_search_queries=["weather today"],
    )
    out = _grounding_metadata_to_dict(gm)
    assert out == {
        "sources": [{"title": "Example", "uri": "https://example.com"}],
        "search_queries": ["weather today"],
    }


def _install_fake_google_genai(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream_chunks: list[Any] | None = None,
    count_tokens_error: BaseException | None = None,
    stream_errors: list[BaseException] | None = None,
    count_tokens_errors: list[BaseException] | None = None,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    pending_errors = list(stream_errors or [])
    pending_count_errors = list(count_tokens_errors or [])

    class FakeModels:
        async def generate_content_stream(self, **kwargs: Any) -> Any:
            captured.setdefault("configs", []).append(kwargs["config"])
            captured["config"] = kwargs["config"]
            if pending_errors:
                raise pending_errors.pop(0)

            async def _gen() -> AsyncIterator[Any]:
                if stream_chunks is None:
                    return
                    yield  # pragma: no cover
                for chunk in stream_chunks:
                    yield chunk

            return _gen()

        async def count_tokens(self, **kwargs: Any) -> Any:
            if count_tokens_error is not None:
                raise count_tokens_error
            captured.setdefault("count_configs", []).append(kwargs.get("config"))
            if pending_count_errors:
                raise pending_count_errors.pop(0)
            captured["model"] = kwargs["model"]
            captured["contents"] = kwargs["contents"]
            captured["config"] = kwargs.get("config")
            return types.SimpleNamespace(total_tokens=42)

    class FakeClient:
        def __init__(self, **client_kwargs: Any) -> None:
            captured["client_kwargs"] = client_kwargs
            self.aio = types.SimpleNamespace(models=FakeModels())

    fake_google = ModuleType("google")
    fake_genai = ModuleType("google.genai")
    fake_types = ModuleType("google.genai.types")
    fake_genai.Client = FakeClient  # type: ignore[attr-defined]
    fake_types.GenerateContentConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.CountTokensConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.GenerationConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.ThinkingConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.Tool = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.GoogleSearch = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.FunctionDeclaration = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.Content = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.Part = lambda **kw: kw  # type: ignore[attr-defined]
    fake_google.genai = fake_genai  # type: ignore[attr-defined]
    fake_genai.types = fake_types  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_types)
    monkeypatch.setenv("VERTEX_AI_PROJECT_ID", "p")
    return captured


@pytest.mark.asyncio
async def test_stream_adds_google_search_tool_when_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cand = types.SimpleNamespace(
        content=types.SimpleNamespace(parts=[types.SimpleNamespace(text="hi", function_call=None)]),
        grounding_metadata=None,
    )
    captured_config = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[types.SimpleNamespace(candidates=[cand], usage_metadata=None)],
    )

    provider = GeminiProvider()
    events = [
        ev
        async for ev in provider.stream([], [], model="gemini-2.5-flash", vertex_google_search=True)
    ]

    assert {"google_search": {}} in captured_config["config"]["tools"]
    assert not any(isinstance(ev, GroundingEvent) for ev in events)
    # Vertex AI (Gemini Enterprise Agent Platform) rejects `ToolConfig(include_
    # server_side_tool_invocations=...)`: it's Gemini Developer API (AI Studio) only.
    assert "tool_config" not in captured_config["config"]


@pytest.mark.asyncio
async def test_stream_combines_google_search_with_function_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real agent turns always carry function-call tools (read_file, run_command, ...);

    grounding must be wired in *alongside* them, not only when ``tools=[]``. This is a
    mocked structural check that both ``Tool`` entries are sent together — it does not
    prove the real Vertex API accepts the combination for a given model generation (see
    the live test in tests/integration/test_vertex_google_search_live.py for that).
    """
    cand = types.SimpleNamespace(
        content=types.SimpleNamespace(parts=[types.SimpleNamespace(text="hi", function_call=None)]),
        grounding_metadata=None,
    )
    captured_config = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[types.SimpleNamespace(candidates=[cand], usage_metadata=None)],
    )

    provider = GeminiProvider()
    tool = ToolDef("read_file", "Read a file", {"type": "object", "properties": {}})
    [
        ev
        async for ev in provider.stream(
            [], [tool], model="gemini-2.5-flash", vertex_google_search=True
        )
    ]

    tools = captured_config["config"]["tools"]
    assert {"google_search": {}} in tools
    assert any("function_declarations" in t for t in tools)


@pytest.mark.asyncio
async def test_stream_omits_google_search_tool_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_config = _install_fake_google_genai(monkeypatch, stream_chunks=[])

    provider = GeminiProvider()
    [ev async for ev in provider.stream([], [], model="gemini-2.5-flash")]

    assert "tools" not in captured_config["config"]


def test_estimate_developer_api_tool_tokens_includes_schemas() -> None:
    tool = ToolDef("read_file", "Read a file", {"type": "object", "properties": {"path": {}}})
    assert _estimate_developer_api_tool_tokens([]) == 0
    n = _estimate_developer_api_tool_tokens([tool])
    assert n > 0
    with_search = _estimate_developer_api_tool_tokens([tool], vertex_google_search=True)
    assert with_search > n


@pytest.mark.asyncio
async def test_count_tokens_developer_api_folds_system_omits_unsupported_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AI Studio (api_key) CountTokensConfig rejects system_instruction/tools/gen_cfg."""
    captured = _install_fake_google_genai(monkeypatch)
    provider = GeminiProvider(api_key="test-key")
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "hi"),
    ]
    tool = ToolDef("read_file", "Read a file", {"type": "object", "properties": {}})

    n = await provider.count_input_tokens(messages, [tool], model="gemini-2.5-flash")

    tool_est = _estimate_developer_api_tool_tokens([tool])
    assert tool_est > 0
    assert n == 42 + tool_est
    assert captured["client_kwargs"].get("api_key") == "test-key"
    assert captured["config"] is None
    contents = captured["contents"]
    assert contents[0]["role"] == "user"
    assert contents[0]["parts"][0]["text"] == "You are helpful."


@pytest.mark.asyncio
async def test_count_tokens_developer_api_adds_google_search_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even on api_key, stream may send google_search; count should not drop it."""
    _install_fake_google_genai(monkeypatch)
    provider = GeminiProvider(api_key="test-key")

    n = await provider.count_input_tokens(
        [], [], model="gemini-2.5-flash", vertex_google_search=True
    )

    assert n == 42 + _estimate_developer_api_tool_tokens([], vertex_google_search=True)


@pytest.mark.asyncio
async def test_count_tokens_vertex_keeps_system_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _install_fake_google_genai(monkeypatch)
    provider = GeminiProvider()
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "hi"),
    ]

    n = await provider.count_input_tokens(messages, [], model="gemini-2.5-flash")

    assert n == 42
    assert captured["client_kwargs"].get("vertexai") is True
    assert captured["config"]["system_instruction"] == "You are helpful."
    assert "generation_config" in captured["config"]


@pytest.mark.asyncio
async def test_count_tokens_error_logs_before_wrapping(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_fake_google_genai(monkeypatch, count_tokens_error=RuntimeError("boom"))

    provider = GeminiProvider()
    with (
        caplog.at_level("WARNING", logger="monkeybot.providers.gemini"),
        pytest.raises(LLMError, match="boom"),
    ):
        await provider.count_input_tokens([], [], model="gemini-2.5-flash")

    assert "Gemini count_tokens error" in caplog.text
    assert "provider=gemini" in caplog.text
    assert "model=gemini-2.5-flash" in caplog.text


@pytest.mark.asyncio
async def test_stream_error_logs_before_wrapping(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FakeModels:
        async def generate_content_stream(self, **_kwargs: Any) -> Any:
            raise RuntimeError("boom")

    class FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            self.aio = types.SimpleNamespace(models=FakeModels())

    fake_google = ModuleType("google")
    fake_genai = ModuleType("google.genai")
    fake_types = ModuleType("google.genai.types")
    fake_genai.Client = FakeClient  # type: ignore[attr-defined]
    fake_types.GenerateContentConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.ThinkingConfig = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.Tool = lambda **kw: kw  # type: ignore[attr-defined]
    fake_types.FunctionDeclaration = lambda **kw: kw  # type: ignore[attr-defined]
    fake_google.genai = fake_genai  # type: ignore[attr-defined]
    fake_genai.types = fake_types  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_types)
    monkeypatch.setenv("VERTEX_AI_PROJECT_ID", "p")

    provider = GeminiProvider()
    with (
        caplog.at_level("WARNING", logger="monkeybot.providers.gemini"),
        pytest.raises(LLMError, match="boom"),
    ):
        [ev async for ev in provider.stream([], [], model="gemini-2.5-flash")]

    assert "Gemini stream error" in caplog.text
    assert "provider=gemini" in caplog.text
    assert "model=gemini-2.5-flash" in caplog.text


def test_apply_thinking_config_uses_sdk_levels_and_falls_back() -> None:
    from google.genai import types

    from monkeybot.providers.gemini import _UNKNOWN_GEMINI_LEVELS, _apply_thinking_config

    _UNKNOWN_GEMINI_LEVELS.clear()
    cfg: dict[str, Any] = {}
    _apply_thinking_config(types, cfg, effort="high", budget=12)
    assert cfg["thinking_config"].thinking_level == types.ThinkingLevel.HIGH
    assert cfg["thinking_config"].thinking_budget is None

    cfg = {}
    _apply_thinking_config(types, cfg, effort="max", budget=12)
    assert cfg["thinking_config"].thinking_budget == 12
    assert cfg["thinking_config"].thinking_level is None

    cfg = {}
    _apply_thinking_config(types, cfg, effort="none", budget=12)
    assert cfg["thinking_config"].thinking_budget == 0


class _ThinkingRejectedError(Exception):
    status_code = 400

    def __str__(self) -> str:
        return "Error code: 400 - thinking_level is not supported for this model"


@pytest.mark.asyncio
async def test_gemini_retries_without_rejected_thinking_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cand = types.SimpleNamespace(
        content=types.SimpleNamespace(
            parts=[types.SimpleNamespace(text="hi", function_call=None, thought=False)]
        ),
        grounding_metadata=None,
        finish_reason=None,
    )
    captured = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[types.SimpleNamespace(candidates=[cand], usage_metadata=None)],
        stream_errors=[_ThinkingRejectedError()],
    )

    class _Levels:
        __members__ = {
            "MINIMAL": "MINIMAL",
            "LOW": "LOW",
            "MEDIUM": "MEDIUM",
            "HIGH": "HIGH",
        }

    sys.modules["google.genai.types"].ThinkingLevel = _Levels  # type: ignore[attr-defined]
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider(reasoning_effort="high")
    events = [ev async for ev in provider.stream([], [], model="gemini-2.5-flash")]
    configs = captured["configs"]
    assert len(configs) == 2
    assert configs[0]["thinking_config"]["thinking_level"] == "HIGH"
    assert "thinking_config" not in configs[1]
    assert any(getattr(ev, "text", None) == "hi" for ev in events)

    captured["configs"].clear()
    _ = [ev async for ev in provider.stream([], [], model="gemini-2.5-flash")]
    assert len(captured["configs"]) == 1
    assert "thinking_config" not in captured["configs"][0]


def test_gemini_client_error_counts_as_400() -> None:
    from google.genai import errors

    from monkeybot.providers.gemini import _gemini_blames_thinking

    exc = errors.ClientError(
        400,
        {
            "error": {
                "code": 400,
                "message": "thinking_level is not supported for this model.",
                "status": "INVALID_ARGUMENT",
            }
        },
    )
    assert _gemini_blames_thinking(exc)


def test_apply_thinking_config_without_sdk_levels_uses_budget() -> None:
    from monkeybot.providers.gemini import _UNKNOWN_GEMINI_LEVELS, _apply_thinking_config

    class _Cfg:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    fake_types = types.SimpleNamespace(ThinkingConfig=_Cfg)
    _UNKNOWN_GEMINI_LEVELS.clear()
    cfg: dict[str, Any] = {}
    assert _apply_thinking_config(fake_types, cfg, effort="high", budget=12) == {}
    assert cfg["thinking_config"].kwargs == {"thinking_budget": 12}


@pytest.mark.asyncio
async def test_gemini_does_not_retry_budget_only_thinking_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.providers.rejected_sampling import was_rejected

    captured = _install_fake_google_genai(
        monkeypatch,
        stream_errors=[_ThinkingRejectedError()],
    )
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)

    provider = GeminiProvider(thinking_budget=32768)
    with pytest.raises(LLMError):
        [ev async for ev in provider.stream([], [], model="gemini-2.5-flash")]
    assert len(captured["configs"]) == 1
    assert not was_rejected("gemini", "gemini-2.5-flash", "thinking_level")


# Real google-genai text for a thinking-only model (gemini-2.5-pro) asked for budget 0.
_BUDGET_ZERO_REJECTED = (
    "400 INVALID_ARGUMENT. {'error': {'code': 400, 'message': "
    "'Budget 0 is invalid. This model only works in thinking mode.', "
    "'status': 'INVALID_ARGUMENT'}}"
)


class _BudgetZeroRejectedError(Exception):
    code = 400

    def __str__(self) -> str:
        return _BUDGET_ZERO_REJECTED


def _hi_chunk() -> Any:
    cand = types.SimpleNamespace(
        content=types.SimpleNamespace(
            parts=[types.SimpleNamespace(text="hi", function_call=None, thought=False)]
        ),
        grounding_metadata=None,
        finish_reason=None,
    )
    return types.SimpleNamespace(candidates=[cand], usage_metadata=None)


def test_gemini_blames_thinking_on_real_budget_zero_error() -> None:
    from monkeybot.providers.gemini import _gemini_blames_thinking

    assert _gemini_blames_thinking(_BudgetZeroRejectedError())


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_budget", [-1, 0])
async def test_gemini_off_retries_without_thinking_on_thinking_only_model(
    monkeypatch: pytest.MonkeyPatch,
    configured_budget: int,
) -> None:
    captured = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[_hi_chunk()],
        stream_errors=[_BudgetZeroRejectedError()],
    )
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)

    provider = GeminiProvider(reasoning_effort="off", thinking_budget=configured_budget)
    events = [ev async for ev in provider.stream([], [], model="gemini-2.5-pro")]
    configs = captured["configs"]
    assert len(configs) == 2
    assert configs[0]["thinking_config"] == {"thinking_budget": 0}
    # The retry must not resend the budget 0 the model just rejected.
    assert "thinking_config" not in configs[1]
    assert any(getattr(ev, "text", None) == "hi" for ev in events)

    # Next turn goes straight to the request that works.
    captured["configs"].clear()
    _ = [ev async for ev in provider.stream([], [], model="gemini-2.5-pro")]
    assert len(captured["configs"]) == 1
    assert "thinking_config" not in captured["configs"][0]


def _curator_messages() -> list[Message]:
    from monkeybot.core.types.content_blocks import Text

    return [
        Message(role="system", content=[Text(text="You narrow context for another assistant.")]),
        Message.text("user", "history"),
    ]


@pytest.mark.asyncio
async def test_gemini_auxiliary_budget_zero_retries_on_thinking_only_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No effort configured: the curator's forced budget 0 must not fail every call."""
    captured = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[_hi_chunk()],
        stream_errors=[_BudgetZeroRejectedError()],
    )
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider()
    events = [ev async for ev in provider.stream(_curator_messages(), [], model="gemini-2.5-pro")]
    configs = captured["configs"]
    assert len(configs) == 2
    assert configs[0]["thinking_config"] == {"thinking_budget": 0}
    assert "thinking_config" not in configs[1]
    assert any(getattr(ev, "text", None) == "hi" for ev in events)

    captured["configs"].clear()
    _ = [ev async for ev in provider.stream(_curator_messages(), [], model="gemini-2.5-pro")]
    assert len(captured["configs"]) == 1
    assert "thinking_config" not in captured["configs"][0]


@pytest.mark.asyncio
async def test_gemini_count_tokens_retries_rejected_off_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Assumed wording: Vertex count_tokens is taken to reject budget 0 with the
    same text generate_content uses on a thinking-only model."""
    captured = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[_hi_chunk()],
        count_tokens_errors=[_BudgetZeroRejectedError()],
    )
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider(reasoning_effort="off")
    n = await provider.count_input_tokens([Message.text("user", "hi")], [], model="gemini-2.5-pro")
    assert n == 42
    count_configs = captured["count_configs"]
    assert len(count_configs) == 2
    assert count_configs[0]["generation_config"]["thinking_config"] == {"thinking_budget": 0}
    assert "thinking_config" not in count_configs[1]["generation_config"]

    # A count rejection is not remembered, so the stream still tries the effort.
    _ = [ev async for ev in provider.stream([], [], model="gemini-2.5-pro")]
    assert captured["configs"][0]["thinking_config"] == {"thinking_budget": 0}


class _IncludeThoughtsRejectedError(Exception):
    status_code = 400

    def __str__(self) -> str:
        return "Error code: 400 - include_thoughts is not supported for this model"


def _install_thinking_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Levels:
        __members__ = {
            "MINIMAL": "MINIMAL",
            "LOW": "LOW",
            "MEDIUM": "MEDIUM",
            "HIGH": "HIGH",
        }

    sys.modules["google.genai.types"].ThinkingLevel = _Levels  # type: ignore[attr-defined]


def test_apply_thinking_config_include_thoughts_rules() -> None:
    from google.genai import types

    from monkeybot.providers.gemini import _UNKNOWN_GEMINI_LEVELS, _apply_thinking_config

    _UNKNOWN_GEMINI_LEVELS.clear()
    cfg: dict[str, Any] = {}
    sent = _apply_thinking_config(
        types, cfg, effort="low", budget=-1, model="gemini-test-1", include_thoughts=True
    )
    assert cfg["thinking_config"].thinking_level == types.ThinkingLevel.LOW
    assert cfg["thinking_config"].include_thoughts is True
    assert sent == {"thinking_level": "low", "include_thoughts": True}

    cfg = {}
    sent = _apply_thinking_config(
        types, cfg, effort=None, budget=1024, model="gemini-test-2", include_thoughts=True
    )
    assert cfg["thinking_config"].thinking_budget == 1024
    assert cfg["thinking_config"].include_thoughts is True
    assert sent == {"include_thoughts": True}

    cfg = {}
    sent = _apply_thinking_config(
        types, cfg, effort="none", budget=1024, model="gemini-test-3", include_thoughts=True
    )
    assert cfg["thinking_config"].thinking_budget == 0
    assert cfg["thinking_config"].include_thoughts is None
    assert sent == {"thinking_budget": 0}

    cfg = {}
    sent = _apply_thinking_config(
        types, cfg, effort=None, budget=-1, model="gemini-test-4", include_thoughts=True
    )
    assert "thinking_config" not in cfg
    assert sent == {}


@pytest.mark.asyncio
async def test_gemini_stream_requests_thoughts_but_count_tokens_omits_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _install_fake_google_genai(monkeypatch, stream_chunks=[_hi_chunk()])
    _install_thinking_levels(monkeypatch)
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider(reasoning_effort="low")
    await provider.count_input_tokens([Message.text("user", "hi")], [], model="gemini-3-flash-test")
    assert captured["config"]["generation_config"]["thinking_config"] == {"thinking_level": "LOW"}

    _ = [ev async for ev in provider.stream([], [], model="gemini-3-flash-test")]
    assert captured["configs"][0]["thinking_config"] == {
        "thinking_level": "LOW",
        "include_thoughts": True,
    }


@pytest.mark.asyncio
async def test_gemini_stream_requests_thoughts_with_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _install_fake_google_genai(monkeypatch, stream_chunks=[_hi_chunk()])
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider(thinking_budget=1024)
    _ = [ev async for ev in provider.stream([], [], model="gemini-budget-thoughts-test")]
    assert captured["configs"][0]["thinking_config"] == {
        "thinking_budget": 1024,
        "include_thoughts": True,
    }


@pytest.mark.asyncio
async def test_gemini_retries_without_rejected_include_thoughts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[_hi_chunk()],
        stream_errors=[_IncludeThoughtsRejectedError()],
    )
    _install_thinking_levels(monkeypatch)
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider(reasoning_effort="low")
    events = [ev async for ev in provider.stream([], [], model="gemini-no-thoughts-test")]
    assert len(captured["configs"]) == 2
    assert captured["configs"][0]["thinking_config"] == {
        "thinking_level": "LOW",
        "include_thoughts": True,
    }
    assert captured["configs"][1]["thinking_config"] == {"thinking_level": "LOW"}
    assert any(getattr(ev, "text", None) == "hi" for ev in events)

    captured["configs"].clear()
    _ = [ev async for ev in provider.stream([], [], model="gemini-no-thoughts-test")]
    assert len(captured["configs"]) == 1
    assert captured["configs"][0]["thinking_config"] == {"thinking_level": "LOW"}


@pytest.mark.asyncio
async def test_gemini_rejecting_thinking_level_does_not_poison_include_thoughts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.providers.rejected_sampling import was_rejected

    captured = _install_fake_google_genai(
        monkeypatch,
        stream_chunks=[_hi_chunk()],
        stream_errors=[_ThinkingRejectedError()],
    )
    _install_thinking_levels(monkeypatch)
    monkeypatch.delenv("MODEL_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MODEL_THINKING_BUDGET", raising=False)

    provider = GeminiProvider(reasoning_effort="low")
    _ = [ev async for ev in provider.stream([], [], model="gemini-level-only-reject-test")]
    assert len(captured["configs"]) == 2
    assert captured["configs"][0]["thinking_config"] == {
        "thinking_level": "LOW",
        "include_thoughts": True,
    }
    assert "thinking_config" not in captured["configs"][1]
    assert was_rejected("gemini", "gemini-level-only-reject-test", "thinking_level", "low")
    assert not was_rejected("gemini", "gemini-level-only-reject-test", "include_thoughts", True)
