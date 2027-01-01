from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from monkeybot.core.llm.provider import Message


@dataclass(frozen=True)
class RowMeta:
    created_at: int | None = None
    turn_id: str | None = None
    message_id: str | None = None


def stored_text(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def match_stored(
    messages: Sequence[Message],
    stored: Sequence[tuple[str, RowMeta]],
) -> list[int | None]:
    buckets: dict[str, deque[int]] = {}
    for index, (row_id, _meta) in enumerate(stored):
        if row_id:
            buckets.setdefault(row_id, deque()).append(index)
    matched: list[int | None] = []
    for message in messages:
        queue = buckets.get(message.row_id) if message.row_id else None
        matched.append(queue.popleft() if queue else None)
    return matched


def carry_created_at(
    carried: Sequence[int | None],
    *,
    now_ms: int,
    step: int,
) -> list[int]:
    count = len(carried)
    if count == 0:
        return []
    known = [index for index, stamp in enumerate(carried) if stamp is not None]
    if not known:
        return [now_ms - (count - 1 - index) * step for index in range(count)]

    out = [0] * count
    first = known[0]
    anchor = carried[first]
    assert anchor is not None
    out[first] = anchor
    previous = anchor
    for index in range(first + 1, count):
        want = carried[index]
        floor = previous + step
        chosen = floor if want is None or want < floor else want
        out[index] = chosen
        previous = chosen
    previous = anchor
    for index in range(first - 1, -1, -1):
        previous -= step
        out[index] = previous
    return out
