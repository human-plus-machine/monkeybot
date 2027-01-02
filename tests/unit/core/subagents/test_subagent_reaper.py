from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

import pytest

from monkeybot.core.subprocess_groups import (
    _ACTIVE_SUBAGENT_PGIDS,
    reap_registered_subagents,
    register_subagent_process,
    unregister_subagent_process,
)
from monkeybot.core.subagents.subagent_worker import _install_parent_death_watcher


def test_subagent_pgid_registry_registers_unregisters_and_reaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ACTIVE_SUBAGENT_PGIDS.clear()
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("monkeybot.core.subprocess_groups.SUPPORTS_PROCESS_GROUPS", True)
    monkeypatch.setattr(
        "monkeybot.core.subprocess_groups.os.killpg", lambda p, s: killed.append((p, s))
    )

    register_subagent_process(101, 201)
    register_subagent_process(102, 202)
    unregister_subagent_process(101)
    reap_registered_subagents()

    assert killed == [(202, signal.SIGKILL)]
    assert _ACTIVE_SUBAGENT_PGIDS == {}


@pytest.mark.asyncio
async def test_parent_death_watcher_cancels_task_on_pipe_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r_fd, w_fd = os.pipe()
    monkeypatch.setenv("MONKEYBOT_PARENT_DEATH_FD", str(r_fd))
    cancelled = asyncio.Event()
    blocker = asyncio.Event()

    async def _worker() -> None:
        await blocker.wait()

    task: asyncio.Task[Any] = asyncio.create_task(_worker())
    cleanup = _install_parent_death_watcher(asyncio.get_running_loop(), cancelled, task)
    try:
        assert "MONKEYBOT_PARENT_DEATH_FD" not in os.environ
        os.close(w_fd)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        assert cancelled.is_set()
    finally:
        cleanup()
