from __future__ import annotations

import asyncio
import logging
import re
import shlex
from collections.abc import Sequence
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any

from monkeybot.core.tools.background_jobs import (
    BackgroundJob,
    JobStatus,
    append_log,
    clamp_job_timeout,
)
from monkeybot.core.tools.sandbox_config import (
    SandboxConfig as SandboxConfig,
)
from monkeybot.core.tools.sandbox_config import (
    _volume_name as _volume_name,
)
from monkeybot.core.tools.sandbox_session import SandboxSession
from monkeybot.core.tools.session_jobs import SessionJobs
from monkeybot.core.tools.terminal import (
    ALLOWED_COMMANDS,
    ALLOWED_PATHS,
    ExecutionResult,
    SecurityError,
    _path_candidates,
    _resolved_path,
    validate_mempalace_subcommand,
)

logger = logging.getLogger(__name__)
_ABSOLUTE_PATH_FRAGMENT = re.compile(r"(?<![\w.-])/(?:[^\s'\"`;()]+)")


class SandboxExecutor:
    def __init__(
        self,
        config: SandboxConfig,
        workspace_root: Path,
        *,
        skills_path: Path | None = None,
        artifacts_path: Path | None = None,
        allowed_commands: Sequence[str] | None = None,
        allowed_path_prefixes: Sequence[str] | None = None,
        session: Any | None = None,
        jobs: Any | None = None,
    ) -> None:
        self._config = config
        self._workspace_root = Path(workspace_root).resolve()
        self._skills_path = Path(skills_path).resolve() if skills_path is not None else None
        self._artifacts_path = (
            Path(artifacts_path).resolve() if artifacts_path is not None else None
        )
        self._owns_session = session is None
        self._session: SandboxSession = session or SandboxSession(
            config,
            self._workspace_root,
            skills_path=self._skills_path,
            artifacts_path=self._artifacts_path,
        )
        self._owns_jobs = jobs is None
        self._jobs: SessionJobs = jobs or SessionJobs(max_jobs=max(1, config.max_background_jobs))
        if self._owns_session:
            self._session.bind_jobs(lambda: bool(self._jobs.running()))
        self._lock = asyncio.Lock()
        self._allowed_commands: tuple[str, ...] = (
            tuple(allowed_commands) if allowed_commands is not None else tuple(ALLOWED_COMMANDS)
        )
        self._allowed_path_prefixes_value: tuple[str, ...] = (
            tuple(allowed_path_prefixes)
            if allowed_path_prefixes is not None
            else tuple(ALLOWED_PATHS)
        )

    @property
    def allowed_commands(self) -> tuple[str, ...]:
        return self._allowed_commands

    @property
    def max_job_seconds(self) -> int:
        return self._config.max_job_seconds

    @property
    def jobs_survive_turn(self) -> bool:
        return not self._owns_jobs

    @property
    def _sandbox(self) -> Any:
        return self._session.sandbox

    @property
    def _renew_task(self) -> asyncio.Task[None] | None:
        return self._session.renew_task

    @property
    def allowed_path_prefixes(self) -> tuple[str, ...]:
        return self._allowed_path_prefixes_value

    def _validate_paths(self, args: list[str], *, command: str, cwd: Path | str | None) -> None:
        base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        allowed_roots = tuple(
            _resolved_path(prefix, cwd=base) for prefix in self._allowed_path_prefixes_value
        )
        for arg in _path_candidates(command, args):
            candidate = _resolved_path(arg, cwd=base)
            if any(candidate == root or root in candidate.parents for root in allowed_roots):
                continue
            raise SecurityError(f"Path '{arg}' not allowed")

    def _remote_requests_mounted_path(self, args: list[str], cwd: Path | str | None) -> bool:
        mounted_roots = tuple(
            root
            for root in (self._workspace_root, self._skills_path, self._artifacts_path)
            if root is not None
        )
        raw_values = [str(cwd)] if cwd is not None else []
        raw_values.extend(args)
        for raw in raw_values:
            tokens = [raw]
            with suppress(ValueError):
                tokens.extend(shlex.split(raw))
            tokens.extend(_ABSOLUTE_PATH_FRAGMENT.findall(raw))
            if any(
                re.search(rf"(?<![\w.-]){re.escape(str(root))}(?=$|[\s/'\"`;,)])", raw)
                for root in mounted_roots
            ):
                return True
            for token in tokens:
                candidates = (token, token.split("=", 1)[1]) if "=" in token else (token,)
                for candidate in candidates:
                    path = Path(candidate).expanduser()
                    if not path.is_absolute():
                        continue
                    resolved = path.resolve()
                    if any(resolved == root or root in resolved.parents for root in mounted_roots):
                        return True
        return False

    def _workdir(self, cwd: Path | str | None) -> str:
        if cwd is not None and self._config.shared_filesystem:
            return str(Path(cwd).resolve())
        return "/tmp"

    async def _open_for_command(self) -> tuple[Any, bool, bool, bool]:
        return await self._session.ensure()

    def _log_command(
        self,
        *,
        reused: bool,
        prewarmed: bool,
        first: bool,
        started: float,
    ) -> None:
        extra: dict[str, Any] = {
            "sandbox_reused": reused,
            "sandbox_prewarmed": prewarmed,
            "sandbox_first_command_ms": None,
        }
        if first:
            extra["sandbox_first_command_ms"] = (self._session.now() - started) * 1000.0
        self._session.note_command()
        logger.info("sandbox command", extra=extra)

    async def execute(
        self,
        command: str,
        args: list[str],
        *,
        timeout: int = 60,
        cwd: Path | str | None = None,
        extra_allowed_commands: Sequence[str] | None = None,
    ) -> ExecutionResult:
        self._screen_command(command, args, cwd=cwd, extra_allowed_commands=extra_allowed_commands)

        sandbox, reused, prewarmed, first = await self._open_for_command()

        full_cmd = " ".join([command] + [shlex.quote(a) for a in args])
        logger.info("Sandbox execute: %s", full_cmd)

        from opensandbox.models.execd import RunCommandOpts

        started = self._session.now()
        execution = await sandbox.commands.run(
            full_cmd,
            opts=RunCommandOpts(
                timeout=timedelta(seconds=timeout),
                working_directory=self._workdir(cwd),
            ),
        )
        self._log_command(reused=reused, prewarmed=prewarmed, first=first, started=started)

        stdout_entries = execution.logs.stdout or []
        stderr_entries = execution.logs.stderr or []
        stdout = "".join(getattr(e, "text", str(e)) for e in stdout_entries)
        stderr = "".join(getattr(e, "text", str(e)) for e in stderr_entries)

        return ExecutionResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=execution.exit_code if execution.exit_code is not None else 0,
        )

    def running_jobs(self) -> list[BackgroundJob]:
        return self._jobs.running()

    def has_job(self, job_id: str) -> bool:
        return self._jobs.has_job(job_id)

    def mark_job_awaited(self, job_id: str) -> None:
        self._jobs.mark_awaited(job_id)

    async def wait_until_settled(self, job_id: str, *, timeout: float) -> None:
        await self._jobs.wait_until_settled(job_id, timeout=timeout)

    def _log_job(
        self,
        job: BackgroundJob,
        message: str,
        *,
        failed: bool = False,
        exc_info: bool = False,
    ) -> None:
        log = logger.warning if failed else logger.info
        log(
            message,
            extra={
                "job_id": job.job_id,
                "remote_id": job.remote_id,
                "status": job.status.value,
                "exit_code": job.exit_code,
            },
            exc_info=exc_info,
        )

    async def _run_remote_background(
        self,
        job: BackgroundJob,
        full_cmd: str,
        workdir: str,
        effective: int,
        sandbox: Any,
    ) -> Any:
        logger.info("Sandbox background execute: %s", full_cmd)
        try:
            from opensandbox.models.execd import RunCommandOpts

            return await sandbox.commands.run(
                full_cmd,
                opts=RunCommandOpts(
                    background=True,
                    timeout=timedelta(seconds=effective),
                    working_directory=workdir,
                ),
            )
        except Exception:
            job.status = JobStatus.LOST
            job.error = "failed to start background command"
            self._log_job(
                job,
                "sandbox background command failed to start",
                failed=True,
                exc_info=True,
            )
            raise

    async def start_background(
        self,
        command: str,
        args: list[str],
        *,
        timeout: int | None = None,
        cwd: Path | str | None = None,
        extra_allowed_commands: Sequence[str] | None = None,
        log_dir: Path | None = None,
    ) -> BackgroundJob:
        requested = self._config.max_job_seconds if timeout is None else timeout
        effective, hit_ceiling = clamp_job_timeout(requested, ceiling=self._config.max_job_seconds)
        self._screen_command(command, args, cwd=cwd, extra_allowed_commands=extra_allowed_commands)
        sandbox, reused, prewarmed, first = await self._open_for_command()
        job = self._jobs.allocate(
            command,
            args,
            effective=effective,
            hit_ceiling=hit_ceiling,
            log_dir=log_dir,
        )
        full_cmd = " ".join([command] + [shlex.quote(a) for a in args])
        started = self._session.now()
        try:
            execution = await self._run_remote_background(
                job, full_cmd, self._workdir(cwd), effective, sandbox
            )
        except Exception:
            self._jobs.mark_awaited(job.job_id)
            raise
        self._log_command(reused=reused, prewarmed=prewarmed, first=first, started=started)
        remote_id = getattr(execution, "id", None)
        if not remote_id:
            job.status = JobStatus.LOST
            job.error = "sandbox background command returned no execution id"
            self._jobs.mark_awaited(job.job_id)
            self._log_job(job, "sandbox background job lost", failed=True)
            raise OSError(job.error)
        job.remote_id = str(remote_id)
        self._capture_execution_logs(job, execution)
        await self._jobs.adopt_remote(job, self._session)
        self._session.poke_renew()
        self._log_job(job, "sandbox background job started")
        return job

    async def get_status(self, job_id: str) -> BackgroundJob:
        async with self._lock:
            return await self._jobs.get_status(job_id)

    async def read_output(self, job_id: str, cursor: int) -> tuple[str, int]:
        return await self._jobs.read_output(job_id, cursor)

    async def kill(self, job_id: str) -> BackgroundJob:
        async with self._lock:
            return await self._jobs.kill(job_id, reason="killed")

    async def aclose(self) -> list[BackgroundJob]:
        killed: list[BackgroundJob] = []
        if self._owns_jobs:
            killed = await self._jobs.aclose("turn end")
        if self._owns_session:
            await self._session.aclose()
        return killed

    def _screen_command(
        self,
        command: str,
        args: list[str],
        *,
        cwd: Path | str | None,
        extra_allowed_commands: Sequence[str] | None,
    ) -> None:
        if command not in self._allowed_commands and command not in (extra_allowed_commands or ()):
            raise SecurityError(f"Command '{command}' not allowed")
        if command == "mempalace":
            validate_mempalace_subcommand(args)
        check_cwd = cwd
        if (
            not self._config.shared_filesystem
            and cwd is not None
            and Path(cwd).resolve() == self._workspace_root
        ):
            check_cwd = None
        if not self._config.shared_filesystem and self._remote_requests_mounted_path(
            args, check_cwd
        ):
            raise SecurityError(
                "remote sandbox is compute-only and cannot access workspace or skills files"
            )
        self._validate_paths(args, command=command, cwd=cwd)

    def _capture_execution_logs(self, job: BackgroundJob, execution: Any) -> None:
        logs = getattr(execution, "logs", None)
        if logs is None:
            return
        stdout = "".join(getattr(entry, "text", str(entry)) for entry in (logs.stdout or []))
        stderr = "".join(getattr(entry, "text", str(entry)) for entry in (logs.stderr or []))
        if stdout:
            append_log(job.log_path, stdout if stdout.endswith("\n") else stdout + "\n")
        if stderr:
            append_log(job.log_path, stderr if stderr.endswith("\n") else stderr + "\n")
