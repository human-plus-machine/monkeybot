from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

from monkeybot_cli.process_tree import (
    IS_WINDOWS,
    assign_process_to_job,
    kill_process_tree,
    popen_kwargs_for_platform,
)

_MAX_CAPTURE_CHARS = 100_000
_READ_CHUNK = 4_096


def _append_capped(chunks: list[str], total: int, data: str) -> tuple[int, bool]:
    remain = _MAX_CAPTURE_CHARS - total
    if remain <= 0:
        return total, True
    if len(data) <= remain:
        chunks.append(data)
        return total + len(data), False
    chunks.append(data[:remain])
    return total + remain, True


def run_local_shell(command: str, cwd: Path, *, timeout: float = 120.0) -> tuple[str, int | None]:
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **popen_kwargs_for_platform(),
    )
    assign_process_to_job(proc)
    assert proc.stdout is not None

    chunks: list[str] = []
    state = {"total": 0, "capped": False}
    stop_reader = threading.Event()

    def _reader() -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while not stop_reader.is_set():
                chunk = stdout.read(_READ_CHUNK)
                if chunk == "":
                    break
                state["total"], hit = _append_capped(chunks, state["total"], chunk)
                if hit:
                    state["capped"] = True
                    kill_process_tree(proc.pid)
                    break
        except (ValueError, OSError):
            return

    reader = threading.Thread(target=_reader, name="monkeybot-local-shell-reader", daemon=True)
    reader.start()

    timed_out = False
    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_process_tree(proc.pid)

        if reader.is_alive():
            kill_process_tree(proc.pid)
            stop_reader.set()
            try:
                proc.stdout.close()
            except OSError:
                pass
            reader.join(timeout=2.0)
            if reader.is_alive() and not timed_out:
                timed_out = True
        else:
            reader.join(timeout=0.1)
    except Exception:
        timed_out = True
        kill_process_tree(proc.pid)
        stop_reader.set()
        try:
            proc.stdout.close()
        except OSError:
            pass
        reader.join(timeout=1.0)

    try:
        if proc.poll() is None:
            kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
    except Exception:
        pass

    output = "".join(chunks)
    if timed_out:
        return output + f"\n(timed out after {timeout:.0f}s)", None
    if state["capped"]:
        output += f"\n… (output capped at {_MAX_CAPTURE_CHARS} chars)"
    return output, proc.returncode


def truncate_output(text: str, *, max_lines: int = 200, max_chars: int = 10_000) -> str:
    lines = text.splitlines()
    if len(lines) > max_lines:
        dropped = len(lines) - max_lines
        text = "\n".join(lines[:max_lines]) + f"\n… (+{dropped} lines truncated)"
    if len(text) > max_chars:
        dropped_chars = len(text) - max_chars
        text = text[:max_chars] + f"\n… (+{dropped_chars} chars truncated)"
    return text
