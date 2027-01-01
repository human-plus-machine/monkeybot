from __future__ import annotations


class WakeBudget:
    def __init__(self, *, max_consecutive: int = 3) -> None:
        self._max = max(1, max_consecutive)
        self._count = 0

    def note_human_turn(self) -> None:
        self._count = 0

    def allow(self) -> bool:
        return self._count < self._max

    def record(self) -> None:
        self._count += 1
