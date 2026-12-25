"""Cold-start gates (1c): import wall time and /health via ASGI (Story 8)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

REPO_ROOT = Path(__file__).resolve().parents[3]

# OTEL env from observability tests can make a child process block on OTLP export.
_OTEL_ENV_PREFIXES = ("OTEL_", "MONKEYBOT_OTEL")


def _subprocess_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_OTEL_ENV_PREFIXES)}
    env["PYTHONNOUSERSITE"] = "1"
    env.update(overrides)
    return env


def test_import_gateway_main_under_budget() -> None:
    """Integrated entry `monkeybot.gateway.main` must import quickly (1c deploy path)."""
    start = time.perf_counter()
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import time; "
                "t0 = time.process_time(); "
                "import monkeybot.gateway.main; "
                "print(f'{time.process_time() - t0:.6f}')"
            ),
        ],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
        env=_subprocess_env(),
    )
    wall_elapsed = time.perf_counter() - start
    cpu_elapsed = float(completed.stdout.strip().splitlines()[-1])
    assert cpu_elapsed < 1.5, (
        f"import monkeybot.gateway.main used {cpu_elapsed:.3f}s CPU (budget 1.5s)"
    )
    wall_budget = 15.0 if os.environ.get("PYTEST_XDIST_WORKER") else 1.5
    assert wall_elapsed < wall_budget, (
        f"import monkeybot.gateway.main took {wall_elapsed:.3f}s wall (budget {wall_budget:.1f}s)"
    )


@pytest.mark.asyncio
async def test_health_under_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """First /health through ASGI stack should stay within the 1c budget."""
    from monkeybot.core.mcp.mcp_client import MCPClient
    from monkeybot.gateway.sse.app import app
    from monkeybot.observability import shutdown_observability

    shutdown_observability()

    async def _skip_mcp_load(self: MCPClient, _path: object, *_a: object, **_kw: object) -> None:
        return

    class _FastMemory:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def prepare(self) -> None:
            return

        def start_warm(self) -> None:
            return

        async def ensure_ready(self) -> None:
            return

        def register_hooks(self, _mgr: object) -> None:
            return

    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    (cfg_dir / "monkeybot.yaml").write_text(
        "model:\n  provider: fake\n  name: fake\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(MCPClient, "load_from_config", _skip_mcp_load)
    monkeypatch.setattr("monkeybot.gateway.sse.app.MemorySubsystem", _FastMemory)
    monkeypatch.setenv("DB_URL", "sqlite:///:memory:")
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "false")
    monkeypatch.setenv("MCP_CONFIG", "/nonexistent/mcp.json")
    monkeypatch.setenv("COMMAND_ALLOWLIST_CONFIG", "/nonexistent/command_allowlist.yaml")

    start = time.perf_counter()
    async with LifespanManager(app, startup_timeout=15, shutdown_timeout=15):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            resp = await client.get("/health")
    elapsed = time.perf_counter() - start
    assert resp.status_code == 200
    budget = 5.0 if os.environ.get("PYTEST_XDIST_WORKER") else 1.5
    assert elapsed < budget, f"/health took {elapsed:.3f}s (budget {budget:.1f}s)"


def _agent_tree(tmp_path: Path, *, memory: bool) -> Path:
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    memory_block = "memory:\n  enabled: true\n" if memory else "memory:\n  enabled: false\n"
    (cfg_dir / "monkeybot.yaml").write_text(
        f"model:\n  provider: fake\n  name: fake\npaths:\n  auto_schema: true\n{memory_block}",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.asyncio
async def test_health_ready_when_provider_warm_hangs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from monkeybot.core.mcp.mcp_client import MCPClient
    from monkeybot.gateway.sse.app import app, gateway_runtime
    from monkeybot.observability import shutdown_observability

    shutdown_observability()
    hang = asyncio.Event()

    async def _hang(_provider: object) -> None:
        await hang.wait()

    async def _skip_mcp_load(self: MCPClient, _path: object, *_a: object, **_kw: object) -> None:
        return

    _agent_tree(tmp_path, memory=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(MCPClient, "load_from_config", _skip_mcp_load)
    monkeypatch.setattr("monkeybot.providers._openai_compat.warm_provider_connection", _hang)
    monkeypatch.setenv("DB_URL", f"sqlite:///{tmp_path / 'agent.db'}")
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "false")
    monkeypatch.setenv("MCP_CONFIG", "/nonexistent/mcp.json")
    monkeypatch.setenv("COMMAND_ALLOWLIST_CONFIG", "/nonexistent/command_allowlist.yaml")
    monkeypatch.setenv("MEMORY_STORAGE_URI", f"local://{tmp_path / 'memory'}")

    start = time.perf_counter()
    try:
        async with LifespanManager(app, startup_timeout=15, shutdown_timeout=15):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://t") as client:
                resp = await client.get("/health")
            elapsed = time.perf_counter() - start
            assert resp.status_code == 200
            budget = 5.0 if os.environ.get("PYTEST_XDIST_WORKER") else 1.5
            assert elapsed < budget, f"/health waited on provider warm ({elapsed:.3f}s)"
            task = gateway_runtime._provider_warm_task
            assert task is not None
            assert not task.done()
            hang.set()
            await asyncio.wait_for(task, timeout=5)
    finally:
        hang.set()


@pytest.mark.asyncio
async def test_health_ready_while_memory_warms_and_first_turn_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from monkeybot.core.mcp.mcp_client import MCPClient
    from monkeybot.core.memory.palace import MemPalaceAdapter
    from monkeybot.gateway.sse.app import app
    from monkeybot.observability import shutdown_observability

    shutdown_observability()
    entered = threading.Event()
    release = threading.Event()
    original = MemPalaceAdapter.ensure_ready

    def _slow_ready(self: MemPalaceAdapter) -> None:
        entered.set()
        release.wait(timeout=10)
        original(self)

    async def _skip_mcp_load(self: MCPClient, _path: object, *_a: object, **_kw: object) -> None:
        return

    _agent_tree(tmp_path, memory=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(MCPClient, "load_from_config", _skip_mcp_load)
    monkeypatch.setattr(MemPalaceAdapter, "ensure_ready", _slow_ready)
    monkeypatch.setenv("DB_URL", f"sqlite:///{tmp_path / 'agent.db'}")
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "false")
    monkeypatch.setenv("MCP_CONFIG", "/nonexistent/mcp.json")
    monkeypatch.setenv("COMMAND_ALLOWLIST_CONFIG", "/nonexistent/command_allowlist.yaml")
    monkeypatch.setenv("MEMORY_STORAGE_URI", f"local://{tmp_path / 'memory'}")

    start = time.perf_counter()
    try:
        async with LifespanManager(app, startup_timeout=15, shutdown_timeout=15):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://t") as client:
                resp = await client.get("/health")
            elapsed = time.perf_counter() - start
            assert resp.status_code == 200
            budget = 5.0 if os.environ.get("PYTEST_XDIST_WORKER") else 1.5
            assert elapsed < budget, f"/health waited on memory warm ({elapsed:.3f}s)"
            memory = app.state.memory
            assert memory is not None
            assert entered.wait(timeout=10)
            assert memory._palace_ready is False

            async def _first_turn() -> list[str]:
                return await memory.load_index()

            pending = asyncio.create_task(_first_turn())
            await asyncio.sleep(0.05)
            assert not pending.done()
            release.set()
            lines = await asyncio.wait_for(pending, timeout=15)
            assert isinstance(lines, list)
            assert memory._palace_ready is True
    finally:
        release.set()
