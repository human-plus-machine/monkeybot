from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from monkeybot.core.tools.background_jobs import BackgroundJob
from monkeybot.core.tools.terminal import ExecutionResult


class BackgroundCommandExecutor(Protocol):
    def running_jobs(self) -> list[BackgroundJob]: ...

    def has_job(self, job_id: str) -> bool: ...

    async def execute(
        self,
        command: str,
        args: list[str],
        *,
        timeout: int = 60,
        cwd: Path | str | None = None,
        extra_allowed_commands: Sequence[str] | None = None,
    ) -> ExecutionResult: ...

    async def start_background(
        self,
        command: str,
        args: list[str],
        *,
        timeout: int | None = None,
        cwd: Path | str | None = None,
        extra_allowed_commands: Sequence[str] | None = None,
        log_dir: Path | None = None,
    ) -> BackgroundJob: ...

    async def get_status(self, job_id: str) -> BackgroundJob: ...

    async def read_output(self, job_id: str, cursor: int) -> tuple[str, int]: ...

    async def kill(self, job_id: str) -> BackgroundJob: ...

    async def aclose(self) -> list[BackgroundJob]: ...
