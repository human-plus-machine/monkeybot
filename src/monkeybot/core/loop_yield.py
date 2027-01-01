from __future__ import annotations

import asyncio
import time


def _resume(done: asyncio.Future[None]) -> None:
    if not done.done():
        done.set_result(None)


class LoopYield:
    def __init__(self, budget_s: float = 0.002) -> None:
        self._budget = budget_s
        self._deadline = time.perf_counter() + budget_s

    async def tick(self) -> None:
        if time.perf_counter() < self._deadline:
            return
        loop = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()
        loop.call_later(0, _resume, done)
        await done
        self._deadline = time.perf_counter() + self._budget
