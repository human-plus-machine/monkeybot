from __future__ import annotations

import os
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


@pytest.fixture(autouse=True)
def _fail_on_leaked_aiosqlite_connections(monkeypatch: pytest.MonkeyPatch) -> Any:
    try:
        import aiosqlite
    except ImportError:
        yield
        return

    real_connect = aiosqlite.connect
    opened: dict[int, tuple[aiosqlite.Connection, str]] = {}

    def _tracked_connect(database: Any, *args: Any, **kwargs: Any) -> aiosqlite.Connection:
        conn = real_connect(database, *args, **kwargs)
        key = id(conn)
        opened[key] = (conn, str(database))
        real_close = conn.close
        real_stop = conn.stop

        async def _tracked_close() -> None:
            try:
                await real_close()
            finally:
                opened.pop(key, None)

        def _tracked_stop() -> Any:
            try:
                return real_stop()
            finally:
                opened.pop(key, None)

        conn.close = _tracked_close  # type: ignore[method-assign]
        conn.stop = _tracked_stop  # type: ignore[method-assign]
        return conn

    monkeypatch.setattr(aiosqlite, "connect", _tracked_connect)
    yield
    if not opened:
        return
    leaked = [target for _, target in opened.values()]
    for conn, _ in list(opened.values()):
        conn.stop()
    opened.clear()
    pytest.fail(f"Test leaked {len(leaked)} open aiosqlite connection(s): {', '.join(leaked)}")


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
