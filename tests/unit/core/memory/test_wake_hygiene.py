from __future__ import annotations

from typing import Any

import pytest

from monkeybot.core.llm.provider import Message
from monkeybot.core.memory.ingest import (
    DELEGATED_TASK_WAKE_SENTINEL,
    is_synthetic_wake_text,
    persist_message,
)
from monkeybot.core.memory.palace import (
    DrawerRecord,
    _strip_synthetic_wake_bullets,
    format_recall_lines,
    format_thread_wake_up,
)
from monkeybot.core.types.content_blocks import Text


class _FakeHistory:
    def __init__(self) -> None:
        self.rows: list[tuple[str, Message, str, str]] = []

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str,
        message_id: str,
    ) -> None:
        self.rows.append((thread_id, message, turn_id, message_id))


class _FakeMemory:
    def __init__(self) -> None:
        self.ingest_enabled = True
        self.enqueued: list[dict[str, Any]] = []
        self.wakes = 0

    async def enqueue(self, **kwargs: Any) -> None:
        self.enqueued.append(kwargs)

    def wake_writer(self) -> None:
        self.wakes += 1


def _drawer(drawer_id: str, content: str, *, thread_id: str = "t1") -> DrawerRecord:
    return DrawerRecord(
        drawer_id=drawer_id,
        content=content,
        wing="main",
        room="conversation",
        filed_at="2026-12-28T12:00:00Z",
        metadata={"thread_id": thread_id, "room": "conversation", "role": "user"},
    )


def test_is_synthetic_wake_text() -> None:
    assert is_synthetic_wake_text(f"{DELEGATED_TASK_WAKE_SENTINEL}\nTask finished.")
    assert is_synthetic_wake_text(f"  {DELEGATED_TASK_WAKE_SENTINEL} wake")
    assert not is_synthetic_wake_text("Review these PRs")


@pytest.mark.asyncio
async def test_persist_message_skips_memory_ingest_for_synthetic_wake() -> None:
    history = _FakeHistory()
    memory = _FakeMemory()
    wake_msg = Message(
        role="user",
        content=[Text(text=f"{DELEGATED_TASK_WAKE_SENTINEL}\nDelegated task done.")],
    )
    normal_msg = Message(role="user", content=[Text(text="Hello agent")])

    await persist_message(
        history,
        wake_msg,
        thread_id="t1",
        turn_id="turn-1",
        memory=memory,
        ingest=True,
        message_id="m1",
    )
    await persist_message(
        history,
        normal_msg,
        thread_id="t1",
        turn_id="turn-2",
        memory=memory,
        ingest=True,
        message_id="m2",
    )

    assert [row[3] for row in history.rows] == ["m1", "m2"]
    assert [row["message_id"] for row in memory.enqueued] == ["m2"]


def test_wake_up_and_recall_filter_synthetic_wake_drawers() -> None:
    wake = _drawer("d-wake", f"{DELEGATED_TASK_WAKE_SENTINEL}\nDelegated task failed.")
    real = _drawer("d-real", "User asked for PR reviews")

    rendered = format_thread_wake_up("identity", [wake, real], wing="main", thread_id="t1")
    assert "User asked for PR reviews" in rendered
    assert DELEGATED_TASK_WAKE_SENTINEL not in rendered

    recall = format_recall_lines([wake, real])
    assert len(recall) == 1
    assert "User asked for PR reviews" in recall[0]
    assert DELEGATED_TASK_WAKE_SENTINEL not in recall[0]


def test_strip_synthetic_wake_bullets_handles_both_formats() -> None:
    raw = "\n".join(
        [
            "## L1 — ESSENTIAL STORY",
            f"- [conversation] {DELEGATED_TASK_WAKE_SENTINEL} old thread wake",
            "- [conversation] real thread memory",
            f"  - {DELEGATED_TASK_WAKE_SENTINEL} old palace wake",
            "  - real palace memory",
        ]
    )
    cleaned = _strip_synthetic_wake_bullets(raw)
    assert DELEGATED_TASK_WAKE_SENTINEL not in cleaned
    assert "real thread memory" in cleaned
    assert "real palace memory" in cleaned
