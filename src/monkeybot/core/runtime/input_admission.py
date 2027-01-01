from __future__ import annotations

import asyncio
import os
from collections import deque
from dataclasses import dataclass

from monkeybot.core.types.content_blocks import ContentBlock, Text


class AdmissionQueueFullError(Exception):
    def __init__(self, queue: str, max_size: int) -> None:
        super().__init__(f"{queue} queue is full (max {max_size})")
        self.queue = queue
        self.max_size = max_size


class FollowUpNotFoundError(Exception):
    def __init__(self, request_id: str) -> None:
        super().__init__(f"follow-up {request_id} is not queued")
        self.request_id = request_id


def _queue_limit(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


@dataclass(frozen=True)
class FollowUpItem:
    request_id: str
    content: list[ContentBlock]
    first_lock_fail_at_ms: int | None = None
    provenance: str = "human"
    harness_run_ids: tuple[str, ...] = ()
    harness_job_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SteerItem:
    content: list[ContentBlock]
    provenance: str = "human"
    queued_request_id: str | None = None


class InputAdmission:
    def __init__(
        self,
        *,
        max_steer: int | None = None,
        max_follow_up: int | None = None,
    ) -> None:
        self.max_steer = (
            max_steer if max_steer is not None else _queue_limit("MONKEYBOT_STEER_QUEUE_MAX", 8)
        )
        self.max_follow_up = (
            max_follow_up
            if max_follow_up is not None
            else _queue_limit("MONKEYBOT_FOLLOW_UP_QUEUE_MAX", 16)
        )
        self._steer: deque[SteerItem] = deque()
        self._follow_up: deque[FollowUpItem] = deque()
        self._draining_ids: set[str] = set()
        self._dropped_while_draining: set[str] = set()
        self.preempt_event = asyncio.Event()

    @property
    def steer_depth(self) -> int:
        return len(self._steer)

    @property
    def follow_up_depth(self) -> int:
        return len(self._follow_up)

    def enqueue_steer(
        self,
        content: list[ContentBlock],
        *,
        provenance: str = "human",
        queued_request_id: str | None = None,
    ) -> int:
        if not content:
            raise ValueError("steer content must be non-empty")
        if len(self._steer) >= self.max_steer:
            raise AdmissionQueueFullError("steer", self.max_steer)
        self._steer.append(
            SteerItem(
                content=list(content),
                provenance=provenance,
                queued_request_id=queued_request_id,
            )
        )
        return len(self._steer) - 1

    def enqueue_follow_up(
        self,
        request_id: str,
        content: list[ContentBlock],
        *,
        provenance: str = "human",
        harness_run_ids: tuple[str, ...] = (),
        harness_job_ids: tuple[str, ...] = (),
    ) -> int:
        if not request_id.strip():
            raise ValueError("follow-up request_id must be non-empty")
        if not content:
            raise ValueError("follow-up content must be non-empty")
        if len(self._follow_up) >= self.max_follow_up:
            raise AdmissionQueueFullError("follow_up", self.max_follow_up)
        self._follow_up.append(
            FollowUpItem(
                request_id=request_id,
                content=list(content),
                provenance=provenance,
                harness_run_ids=harness_run_ids,
                harness_job_ids=harness_job_ids,
            )
        )
        return len(self._follow_up) - 1

    def _follow_up_index(self, request_id: str) -> int | None:
        return next(
            (i for i, item in enumerate(self._follow_up) if item.request_id == request_id),
            None,
        )

    def request_preempt(self) -> None:
        self.preempt_event.set()

    def clear_preempt(self) -> None:
        self.preempt_event.clear()

    def promote_follow_up(self, request_id: str) -> int:
        if not request_id.strip():
            raise ValueError("follow-up request_id must be non-empty")
        if len(self._steer) >= self.max_steer:
            raise AdmissionQueueFullError("steer", self.max_steer)
        index = self._follow_up_index(request_id)
        if index is None:
            raise FollowUpNotFoundError(request_id)
        item = self._follow_up[index]
        del self._follow_up[index]
        self._steer.append(
            SteerItem(
                content=list(item.content),
                provenance="human",
                queued_request_id=item.request_id,
            )
        )
        self.request_preempt()
        return len(self._steer) - 1

    def drop_follow_up(self, request_id: str) -> None:
        if not request_id.strip():
            raise ValueError("follow-up request_id must be non-empty")
        index = self._follow_up_index(request_id)
        if index is not None:
            del self._follow_up[index]
            return
        if request_id in self._draining_ids:
            self._dropped_while_draining.add(request_id)
            return
        raise FollowUpNotFoundError(request_id)

    def pop_steer(self) -> SteerItem | None:
        if not self._steer:
            return None
        return self._steer.popleft()

    def pop_follow_up(self) -> FollowUpItem | None:
        if not self._follow_up:
            return None
        item = self._follow_up.popleft()
        self._draining_ids.add(item.request_id)
        return item

    def requeue_follow_up_front(self, item: FollowUpItem) -> bool:
        self._draining_ids.discard(item.request_id)
        if item.request_id in self._dropped_while_draining:
            self._dropped_while_draining.discard(item.request_id)
            return False
        self._follow_up.appendleft(item)
        return True

    def finish_follow_up_drain(self, request_id: str) -> bool:
        self._draining_ids.discard(request_id)
        if request_id in self._dropped_while_draining:
            self._dropped_while_draining.discard(request_id)
            return False
        return True

    def restore_promoted_steers(self) -> int:
        remaining: deque[SteerItem] = deque()
        promoted: list[FollowUpItem] = []
        while self._steer:
            item = self._steer.popleft()
            if item.queued_request_id:
                promoted.append(
                    FollowUpItem(
                        request_id=item.queued_request_id,
                        content=list(item.content),
                    )
                )
            else:
                remaining.append(item)
        self._steer = remaining
        for follow_up in reversed(promoted):
            self._follow_up.appendleft(follow_up)
        if promoted:
            self.clear_preempt()
        return len(promoted)

    def clear_steer(self) -> None:
        self.restore_promoted_steers()
        self._steer.clear()
        self.clear_preempt()

    def clear_all(self) -> None:
        self._steer.clear()
        self._follow_up.clear()
        self._draining_ids.clear()
        self._dropped_while_draining.clear()
        self.clear_preempt()


def join_text(content: list[ContentBlock]) -> str:
    parts: list[str] = []
    for block in content:
        if isinstance(block, Text) and block.text.strip():
            parts.append(block.text.strip())
    return " ".join(parts).strip()


def preview_text(content: list[ContentBlock], *, limit: int = 200) -> str:
    joined = join_text(content)
    if len(joined) <= limit:
        return joined
    return joined[: limit - 1] + "…"


__all__ = [
    "AdmissionQueueFullError",
    "FollowUpItem",
    "FollowUpNotFoundError",
    "InputAdmission",
    "SteerItem",
    "join_text",
    "preview_text",
]
