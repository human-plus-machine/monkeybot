"""Tests for :mod:`monkeybot.core.bootstrap`."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from monkeybot.core.bootstrap import (
    PatternBcTurnError,
    create_harness_deps,
    run_pattern_bc_turn,
)
from monkeybot.core.llm.provider import Done, TextDelta, UsageEvent
from monkeybot.core.memory.subsystem import MemorySubsystem
from monkeybot.core.persistence.backends import create_storage_backend
from monkeybot.core.runtime.events import Error, TurnComplete, UsageTotals
from monkeybot.core.testing.mocks_provider import ScriptedFakeProvider
from monkeybot.core.tools.terminal import ALLOWED_COMMANDS


def _fake() -> ScriptedFakeProvider:
    return ScriptedFakeProvider(
        [TextDelta(text="x"), UsageEvent(input_tokens=1, output_tokens=1, cached_tokens=0), Done()]
    )


@pytest.mark.asyncio
async def test_create_harness_deps_opens_storage() -> None:
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        _provider_override=_fake(),
    )
    assert await deps.storage.history().load("t", 1) == []
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_no_memory_when_uri_none() -> None:
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        _provider_override=_fake(),
    )
    assert deps.memory is None
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_memory_set_when_uri_given(tmp_path: Path) -> None:
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    uri = "local://" + str(mem_root.resolve())
    db = tmp_path / "monkeybot.db"
    deps = await create_harness_deps(
        f"sqlite:///{db}",
        uri,
        open_mcp=False,
        _provider_override=_fake(),
    )
    assert isinstance(deps.memory, MemorySubsystem)
    assert deps.memory.uri == uri
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_skips_memory_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "monkeybot.yaml"
    cfg.write_text("memory:\n  enabled: false\n", encoding="utf-8")
    monkeypatch.setenv("MONKEYBOT_CONFIG", str(cfg))
    monkeypatch.setenv("MONKEYBOT_MEMORY_HOOK_ENABLED", "1")
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    uri = "local://" + str(mem_root.resolve())
    db = tmp_path / "monkeybot.db"
    deps = await create_harness_deps(
        f"sqlite:///{db}",
        uri,
        open_mcp=False,
        _provider_override=_fake(),
    )
    assert deps.memory is None
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_mcp_empty_when_open_mcp_false() -> None:
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        _provider_override=_fake(),
    )
    assert deps.mcp.all_tools() == []
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_open_mcp_true_skips_load_when_path_none() -> None:
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=True,
        mcp_config_path=None,
        _provider_override=_fake(),
    )
    assert deps.mcp.all_tools() == []
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_open_mcp_true_empty_mcp_servers(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text('{"mcpServers": {}}', encoding="utf-8")
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=True,
        mcp_config_path=cfg,
        _provider_override=_fake(),
    )
    assert deps.mcp.all_tools() == []
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_threads_agent_scope_to_storage_backend() -> None:
    """Regression for PR #179 review: Pattern B/C embedders (e.g. multiple
    tenants in one Lambda handler sharing a db_url) must be able to isolate
    conversation history the same way the gateway does, by passing
    agent_scope through to create_storage_backend — otherwise every embedded
    agent shares one unscoped namespace and can read/resume each other's
    threads.
    """
    with patch(
        "monkeybot.core.bootstrap.create_storage_backend",
        wraps=create_storage_backend,
    ) as spy:
        deps = await create_harness_deps(
            "sqlite:///:memory:",
            None,
            open_mcp=False,
            _provider_override=_fake(),
            agent_scope="tenant-42",
        )
    spy.assert_called_once_with("sqlite:///:memory:", agent_scope="tenant-42")
    assert await deps.storage.history().list_threads() == []
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_defaults_agent_scope_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for PR #179 review: isolation must not be opt-in-only —
    when agent_scope isn't passed explicitly, create_harness_deps() should
    pick up the same MONKEYBOT_AGENT_ID env var the gateway/subagent workers
    already use (AgentLayout.export_environment), so an embedder that already
    sets it for that reason gets isolation here for free.
    """
    monkeypatch.setenv("MONKEYBOT_AGENT_ID", "env-agent-id")
    with patch(
        "monkeybot.core.bootstrap.create_storage_backend",
        wraps=create_storage_backend,
    ) as spy:
        deps = await create_harness_deps(
            "sqlite:///:memory:",
            None,
            open_mcp=False,
            _provider_override=_fake(),
        )
    spy.assert_called_once_with("sqlite:///:memory:", agent_scope="env-agent-id")
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_explicit_empty_agent_scope_overrides_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing agent_scope='' explicitly is a deliberate opt-out and must win
    over MONKEYBOT_AGENT_ID, not be treated as "unset."
    """
    monkeypatch.setenv("MONKEYBOT_AGENT_ID", "env-agent-id")
    with patch(
        "monkeybot.core.bootstrap.create_storage_backend",
        wraps=create_storage_backend,
    ) as spy:
        deps = await create_harness_deps(
            "sqlite:///:memory:",
            None,
            open_mcp=False,
            _provider_override=_fake(),
            agent_scope="",
        )
    spy.assert_called_once_with("sqlite:///:memory:", agent_scope="")
    await deps.close()


@pytest.mark.asyncio
async def test_create_harness_deps_continues_when_memory_subsystem_fails(
    tmp_path: Path,
) -> None:
    backend = MagicMock()
    backend.open = AsyncMock()
    backend.close = AsyncMock()
    mem_root = tmp_path / "mem"
    mem_root.mkdir()
    uri = "local://" + str(mem_root.resolve())
    with (
        patch("monkeybot.core.bootstrap.create_storage_backend", return_value=backend),
        patch(
            "monkeybot.core.bootstrap.MemorySubsystem",
            side_effect=RuntimeError("boom"),
        ),
    ):
        deps = await create_harness_deps(
            "sqlite:///:memory:",
            uri,
            open_mcp=False,
            _provider_override=_fake(),
        )
    assert deps.memory is None
    backend.open.assert_awaited_once()
    backend.close.assert_not_awaited()
    await deps.close()
    backend.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_closes_storage() -> None:
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        _provider_override=_fake(),
    )
    await deps.close()
    with pytest.raises(RuntimeError, match="open\\(\\) has not been called"):
        deps.storage.history()


def _child_pids(parent: int) -> set[int]:
    out = subprocess.run(
        ["pgrep", "-P", str(parent)],
        check=False,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        return set()
    return {int(line) for line in out.stdout.split() if line.strip().isdigit()}


def _cmdline(pid: int) -> str:
    out = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        check=False,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


@pytest.mark.asyncio
async def test_cancelled_harness_startup_reaps_background_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling setup after autoConnect starts must not leave the stdio child up.

    Boot returns before those connects finish, then warms the provider. A cancel
    in that window never hands back ``HarnessDeps``, so setup itself has to
    disconnect.
    """
    script = tmp_path / "slow_mcp.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    cfg = tmp_path / "mcp.json"
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "slow": {
                        "command": sys.executable,
                        "args": [str(script)],
                        "autoConnect": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("MCP_STRICT_LOAD", raising=False)

    async def _warm(_provider: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "monkeybot.providers._openai_compat.warm_provider_connection",
        _warm,
    )
    task = asyncio.create_task(
        create_harness_deps(
            "sqlite:///:memory:",
            None,
            mcp_config_path=cfg,
            open_mcp=True,
            _provider_override=_fake(),
        )
    )
    spawned: list[int] = []
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            spawned = [pid for pid in _child_pids(os.getpid()) if "slow_mcp.py" in _cmdline(pid)]
            if spawned:
                break
            await asyncio.sleep(0.02)
        assert spawned, "background autoConnect did not spawn the stdio server"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # stdio gives the child 2s to exit after stdin closes, then signals it.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if all(pid not in _child_pids(os.getpid()) for pid in spawned):
                return
            await asyncio.sleep(0.02)
        pytest.fail(f"stdio server still running after cancelled setup: {spawned}")
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for pid in spawned:
            if pid in _child_pids(os.getpid()):
                subprocess.run(["kill", "-9", str(pid)], check=False)


@pytest.mark.asyncio
async def test_close_await_disconnect_all() -> None:
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        _provider_override=_fake(),
    )
    mock_disconnect = AsyncMock()
    deps.mcp.disconnect_all = mock_disconnect
    await deps.close()
    mock_disconnect.assert_awaited_once()


