from __future__ import annotations


class FakeClock:
    def __init__(self, start_ms: int = 0) -> None:
        self._now_ms = start_ms

    def now_ms(self) -> int:
        return self._now_ms

    def advance(self, ms: int) -> int:
        if ms < 0:
            raise ValueError("ms must be >= 0")
        self._now_ms += ms
        return self._now_ms
