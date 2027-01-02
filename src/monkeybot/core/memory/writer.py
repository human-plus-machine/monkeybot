from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import threading
import uuid
from typing import Any

from monkeybot.core.memory.observability import (
    Timer,
    link_to_traceparent,
    log_event,
    memory_span,
)
from monkeybot.core.memory.outbox import OutboxRow, OutboxStore, is_permanent_error
from monkeybot.core.memory.palace import MemPalaceAdapter, PalacePort

logger = logging.getLogger(__name__)

_STOP_TIMEOUT_S = 10.0


class _RemoteUpsertError(RuntimeError):
    def __init__(self, error_class: str, message: str) -> None:
        super().__init__(message)
        self.error_class = error_class


class _SubprocessUpsertClient:
    def __init__(self, palace: MemPalaceAdapter) -> None:
        self._palace = palace
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def _ensure_started(self) -> asyncio.subprocess.Process:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            return proc
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "monkeybot.core.memory.upsert_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        init_payload = {
            "palace_path": str(self._palace.palace_path),
            "agent_name": self._palace._agent_name,
            "backend": self._palace.backend,
            "embedding_model": self._palace.embedding_model,
        }
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(init_payload, ensure_ascii=False) + "\n").encode("utf-8"))
        await proc.stdin.drain()
        self._proc = proc
        return proc

    async def upsert(self, row: OutboxRow) -> float:
        async with self._lock:
            proc = await self._ensure_started()
            assert proc.stdin is not None
            assert proc.stdout is not None
            req = {
                "id": row.id,
                "content": row.content or "",
                "metadata": row.metadata(),
            }
            proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            raw = await proc.stdout.readline()
            if not raw:
                await self.terminate()
                raise RuntimeError("memory upsert worker exited unexpectedly")
            resp: dict[str, Any] = json.loads(raw.decode("utf-8"))
            if not resp.get("ok"):
                raise _RemoteUpsertError(
                    str(resp.get("error_class") or "RuntimeError"),
                    str(resp.get("error") or "memory upsert failed"),
                )
            return float(resp.get("wait_ms") or 0.0)

    async def terminate(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.returncode is None:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(TimeoutError, ProcessLookupError):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
        elif proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.close()


class MemoryWriter:
    def __init__(
        self,
        *,
        palace: PalacePort,
        outbox: OutboxStore,
        agent_id: str,
        backend: str,
        embedding_model: str,
        palace_id: str = "",
    ) -> None:
        self._palace = palace
        self._outbox = outbox
        self._agent_id = agent_id
        self._backend = backend
        self._embedding_model = embedding_model
        self._palace_id = palace_id
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self._lease_owner = uuid.uuid4().hex
        self._flush_lock = asyncio.Lock()
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._subprocess_client: _SubprocessUpsertClient | None = (
            _SubprocessUpsertClient(palace) if isinstance(palace, MemPalaceAdapter) else None
        )

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopped = False
            self._task = asyncio.create_task(self._run(), name="memory-writer")
            log_event("writer_start", memory_status="ok", memory_backend=self._backend)

    def wake(self) -> None:
        self._wake.set()

    async def drain(self, *, timeout_s: float = 5.0) -> int:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.1, timeout_s)
        flushed = 0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                n = await asyncio.wait_for(self.flush_once(), timeout=remaining)
            except TimeoutError:
                released = await self._outbox.release_processing(lease_owner=self._lease_owner)
                logger.warning(
                    "memory writer drain timed out after %.1fs; left %s row(s) pending",
                    timeout_s,
                    released,
                )
                break
            flushed += n
            if n == 0:
                break
        return flushed

    async def stop(self, *, timeout_s: float = _STOP_TIMEOUT_S) -> None:
        self._stopped = True
        self._wake.set()
        task = self._task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=max(0.1, timeout_s))
            except TimeoutError:
                logger.warning(
                    "memory writer stop timed out after %.1fs; abandoning in-flight write",
                    timeout_s,
                )
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                    await asyncio.wait_for(task, timeout=0.2)
        self._task = None
        if self._subprocess_client is not None:
            await self._subprocess_client.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._idle.wait(), timeout=0.2)
        log_event("writer_stop", memory_status="ok", memory_backend=self._backend)

    async def _run(self) -> None:
        while not self._stopped:
            try:
                await self.flush_once()
            except Exception:
                logger.warning("memory writer flush failed", exc_info=True)
            if self._stopped:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=2.0)
            except TimeoutError:
                continue
            self._wake.clear()

    async def flush_once(self) -> int:
        async with self._flush_lock:
            self._in_flight += 1
            self._idle.clear()
            try:
                rows = await self._outbox.claim_batch(
                    agent_id=self._agent_id,
                    lease_owner=self._lease_owner,
                    palace_id=self._palace_id,
                )
                if not rows:
                    return 0
                log_event(
                    "outbox_claim",
                    memory_status="ok",
                    memory_batch_size=len(rows),
                    memory_backend=self._backend,
                )
                return await self._commit_rows(rows)
            finally:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self._idle.set()

    async def _commit_rows(self, rows: list[OutboxRow]) -> int:
        committed = 0
        for row in rows:
            timer = Timer()
            try:
                wait_ms = await self._upsert_async(row)
                await self._outbox.mark_committed([row.id], lease_owner=self._lease_owner)
                committed += 1
                log_event(
                    "writer_commit",
                    memory_status="committed",
                    memory_batch_size=1,
                    memory_backend=self._backend,
                    memory_duration_ms=round(timer.ms(), 1),
                    memory_lock_wait_ms=round(wait_ms, 1),
                )
            except Exception as exc:
                error_class = (
                    exc.error_class if isinstance(exc, _RemoteUpsertError) else type(exc).__name__
                )
                permanent = is_permanent_error(error_class)
                logger.warning(
                    "memory writer upsert failed id=%s permanent=%s: %r",
                    row.id,
                    permanent,
                    exc,
                )
                log_event(
                    "writer_retry" if not permanent else "writer_dead",
                    memory_status="dead" if permanent else "retry",
                    memory_error_class=error_class,
                    memory_batch_size=1,
                )
                await self._outbox.mark_retry(
                    row.id,
                    error_class=error_class,
                    attempts=row.attempts + 1,
                    permanent=permanent,
                    lease_owner=self._lease_owner,
                )
        return committed

    async def _upsert_async(self, row: OutboxRow) -> float:
        if self._subprocess_client is not None:
            with memory_span(
                "monkeybot.memory.writer.flush",
                **{
                    "memory.backend": self._backend,
                    "memory.embedding_model": self._embedding_model,
                    "memory.operation": "flush",
                    "memory.batch_size": 1,
                },
            ) as span:
                if row.traceparent:
                    link_to_traceparent(span, row.traceparent)
                return await self._subprocess_client.upsert(row)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[float] = loop.create_future()

        def _worker() -> None:
            try:
                result = self._upsert_one(row)
            except BaseException as exc:

                def _fail(err: BaseException = exc) -> None:
                    if not future.done():
                        future.set_exception(err)

                if not future.done():
                    loop.call_soon_threadsafe(_fail)
            else:

                def _succeed(val: float = result) -> None:
                    if not future.done():
                        future.set_result(val)

                if not future.done():
                    loop.call_soon_threadsafe(_succeed)

        thread = threading.Thread(target=_worker, name="memory-palace-upsert", daemon=True)
        thread.start()
        return await future

    def _upsert_one(self, row: OutboxRow) -> float:
        lock_timer = Timer()
        with self._palace.acquire_write_lock():
            wait_ms = lock_timer.ms()
            with memory_span(
                "monkeybot.memory.writer.flush",
                **{
                    "memory.backend": self._backend,
                    "memory.embedding_model": self._embedding_model,
                    "memory.operation": "flush",
                    "memory.batch_size": 1,
                },
            ) as span:
                if row.traceparent:
                    link_to_traceparent(span, row.traceparent)
                self._palace.upsert_drawer(row.id, row.content or "", row.metadata())
            return wait_ms
