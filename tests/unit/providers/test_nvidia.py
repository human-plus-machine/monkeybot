from __future__ import annotations

import pytest

from monkeybot.providers.nvidia import NvidiaProvider


def test_nvidia_provider_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    with pytest.raises(ValueError, match="NVIDIA_API_KEY"):
        NvidiaProvider()


def test_nvidia_provider_default_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.delenv("NVIDIA_BASE_URL", raising=False)
    provider = NvidiaProvider()
    assert provider._base_url == "https://integrate.api.nvidia.com/v1"


def test_nvidia_provider_base_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setenv("NVIDIA_BASE_URL", "https://example.internal/v1/")
    provider = NvidiaProvider()
    assert provider._base_url == "https://example.internal/v1"


def test_nvidia_error_classifiers() -> None:
    import sys
    from types import ModuleType

    from monkeybot.providers.nvidia import is_nvidia_rate_limit_error, is_nvidia_server_error

    assert is_nvidia_rate_limit_error(
        RuntimeError("ResourceExhausted: Worker local total request limit reached")
    )
    assert not is_nvidia_rate_limit_error(RuntimeError("bad request"))

    class _FakeAPIError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.message = message

    class _FakeAPIStatusError(_FakeAPIError):
        def __init__(self, status_code: int) -> None:
            super().__init__(f"Internal server error {status_code}")
            self.status_code = status_code

    fake_openai = ModuleType("openai")
    fake_openai.APIError = _FakeAPIError
    fake_openai.APIStatusError = _FakeAPIStatusError
    old = sys.modules.get("openai")
    sys.modules["openai"] = fake_openai
    try:
        assert is_nvidia_server_error(_FakeAPIError("Internal server error"))
        assert not is_nvidia_server_error(_FakeAPIStatusError(400))
        assert not is_nvidia_server_error(_FakeAPIError("invalid field"))
    finally:
        if old is None:
            sys.modules.pop("openai", None)
        else:
            sys.modules["openai"] = old


def test_configured_max_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.providers._openai_compat import configured_max_concurrency

    monkeypatch.delenv("MODEL_MAX_CONCURRENCY", raising=False)
    assert configured_max_concurrency(default=4) == 4
    monkeypatch.setenv("MODEL_MAX_CONCURRENCY", "8")
    assert configured_max_concurrency(default=4) == 8
    monkeypatch.setenv("MODEL_MAX_CONCURRENCY", "0")
    assert configured_max_concurrency(default=4) is None
