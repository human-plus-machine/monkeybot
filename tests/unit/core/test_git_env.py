from __future__ import annotations

import pytest

from monkeybot.core.git_env import GIT_REPO_ENV_VARS, sanitized_git_env


def test_sanitized_git_env_strips_all_repo_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in GIT_REPO_ENV_VARS:
        monkeypatch.setenv(key, f"/fake/{key}")
    monkeypatch.setenv("KEEP_ME", "yes")

    env = sanitized_git_env()
    for key in GIT_REPO_ENV_VARS:
        assert key not in env
    assert env["KEEP_ME"] == "yes"
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["LC_ALL"] == "C"


def test_sanitized_git_env_optional_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_NAMESPACE", "ns")
    monkeypatch.setenv("GIT_PREFIX", "sub/")
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)

    env = sanitized_git_env(optional_locks=False, c_locale=False)
    assert "GIT_NAMESPACE" not in env
    assert "GIT_PREFIX" not in env
    assert "GIT_OPTIONAL_LOCKS" not in env
    assert "LC_ALL" not in env
