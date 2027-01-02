from __future__ import annotations

import asyncio
import atexit
import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from typing import Any

IS_WINDOWS = sys.platform == "win32"

SHUTDOWN_TIMEOUT_SECS = 5.0
KILL_TIMEOUT_SECS = 1.0

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001

_JOB_LOCK = threading.Lock()
_JOB_HANDLES: dict[int, int] = {}


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _win32_kernel32() -> Any:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    return windll.kernel32


def _create_kill_on_close_job(kernel32: Any) -> int | None:
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JobObjectExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        kernel32.CloseHandle(job)
        return None
    return int(job)


def assign_process_to_job(proc_or_pid: Any) -> bool:
    if not IS_WINDOWS:
        return False
    pid = proc_or_pid if isinstance(proc_or_pid, int) else getattr(proc_or_pid, "pid", None)
    if not isinstance(pid, int):
        return False
    kernel32 = _win32_kernel32()
    if kernel32 is None:
        return False
    job = _create_kill_on_close_job(kernel32)
    if job is None:
        return False
    proc_handle = getattr(proc_or_pid, "_handle", None)
    opened = False
    if proc_handle is None:
        proc_handle = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        opened = True
    try:
        if not proc_handle:
            kernel32.CloseHandle(job)
            return False
        assigned = kernel32.AssignProcessToJobObject(job, proc_handle)
        if not assigned:
            kernel32.CloseHandle(job)
            return False
    finally:
        if opened and proc_handle:
            kernel32.CloseHandle(proc_handle)
    with _JOB_LOCK:
        old = _JOB_HANDLES.pop(pid, None)
        _JOB_HANDLES[pid] = job
    if old is not None:
        kernel32.CloseHandle(old)
    return True


def release_process_job(pid: int | None) -> None:
    if not IS_WINDOWS or not isinstance(pid, int):
        return
    with _JOB_LOCK:
        job = _JOB_HANDLES.pop(pid, None)
    if job is None:
        return
    kernel32 = _win32_kernel32()
    if kernel32 is not None:
        kernel32.CloseHandle(job)


def _cleanup_all_jobs() -> None:
    if not IS_WINDOWS:
        return
    with _JOB_LOCK:
        handles = list(_JOB_HANDLES.values())
        _JOB_HANDLES.clear()
    kernel32 = _win32_kernel32()
    if kernel32 is not None:
        for handle in handles:
            kernel32.CloseHandle(handle)


atexit.register(_cleanup_all_jobs)


def popen_kwargs_for_platform() -> dict[str, object]:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_process_tree(pid: int) -> None:
    if IS_WINDOWS:
        kernel32 = _win32_kernel32()
        with _JOB_LOCK:
            job = _JOB_HANDLES.pop(pid, None)
        if kernel32 is not None and job is not None:
            try:
                kernel32.TerminateJobObject(job, 1)
            finally:
                kernel32.CloseHandle(job)
            return
        if kernel32 is not None:
            proc_handle = kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
            if proc_handle:
                try:
                    kernel32.TerminateProcess(proc_handle, 1)
                finally:
                    kernel32.CloseHandle(proc_handle)
                return
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def signal_process_group(proc: Any, signum: int) -> None:
    pid = proc.pid
    if not isinstance(pid, int):
        return
    if IS_WINDOWS:
        try:
            proc.send_signal(signum)
        except OSError as exc:
            print(f"failed to signal gateway: {exc}", file=sys.stderr)
        return
    try:
        os.killpg(pid, signum)
        return
    except ProcessLookupError:
        return
    except OSError as exc:
        try:
            proc.send_signal(signum)
        except OSError:
            print(f"failed to signal gateway: {exc}", file=sys.stderr)


def process_group_alive(pid: int) -> bool:
    if IS_WINDOWS:
        return False
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _leader_reaped(proc: Any) -> bool:
    poll = getattr(proc, "poll", None)
    if callable(poll):
        return poll() is not None
    return getattr(proc, "returncode", None) is not None


def _tree_is_gone(proc: Any) -> bool:
    if not _leader_reaped(proc):
        return False
    if IS_WINDOWS:
        return True
    pid = proc.pid
    if not isinstance(pid, int):
        return True
    return not process_group_alive(pid)


def _escalate(proc: Any) -> None:
    pid = proc.pid
    if not isinstance(pid, int):
        return
    print("gateway did not exit after signal; killing process tree", file=sys.stderr)
    kill_process_tree(pid)


def stop_process_group(
    proc: subprocess.Popen[Any],
    *,
    shutdown_timeout: float = SHUTDOWN_TIMEOUT_SECS,
    kill_timeout: float = KILL_TIMEOUT_SECS,
) -> None:
    try:
        if not isinstance(proc.pid, int) or _tree_is_gone(proc):
            return
        signal_process_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + shutdown_timeout
        while not _tree_is_gone(proc):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _escalate(proc)
                try:
                    proc.wait(timeout=kill_timeout)
                except subprocess.TimeoutExpired:
                    print("gateway still running after kill", file=sys.stderr)
                return
            if proc.poll() is None:
                try:
                    proc.wait(timeout=min(0.1, remaining))
                except subprocess.TimeoutExpired:
                    continue
            else:
                time.sleep(min(0.1, remaining))
    finally:
        release_process_job(getattr(proc, "pid", None))


async def stop_process_group_async(
    proc: asyncio.subprocess.Process,
    *,
    shutdown_timeout: float = SHUTDOWN_TIMEOUT_SECS,
    kill_timeout: float = KILL_TIMEOUT_SECS,
) -> None:
    try:
        if not isinstance(proc.pid, int) or _tree_is_gone(proc):
            return
        signal_process_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + shutdown_timeout
        while not _tree_is_gone(proc):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _escalate(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=kill_timeout)
                except TimeoutError:
                    print("gateway still running after kill", file=sys.stderr)
                return
            await asyncio.sleep(min(0.1, remaining))
    finally:
        release_process_job(getattr(proc, "pid", None))
