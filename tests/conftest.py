from __future__ import annotations

import gc
import os
import threading
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def _default_sandbox_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_ENABLED", "false")


_LAYOUT_ENV_KEYS = (
    "MONKEYBOT_AGENT_ROOT",
    "MONKEYBOT_CONFIG",
    "MONKEYBOT_WORKSPACE_ROOT",
    "SKILLS_PATH",
    "AGENT_MD",
    "MCP_CONFIG",
    "COMMAND_ALLOWLIST_CONFIG",
    "PERMISSION_CONFIG",
    "DB_URL",
    "MEMORY_STORAGE_URI",
    "MONKEYBOT_PYTHON",
)


@pytest.fixture(autouse=True)
def _isolate_exported_layout_environment() -> None:
    before = {key: os.environ.get(key) for key in _LAYOUT_ENV_KEYS}
    yield
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    reset_runtime_env_state_for_tests()


def _stop_leaked_aiosqlite_connections(*, timeout: float = 0.5) -> int:
    try:
        import aiosqlite
    except ImportError:
        return 0

    stopped = 0
    for obj in gc.get_objects():
        if not isinstance(obj, aiosqlite.Connection):
            continue
        thread: threading.Thread | None = getattr(obj, "_thread", None)
        if thread is None or not thread.is_alive():
            continue
        try:
            stop = getattr(obj, "stop", None)
            if callable(stop):
                stop()
            else:
                continue
        except Exception:
            continue
        thread.join(timeout=timeout)
        stopped += 1
    return stopped


@pytest.fixture(autouse=True)
def _reap_leaked_aiosqlite_after_test() -> Any:
    yield
    _stop_leaked_aiosqlite_connections()


@pytest.fixture(autouse=True)
def _fast_provider_retries() -> Any:
    from monkeybot.core.runtime.provider_retry import testing_policy, use_retry_policy

    with use_retry_policy(testing_policy()):
        yield


@pytest.fixture(autouse=True)
def _clear_provider_sdk_clients() -> Any:
    from monkeybot.providers._sdk_client import clear_sdk_clients

    clear_sdk_clients()
    yield
    clear_sdk_clients()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    _stop_leaked_aiosqlite_connections()
