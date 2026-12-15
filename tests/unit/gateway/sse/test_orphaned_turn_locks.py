"""Gateway startup frees turn locks a killed gateway left behind."""

from __future__ import annotations

from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager

from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
from monkeybot.gateway.sse.app import _release_orphaned_turn_locks, app


class _SharedLocks:
    """Stands in for a replica-shared store (Postgres, Firestore)."""

    def __init__(self) -> None:
        self.calls = 0

    async def release_all_claims(self) -> int:
        self.calls += 1
        return 1


class _SharedBackend:
    def __init__(self) -> None:
        self.locks = _SharedLocks()

    def session_turns(self) -> _SharedLocks:
        return self.locks


@pytest.mark.asyncio
async def test_sweep_frees_sqlite_claims(tmp_path: Path) -> None:
    backend = SQLiteStorageBackend(f"sqlite:///{tmp_path / 'g.db'}")
    await backend.open()
    assert await backend.session_turns().try_acquire("sess-a", "req-1")
    assert await _release_orphaned_turn_locks(backend) == 1
    assert not await backend.session_turns().is_busy("sess-a")
    await backend.close()


@pytest.mark.asyncio
async def test_sweep_skips_shared_stores() -> None:
    backend = _SharedBackend()
    assert await _release_orphaned_turn_locks(backend) == 0  # type: ignore[arg-type]
    assert backend.locks.calls == 0


@pytest.mark.asyncio
async def test_gateway_startup_releases_leftover_turn_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock held when the previous gateway was killed no longer blocks replies."""
    from monkeybot.core.mcp.mcp_client import MCPClient

    async def _skip_mcp_load(self: MCPClient, _path: object, *_a: object, **_kw: object) -> None:
        return

    db_url = f"sqlite:///{tmp_path / 'agent.db'}"
    killed = SQLiteStorageBackend(db_url)
    await killed.open()
    assert await killed.session_turns().try_acquire("sess-a", "req-killed")
    await killed.close()

    monkeypatch.setattr(MCPClient, "load_from_config", _skip_mcp_load)
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "false")
    monkeypatch.setenv("DB_URL", db_url)
    monkeypatch.setenv("MCP_CONFIG", "/nonexistent/mcp.json")
    async with LifespanManager(app):
        locks = app.state.storage.session_turns()
        assert not await locks.is_busy("sess-a")
        assert await locks.try_acquire("sess-a", "req-next")
