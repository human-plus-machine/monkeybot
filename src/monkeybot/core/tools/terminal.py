from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import shlex
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from monkeybot.core.subprocess_groups import (
    SUPPORTS_PROCESS_GROUPS,
    kill_process_group,
    process_group_id,
)
from monkeybot.core.tools.background_jobs import (
    DEFAULT_MAX_BACKGROUND_JOBS,
    DEFAULT_MAX_JOB_SECONDS,
    BackgroundJob,
    clamp_job_timeout,
)
from monkeybot.core.tools.fs_isolation import (
    JailRoots,
    isolated_argv,
    isolation_failed,
    isolation_support,
    jailed_argv,
)
from monkeybot.core.tools.memory_guard import MemoryKill, start_memory_guard, stop_memory_guard
from monkeybot.core.tools.session_jobs import (
    SessionJobs,
    spawn_subprocess_with_exit_event,
)
from monkeybot.core.tools.session_jobs import wait_for_exit as _wait_for_exit

_spawn_subprocess = spawn_subprocess_with_exit_event

logger = logging.getLogger(__name__)

_jail_unavailable_warned = False


def _warn_jail_unavailable_once(detail: str) -> None:
    global _jail_unavailable_warned
    if _jail_unavailable_warned:
        return
    _jail_unavailable_warned = True
    logger.warning(
        "Filesystem isolation is unavailable on this host (%s); run_command "
        "is running WITHOUT the workspace jail (no filesystem confinement "
        "beyond the argument-string screening in _validate_paths, which a "
        "shell or interpreter can defeat). Linux needs unprivileged user "
        "namespaces; macOS needs sandbox-exec.",
        detail,
        extra={"component": "terminal_executor"},
    )


_STREAM_DRAIN_TIMEOUT_SEC = 2.0

ALLOWED_COMMANDS = [
    "cat",
    "ls",
    "grep",
    "rg",
    "echo",
    "python",
    "python3",
    "uv",
    "git",
    "gh",
    "bash",
    "mempalace",
]

ALLOWED_MEMPALACE_SUBCOMMANDS = frozenset({"search"})
_RG_PROCESS_LAUNCH_OPTIONS = frozenset({"--hostname-bin", "--pre"})
_MEMORY_ROUTING_ENV_KEYS = (
    "MEMPALACE_PALACE_PATH",
    "MEMPALACE_BACKEND",
    "MEMORY_STORAGE_URI",
    "MEMORY_PATH",
)

ALLOWED_PATHS = [
    "../memory/",
    "../memory",
    "./skills/",
    "./skills",
    "./global-skills/",
    "./global-skills",
    "./test-data/",
    "./code/",
    "./code",
]


_VERTEX_SKILL_ENV_KEYS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "VERTEX_AI_PROJECT_ID",
    "GOOGLE_CLOUD_PROJECT",
    "GCP_PROJECT_ID",
    "VERTEX_AI_LOCATION",
    "GOOGLE_CLOUD_REGION",
)


def build_skill_runtime_env(*, cwd: Path | str) -> dict[str, str]:
    exec_cwd = str(Path(cwd).resolve())
    env = os.environ.copy()
    env["MONKEYBOT_WORKSPACE_ROOT"] = exec_cwd
    env["WORKSPACE_ROOT"] = exec_cwd
    venv_bin = str(Path(sys.executable).resolve().parent)
    existing_path = env.get("PATH", "")
    env["PATH"] = f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else venv_bin
    env.setdefault("MONKEYBOT_PYTHON", sys.executable)
    for key in _VERTEX_SKILL_ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if val:
            env[key] = val
    for cred_env in ("GOOGLE_APPLICATION_CREDENTIALS", "GCP_AUTH_FILE"):
        raw = os.environ.get(cred_env, "").strip()
        if not raw:
            continue
        cred_path = Path(raw).expanduser()
        if not cred_path.is_absolute():
            cred_path = (Path.cwd() / cred_path).resolve()
        else:
            cred_path = cred_path.resolve()
        env[cred_env] = str(cred_path)
    return env


def _resolve_run_executable(
    command: str, args: list[str], env: dict[str, str]
) -> tuple[str, list[str]]:
    if command in ("python3", "python"):
        return sys.executable, args
    found = shutil.which(command, path=env.get("PATH", os.defpath))
    if found:
        return found, ["--no-config", *args] if command == "rg" else args
    if command == "mempalace":
        return sys.executable, ["-m", "mempalace", *args]
    return command, args


