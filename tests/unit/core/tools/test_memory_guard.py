"""Tests for the ``wsp.memory_guard`` process-tree RSS cap."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from monkeybot.core.tools.background_jobs import poll_background_job
from monkeybot.core.tools.memory_guard import (
    MemoryKill,
    Proc,
    ProcessTable,
    guard_process_tree,
    over_limit,
    start_memory_guard,
    stop_memory_guard,
    tree_usage,
)
from monkeybot.core.tools.terminal import TerminalExecutor

_MIB = 1024 * 1024
# Allocate and touch ~200 MiB, then wait to be killed.
_HOG = "b = bytearray(200 * 1024 * 1024)\nimport time\ntime.sleep(20)\n"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="process groups / ps")


def _table() -> ProcessTable:
    # 1 -> 10 -> 11, 1 -> 20 (unrelated)
    return {
        1: Proc(0, 5 * _MIB, pgid=1),
        10: Proc(1, 30 * _MIB, pgid=10),
        11: Proc(10, 90 * _MIB, pgid=10),
        20: Proc(1, 500 * _MIB, pgid=20),
    }


def test_tree_usage_covers_root_and_descendants_only() -> None:
    assert sorted(tree_usage(10, _table())) == [(10, 30 * _MIB), (11, 90 * _MIB)]
    assert tree_usage(99, _table()) == []


def test_over_limit_picks_the_largest_process() -> None:
    kill = over_limit(10, 100 * _MIB, _table())
    assert kill == MemoryKill(
        pid=11, rss_bytes=90 * _MIB, tree_bytes=120 * _MIB, limit_bytes=100 * _MIB
    )
    assert "killed pid 11" in kill.note() and "wsp.memory_guard.limit_mb" in kill.note()
    assert over_limit(10, 200 * _MIB, _table()) is None


def test_tree_usage_skips_zombies_and_excluded_but_keeps_reparented_group() -> None:
    table = _table()
    table[12] = Proc(10, 400 * _MIB, pgid=10, zombie=True)
    table[13] = Proc(1, 70 * _MIB, pgid=10)  # double-forked: parent is init, group is ours
    assert sorted(tree_usage(10, table)) == [(10, 30 * _MIB), (11, 90 * _MIB), (13, 70 * _MIB)]
    assert sorted(tree_usage(10, table, exclude={11})) == [(10, 30 * _MIB), (13, 70 * _MIB)]
    kill = over_limit(10, 90 * _MIB, table, exclude={11})
    assert kill is not None and kill.pid == 13


def _fake_kill(calls: list[int], error: type[Exception] | None = None) -> object:
    def kill(pid: int, _sig: int) -> None:
        calls.append(pid)
        if error is not None:
            raise error()

    return kill


@pytest.mark.asyncio
async def test_guard_kills_a_slow_dying_process_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    kills: list[MemoryKill] = []
    monkeypatch.setattr("monkeybot.core.tools.memory_guard.os.kill", _fake_kill(calls))
    polls = 0

    def alive() -> bool:
        return polls < 4

    def table() -> ProcessTable:
        nonlocal polls
        polls += 1
        return _table()  # pid 11 never leaves: it is still tearing down

    await asyncio.wait_for(
        guard_process_tree(
            10,
            limit_bytes=100 * _MIB,
            poll_seconds=0.01,
            on_kill=kills.append,
            read_table=table,
            alive=alive,
        ),
        timeout=2,
    )
    assert calls == [11] and [k.pid for k in kills] == [11]


@pytest.mark.asyncio
async def test_guard_survives_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(
        "monkeybot.core.tools.memory_guard.os.kill", _fake_kill(calls, PermissionError)
    )
    polls = 0

    def table() -> ProcessTable:
        nonlocal polls
        polls += 1
        return _table()

    await asyncio.wait_for(
        guard_process_tree(
            10,
            limit_bytes=100 * _MIB,
            poll_seconds=0.01,
            on_kill=lambda _k: pytest.fail("no kill happened"),
            read_table=table,
            alive=lambda: polls < 3,
        ),
        timeout=2,
    )
    assert calls == [11]  # tried once, then left alone; the guard kept running


@pytest.mark.asyncio
async def test_guard_never_signals_after_root_is_reaped(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr("monkeybot.core.tools.memory_guard.os.kill", _fake_kill(calls))
    await asyncio.wait_for(
        guard_process_tree(
            10,
            limit_bytes=1,
            poll_seconds=0.01,
            on_kill=lambda _k: None,
            read_table=_table,
            alive=lambda: False,
        ),
        timeout=2,
    )
    assert calls == []


def test_start_without_limit_is_a_noop() -> None:
    assert (
        start_memory_guard(1, limit_bytes=None, poll_seconds=1.0, on_kill=lambda _k: None) is None
    )


@pytest.mark.asyncio
async def test_guard_stops_when_root_is_gone() -> None:
    await asyncio.wait_for(
        guard_process_tree(
            424242, limit_bytes=1, poll_seconds=0.01, on_kill=lambda _k: None, read_table=dict
        ),
        timeout=2,
    )


@pytest.mark.asyncio
async def test_guard_stops_when_ps_fails() -> None:
    def broken() -> ProcessTable:
        raise OSError("no ps")

    await asyncio.wait_for(
        guard_process_tree(
            1, limit_bytes=1, poll_seconds=0.01, on_kill=lambda _k: None, read_table=broken
        ),
        timeout=2,
    )


@posix_only
@pytest.mark.asyncio
async def test_execute_kills_tree_over_limit() -> None:
    executor = TerminalExecutor()
    result = await executor.execute(
        "python3",
        ["-c", _HOG],
        timeout=30,
        memory_limit_bytes=64 * _MIB,
        memory_poll_seconds=0.2,
    )
    assert result.exit_code != 0
    assert "[memory guard] killed pid" in result.stderr


@posix_only
@pytest.mark.asyncio
async def test_execute_under_limit_is_untouched() -> None:
    executor = TerminalExecutor()
    result = await executor.execute(
        "python3",
        ["-c", "print('small')"],
        timeout=30,
        memory_limit_bytes=512 * _MIB,
        memory_poll_seconds=0.2,
    )
    assert result.exit_code == 0
    assert "memory guard" not in result.stderr
    # The guard task is gone once execute returns.
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("memory-guard-")]


@posix_only
@pytest.mark.asyncio
async def test_background_job_over_limit_is_killed_and_noted(tmp_path: Path) -> None:
    executor = TerminalExecutor(max_background_jobs=1, max_job_seconds=30)
    job = await executor.start_background(
        "python3",
        ["-c", _HOG],
        log_dir=tmp_path,
        memory_limit_bytes=64 * _MIB,
        memory_poll_seconds=0.2,
    )
    payload = await poll_background_job(executor, job.job_id, wait_seconds=15, cursor=0)
    assert payload["status"] == "killed"  # the guard killed the job's own process
    assert payload["ok"] is False
    assert payload["exit_code"] != 0
    assert "[memory guard] killed pid" in payload["new_output"]
    assert "[memory guard]" in payload["error"]
    assert await executor.aclose() == []


@pytest.mark.asyncio
async def test_stop_memory_guard_cancels() -> None:
    task = asyncio.create_task(asyncio.sleep(60))
    await stop_memory_guard(task)  # type: ignore[arg-type]
    assert task.cancelled()
    await stop_memory_guard(None)


@pytest.mark.asyncio
async def test_shared_process_table_coalesces_concurrent_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import time

    from monkeybot.core.tools import memory_guard

    calls = 0

    class _FakeCompleted:
        stdout = "10 1 10 S 10240\n"

    def _fake_run(*args: object, **kwargs: object) -> _FakeCompleted:
        nonlocal calls
        del args, kwargs
        calls += 1
        return _FakeCompleted()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    memory_guard._shared_table_caches.clear()
    stop_at = time.monotonic() + 0.25
    tasks = [
        asyncio.create_task(
            guard_process_tree(
                10,
                limit_bytes=1024 * _MIB,
                poll_seconds=0.1,
                on_kill=lambda _k: None,
                alive=lambda: time.monotonic() < stop_at,
            )
        )
        for _ in range(6)
    ]
    await asyncio.gather(*tasks)
    assert calls < 12
