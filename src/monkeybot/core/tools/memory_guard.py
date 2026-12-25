"""RSS cap on the process tree of a local ``run_command`` (``wsp.memory_guard``).

Ported from wsp_harness's ``MemoryGuard`` (MIT). macOS does not enforce
``RLIMIT_AS``, so one runaway script can exhaust the machine. Every
``poll_seconds`` the guard reads ``ps`` once, sums the resident memory of the
command's tree (its descendants, plus anything still in its process group after
being reparented), and over the limit sends SIGKILL to the largest process in that
tree. Zombies and processes already signalled do not count. The command sees the
killed process exit; the caller adds a note to its output.

The caller stops the guard as soon as the command's root process has exited and
been reaped, before draining output, so a recycled PID is never signalled.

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
import time
import weakref
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import NamedTuple

from monkeybot.core.subprocess_groups import SUPPORTS_PROCESS_GROUPS

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
_SHARED_TABLE_MAX_TTL_S = 0.5


class _SharedTableCache:
    """Per-event-loop single-flight cache for the default ``read_process_table``."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.ts = 0.0
        self.table: ProcessTable | None = None


_shared_table_caches: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _SharedTableCache] = (
    weakref.WeakKeyDictionary()
)


async def _read_shared_process_table(*, ttl_s: float) -> ProcessTable:
    loop = asyncio.get_running_loop()
    cache = _shared_table_caches.get(loop)
    if cache is None:
        cache = _SharedTableCache()
        _shared_table_caches[loop] = cache
    now = time.monotonic()
    if cache.table is not None and (now - cache.ts) < ttl_s:
        return cache.table
    async with cache.lock:
        now = time.monotonic()
        if cache.table is not None and (now - cache.ts) < ttl_s:
            return cache.table
        table = await asyncio.to_thread(read_process_table)
        cache.table = table
        cache.ts = time.monotonic()
        return table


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


class Proc(NamedTuple):
    ppid: int
    rss: int  # bytes
    pgid: int = 0
    zombie: bool = False


ProcessTable = dict[int, Proc]


def read_process_table() -> ProcessTable:
    """Every process's parent, group, state and resident memory, from one ``ps`` call."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,pgid=,stat=,rss="],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    table: ProcessTable = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) != 5:
            continue
        try:
            pid, ppid, pgid, rss_kib = (int(p) for p in (parts[0], parts[1], parts[2], parts[4]))
        except ValueError:
            continue
        table[pid] = Proc(ppid=ppid, rss=rss_kib * 1024, pgid=pgid, zombie="Z" in parts[3])
    return table


def tree_usage(
    root_pid: int, table: ProcessTable, exclude: Collection[int] = ()
) -> list[tuple[int, int]]:
    """``(pid, rss)`` for live processes in the tree of ``root_pid``.

    The tree is ``root_pid``, every member of its process group (``run_command``
    starts each command in a new session, so a double-forked child reparented to
    init keeps that group), and their descendants. Zombies and ``exclude`` hold no
    memory worth counting and are skipped; their children are still walked.
    """
    children: dict[int, list[int]] = {}
    for pid, proc in table.items():
        children.setdefault(proc.ppid, []).append(pid)
    out: list[tuple[int, int]] = []
    stack = [root_pid, *(pid for pid, proc in table.items() if proc.pgid == root_pid)]
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen or pid not in table:
            continue
        seen.add(pid)
        proc = table[pid]
        if not proc.zombie and pid not in exclude:
            out.append((pid, proc.rss))
        stack.extend(children.get(pid, ()))
    return out


def over_limit(
    root_pid: int, limit_bytes: int, table: ProcessTable, exclude: Collection[int] = ()
) -> MemoryKill | None:
    """The process to kill when the tree under ``root_pid`` is over ``limit_bytes``."""
    usage = tree_usage(root_pid, table, exclude)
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
    alive: Callable[[], bool] = lambda: True,
) -> None:
    """Poll until cancelled, killing the largest process whenever the tree is over the limit.

    ``alive`` reports whether the root process is still unreaped; once it is not, its
    PID may be reused, so the guard stops instead of signalling anything.
    """
    signalled: set[int] = set()
    use_shared = read_table is read_process_table
    shared_ttl_s = min(_SHARED_TABLE_MAX_TTL_S, max(0.0, poll_seconds / 2.0))
    while alive():
        await asyncio.sleep(poll_seconds)
        if not alive():
            return
        try:
            if use_shared and shared_ttl_s > 0:
                table = await _read_shared_process_table(ttl_s=shared_ttl_s)
            else:
                table = await asyncio.to_thread(read_table)
        except (OSError, subprocess.SubprocessError):
            logger.warning(
                "memory guard cannot read the process table; guard stopped",
                extra={"component": "memory_guard", "root_pid": root_pid},
                exc_info=True,
            )
            return
        # A PID that left the table may come back as a new process: forget it.
        signalled &= table.keys()
        if not tree_usage(root_pid, table):
            return
        kill = over_limit(root_pid, limit_bytes, table, exclude=signalled)
        if kill is None or not alive():
            continue
        # A process still tearing down after SIGKILL is not killed (or reported) twice.
        signalled.add(kill.pid)
        try:
            os.kill(kill.pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        except PermissionError:
            logger.warning(
                "memory guard may not signal a process over the limit",
                extra={"component": "memory_guard", "root_pid": root_pid, "pid": kill.pid},
            )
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
    alive: Callable[[], bool] = lambda: True,
) -> asyncio.Task[None] | None:
    """Start :func:`guard_process_tree` as a task, or ``None`` when there is no limit."""
    if limit_bytes is None or not SUPPORTS_PROCESS_GROUPS:
        return None
    return asyncio.create_task(
        guard_process_tree(
            root_pid,
            limit_bytes=limit_bytes,
            poll_seconds=poll_seconds,
            on_kill=on_kill,
            alive=alive,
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
