from __future__ import annotations

import os

from regression.t4.models import Scenario
from regression.t4.score import _build_judge_model, judge_expected


def _scenario(assertions: dict) -> Scenario:
    return Scenario(id="s", messages=["hi"], assertions=assertions)


def test_default_metrics_expect_a_judge() -> None:
    os.environ.pop("JUDGE_PROVIDER", None)
    assert judge_expected(_scenario({})) is True


def test_explicitly_empty_metrics_do_not_expect_a_judge() -> None:
    os.environ.pop("JUDGE_PROVIDER", None)
    assert judge_expected(_scenario({"metrics": []})) is False


def test_disabled_judge_provider_does_not_expect_a_judge() -> None:
    os.environ["JUDGE_PROVIDER"] = "fake"
    try:
        assert judge_expected(_scenario({})) is False
    finally:
        del os.environ["JUDGE_PROVIDER"]


def test_enabled_judge_provider_expects_a_judge() -> None:
    os.environ["JUDGE_PROVIDER"] = "nvidia"
    try:
        assert judge_expected(_scenario({"metrics": ["turn_relevancy"]})) is True
    finally:
        del os.environ["JUDGE_PROVIDER"]


def test_build_judge_model_preserves_custom_gemini_model(monkeypatch) -> None:
    monkeypatch.setenv("JUDGE_PROVIDER", "gemini")
    monkeypatch.setenv("JUDGE_MODEL", "gemini-3.5-pro-preview")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake-key")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("VERTEX_AI_PROJECT_ID", raising=False)
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    judge = _build_judge_model()
    assert judge is not None
    assert judge.name == "gemini-3.5-pro-preview"


def test_build_judge_model_uses_openai_model_without_deprecation(monkeypatch) -> None:
    import warnings

    from deepeval.models import OpenAIModel

    monkeypatch.setenv("JUDGE_PROVIDER", "openai")
    monkeypatch.setenv("JUDGE_MODEL", "gpt-4.1-mini")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        judge = _build_judge_model()
    assert isinstance(judge, OpenAIModel)
    assert judge.name == "gpt-4.1-mini"
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
