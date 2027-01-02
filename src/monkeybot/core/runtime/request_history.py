from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from typing import Any, cast

from monkeybot.core.llm.provider import Message
from monkeybot.core.logging_utils import kv
from monkeybot.core.persistence.backends import ArchivedRow, HistoryStore
from monkeybot.core.persistence.row_ids import new_row_id
from monkeybot.core.persistence.thread_summary import ChatThreadSummary
from monkeybot.core.types.content_blocks import ContentBlock

logger = logging.getLogger(__name__)


def _normalize(message: Message) -> Message:
    blocks = [ContentBlock.from_dict(block.to_dict()) for block in message.content]
    return Message(role=message.role, content=blocks, row_id=message.row_id or new_row_id())


def _copy_rows(rows: list[Message]) -> list[Message]:
    return [replace(row, content=list(row.content)) for row in rows]


def _same_newest(message: Message, stored: str) -> bool:
    try:
        parsed = json.loads(stored)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    return bool(parsed == [block.to_dict() for block in message.content])


class RequestHistory:
    def __init__(self, inner: HistoryStore, thread_id: str) -> None:
        self._inner = inner
        self._thread_id = thread_id
        self._rows: list[Message] | None = None
        self._version: int | None = None
        lock_fn = getattr(inner, "thread_write_lock", None)
        self._lock: asyncio.Lock = lock_fn(thread_id) if callable(lock_fn) else asyncio.Lock()
        self._has_version = callable(getattr(inner, "thread_version", None))
        self._can_probe = callable(getattr(inner, "last_row", None))
        if callable(getattr(inner, "append_with_outbox", None)):
            self.append_with_outbox = self._append_with_outbox

    @classmethod
    def wrap(cls, inner: HistoryStore, *, thread_id: str) -> RequestHistory:
        return cls(inner, thread_id)

    def _tracks(self, thread_id: str) -> bool:
        return (self._has_version or self._can_probe) and thread_id == self._thread_id

    def _current_version(self) -> int:
        return int(cast(Any, self._inner).thread_version(self._thread_id))

    def _drop(self) -> None:
        self._rows = None
        self._version = None

    async def _is_current(self) -> bool:
        assert self._rows is not None
        if self._has_version:
            current_ver = self._current_version()
            current = self._version is not None and current_ver == self._version
            if not current:
                logger.warning(
                    "request history snapshot stale %s",
                    kv(
                        thread_id=self._thread_id,
                        snapshot_rows=len(self._rows),
                        snapshot_version=self._version,
                        store_version=current_ver,
                    ),
                )
            return current
        probed = await self._inner.last_row(self._thread_id)
        rows = self._rows
        if probed is None:
            current = not rows
            store_rows = 0
        else:
            store_rows, content = probed
            current = store_rows == len(rows) and bool(rows) and _same_newest(rows[-1], content)
        if not current:
            logger.warning(
                "request history snapshot stale %s",
                kv(
                    thread_id=self._thread_id,
                    snapshot_rows=len(rows),
                    store_rows=store_rows,
                ),
            )
        return current

    async def _fill(self) -> list[Message]:
        ver = self._current_version() if self._has_version else None
        rows = await self._inner.load(self._thread_id)
        self._rows = rows
        self._version = ver
        return _copy_rows(rows)

    async def load(self, thread_id: str, limit: int | None = None) -> list[Message]:
        async with self._lock:
            if not self._tracks(thread_id) or limit is not None:
                return await self._inner.load(thread_id, limit)
            if self._rows is None:
                return await self._fill()
            if await self._is_current():
                return _copy_rows(self._rows)
            return await self._fill()

    async def _commit(
        self,
        thread_id: str,
        write: Callable[[], Awaitable[None]],
        remember: Callable[[], None] | None,
    ) -> None:
        try:
            await write()
        except BaseException:
            if thread_id == self._thread_id:
                self._drop()
            raise
        if remember is not None:
            remember()

    async def _append_tracked(
        self,
        thread_id: str,
        normalized: Message,
        write: Callable[[], Awaitable[None]],
    ) -> None:
        before = self._current_version() if self._has_version else None

        def remember() -> None:
            if not self._has_version:
                if self._rows is not None:
                    self._rows.append(normalized)
                return
            assert before is not None
            after = self._current_version()
            if after == before:
                return
            if after == before + 1 and self._rows is not None and self._version == before:
                self._rows.append(normalized)
                self._version = after
            else:
                self._drop()

        await self._commit(thread_id, write, remember)

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        async with self._lock:
            if not self._tracks(thread_id):
                await self._commit(
                    thread_id,
                    lambda: self._inner.append(
                        thread_id, message, turn_id=turn_id, message_id=message_id
                    ),
                    None,
                )
                return
            normalized = _normalize(message)
            await self._append_tracked(
                thread_id,
                normalized,
                lambda: self._inner.append(
                    thread_id, normalized, turn_id=turn_id, message_id=message_id
                ),
            )

    async def _append_with_outbox(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str,
        message_id: str,
        outbox: dict[str, Any],
    ) -> None:
        async with self._lock:
            store = cast(Any, self._inner)
            if not self._tracks(thread_id):
                await self._commit(
                    thread_id,
                    lambda: store.append_with_outbox(
                        thread_id,
                        message,
                        turn_id=turn_id,
                        message_id=message_id,
                        outbox=outbox,
                    ),
                    None,
                )
                return
            normalized = _normalize(message)
            await self._append_tracked(
                thread_id,
                normalized,
                lambda: store.append_with_outbox(
                    thread_id,
                    normalized,
                    turn_id=turn_id,
                    message_id=message_id,
                    outbox=outbox,
                ),
            )

    async def reset(self, thread_id: str, messages: list[Message]) -> None:
        async with self._lock:
            if not self._tracks(thread_id):
                await self._commit(
                    thread_id,
                    lambda: self._inner.reset(thread_id, messages),
                    None,
                )
                return
            normalized = [_normalize(message) for message in messages]

            def remember() -> None:
                self._rows = normalized
                self._version = self._current_version() if self._has_version else None

            await self._commit(
                thread_id,
                lambda: self._inner.reset(thread_id, normalized),
                remember,
            )

    async def reset_archiving(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        reason: str,
        summary_row_id: str | None,
    ) -> int:
        archive = getattr(self._inner, "reset_archiving", None)
        async with self._lock:
            if not self._tracks(thread_id):
                if not callable(archive):
                    logger.warning(
                        "history store has no archive; dropped rows will not be recoverable %s",
                        kv(thread_id=thread_id, reason=reason),
                    )
                    await self._inner.reset(thread_id, messages)
                    return 0
                archived: int = await archive(
                    thread_id,
                    messages,
                    reason=reason,
                    summary_row_id=summary_row_id,
                )
                return archived
            normalized = [_normalize(message) for message in messages]
            try:
                if not callable(archive):
                    logger.warning(
                        "history store has no archive; dropped rows will not be recoverable %s",
                        kv(thread_id=thread_id, reason=reason),
                    )
                    await self._inner.reset(thread_id, normalized)
                    archived = 0
                else:
                    archived = await archive(
                        thread_id,
                        normalized,
                        reason=reason,
                        summary_row_id=summary_row_id,
                    )
            except BaseException:
                self._drop()
                raise
            self._rows = normalized
            self._version = self._current_version() if self._has_version else None
            return archived

    async def load_archive(self, thread_id: str) -> list[ArchivedRow]:
        return await self._inner.load_archive(thread_id)

    async def delete_archive(self, thread_id: str) -> int:
        return await self._inner.delete_archive(thread_id)

    async def delete_rows(self, thread_id: str, row_ids: Collection[str]) -> int:
        async with self._lock:
            if thread_id == self._thread_id:
                self._drop()
            return await self._inner.delete_rows(thread_id, row_ids)

    async def last_row(self, thread_id: str) -> tuple[int, str] | None:
        return await self._inner.last_row(thread_id)

    async def list_threads(self, limit: int = 50) -> list[ChatThreadSummary]:
        return await self._inner.list_threads(limit)
