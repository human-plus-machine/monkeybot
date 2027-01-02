from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

from monkeybot_cli.config_resolve import (
    load_agent_dotenv,
    load_config_doc,
    resolve_agent_root,
    resolve_config,
)
from monkeybot_cli.opensandbox_lifecycle import (
    ensure_opensandbox_for_agent,
    is_sandbox_enabled,
    server_url_from_config,
)
from monkeybot_cli.process_tree import (
    IS_WINDOWS,
    KILL_TIMEOUT_SECS,
    SHUTDOWN_TIMEOUT_SECS,
    assign_process_to_job,
    kill_process_tree,
    popen_kwargs_for_platform,
    signal_process_group,
)
from monkeybot_cli.runtime_python import gateway_argv, prepare_runtime_python

_Handler = Callable[[int, FrameType | None], Any] | int | None


def _cli_exit_status(rc: int | None, received: int | None) -> int:
    if received == signal.SIGINT:
        return 130
    if rc is None:
        return 1
    if rc < 0:
        return 128 + (-rc)
    return rc


def _signal_process_group(proc: subprocess.Popen[bytes], signum: int) -> None:
    if proc.poll() is not None:
        return
    signal_process_group(proc, signum)


def run_gateway_process(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    shutdown_timeout: float = SHUTDOWN_TIMEOUT_SECS,
    kill_timeout: float = KILL_TIMEOUT_SECS,
) -> int:
    received: int | None = None
    proc: subprocess.Popen[bytes] | None = None
    signal_forwarded = False
    deadline: float | None = None

    def _forward(signum: int, _frame: object | None) -> None:
        nonlocal received, signal_forwarded, deadline
        if received is None:
            received = signum
        if proc is not None:
            _signal_process_group(proc, signum)
            signal_forwarded = True
            if deadline is None:
                deadline = time.monotonic() + shutdown_timeout

    restored: dict[int, _Handler] = {}
    forwarded = [signal.SIGINT, signal.SIGTERM]
    if not IS_WINDOWS:
        forwarded.append(signal.SIGHUP)
    for sig in forwarded:
        try:
            restored[sig] = signal.signal(sig, _forward)
        except (ValueError, OSError) as exc:
            print(f"failed to install {sig.name} handler: {exc}", file=sys.stderr)
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            cwd=cwd,
            **popen_kwargs_for_platform(),
        )
        assign_process_to_job(proc)
        if received is not None and not signal_forwarded:
            _signal_process_group(proc, received)
            if deadline is None:
                deadline = time.monotonic() + shutdown_timeout
        while True:
            try:
                rc = proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                if deadline is None or time.monotonic() < deadline:
                    continue
                print(
                    "gateway did not exit after signal; killing process tree",
                    file=sys.stderr,
                )
                kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=kill_timeout)
                except subprocess.TimeoutExpired:
                    print("gateway still running after kill", file=sys.stderr)
                rc = proc.returncode
            return _cli_exit_status(rc, received)
    finally:
        for sig, handler in restored.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError) as exc:
                print(f"failed to restore {sig.name} handler: {exc}", file=sys.stderr)


def run_run(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None
    config_path = resolve_config(args.config, cwd=cwd)
    load_agent_dotenv(cwd=cwd, config_path=config_path)
    env = os.environ.copy()
    if config_path is not None:
        env["MONKEYBOT_CONFIG"] = str(config_path)
    if args.port:
        env["PORT"] = str(args.port)
    agent_root = resolve_agent_root(cwd=cwd, config_path=config_path)
    if config_path is not None:
        _, cfg_doc = load_config_doc(config_path)
        if is_sandbox_enabled(cfg_doc):
            if not ensure_opensandbox_for_agent(
                agent_root,
                server_url=server_url_from_config(cfg_doc),
                docker_wait_secs=2.0,
            ):
                print(
                    "Continuing without a healthy OpenSandbox — run_command may fail.",
                    flush=True,
                )
    runtime = prepare_runtime_python(agent_root, config_path)
    cmd = gateway_argv(runtime)
    return run_gateway_process(cmd, env=env, cwd=agent_root)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser("run", help="Start the monkeybot SSE gateway")
    p.add_argument("--config", help="Path to monkeybot.yaml (sets MONKEYBOT_CONFIG)")
    p.add_argument("--port", type=int, help="Listen port (sets PORT)")
    p.add_argument("--cwd", help="Working directory for the gateway process")
    p.set_defaults(func=run_run)
