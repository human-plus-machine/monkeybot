from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable
from typing import Any, TypeVar

T = TypeVar("T")


class StepPreemptedError(Exception): ...


class StreamStalledError(TimeoutError):
    def __init__(self, idle_timeout_s: float) -> None:
        super().__init__(f"Provider stream stalled: no event for {idle_timeout_s:g}s")
        self.idle_timeout_s = idle_timeout_s


async def race_preempt(
    awaitable: Awaitable[T],
    preempt: asyncio.Event | None,
    *,
    cancelled: asyncio.Event | None = None,
    idle_timeout_s: float | None = None,
) -> T:
    if idle_timeout_s is not None and idle_timeout_s <= 0:
        idle_timeout_s = None
    task: asyncio.Task[T] = asyncio.ensure_future(awaitable)
    if cancelled is not None and cancelled.is_set():
        await _abandon(task)
        raise asyncio.CancelledError
    if preempt is None and cancelled is None and idle_timeout_s is None:
        return await task

    preempt_wait = asyncio.create_task(preempt.wait()) if preempt is not None else None
    cancel_wait = asyncio.create_task(cancelled.wait()) if cancelled is not None else None
    waiters: set[asyncio.Future[Any]] = {task}
    if preempt_wait is not None:
        waiters.add(preempt_wait)
    if cancel_wait is not None:
        waiters.add(cancel_wait)
    try:
        done, _pending = await asyncio.wait(
            waiters,
            return_when=asyncio.FIRST_COMPLETED,
            timeout=idle_timeout_s,
        )
        if not done:
            await _abandon(task)
            raise StreamStalledError(idle_timeout_s or 0)
        if _stream_ended(task):
            return task.result()
        if cancelled is not None and cancelled.is_set():
            await _abandon(task)
            raise asyncio.CancelledError
        if preempt is not None and preempt.is_set():
            await _abandon(task)
            raise StepPreemptedError
        return task.result()
    finally:
        for waiter in (preempt_wait, cancel_wait):
            if waiter is not None and not waiter.done():
                waiter.cancel()
        for waiter in (preempt_wait, cancel_wait):
            if waiter is None:
                continue
            with contextlib.suppress(asyncio.CancelledError):
                await waiter


class StreamPreemptGuard:
    def __init__(
        self,
        preempt: asyncio.Event | None,
        *,
        cancelled: asyncio.Event | None = None,
        idle_timeout_s: float | None = None,
    ) -> None:
        self._preempt = preempt
        self._cancelled = cancelled
        self._idle_timeout_s = (
            None if idle_timeout_s is not None and idle_timeout_s <= 0 else idle_timeout_s
        )
        self._preempt_wait: asyncio.Task[bool] | None = None
        self._cancel_wait: asyncio.Task[bool] | None = None

    async def __aenter__(self) -> StreamPreemptGuard:
        if self._preempt is not None and not self._preempt.is_set():
            self._preempt_wait = asyncio.create_task(self._preempt.wait())
        if self._cancelled is not None and not self._cancelled.is_set():
            self._cancel_wait = asyncio.create_task(self._cancelled.wait())
        return self

    async def __aexit__(self, *exc: object) -> None:
        waiters = (self._preempt_wait, self._cancel_wait)
        self._preempt_wait = None
        self._cancel_wait = None
        for waiter in waiters:
            if waiter is not None and not waiter.done():
                waiter.cancel()
        for waiter in waiters:
            if waiter is None:
                continue
            with contextlib.suppress(asyncio.CancelledError):
                await waiter

    async def next_event(self, awaitable: Awaitable[T]) -> T:
        if self._cancelled is not None and self._cancelled.is_set():
            await _abandon(asyncio.ensure_future(awaitable))
            raise asyncio.CancelledError
        if self._preempt is None and self._cancelled is None and self._idle_timeout_s is None:
            return await awaitable
        task: asyncio.Task[T] = asyncio.ensure_future(awaitable)
        waiters: set[asyncio.Future[Any]] = {task}
        if self._preempt_wait is not None:
            waiters.add(self._preempt_wait)
        elif self._preempt is not None and self._preempt.is_set():
            ended_done, _ = await asyncio.wait({task}, timeout=0)
            if ended_done and _stream_ended(task):
                return task.result()
            if self._cancelled is not None and self._cancelled.is_set():
                await _abandon(task)
                raise asyncio.CancelledError
            await _abandon(task)
            raise StepPreemptedError
        if self._cancel_wait is not None:
            waiters.add(self._cancel_wait)
        done, _pending = await asyncio.wait(
            waiters,
            return_when=asyncio.FIRST_COMPLETED,
            timeout=self._idle_timeout_s,
        )
        if not done:
            await _abandon(task)
            raise StreamStalledError(self._idle_timeout_s or 0)
        if _stream_ended(task):
            return task.result()
        if self._cancelled is not None and self._cancelled.is_set():
            await _abandon(task)
            raise asyncio.CancelledError
        if self._preempt is not None and self._preempt.is_set():
            await _abandon(task)
            raise StepPreemptedError
        return task.result()


def _stream_ended(task: asyncio.Task[object]) -> bool:
    if not task.done() or task.cancelled():
        return False
    return isinstance(task.exception(), StopAsyncIteration)


async def _abandon(task: asyncio.Task[object]) -> None:
    if not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return
    if not task.cancelled():
        task.exception()
