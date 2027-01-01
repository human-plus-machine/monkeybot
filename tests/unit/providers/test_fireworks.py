from __future__ import annotations

import pytest

from monkeybot.providers.fireworks import FireworksProvider


def test_fireworks_provider_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREWORKS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="FIREWORKS_API_KEY"):
        FireworksProvider()


def test_fireworks_provider_default_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-test")
    monkeypatch.delenv("FIREWORKS_BASE_URL", raising=False)
    provider = FireworksProvider()
    assert provider._base_url == "https://api.fireworks.ai/inference/v1"


def test_fireworks_provider_base_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-test")
    monkeypatch.setenv("FIREWORKS_BASE_URL", "https://example.internal/v1/")
    provider = FireworksProvider()
    assert provider._base_url == "https://example.internal/v1"


@pytest.mark.asyncio
async def test_openai_compat_ema_calibration_scales_and_isolates_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.llm.provider import Message
    from monkeybot.providers._openai_compat import (
        note_openai_compat_token_estimate_observation,
        openai_compat_token_correction,
        reset_openai_compat_token_estimate_correction,
    )
    from monkeybot.providers.openrouter import OpenRouterProvider

    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    fw = FireworksProvider()
    or_prov = OpenRouterProvider()
    msgs = [Message.text("user", "hello world " * 20)]

    base_fw = await fw.count_input_tokens(msgs, [], model="accounts/fireworks/models/deepseek-v3")
    base_or = await or_prov.count_input_tokens(msgs, [], model="deepseek/deepseek-r1")

    for _ in range(15):
        current = await fw.count_input_tokens(
            msgs, [], model="accounts/fireworks/models/deepseek-v3"
        )
        note_openai_compat_token_estimate_observation(
            provider="fireworks",
            model="accounts/fireworks/models/deepseek-v3",
            estimated=current,
            actual=base_fw * 2,
        )

    scaled_fw = await fw.count_input_tokens(msgs, [], model="accounts/fireworks/models/deepseek-v3")
    unchanged_or = await or_prov.count_input_tokens(msgs, [], model="deepseek/deepseek-r1")
    assert scaled_fw == pytest.approx(base_fw * 2, abs=2)
    assert unchanged_or == base_or
    assert (
        openai_compat_token_correction(provider="openrouter", model="deepseek/deepseek-r1") == 1.0
    )

    note_openai_compat_token_estimate_observation(
        provider="openrouter", model="deepseek/deepseek-r1", estimated=100, actual=10_000
    )
    clamped = openai_compat_token_correction(provider="openrouter", model="deepseek/deepseek-r1")
    assert clamped == pytest.approx(0.7 * 1.0 + 0.3 * 4.0)

    reset_openai_compat_token_estimate_correction()
    assert (
        openai_compat_token_correction(
            provider="fireworks", model="accounts/fireworks/models/deepseek-v3"
        )
        == 1.0
    )