@dataclass
class ExecutionResult:
    stdout: str
    stderr: str
    exit_code: int


class SecurityError(Exception):
    pass


def validate_mempalace_subcommand(args: Sequence[str]) -> None:
    sub = args[0] if args else ""
    if sub not in ALLOWED_MEMPALACE_SUBCOMMANDS:
        raise SecurityError(
            f"mempalace subcommand {sub!r} is not allowed; only 'search' is permitted"
        )


class CommandTimeoutError(TimeoutError):
    def __init__(
        self,
        message: str,
        *,
        timeout: int,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.timeout = timeout
        self.stdout = stdout
        self.stderr = stderr


_MAX_CAPTURE_OUTPUT_BYTES = 1024 * 1024


async def _pump_stream(
    stream: asyncio.StreamReader,
    chunks: list[bytes],
    *,
    max_bytes: int | None = None,
    total_counter: list[int] | None = None,
) -> None:
    kept = 0
    while True:
        data = await stream.read(65536)
        if not data:
            return
        if total_counter is not None:
            total_counter[0] += len(data)
        if max_bytes is None:
            chunks.append(data)
            continue
        remaining = max_bytes - kept
        if remaining <= 0:
            continue
        if len(data) > remaining:
            chunks.append(data[:remaining])
            kept = max_bytes
        else:
            chunks.append(data)
            kept += len(data)


async def _drain_pumps(
    *tasks: asyncio.Task[None],
    timeout: float = _STREAM_DRAIN_TIMEOUT_SEC,
) -> bool:
    if not tasks:
        return True
    _done, pending = await asyncio.wait(set(tasks), timeout=timeout)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
        logger.warning(
            "stream drain timed out; cancelled %d reader(s)",
            len(pending),
            extra={"component": "terminal_executor", "pending_readers": len(pending)},
        )
        return False
    return True


def _path_candidates(command: str, args: list[str]) -> list[str]:
    return [value for value in argv_values(command, args) if value.startswith(_PATHISH_PREFIXES)]


_PATHISH_PREFIXES = ("./", "../", "/", "~/")


def argv_values(command: str, args: list[str]) -> list[str]:
    values = list(args)
    if command == "bash":
        scripts: set[int] = set()
        for index, arg in enumerate(args[:-1]):
            if arg not in {"-c", "-lc"}:
                continue
            with contextlib.suppress(ValueError):
                values.extend(shlex.split(args[index + 1], posix=True))
                scripts.add(index + 1)
        values = [v for i, v in enumerate(values) if i not in scripts or i >= len(args)]
    out: list[str] = []
    for value in values:
        candidate = value.split("=", 1)[1] if value.startswith("-") and "=" in value else value
        if candidate and not candidate.startswith("-"):
            out.append(candidate)
    return out


def _resolved_path(value: str, *, cwd: Path) -> Path:
    from monkeybot.computer.safety import expand_user_tilde

    try:
        path = expand_user_tilde(value)
    except ValueError:
        path = Path(value)
    return path.resolve() if path.is_absolute() else (cwd / path).resolve()


class TerminalExecutor:
    def __init__(
        self,
        *,
        allowed_commands: Sequence[str] | None = None,
        allowed_path_prefixes: Sequence[str] | None = None,
        hidden_paths: Sequence[Path | str] | None = None,
        workspace_root: Path | str | None = None,
        max_background_jobs: int = DEFAULT_MAX_BACKGROUND_JOBS,
        max_job_seconds: int = DEFAULT_MAX_JOB_SECONDS,
        jobs: SessionJobs | None = None,
    ) -> None:
        self._allowed_commands: tuple[str, ...] = (
            tuple(allowed_commands) if allowed_commands is not None else tuple(ALLOWED_COMMANDS)
        )
        self._allowed_path_prefixes: tuple[str, ...] = (
            tuple(allowed_path_prefixes)
            if allowed_path_prefixes is not None
            else tuple(ALLOWED_PATHS)
        )
        self._hidden_paths: tuple[Path, ...] = tuple(Path(path) for path in (hidden_paths or ()))
        self._workspace_root: Path | None = (
            Path(workspace_root).resolve() if workspace_root is not None else None
        )
        self._max_job_seconds = max(1, max_job_seconds)
        self._owns_jobs = jobs is None
        self._jobs = jobs if jobs is not None else SessionJobs(max_jobs=max(1, max_background_jobs))

    @property
    def allowed_commands(self) -> tuple[str, ...]:
        return self._allowed_commands

    @property
    def max_job_seconds(self) -> int:
        return self._max_job_seconds

    @property
    def allowed_path_prefixes(self) -> tuple[str, ...]:
        return self._allowed_path_prefixes

    @property
    def hidden_paths(self) -> tuple[Path, ...]:
        return self._hidden_paths

    def restricted(
        self,
        *,
        allowed_commands: Sequence[str] | None = None,
        allowed_path_prefixes: Sequence[str] | None = None,
        hidden_paths: Sequence[Path | str] | None = None,
        workspace_root: Path | str | None = None,
    ) -> TerminalExecutor:
        return TerminalExecutor(
            allowed_commands=(
                self._allowed_commands if allowed_commands is None else allowed_commands
            ),
            allowed_path_prefixes=(
                self._allowed_path_prefixes
                if allowed_path_prefixes is None
                else allowed_path_prefixes
            ),
            hidden_paths=self._hidden_paths if hidden_paths is None else hidden_paths,
            workspace_root=(self._workspace_root if workspace_root is None else workspace_root),
            max_background_jobs=self._jobs.max_jobs,
            max_job_seconds=self._max_job_seconds,
            jobs=None if self._owns_jobs else self._jobs,
        )

    def configure_background_limits(self, *, max_jobs: int, max_job_seconds: int) -> None:
        if self._jobs.running():
            return
        self._max_job_seconds = max(1, max_job_seconds)
        self._jobs.set_max_jobs(max(1, max_jobs))

    def running_jobs(self) -> list[BackgroundJob]:
        return self._jobs.running()

    def has_job(self, job_id: str) -> bool:
        return self._jobs.has_job(job_id)

    @property
    def jobs_survive_turn(self) -> bool:
        return not self._owns_jobs

    def mark_job_awaited(self, job_id: str) -> None:
        self._jobs.mark_awaited(job_id)

    async def aclose(self) -> list[BackgroundJob]:
        if not self._owns_jobs:
            return []
        return await self._jobs.aclose("turn end")

    async def _isolate(
        self, executable: str, args: list[str], *, jail_roots: JailRoots | None = None
    ) -> tuple[str, list[str]]:
        if jail_roots is not None and not jail_roots.is_empty():
            return await self._isolate_jail(executable, args, jail_roots)
        return await self._isolate_hide(executable, args)

    async def _isolate_hide(self, executable: str, args: list[str]) -> tuple[str, list[str]]:
        if not self._hidden_paths:
            return executable, args
        support = await asyncio.to_thread(isolation_support)
        if not support.available:
            existing = [path for path in self._hidden_paths if path.expanduser().exists()]
            if not existing:
                logger.info(
                    "Filesystem isolation is unavailable on this host (%s); "
                    "running unwrapped because none of the hidden paths exist "
                    "(nothing to hide).",
                    support.detail,
                    extra={
                        "component": "terminal_executor",
                        "hidden_paths": [str(path) for path in self._hidden_paths],
                    },
                )
                return executable, args
            raise SecurityError(
                "Filesystem isolation is unavailable on this host "
                f"({support.detail}); refusing to run commands while memory "
                "directories must stay hidden. Linux needs unprivileged user "
                "namespaces; macOS needs sandbox-exec."
            )
        try:
            return isolated_argv(executable, args, self._hidden_paths, support=support)
        except ValueError as exc:
            raise SecurityError(str(exc)) from exc

    async def _isolate_jail(
        self, executable: str, args: list[str], jail_roots: JailRoots
    ) -> tuple[str, list[str]]:
        merged_always_deny = tuple(dict.fromkeys((*jail_roots.always_deny, *self._hidden_paths)))
        merged = dataclasses.replace(jail_roots, always_deny=merged_always_deny)
        support = await asyncio.to_thread(isolation_support)
        if not support.available:
            _warn_jail_unavailable_once(support.detail)
            return executable, args
        try:
            return jailed_argv(executable, args, merged, support=support)
        except ValueError as exc:
            raise SecurityError(str(exc)) from exc

    async def execute(
        self,
        command: str,
        args: list[str],
        timeout: int = 60,
        *,
        cwd: Path | str | None = None,
        env_overrides: Mapping[str, str] | None = None,
        extra_allowed_commands: Sequence[str] | None = None,
        extra_allowed_paths: Sequence[Path] | None = None,
        jail_roots: JailRoots | None = None,
        memory_limit_bytes: int | None = None,
        memory_poll_seconds: float = 2.0,
    ) -> ExecutionResult:
        executable, exec_args, exec_cwd, env = await self._prepare_invocation(
            command,
            args,
            cwd=cwd,
            env_overrides=env_overrides,
            extra_allowed_commands=extra_allowed_commands,
            extra_allowed_paths=extra_allowed_paths,
            jail_roots=jail_roots,
        )

        try:
            process, exited_event = await _spawn_subprocess(
                executable,
                *exec_args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=exec_cwd,
                env=env,
                start_new_session=SUPPORTS_PROCESS_GROUPS,
            )
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Executable {command!r} not found on PATH ({executable}). "
                "For mempalace, the gateway Python must have the mempalace package."
            ) from exc
        assert process.stdout is not None and process.stderr is not None
        pgid = process_group_id(process.pid)
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_total = [0]
        stderr_total = [0]
        stdout_task = asyncio.create_task(
            _pump_stream(
                process.stdout,
                stdout_chunks,
                max_bytes=_MAX_CAPTURE_OUTPUT_BYTES,
                total_counter=stdout_total,
            )
        )
        stderr_task = asyncio.create_task(
            _pump_stream(
                process.stderr,
                stderr_chunks,
                max_bytes=_MAX_CAPTURE_OUTPUT_BYTES,
                total_counter=stderr_total,
            )
        )
        memory_kills: list[MemoryKill] = []
        guard = start_memory_guard(
            process.pid,
            limit_bytes=memory_limit_bytes,
            poll_seconds=memory_poll_seconds,
            on_kill=memory_kills.append,
            alive=lambda: process.returncode is None,
        )
        timed_out = False
        try:
            if await _wait_for_exit(process, timeout, exited=exited_event):
                timed_out = True
                kill_process_group(pgid, process)
                with contextlib.suppress(ProcessLookupError):
                    await _wait_for_exit(process, _STREAM_DRAIN_TIMEOUT_SEC, exited=exited_event)
            await stop_memory_guard(guard)

            drained_clean = await _drain_pumps(stdout_task, stderr_task)
        except asyncio.CancelledError:
            kill_process_group(pgid, process)
            stdout_task.cancel()
            stderr_task.cancel()
            with contextlib.suppress(ProcessLookupError, asyncio.CancelledError):
                await _wait_for_exit(process, _STREAM_DRAIN_TIMEOUT_SEC, exited=exited_event)
            with contextlib.suppress(asyncio.CancelledError):
                await _drain_pumps(stdout_task, stderr_task)
            raise
        finally:
            await stop_memory_guard(guard)
        if not drained_clean:
            kill_process_group(pgid, process)
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(process.wait(), timeout=_STREAM_DRAIN_TIMEOUT_SEC)

        stdout_raw = self._truncate_output(
            b"".join(stdout_chunks), "stdout", original_size=stdout_total[0]
        )
        stderr_raw = self._truncate_output(
            b"".join(stderr_chunks), "stderr", original_size=stderr_total[0]
        )
        stdout = stdout_raw.decode("utf-8", errors="replace")
        stderr = stderr_raw.decode("utf-8", errors="replace")
        if memory_kills:
            notes = "\n".join(kill.note() for kill in memory_kills)
            stderr = f"{stderr.rstrip()}\n{notes}\n" if stderr.strip() else f"{notes}\n"

        if timed_out or not drained_clean:
            if timed_out:
                error_msg = f"Command exceeded {timeout}s timeout"
            else:
                error_msg = (
                    "Command exited but capture streams did not close "
                    "(a descendant was still writing); unfinished work was killed"
                )
            logger.error(
                error_msg,
                extra={
                    "component": "terminal_executor",
                    "command": command,
                    "timeout": timeout,
                    "timed_out": timed_out,
                    "drained_clean": drained_clean,
                    "stdout_chars": len(stdout),
                    "stderr_chars": len(stderr),
                },
            )
            raise CommandTimeoutError(
                error_msg,
                timeout=timeout,
                stdout=stdout,
                stderr=stderr,
            )

        exit_code = process.returncode or 0
        if self._hidden_paths and isolation_failed(exit_code, stderr):
            error_msg = f"Filesystem isolation could not be established: {stderr.strip()}"
            logger.error(
                "Security violation: %s",
                error_msg,
                extra={
                    "component": "terminal_executor",
                    "severity": "SECURITY_VIOLATION",
                    "command": command,
                    "hidden_paths": [str(path) for path in self._hidden_paths],
                },
            )
            raise SecurityError(error_msg)

        return ExecutionResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
        )

    async def _prepare_invocation(
        self,
        command: str,
        args: list[str],
        *,
        cwd: Path | str | None,
        env_overrides: Mapping[str, str] | None,
        extra_allowed_commands: Sequence[str] | None,
        extra_allowed_paths: Sequence[Path] | None,
        jail_roots: JailRoots | None,
    ) -> tuple[str, list[str], str | None, dict[str, str]]:
        self._validate_command(command, extra_allowed_commands=extra_allowed_commands)
        if command == "mempalace":
            self._validate_mempalace_args(args)
        elif command == "rg":
            self._validate_rg_args(args)
        self._validate_paths(
            args, command=command, cwd=cwd, extra_allowed_paths=extra_allowed_paths
        )
        logger.info(
            f"Executing command: {command} {' '.join(args)}",
            extra={"component": "terminal_executor", "command": command, "args_count": len(args)},
        )
        exec_cwd: str | None = None
        env: dict[str, str] | None = None
        if cwd is not None:
            exec_cwd = str(Path(cwd).resolve())
            env = build_skill_runtime_env(cwd=exec_cwd)
        run_env = env if env is not None else os.environ.copy()
        for key in _MEMORY_ROUTING_ENV_KEYS:
            run_env.pop(key, None)
        if env_overrides is not None:
            run_env.update(env_overrides)
        executable, exec_args = _resolve_run_executable(command, args, run_env)
        executable, exec_args = await self._isolate(executable, exec_args, jail_roots=jail_roots)
        if env is None:
            env = run_env
        return executable, exec_args, exec_cwd, env

    async def start_background(
        self,
        command: str,
        args: list[str],
        *,
        timeout: int | None = None,
        cwd: Path | str | None = None,
        env_overrides: Mapping[str, str] | None = None,
        extra_allowed_commands: Sequence[str] | None = None,
        extra_allowed_paths: Sequence[Path] | None = None,
        jail_roots: JailRoots | None = None,
        log_dir: Path | None = None,
        memory_limit_bytes: int | None = None,
        memory_poll_seconds: float = 2.0,
    ) -> BackgroundJob:
        requested = self._max_job_seconds if timeout is None else timeout
        effective, hit_ceiling = clamp_job_timeout(requested, ceiling=self._max_job_seconds)
        executable, exec_args, exec_cwd, env = await self._prepare_invocation(
            command,
            args,
            cwd=cwd,
            env_overrides=env_overrides,
            extra_allowed_commands=extra_allowed_commands,
            extra_allowed_paths=extra_allowed_paths,
            jail_roots=jail_roots,
        )
        return await self._jobs.spawn(
            command,
            args,
            effective=effective,
            hit_ceiling=hit_ceiling,
            log_dir=log_dir,
            executable=executable,
            exec_args=exec_args,
            exec_cwd=exec_cwd,
            env=env,
            memory_limit_bytes=memory_limit_bytes,
            memory_poll_seconds=memory_poll_seconds,
        )

    async def get_status(self, job_id: str) -> BackgroundJob:
        return await self._jobs.get_status(job_id)

    async def read_output(self, job_id: str, cursor: int) -> tuple[str, int]:
        return await self._jobs.read_output(job_id, cursor)

    async def wait_until_settled(self, job_id: str, *, timeout: float) -> None:
        await self._jobs.wait_until_settled(job_id, timeout=timeout)

    async def kill(self, job_id: str) -> BackgroundJob:
        return await self._jobs.kill(job_id)

    def _validate_command(
        self, command: str, *, extra_allowed_commands: Sequence[str] | None = None
    ) -> None:
        if command in self._allowed_commands:
            return
        if extra_allowed_commands is not None and command in extra_allowed_commands:
            return
        error_msg = f"Command '{command}' not allowed"
        logger.error(
            f"Security violation: {error_msg}",
            extra={
                "component": "terminal_executor",
                "severity": "SECURITY_VIOLATION",
                "command": command,
                "allowed_commands": list(self._allowed_commands),
            },
        )
        raise SecurityError(error_msg)

    def _validate_mempalace_args(self, args: list[str]) -> None:
        try:
            validate_mempalace_subcommand(args)
        except SecurityError as exc:
            sub = args[0] if args else ""
            error_msg = str(exc)
            logger.error(
                "Security violation: %s",
                error_msg,
                extra={
                    "component": "terminal_executor",
                    "severity": "SECURITY_VIOLATION",
                    "command": "mempalace",
                    "subcommand": sub,
                },
            )
            raise SecurityError(error_msg) from exc

    def _validate_rg_args(self, args: list[str]) -> None:
        for arg in args:
            option = arg.split("=", 1)[0]
            if option not in _RG_PROCESS_LAUNCH_OPTIONS:
                continue
            error_msg = f"ripgrep option {option!r} is not allowed because it launches a process"
            logger.error(
                "Security violation: %s",
                error_msg,
                extra={
                    "component": "terminal_executor",
                    "severity": "SECURITY_VIOLATION",
                    "command": "rg",
                    "option": option,
                },
            )
            raise SecurityError(error_msg)

    def _validate_paths(
        self,
        args: list[str],
        *,
        command: str = "",
        cwd: Path | str | None = None,
        extra_allowed_paths: Sequence[Path] | None = None,
    ) -> None:

        base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        prefix_base = self._workspace_root if self._workspace_root is not None else base
        allowed_roots = [
            _resolved_path(prefix, cwd=prefix_base) for prefix in self._allowed_path_prefixes
        ]
        prefix_roots = list(allowed_roots)
        for extra in extra_allowed_paths or ():
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                allowed_roots.append(_resolved_path(str(extra), cwd=base))
        for arg in _path_candidates(command, args):
            candidate = _resolved_path(arg, cwd=base)
            if any(candidate == root or root in candidate.parents for root in allowed_roots):
                continue
            error_msg = f"Path '{arg}' not allowed"
            logger.error(
                f"Security violation: {error_msg}",
                extra={
                    "component": "terminal_executor",
                    "severity": "SECURITY_VIOLATION",
                    "path": arg,
                    "allowed_paths": list(self._allowed_path_prefixes),
                },
            )
            raise SecurityError(error_msg)
        self._reject_granted_credentials(
            args, command=command, base=base, prefix_roots=prefix_roots
        )

    def _reject_granted_credentials(
        self,
        args: list[str],
        *,
        command: str,
        base: Path,
        prefix_roots: list[Path],
    ) -> None:
        from monkeybot.computer.safety import (
            _configured_workspace_root,
            is_credential_path,
        )
        from monkeybot.core.tools.credential_rules import credential_name_rules

        ws_root = self._workspace_root
        env_ws_root = _configured_workspace_root()
        denied_basenames, _ = credential_name_rules()
        nested_denied_basenames = frozenset(denied_basenames) - {".monkeybot"}

        def _workspace_exempt(path: Path, root: Path) -> bool:
            if path != root and root not in path.parents:
                return False
            return not any(part in nested_denied_basenames for part in path.relative_to(root).parts)

        def is_exempt(path: Path) -> bool:
            if any(path == root or root in path.parents for root in prefix_roots):
                return True
            if ws_root is not None and _workspace_exempt(path, ws_root):
                return True
            return env_ws_root is not None and _workspace_exempt(path, env_ws_root)

        for arg in (".", *argv_values(command, args)):
            candidate = _resolved_path(arg, cwd=base)
            if is_exempt(candidate) or not is_credential_path(candidate):
                continue
            error_msg = f"Path '{arg}' is a protected credential path"
            logger.error(
                f"Security violation: {error_msg}",
                extra={
                    "component": "terminal_executor",
                    "severity": "SECURITY_VIOLATION",
                    "path": arg,
                },
            )
            raise SecurityError(error_msg)

    def _truncate_output(
        self,
        output: bytes,
        stream_name: str,
        *,
        original_size: int | None = None,
    ) -> bytes:
        max_output_size = _MAX_CAPTURE_OUTPUT_BYTES
        seen_size = len(output) if original_size is None else max(len(output), original_size)

        if seen_size > max_output_size:
            logger.warning(
                f"Truncating {stream_name}: {seen_size} bytes -> {max_output_size} bytes",
                extra={
                    "component": "terminal_executor",
                    "stream": stream_name,
                    "original_size": seen_size,
                    "truncated_size": max_output_size,
                },
            )
            return output[:max_output_size] + b"\n[Output truncated at 1MB limit]"

        return output