def test_context_window_tokens_reads_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.config.snapshot import context_window_tokens

    monkeypatch.setenv("MODEL_CONTEXT_WINDOW", "750000")
    assert context_window_tokens() == 750_000
    monkeypatch.delenv("MODEL_CONTEXT_WINDOW", raising=False)
    assert context_window_tokens() == 200_000


@pytest.mark.asyncio
async def test_provider_override_bypasses_get_provider_config() -> None:
    fake = _fake()
    with patch(
        "monkeybot.core.bootstrap.get_provider_config",
        side_effect=AssertionError("get_provider_config must not run when override is set"),
    ):
        deps = await create_harness_deps(
            "sqlite:///:memory:",
            None,
            open_mcp=False,
            _provider_override=fake,
        )
    assert deps.provider is fake
    await deps.close()


@pytest.mark.asyncio
async def test_run_pattern_bc_turn_smoke(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    agent = tmp_path / "AGENT.md"
    agent.write_text("# Agent\n\nNon-empty.", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        _provider_override=_fake(),
    )
    try:
        text = await run_pattern_bc_turn(
            deps,
            "hello",
            session_id="sid",
            request_id="rid",
            agent_md_path=agent,
            skills_path=tmp_path / "skills",
            workspace_root=ws,
            hook_manager=None,
        )
        assert text == "x"
    finally:
        await deps.close()


@pytest.mark.asyncio
async def test_run_pattern_bc_turn_raises_on_error_event(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    agent = tmp_path / "AGENT.md"
    agent.write_text("# Agent\n\nNon-empty.", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()

    async def _error_loop(*_args, **_kwargs):
        yield Error(request_id="rid", error="provider blew up")
        yield TurnComplete(request_id="rid", usage=UsageTotals())

    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        provider_override=_fake(),
    )
    try:
        with (
            patch("monkeybot.core.bootstrap.run_loop", _error_loop),
            pytest.raises(PatternBcTurnError, match="provider blew up") as excinfo,
        ):
            await run_pattern_bc_turn(
                deps,
                "hello",
                session_id="sid",
                request_id="rid",
                agent_md_path=agent,
                skills_path=tmp_path / "skills",
                workspace_root=ws,
            )
        assert excinfo.value.request_id == "rid"
    finally:
        await deps.close()


@pytest.mark.asyncio
async def test_run_pattern_bc_turn_default_run_command_allowlist(
    tmp_path: Path, monkeypatch
) -> None:
    """Bootstrap must not pass an empty allowlist (issue #7)."""
    monkeypatch.delenv("COMMAND_ALLOWLIST_CONFIG", raising=False)
    (tmp_path / "skills").mkdir()
    agent = tmp_path / "AGENT.md"
    agent.write_text("# Agent\n\nNon-empty.", encoding="utf-8")
    ws = tmp_path / "workspace"
    ws.mkdir()
    deps = await create_harness_deps(
        "sqlite:///:memory:",
        None,
        open_mcp=False,
        provider_override=_fake(),
    )
    captured: list = []

    async def _capture_run_loop(*args, **kwargs):
        captured.append(kwargs.get("tool_executor"))
        if False:
            yield  # pragma: no cover — makes this an async generator

    with patch("monkeybot.core.bootstrap.run_loop", _capture_run_loop):
        try:
            await run_pattern_bc_turn(
                deps,
                "hi",
                session_id="sid",
                request_id="rid",
                agent_md_path=agent,
                skills_path=tmp_path / "skills",
                workspace_root=ws,
            )
        finally:
            await deps.close()

    assert len(captured) == 1
    executor = captured[0]
    # No memory URI was configured, so the memory capability is withheld while
    # the rest of the default allowlist stays intact.
    assert deps.memory is None
    assert tuple(executor._run_cmd_allowed_commands) == tuple(
        cmd for cmd in ALLOWED_COMMANDS if cmd != "mempalace"
    )
