"""RSS cap on the process tree of a local ``run_command`` (``wsp.memory_guard``).

Ported from wsp_harness's ``MemoryGuard`` (MIT). macOS does not enforce
``RLIMIT_AS``, so one runaway script can exhaust the machine. Every
``poll_seconds`` the guard reads ``ps`` once, sums the resident memory of the
command and all its descendants, and over the limit sends SIGKILL to the largest
process in that tree. The command sees the killed process exit; the caller adds a
note to its output.

Only host processes are watched. A ``SandboxExecutor`` command runs in a container,
where the container's own memory limit applies.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from monkeybot.core.subprocess_groups import SUPPORTS_PROCESS_GROUPS

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024


@dataclass(frozen=True)
class MemoryKill:
    """One process the guard killed."""

    pid: int
    rss_bytes: int
    tree_bytes: int
    limit_bytes: int

    def note(self) -> str:
        return (
            f"[memory guard] killed pid {self.pid} ({self.rss_bytes // _MIB} MiB); the command's "
            f"process tree used {self.tree_bytes // _MIB} MiB, over the "
            f"{self.limit_bytes // _MIB} MiB limit (wsp.memory_guard.limit_mb)"
        )


ProcessTable = dict[int, tuple[int, int]]  # pid -> (ppid, rss bytes)


def read_process_table() -> ProcessTable:
    """Every process's parent and resident memory, from one ``ps`` call (macOS and Linux)."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,rss="],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    table: ProcessTable = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            pid, ppid, rss_kib = (int(p) for p in parts)
        except ValueError:
            continue
        table[pid] = (ppid, rss_kib * 1024)
    return table


def tree_usage(root_pid: int, table: ProcessTable) -> list[tuple[int, int]]:
    """``(pid, rss)`` for ``root_pid`` and every descendant still in ``table``."""
    if root_pid not in table:
        return []
    children: dict[int, list[int]] = {}
    for pid, (ppid, _rss) in table.items():
        children.setdefault(ppid, []).append(pid)
    out: list[tuple[int, int]] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        out.append((pid, table[pid][1]))
        stack.extend(children.get(pid, ()))
    return out


def over_limit(root_pid: int, limit_bytes: int, table: ProcessTable) -> MemoryKill | None:
    """The process to kill when the tree under ``root_pid`` is over ``limit_bytes``."""
    usage = tree_usage(root_pid, table)
    total = sum(rss for _pid, rss in usage)
    if not usage or total <= limit_bytes:
        return None
    pid, rss = max(usage, key=lambda item: item[1])
    return MemoryKill(pid=pid, rss_bytes=rss, tree_bytes=total, limit_bytes=limit_bytes)


async def guard_process_tree(
    root_pid: int,
    *,
    limit_bytes: int,
    poll_seconds: float,
    on_kill: Callable[[MemoryKill], None],
    read_table: Callable[[], ProcessTable] = read_process_table,
) -> None:
    """Poll until cancelled, killing the largest process whenever the tree is over the limit."""
    while True:
        await asyncio.sleep(poll_seconds)
        try:
            table = await asyncio.to_thread(read_table)
        except (OSError, subprocess.SubprocessError):
            logger.warning(
                "memory guard cannot read the process table; guard stopped",
                extra={"component": "memory_guard", "root_pid": root_pid},
                exc_info=True,
            )
            return
        if root_pid not in table:
            return
        kill = over_limit(root_pid, limit_bytes, table)
        if kill is None:
            continue
        try:
            os.kill(kill.pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        logger.warning(
            "memory guard killed a process",
            extra={
                "component": "memory_guard",
                "root_pid": root_pid,
                "pid": kill.pid,
                "rss_mib": kill.rss_bytes // _MIB,
                "tree_mib": kill.tree_bytes // _MIB,
                "limit_mib": limit_bytes // _MIB,
            },
        )
        on_kill(kill)


def start_memory_guard(
    root_pid: int,
    *,
    limit_bytes: int | None,
    poll_seconds: float,
    on_kill: Callable[[MemoryKill], None],
) -> asyncio.Task[None] | None:
    """Start :func:`guard_process_tree` as a task, or ``None`` when there is no limit."""
    if limit_bytes is None or not SUPPORTS_PROCESS_GROUPS:
        return None
    return asyncio.create_task(
        guard_process_tree(
            root_pid, limit_bytes=limit_bytes, poll_seconds=poll_seconds, on_kill=on_kill
        ),
        name=f"memory-guard-{root_pid}",
    )


async def stop_memory_guard(task: asyncio.Task[None] | None) -> None:
    """Cancel a guard task and wait for it to finish."""
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
