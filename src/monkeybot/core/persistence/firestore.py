from __future__ import annotations

import asyncio
import builtins
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from google.api_core import exceptions as google_exceptions
from google.cloud import firestore
from google.cloud.firestore import AsyncClient
from google.cloud.firestore_v1.base_query import FieldFilter

from monkeybot.core.llm.provider import Message, Role
from monkeybot.core.llm.usage import (
    Usage,
    UsageBreakdown,
    UsageBucket,
    UsageGranularity,
    UsageSeriesPoint,
    UsageSummary,
)
from monkeybot.core.loop_yield import LoopYield
from monkeybot.core.memory.ids import outbox_id, utc_now_iso
from monkeybot.core.memory.outbox import (
    STATUS_COMMITTED,
    STATUS_DEAD,
    STATUS_PENDING,
    OutboxRow,
    backoff_iso,
    is_permanent_error,
)
from monkeybot.core.persistence.archive import archived_row, kept_row_ids, unmatched_indexes
from monkeybot.core.persistence.backends import ArchivedRow, FirestoreConfig, _ThreadMutationTracker
from monkeybot.core.persistence.branches import (
    BRANCH_COLUMNS,
    ROOT_BRANCH_ID,
    BranchRecord,
    implicit_root,
    record_from_mapping,
)
from monkeybot.core.persistence.durable_runs import (
    SubagentEnvelope,
    SubagentRunRow,
)
from monkeybot.core.persistence.errors import AmbiguousCommitError
from monkeybot.core.persistence.firestore_scheduled_loops import FirestoreScheduledLoopStore
from monkeybot.core.persistence.row_ids import (
    ensure_unique_row_ids,
    loaded_row_id,
    new_row_id,
    row_id_for_insert,
)
from monkeybot.core.persistence.row_meta import (
    RowMeta,
    carry_created_at,
    match_stored,
    stored_text,
)
from monkeybot.core.persistence.scheduled_loops import resolve_now_ms
from monkeybot.core.persistence.thread_summary import (
    ChatThreadSummary,
    is_hidden_thread_id,
    preview_from_content_blob,
)
from monkeybot.core.persistence.usage_buckets import (
    HOUR_BUCKET_MAX_LOOKBACK_MS,
    utc_bucket_key,
)
from monkeybot.core.types.content_blocks import ContentBlock

logger = logging.getLogger(__name__)

_VALID_ROLES: tuple[str, ...] = ("user", "assistant", "system")


def _collection_name(prefix: str, base: str) -> str:
    if not prefix:
        return base
    return f"{prefix}_{base}"


def _memory_outbox_collection(client: AsyncClient, prefix: str) -> Any:
    parent = prefix.strip() or "_default"
    return client.collection(parent).document("outbox").collection("memory_outbox")


def _history_document_id(message_id: str) -> str:
    return "message_" + hashlib.sha256(message_id.encode()).hexdigest()


def _legacy_summary_document_id(thread_id: str) -> str | None:
    if not thread_id or thread_id in {".", ".."} or "/" in thread_id:
        return None
    if len(thread_id.encode("utf-8")) > 1500:
        return None
    return thread_id


async def _await_finished(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


@dataclass(frozen=True)
class _Write:
    kind: str
    ref: Any
    payload: dict[str, Any] | None = None
    option: Any = None
    merge: bool = False


def _stamp(raw: object) -> int | None:
    if raw is None:
        return None
    return _int_value(raw)


def _archive_document_id(source_id: str) -> str:
    return hashlib.sha256(f"archive\0{source_id}".encode()).hexdigest()


def _int_value(raw: object, default: int = 0) -> int:
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    if isinstance(raw, str):
        try:
            return int(raw)
        except ValueError:
            return default
    return default


def _float_value(raw: object, default: float = 0.0) -> float:
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        try:
            return float(raw)
        except ValueError:
            return default
    return default


def _field_int(row: dict[str, object], key: str, default: int = 0) -> int:
    return _int_value(row.get(key, default), default)


def _field_float(row: dict[str, object], key: str, default: float = 0.0) -> float:
    return _float_value(row.get(key, default), default)


_warned_legacy_unscoped_history = False


def _history_row(
    thread_id: str,
    role: str,
    payload: str,
    created_at: int,
    agent_scope: str,
    turn_id: str | None,
    message_id: str | None,
    row_id: str,
) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "role": role,
        "content": payload,
        "created_at": created_at,
        "agent_scope": agent_scope,
        "turn_id": turn_id,
        "message_id": message_id,
        "row_id": row_id,
    }


def _thread_summary_update(
    thread_id: str, created_at: int, payload: str, agent_scope: str
) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "last_message_at": created_at,
        "message_count": firestore.Increment(1),
        "last_content": payload,
        "agent_scope": agent_scope,
    }


def firestore_summary_doc_id(agent_scope: str, thread_id: str) -> str:
    return hashlib.sha256(f"{agent_scope}\x00{thread_id}".encode()).hexdigest()


def _warn_legacy_unscoped_history_possible() -> None:
    global _warned_legacy_unscoped_history
    if _warned_legacy_unscoped_history:
        return
    _warned_legacy_unscoped_history = True
    logger.warning(
        "Firestore conversation_history/threads documents written before "
        "agent_scope existed have no agent_scope field and are not reachable "
        "by this (or any) agent-scoped store's load/list_threads/reset — "
        "Firestore cannot query for a missing field, and this store makes no "
        "attempt to guess it. See docs/migrations/agent-scope-namespacing.md "
        "for the required manual migration."
    )


class FirestoreHistoryStore(_ThreadMutationTracker):
    def __init__(self, client: AsyncClient, prefix: str, agent_scope: str = "") -> None:
        super().__init__()
        self._client = client
        self._prefix = prefix
        self._collection = _collection_name(prefix, "conversation_history")
        self._archive_collection = _collection_name(prefix, "conversation_history_archive")
        self._threads_collection = _collection_name(prefix, "threads")
        self._agent_scope = agent_scope
        self._last_created_at = 0

    def _next_created_at(self) -> int:
        self._last_created_at = max(int(time.time() * 1000), self._last_created_at + 1)
        return self._last_created_at

    def _summary_doc_id(self, thread_id: str) -> str:
        return firestore_summary_doc_id(self._agent_scope, thread_id)

    async def _upsert_thread_summary(
        self,
        thread_id: str,
        *,
        created_at: int,
        content: str,
    ) -> None:
        thread_ref = self._client.collection(self._threads_collection).document(
            self._summary_doc_id(thread_id)
        )
        await thread_ref.set(
            _thread_summary_update(thread_id, created_at, content, self._agent_scope),
            merge=True,
        )

    def _summary_ref(self, thread_id: str) -> Any:
        return self._client.collection(self._threads_collection).document(
            self._summary_doc_id(thread_id)
        )

    async def _delete_thread_summary(self, thread_id: str, legacy: _Write | None = None) -> None:
        if legacy is None:
            legacy = await self._legacy_summary_op(thread_id)
        ops = [_Write("delete", self._summary_ref(thread_id))]
        if legacy is not None:
            ops.append(legacy)
        await self._commit_writes(ops)

    async def _unique_row_id(self, thread_id: str, message: Message) -> str:
        if not message.row_id:
            return new_row_id()
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("thread_id", "==", thread_id))
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
            .where(filter=FieldFilter("row_id", "==", message.row_id))
            .limit(1)
        )
        async for _doc in query.stream():
            return new_row_id()
        return message.row_id

    async def append(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        role = message.role
        if role not in _VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")
        payload = json.dumps(
            [b.to_dict() for b in message.content],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        created_at = self._next_created_at()
        row_id = await self._unique_row_id(thread_id, message)
        history_data = _history_row(
            thread_id,
            role,
            payload,
            created_at,
            self._agent_scope,
            turn_id,
            message_id,
            row_id,
        )
        is_hidden = is_hidden_thread_id(thread_id)
        if not message_id:
            batch = self._client.batch()
            batch.set(self._client.collection(self._collection).document(), history_data)
            if not is_hidden:
                batch.set(
                    self._summary_ref(thread_id),
                    _thread_summary_update(thread_id, created_at, payload, self._agent_scope),
                    merge=True,
                )
            await batch.commit()
            self._bump_thread_version(thread_id)
            return

        legacy_task = asyncio.create_task(self._message_id_taken(message_id))
        hist_ref = self._client.collection(self._collection).document(
            _history_document_id(message_id)
        )
        summary_fields = _thread_summary_update(thread_id, created_at, payload, self._agent_scope)
        wrote: list[bool] = [False]

        async def _append_body(txn: firestore.AsyncTransaction) -> None:
            wrote[0] = False
            snapshot = await hist_ref.get(transaction=txn)
            if snapshot.exists or await legacy_task:
                return
            txn.set(hist_ref, history_data)
            if not is_hidden:
                txn.set(self._summary_ref(thread_id), summary_fields, merge=True)
            wrote[0] = True

        append_txn = cast(
            Callable[[firestore.AsyncTransaction], Awaitable[None]],
            firestore.async_transactional(_append_body),
        )
        try:
            await append_txn(self._client.transaction())
        finally:
            await _await_finished(legacy_task)
        if wrote[0]:
            self._bump_thread_version(thread_id)

    async def append_with_outbox(
        self,
        thread_id: str,
        message: Message,
        *,
        turn_id: str,
        message_id: str,
        outbox: dict[str, Any],
    ) -> None:
        role = message.role
        if role not in _VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")
        payload = json.dumps(
            [b.to_dict() for b in message.content],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        created_at = self._next_created_at()
        outbox_row_id = outbox_id(
            agent_id=str(outbox.get("agent_id") or ""),
            thread_id=str(outbox.get("thread_id") or thread_id),
            message_id=str(outbox.get("message_id") or message_id),
            role=str(outbox.get("role") or role),
        )
        row_id = await self._unique_row_id(thread_id, message)
        history_data = _history_row(
            thread_id,
            role,
            payload,
            created_at,
            self._agent_scope,
            turn_id,
            message_id,
            row_id,
        )
        outbox_data = {
            "id": outbox_row_id,
            "agent_id": str(outbox.get("agent_id") or ""),
            "thread_id": thread_id,
            "turn_id": turn_id,
            "message_id": message_id,
            "role": role,
            "content": outbox.get("content"),
            "workspace_id": outbox.get("workspace_id"),
            "wing": outbox.get("wing") or "main",
            "room": outbox.get("room") or "conversation",
            "created_at": outbox.get("created_at") or utc_now_iso(),
            "status": "pending",
            "attempts": 0,
            "next_attempt_at": None,
            "last_error": None,
            "traceparent": outbox.get("traceparent"),
            "lease_owner": None,
            "lease_expires_at": None,
            "palace_id": str(outbox.get("palace_id") or ""),
        }
        legacy_task = asyncio.create_task(self._message_id_taken(message_id))
        hist_ref = self._client.collection(self._collection).document(
            _history_document_id(message_id)
        )
        summary_fields = _thread_summary_update(thread_id, created_at, payload, self._agent_scope)
        outbox_ref = _memory_outbox_collection(self._client, self._prefix).document(outbox_row_id)
        is_hidden = is_hidden_thread_id(thread_id)

        wrote: list[bool] = [False]

        async def _append_body(txn: firestore.AsyncTransaction) -> None:
            wrote[0] = False
            snaps = await self._transaction_snapshots(txn, [hist_ref, outbox_ref])
            history_snapshot = snaps[hist_ref.path]
            outbox_snapshot = snaps[outbox_ref.path]
            if not await legacy_task and not history_snapshot.exists:
                txn.set(hist_ref, history_data)
                if not is_hidden:
                    txn.set(self._summary_ref(thread_id), summary_fields, merge=True)
                wrote[0] = True
            if not outbox_snapshot.exists:
                txn.set(outbox_ref, outbox_data)

        append_txn = cast(
            Callable[[firestore.AsyncTransaction], Awaitable[None]],
            firestore.async_transactional(_append_body),
        )
        try:
            try:
                await append_txn(self._client.transaction())
            except (
                TimeoutError,
                OSError,
                ConnectionError,
                google_exceptions.DeadlineExceeded,
                google_exceptions.ServiceUnavailable,
                google_exceptions.InternalServerError,
                google_exceptions.Aborted,
                google_exceptions.Unknown,
            ) as extra:
                raise AmbiguousCommitError(str(extra)) from extra
        finally:
            await _await_finished(legacy_task)
        if wrote[0]:
            self._bump_thread_version(thread_id)

    async def load(self, thread_id: str, limit: int | None = None) -> list[Message]:
        if limit is not None:
            query = (
                self._client.collection(self._collection)
                .where(filter=FieldFilter("thread_id", "==", thread_id))
                .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
                .order_by("created_at", direction=firestore.Query.DESCENDING)
                .limit(limit)
            )
            rows = [doc async for doc in query.stream()]
            rows_chrono = list(reversed(rows))
        else:
            query = (
                self._client.collection(self._collection)
                .where(filter=FieldFilter("thread_id", "==", thread_id))
                .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
                .order_by("created_at", direction=firestore.Query.ASCENDING)
            )
            rows = [doc async for doc in query.stream()]
            rows_chrono = list(rows)
        pace = LoopYield()
        out: list[Message] = []
        for doc in rows_chrono:
            data = doc.to_dict() or {}
            doc_id = doc.id
            role = str(data.get("role", ""))
            content_blob = str(data.get("content", ""))
            try:
                raw = json.loads(content_blob)
                if not isinstance(raw, list):
                    raise ValueError("stored content must be a JSON array")
                blocks = [ContentBlock.from_dict(b) for b in raw]
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                logger.error(
                    "Skipping unparseable history row id=%s thread_id=%s: %s",
                    doc_id,
                    thread_id,
                    exc,
                    exc_info=True,
                )
                await pace.tick()
                continue
            if role not in _VALID_ROLES:
                logger.error(
                    "Skipping history row id=%s thread_id=%s with invalid role=%r",
                    doc_id,
                    thread_id,
                    role,
                )
                await pace.tick()
                continue
            out.append(
                Message(
                    role=cast(Role, role),
                    content=blocks,
                    row_id=loaded_row_id(data.get("row_id"), doc_id),
                )
            )
            await pace.tick()
        return out

    async def last_row(self, thread_id: str) -> tuple[int, str] | None:
        base: Any = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("thread_id", "==", thread_id))
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
        )
        latest = base.order_by("created_at", direction=firestore.Query.DESCENDING).limit(1)

        async def newest() -> str | None:
            async for doc in latest.stream():
                return str((doc.to_dict() or {}).get("content") or "")
            return None

        async def counted() -> int:
            result = await base.count().get()
            return int(result[0][0].value)

        content, count = await asyncio.gather(newest(), counted())
        if content is None:
            return None
        return count, content

    async def _message_id_taken(self, message_id: str) -> bool:
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("message_id", "==", message_id))
            .limit(1)
        )
        async for _doc in query.stream():
            return True
        return False

    async def _transaction_snapshots(
        self, txn: firestore.AsyncTransaction, refs: list[Any]
    ) -> dict[str, Any]:
        found: dict[str, Any] = {}
        async for snap in self._client.get_all(refs, transaction=txn):
            found[snap.reference.path] = snap
        missing = [ref.path for ref in refs if ref.path not in found]
        if missing:
            raise RuntimeError(f"firestore batch get omitted {missing}")
        return found

    async def _stored_docs(self, thread_id: str) -> list[Any]:
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("thread_id", "==", thread_id))
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
            .order_by("created_at", direction=firestore.Query.ASCENDING)
        )
        return [doc async for doc in query.stream()]

    async def _legacy_summary_op(self, thread_id: str) -> _Write | None:
        raw_id = _legacy_summary_document_id(thread_id)
        if raw_id is None or raw_id == self._summary_doc_id(thread_id):
            return None
        ref = self._client.collection(self._threads_collection).document(raw_id)
        snap = await ref.get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        if data.get("agent_scope") != self._agent_scope:
            return None
        option = None
        if snap.update_time is not None:
            option = self._client.write_option(last_update_time=snap.update_time)
        return _Write("delete", ref, option=option)

    async def reset(self, thread_id: str, messages: list[Message]) -> None:
        docs, legacy = await asyncio.gather(
            self._stored_docs(thread_id),
            self._legacy_summary_op(thread_id),
        )
        await self._apply_rewrite(thread_id, messages, docs, [], legacy)

    def _plan_live_writes(
        self, thread_id: str, messages: list[Message], stored_docs: list[Any]
    ) -> tuple[list[_Write], list[_Write], list[dict[str, Any]]]:
        stored: list[tuple[str, RowMeta]] = []
        for doc in stored_docs:
            data = doc.to_dict() or {}
            stored.append(
                (
                    loaded_row_id(data.get("row_id"), doc.id),
                    RowMeta(
                        created_at=_stamp(data.get("created_at")),
                        turn_id=stored_text(data.get("turn_id")),
                        message_id=stored_text(data.get("message_id")),
                    ),
                )
            )
        matched = match_stored(messages, stored)
        unique_messages = ensure_unique_row_ids(messages)
        now_ms = int(time.time() * 1000)
        stamps = carry_created_at(
            [stored[index][1].created_at if index is not None else None for index in matched],
            now_ms=now_ms,
            step=1,
        )
        if stamps:
            self._last_created_at = max(self._last_created_at, stamps[-1])

        history = self._client.collection(self._collection)
        mutations: list[_Write] = []
        summary_rows: list[dict[str, Any]] = []
        for message, index, created_at in zip(unique_messages, matched, stamps, strict=True):
            payload = json.dumps(
                [block.to_dict() for block in message.content],
                separators=(",", ":"),
                ensure_ascii=False,
            )
            summary_rows.append({"created_at": created_at, "content": payload})
            if index is None:
                mutations.append(
                    _Write(
                        "set",
                        history.document(),
                        _history_row(
                            thread_id,
                            message.role,
                            payload,
                            created_at,
                            self._agent_scope,
                            None,
                            None,
                            row_id_for_insert(message),
                        ),
                    )
                )
                continue
            data = stored_docs[index].to_dict() or {}
            updates: dict[str, Any] = {}
            if str(data.get("role") or "") != message.role:
                updates["role"] = message.role
            if str(data.get("content") or "") != payload:
                updates["content"] = payload
            if _stamp(data.get("created_at")) != created_at:
                updates["created_at"] = created_at
            if stored_text(data.get("row_id")) != message.row_id:
                updates["row_id"] = row_id_for_insert(message)
            if updates:
                mutations.append(_Write("update", stored_docs[index].reference, updates))

        used = {index for index in matched if index is not None}
        deletions = [
            _Write("delete", doc.reference)
            for index, doc in enumerate(stored_docs)
            if index not in used
        ]
        return mutations, deletions, summary_rows

    def _summary_writes(self, thread_id: str, rows: list[dict[str, Any]]) -> list[_Write]:
        if not rows or is_hidden_thread_id(thread_id):
            return [_Write("delete", self._summary_ref(thread_id))]
        last = rows[-1]
        return [
            _Write(
                "set",
                self._summary_ref(thread_id),
                {
                    "thread_id": thread_id,
                    "last_message_at": int(last.get("created_at") or 0),
                    "message_count": len(rows),
                    "last_content": str(last.get("content") or ""),
                    "agent_scope": self._agent_scope,
                },
            )
        ]

    async def _apply_rewrite(
        self,
        thread_id: str,
        messages: list[Message],
        docs: list[Any],
        archive: list[_Write],
        legacy: _Write | None,
    ) -> None:
        mutations, deletions, summary_rows = self._plan_live_writes(thread_id, messages, docs)
        tail = self._summary_writes(thread_id, summary_rows if messages else [])
        if legacy is not None:
            tail.append(legacy)
        staged = archive + mutations + deletions + tail
        if len(staged) <= _FIRESTORE_BATCH_LIMIT:
            await self._commit_writes(staged)
            self._bump_thread_version(thread_id)
            return
        await self._commit_writes(archive)
        await self._commit_writes(mutations)
        await self._commit_writes(deletions)
        await self._commit_writes(tail)
        self._bump_thread_version(thread_id)

    async def _commit_writes(self, ops: list[_Write]) -> None:
        for start in range(0, len(ops), _FIRESTORE_BATCH_LIMIT):
            chunk = ops[start : start + _FIRESTORE_BATCH_LIMIT]
            batch = self._client.batch()
            for op in chunk:
                if op.kind == "set":
                    batch.set(op.ref, op.payload or {}, merge=op.merge)
                elif op.kind == "update":
                    batch.update(op.ref, op.payload or {})
                elif op.option is None:
                    batch.delete(op.ref)
                else:
                    batch.delete(op.ref, option=op.option)
            await batch.commit()

    async def reset_archiving(
        self,
        thread_id: str,
        messages: list[Message],
        *,
        reason: str,
        summary_row_id: str | None,
    ) -> int:
        docs, legacy = await asyncio.gather(
            self._stored_docs(thread_id),
            self._legacy_summary_op(thread_id),
        )
        archive = self._archive_writes(
            thread_id,
            messages,
            docs,
            archive_id=uuid.uuid4().hex,
            summary_row_id=summary_row_id,
            reason=reason,
            archived_at=int(time.time() * 1000),
        )
        await self._apply_rewrite(thread_id, messages, docs, archive, legacy)
        return len(archive)

    def _archive_writes(
        self,
        thread_id: str,
        messages: list[Message],
        docs: list[Any],
        *,
        archive_id: str,
        summary_row_id: str | None,
        reason: str,
        archived_at: int,
    ) -> list[_Write]:
        stored_ids = [loaded_row_id((doc.to_dict() or {}).get("row_id"), doc.id) for doc in docs]
        dropped = unmatched_indexes(stored_ids, kept_row_ids(messages))
        writes: list[_Write] = []
        for position in dropped:
            doc = docs[position]
            data = doc.to_dict() or {}
            payload: dict[str, Any] = {
                "thread_id": thread_id,
                "agent_scope": self._agent_scope,
                "role": str(data.get("role") or ""),
                "content": str(data.get("content") or ""),
                "created_at": _int_value(data.get("created_at")),
                "row_id": stored_ids[position],
                "archive_id": archive_id,
                "reason": reason,
                "position": position,
                "archived_at": archived_at,
            }
            turn_id = data.get("turn_id")
            message_id = data.get("message_id")
            if isinstance(turn_id, str):
                payload["turn_id"] = turn_id
            if isinstance(message_id, str):
                payload["message_id"] = message_id
            if summary_row_id is not None:
                payload["summary_row_id"] = summary_row_id
            writes.append(
                _Write(
                    "set",
                    self._client.collection(self._archive_collection).document(
                        _archive_document_id(doc.id)
                    ),
                    payload,
                )
            )
        return writes

    async def load_archive(self, thread_id: str) -> list[ArchivedRow]:
        query = (
            self._client.collection(self._archive_collection)
            .where(filter=FieldFilter("thread_id", "==", thread_id))
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
        )
        found: list[ArchivedRow] = []
        async for doc in query.stream():
            data = doc.to_dict() or {}
            try:
                found.append(
                    archived_row(
                        role=str(data.get("role") or ""),
                        content_blob=str(data.get("content") or ""),
                        row_id=str(data.get("row_id") or ""),
                        created_at=_int_value(data.get("created_at")),
                        turn_id=data.get("turn_id")
                        if isinstance(data.get("turn_id"), str)
                        else None,
                        message_id=(
                            data.get("message_id")
                            if isinstance(data.get("message_id"), str)
                            else None
                        ),
                        archive_id=str(data.get("archive_id") or ""),
                        summary_row_id=(
                            data.get("summary_row_id")
                            if isinstance(data.get("summary_row_id"), str)
                            else None
                        ),
                        reason=str(data.get("reason") or ""),
                        position=_int_value(data.get("position")),
                        archived_at=_int_value(data.get("archived_at")),
                    )
                )
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                raise ValueError(f"archive row {doc.id} unparseable: {exc}") from exc
        found.sort(key=lambda row: (row.archived_at, row.archive_id, row.position))
        return found

    async def delete_archive(self, thread_id: str) -> int:
        query = (
            self._client.collection(self._archive_collection)
            .where(filter=FieldFilter("thread_id", "==", thread_id))
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
        )
        batch = self._client.batch()
        pending = 0
        deleted = 0
        async for doc in query.stream():
            batch.delete(doc.reference)
            pending += 1
            deleted += 1
            if pending >= _FIRESTORE_BATCH_LIMIT:
                await batch.commit()
                batch = self._client.batch()
                pending = 0
        if pending:
            await batch.commit()
        return deleted

    async def delete_rows(self, thread_id: str, row_ids: Collection[str]) -> int:
        targets = set(row_ids)
        if not targets:
            return 0
        legacy_task = asyncio.create_task(self._legacy_summary_op(thread_id))
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("thread_id", "==", thread_id))
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
            .order_by("created_at", direction=firestore.Query.ASCENDING)
        )
        kept: list[dict[str, Any]] = []
        batch = self._client.batch()
        pending = 0
        deleted = 0
        try:
            async for doc in query.stream():
                data = doc.to_dict() or {}
                if loaded_row_id(data.get("row_id"), doc.id) not in targets:
                    kept.append(data)
                    continue
                batch.delete(doc.reference)
                pending += 1
                deleted += 1
                if pending >= _FIRESTORE_BATCH_LIMIT:
                    await batch.commit()
                    batch = self._client.batch()
                    pending = 0
            if pending:
                await batch.commit()
        except BaseException:
            await _await_finished(legacy_task)
            raise
        legacy = await legacy_task
        if deleted and not is_hidden_thread_id(thread_id):
            await self._refresh_thread_summary(thread_id, kept, legacy)
        if deleted:
            self._bump_thread_version(thread_id)
        return deleted

    async def _refresh_thread_summary(
        self,
        thread_id: str,
        rows: list[dict[str, Any]],
        legacy: _Write | None = None,
    ) -> None:
        if not rows:
            await self._delete_thread_summary(thread_id, legacy)
            return
        ops = self._summary_writes(thread_id, rows)
        if legacy is not None:
            ops.append(legacy)
        await self._commit_writes(ops)

    async def list_threads(self, limit: int = 50) -> list[ChatThreadSummary]:
        cap = max(1, min(limit, 200))
        out: list[ChatThreadSummary] = []
        seen: set[str] = set()
        cursor: Any = None
        while len(out) < cap:
            query = (
                self._client.collection(self._threads_collection)
                .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
                .order_by("last_message_at", direction=firestore.Query.DESCENDING)
            )
            if cursor is not None:
                query = query.start_after(cursor)
            docs = [doc async for doc in query.limit(cap).stream()]
            if not docs:
                break
            for doc in docs:
                data = doc.to_dict() or {}
                thread_id = str(data.get("thread_id") or doc.id)
                if is_hidden_thread_id(thread_id) or thread_id in seen:
                    continue
                seen.add(thread_id)
                preview = preview_from_content_blob(str(data.get("last_content", "")))
                out.append(
                    ChatThreadSummary(
                        thread_id=thread_id,
                        last_message_at=_field_int(data, "last_message_at"),
                        message_count=_field_int(data, "message_count"),
                        preview=preview or "(empty)",
                    )
                )
                if len(out) >= cap:
                    break
            cursor = docs[-1]
            if len(docs) < cap:
                break
        return out


def _utc_day_start_ms(ts_ms: int) -> int:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
    midnight = datetime(dt.year, dt.month, dt.day, tzinfo=UTC)
    return int(midnight.timestamp() * 1000)


def _daily_rollup_doc_id(day: str, model: str) -> str:
    digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:16]
    return f"{day}__{digest}"


class FirestoreUsageStore:
    def __init__(self, client: AsyncClient, prefix: str) -> None:
        self._client = client
        self._collection = _collection_name(prefix, "turn_usage")
        self._daily_collection = _collection_name(prefix, "turn_usage_daily")

    async def record(
        self,
        thread_id: str,
        model: str,
        usage: Usage,
        run_id: str | None = None,
        *,
        context_json: str | None = None,
        provider: str = "",
    ) -> None:
        now_ms = int(time.time() * 1000)
        day = utc_bucket_key(now_ms, "day")
        day_start_ms = _utc_day_start_ms(now_ms)
        model_key = model or "unknown"
        raw_ref = self._client.collection(self._collection).document()
        rollup_ref = self._client.collection(self._daily_collection).document(
            _daily_rollup_doc_id(day, model_key)
        )
        batch = self._client.batch()
        batch.set(
            raw_ref,
            {
                "thread_id": thread_id,
                "run_id": run_id,
                "model": model,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cached_tokens": usage.cached_tokens,
                "cost_usd": usage.cost_usd,
                "duration_ms": usage.duration_ms,
                "created_at": now_ms,
                "context_json": context_json,
                "estimated_prompt_tokens": usage.estimated_prompt_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_creation_tokens": usage.cache_creation_tokens,
                "provider": provider,
            },
        )
        batch.set(
            rollup_ref,
            {
                "day": day,
                "day_start_ms": day_start_ms,
                "model": model_key,
                "turns": firestore.Increment(1),
                "input_tokens": firestore.Increment(usage.input_tokens),
                "output_tokens": firestore.Increment(usage.output_tokens),
                "cached_tokens": firestore.Increment(usage.cached_tokens),
                "cache_read_tokens": firestore.Increment(usage.cache_read_tokens),
                "cache_creation_tokens": firestore.Increment(usage.cache_creation_tokens),
                "cost_usd": firestore.Increment(usage.cost_usd),
                "updated_at": now_ms,
            },
            merge=True,
        )
        await batch.commit()

    def _base_usage_query(
        self,
        thread_id: str | None,
        since_ms: int | None,
        *,
        until_ms: int | None = None,
    ) -> Any:
        query: Any = self._client.collection(self._collection)
        if thread_id is not None:
            query = query.where(filter=FieldFilter("thread_id", "==", thread_id))
        if since_ms is not None:
            query = query.where(filter=FieldFilter("created_at", ">=", since_ms))
        if until_ms is not None:
            query = query.where(filter=FieldFilter("created_at", "<", until_ms))
        return query

    async def _fetch_usage_rows(
        self,
        thread_id: str | None,
        since_ms: int | None,
        *,
        until_ms: int | None = None,
    ) -> list[dict[str, object]]:
        query = self._base_usage_query(thread_id, since_ms, until_ms=until_ms)
        rows: list[dict[str, object]] = []
        async for doc in query.stream():
            data = doc.to_dict() or {}
            rows.append(data)
        return rows

    async def _fetch_daily_rollups(self, since_day_ms: int | None) -> list[dict[str, object]]:
        query: Any = self._client.collection(self._daily_collection)
        if since_day_ms is not None:
            query = query.where(filter=FieldFilter("day_start_ms", ">=", since_day_ms))
        rows: list[dict[str, object]] = []
        async for doc in query.stream():
            rows.append(doc.to_dict() or {})
        return rows

    async def summary(
        self,
        thread_id: str | None = None,
        since_ms: int | None = None,
    ) -> UsageSummary:
        base = self._base_usage_query(thread_id, since_ms)
        agg_query = (
            base.count(alias="turns")
            .sum("input_tokens", alias="input_tokens")
            .sum("output_tokens", alias="output_tokens")
            .sum("cached_tokens", alias="cached_tokens")
            .sum("cost_usd", alias="cost_usd")
            .sum("cache_read_tokens", alias="cache_read_tokens")
            .sum("cache_creation_tokens", alias="cache_creation_tokens")
        )
        agg_rows = await agg_query.get()
        values: dict[str, Any] = {}
        if agg_rows and agg_rows[0]:
            for item in agg_rows[0]:
                values[str(item.alias)] = item.value
        turns = int(values.get("turns") or 0)
        if turns <= 0:
            return UsageSummary(
                turns=0,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
                cost_usd=0.0,
                period_start_ms=None,
                period_end_ms=None,
                last_prompt_tokens=0,
                last_estimated_prompt_tokens=0,
                cache_read_tokens=0,
                cache_creation_tokens=0,
            )

        period_start_ms: int | None = None
        period_end_ms: int | None = None
        last_pt = 0
        last_est = 0
        earliest_query = base.order_by("created_at", direction=firestore.Query.ASCENDING).limit(1)
        async for doc in earliest_query.stream():
            period_start_ms = _field_int(doc.to_dict() or {}, "created_at")
            break
        latest_query = base.order_by("created_at", direction=firestore.Query.DESCENDING).limit(1)
        async for doc in latest_query.stream():
            latest = doc.to_dict() or {}
            period_end_ms = _field_int(latest, "created_at")
            if thread_id is not None:
                last_pt = _field_int(latest, "input_tokens")
                last_est = _field_int(latest, "estimated_prompt_tokens")
            break

        return UsageSummary(
            turns=turns,
            input_tokens=int(values.get("input_tokens") or 0),
            output_tokens=int(values.get("output_tokens") or 0),
            cached_tokens=int(values.get("cached_tokens") or 0),
            cost_usd=float(values.get("cost_usd") or 0.0),
            period_start_ms=period_start_ms,
            period_end_ms=period_end_ms,
            last_prompt_tokens=last_pt,
            last_estimated_prompt_tokens=last_est,
            cache_read_tokens=int(values.get("cache_read_tokens") or 0),
            cache_creation_tokens=int(values.get("cache_creation_tokens") or 0),
        )

    async def breakdown(
        self,
        since_ms: int | None = None,
        *,
        bucket: UsageGranularity = "day",
    ) -> UsageBreakdown:
        by_model_map: dict[str, list[dict[str, object]]] = {}
        by_day_map: dict[str, list[dict[str, object]]] = {}
        series_map: dict[tuple[str, str], list[dict[str, object]]] = {}

        def _add_entry(
            *,
            model: str,
            day: str,
            bkey: str,
            entry: dict[str, object],
        ) -> None:
            by_model_map.setdefault(model, []).append(entry)
            by_day_map.setdefault(day, []).append(entry)
            series_map.setdefault((bkey, model), []).append(entry)

        if bucket == "hour":
            bounded_since = (
                since_ms
                if since_ms is not None
                else int(time.time() * 1000) - HOUR_BUCKET_MAX_LOOKBACK_MS
            )
            rows = await self._fetch_usage_rows(None, bounded_since)
            for row in rows:
                model = str(row.get("model") or "unknown")
                created_at = _field_int(row, "created_at")
                entry: dict[str, object] = {
                    "turns": 1,
                    "input_tokens": _field_int(row, "input_tokens"),
                    "output_tokens": _field_int(row, "output_tokens"),
                    "cost_usd": _field_float(row, "cost_usd"),
                }
                _add_entry(
                    model=model,
                    day=utc_bucket_key(created_at, "day"),
                    bkey=utc_bucket_key(created_at, "hour"),
                    entry=entry,
                )
        else:
            since_day_ms: int | None = None
            if since_ms is not None:
                day_start = _utc_day_start_ms(since_ms)
                if since_ms > day_start:
                    next_day_ms = day_start + 86_400_000
                    partial_rows = await self._fetch_usage_rows(
                        None, since_ms, until_ms=next_day_ms
                    )
                    for row in partial_rows:
                        model = str(row.get("model") or "unknown")
                        created_at = _field_int(row, "created_at")
                        partial_entry: dict[str, object] = {
                            "turns": 1,
                            "input_tokens": _field_int(row, "input_tokens"),
                            "output_tokens": _field_int(row, "output_tokens"),
                            "cost_usd": _field_float(row, "cost_usd"),
                        }
                        _add_entry(
                            model=model,
                            day=utc_bucket_key(created_at, "day"),
                            bkey=utc_bucket_key(created_at, bucket),
                            entry=partial_entry,
                        )
                    since_day_ms = next_day_ms
                else:
                    since_day_ms = day_start
            rollups = await self._fetch_daily_rollups(since_day_ms)
            for doc in rollups:
                model = str(doc.get("model") or "unknown")
                day = str(doc.get("day") or "")
                day_start_val = _field_int(doc, "day_start_ms")
                if not day and day_start_val:
                    day = utc_bucket_key(day_start_val, "day")
                bkey = utc_bucket_key(day_start_val, bucket) if day_start_val else day
                rollup_entry: dict[str, object] = {
                    "turns": _field_int(doc, "turns"),
                    "input_tokens": _field_int(doc, "input_tokens"),
                    "output_tokens": _field_int(doc, "output_tokens"),
                    "cost_usd": _field_float(doc, "cost_usd"),
                }
                _add_entry(model=model, day=day, bkey=bkey, entry=rollup_entry)

        if not by_model_map:
            return UsageBreakdown(by_model=[], by_day=[], by_bucket_model=[])

        def _bucket(key: str, group: list[dict[str, object]]) -> UsageBucket:
            return UsageBucket(
                key=key,
                turns=sum(_field_int(r, "turns") for r in group),
                input_tokens=sum(_field_int(r, "input_tokens") for r in group),
                output_tokens=sum(_field_int(r, "output_tokens") for r in group),
                cost_usd=sum(_field_float(r, "cost_usd") for r in group),
            )

        def _series_point(
            bkey: str, model: str, group: list[dict[str, object]]
        ) -> UsageSeriesPoint:
            return UsageSeriesPoint(
                bucket=bkey,
                model=model,
                turns=sum(_field_int(r, "turns") for r in group),
                input_tokens=sum(_field_int(r, "input_tokens") for r in group),
                output_tokens=sum(_field_int(r, "output_tokens") for r in group),
                cost_usd=sum(_field_float(r, "cost_usd") for r in group),
            )

        by_model = [_bucket(k, g) for k, g in by_model_map.items()]
        by_model.sort(key=lambda b: (-b.cost_usd, b.key))
        by_day = [_bucket(k, g) for k, g in sorted(by_day_map.items())]
        by_bucket_model = [
            _series_point(bkey, model, group) for (bkey, model), group in series_map.items()
        ]
        by_bucket_model.sort(key=lambda p: (p.bucket, -p.cost_usd, p.model))
        return UsageBreakdown(by_model=by_model, by_day=by_day, by_bucket_model=by_bucket_model)


def _doc_to_run_row(doc_id: str, data: dict[str, object]) -> SubagentRunRow:
    parent = data.get("parent_run_id")
    result = data.get("result_json")
    error = data.get("error_json")
    finished: int | None = data.get("finished_at")  # type: ignore[assignment]
    worker = data.get("worker_id")
    claimed: int | None = data.get("claimed_at")  # type: ignore[assignment]
    return SubagentRunRow(
        run_id=doc_id,
        parent_run_id=str(parent) if parent is not None else None,
        script=str(data.get("script", "")),
        envelope_json=str(data.get("envelope_json", "")),
        status=str(data.get("status", "")),
        result_json=str(result) if result is not None else None,
        error_json=str(error) if error is not None else None,
        started_at=_field_int(data, "started_at"),
        finished_at=int(finished) if finished is not None else None,
        scratch_dir=str(data.get("scratch_dir", "")),
        worker_id=str(worker) if worker is not None else None,
        claimed_at=int(claimed) if claimed is not None else None,
    )


class FirestoreRunStore:
    def __init__(self, client: AsyncClient, prefix: str) -> None:
        self._client = client
        self._collection = _collection_name(prefix, "subagent_runs")

    def _doc(self, run_id: str) -> firestore.AsyncDocumentReference:
        return self._client.collection(self._collection).document(run_id)

    async def record_started(
        self,
        run_id: str,
        parent_run_id: str | None,
        script: str,
        envelope: SubagentEnvelope,
        scratch_dir: object,
        *,
        owner_id: str | None = None,
    ) -> None:
        await self._record_run(
            "running", run_id, parent_run_id, script, envelope, scratch_dir, owner_id=owner_id
        )

    async def _record_run(
        self,
        status: str,
        run_id: str,
        parent_run_id: str | None,
        script: str,
        envelope: SubagentEnvelope,
        scratch_dir: object,
        *,
        owner_id: str | None = None,
    ) -> None:
        now_ms = int(time.time() * 1000)
        claimed_at = now_ms if owner_id else None
        await self._doc(run_id).set(
            {
                "parent_run_id": parent_run_id,
                "script": script,
                "envelope_json": envelope.to_json(),
                "status": status,
                "result_json": None,
                "error_json": None,
                "started_at": now_ms,
                "finished_at": None,
                "scratch_dir": str(scratch_dir),
                "worker_id": owner_id,
                "claimed_at": claimed_at,
            }
        )

    async def renew_claim(self, run_id: str, worker_id: str) -> bool:
        now_ms = int(time.time() * 1000)
        doc_ref = self._doc(run_id)
        transaction = self._client.transaction()

        async def _renew_body(
            txn: firestore.AsyncTransaction,
            ref: firestore.AsyncDocumentReference,
        ) -> bool:
            snap = await ref.get(transaction=txn)
            if not snap.exists:
                return False
            data = snap.to_dict() or {}
            if data.get("status") != "running" or data.get("worker_id") != worker_id:
                return False
            txn.update(ref, {"claimed_at": now_ms})
            return True

        renew_txn = cast(
            Callable[
                [firestore.AsyncTransaction, firestore.AsyncDocumentReference], Awaitable[bool]
            ],
            firestore.async_transactional(_renew_body),
        )
        return bool(await renew_txn(transaction, doc_ref))

    async def list_stale_claims(
        self, stale_after_ms: int, now_ms: int | None = None
    ) -> list[SubagentRunRow]:
        cutoff = resolve_now_ms(now_ms) - stale_after_ms
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("status", "==", "running"))
            .where(filter=FieldFilter("claimed_at", "<", cutoff))
        )
        out: list[SubagentRunRow] = []
        async for doc in query.stream():
            data = doc.to_dict() or {}
            if data.get("claimed_at") is None:
                continue
            out.append(_doc_to_run_row(doc.id, data))
        return out

    async def record_completed(
        self,
        run_id: str,
        result_json: str,
        *,
        worker_id: str | None = None,
    ) -> bool:
        now_ms = int(time.time() * 1000)
        fields = {
            "status": "completed",
            "result_json": result_json,
            "finished_at": now_ms,
            "error_json": None,
        }
        if worker_id is None:
            await self._doc(run_id).update(fields)
            return True

        doc_ref = self._doc(run_id)
        transaction = self._client.transaction()

        async def _complete_body(
            txn: firestore.AsyncTransaction,
            ref: firestore.AsyncDocumentReference,
        ) -> bool:
            snap = await ref.get(transaction=txn)
            if not snap.exists:
                return False
            data = snap.to_dict() or {}
            if data.get("status") != "running" or data.get("worker_id") != worker_id:
                return False
            txn.update(ref, fields)
            return True

        complete_txn = cast(
            Callable[
                [firestore.AsyncTransaction, firestore.AsyncDocumentReference], Awaitable[bool]
            ],
            firestore.async_transactional(_complete_body),
        )
        return bool(await complete_txn(transaction, doc_ref))

    async def record_failed(
        self,
        run_id: str,
        error: str,
        *,
        worker_id: str | None = None,
        result_json: str | None = None,
    ) -> bool:
        now_ms = int(time.time() * 1000)
        err_payload = json.dumps({"message": error})
        fields: dict[str, object] = {
            "status": "failed",
            "error_json": err_payload,
            "finished_at": now_ms,
        }
        if result_json is not None:
            fields["result_json"] = result_json
        if worker_id is None:
            await self._doc(run_id).update(fields)
            return True

        doc_ref = self._doc(run_id)
        transaction = self._client.transaction()

        async def _fail_body(
            txn: firestore.AsyncTransaction,
            ref: firestore.AsyncDocumentReference,
        ) -> bool:
            snap = await ref.get(transaction=txn)
            if not snap.exists:
                return False
            data = snap.to_dict() or {}
            if data.get("status") != "running" or data.get("worker_id") != worker_id:
                return False
            txn.update(ref, fields)
            return True

        fail_txn = cast(
            Callable[
                [firestore.AsyncTransaction, firestore.AsyncDocumentReference], Awaitable[bool]
            ],
            firestore.async_transactional(_fail_body),
        )
        return bool(await fail_txn(transaction, doc_ref))

    async def list_running(self) -> list[SubagentRunRow]:
        rows: list[SubagentRunRow] = []
        query = (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("status", "==", "running"))
            .order_by("started_at")
        )
        async for doc in query.stream():
            rows.append(_doc_to_run_row(doc.id, doc.to_dict() or {}))
        return rows

    async def get_run(self, run_id: str) -> SubagentRunRow | None:
        snapshot = await self._doc(run_id).get()
        if not snapshot.exists:
            return None
        return _doc_to_run_row(snapshot.id, snapshot.to_dict() or {})


def _turn_lock_collection(prefix: str) -> str:
    if not prefix:
        return "session_turn_locks"
    return f"{prefix}_session_turn_locks"


class FirestoreSessionTurnLockStore:
    def __init__(self, client: AsyncClient, prefix: str) -> None:
        self._client = client
        self._collection = _turn_lock_collection(prefix)

    def _doc(self, session_id: str) -> firestore.AsyncDocumentReference:
        return self._client.collection(self._collection).document(session_id)

    async def release_stale_claims(self, stale_after_ms: int, now_ms: int | None = None) -> int:
        cutoff = resolve_now_ms(now_ms) - stale_after_ms
        query = self._client.collection(self._collection).where(
            filter=FieldFilter("claimed_at_ms", "<", cutoff)
        )
        reset = 0
        batch = self._client.batch()
        count = 0
        async for doc in query.stream():
            data = doc.to_dict() or {}
            if data.get("request_id") is None:
                continue
            batch.update(doc.reference, {"request_id": None, "claimed_at_ms": None})
            reset += 1
            count += 1
            if count >= 400:
                await batch.commit()
                batch = self._client.batch()
                count = 0
        if count:
            await batch.commit()
        return reset

    async def try_acquire(self, session_id: str, request_id: str) -> bool:
        from monkeybot.core.persistence.session_turn_locks import session_turn_stale_ms

        stale_ms = session_turn_stale_ms()
        doc_ref = self._doc(session_id)
        transaction = self._client.transaction()
        now_ms = int(time.time() * 1000)
        cutoff = now_ms - stale_ms

        async def _claim_body(
            txn: firestore.AsyncTransaction,
            ref: firestore.AsyncDocumentReference,
        ) -> bool:
            snapshot = await ref.get(transaction=txn)
            if not snapshot.exists:
                txn.set(ref, {"request_id": request_id, "claimed_at_ms": now_ms})
                return True
            data = snapshot.to_dict() or {}
            current = data.get("request_id")
            claimed_at = data.get("claimed_at_ms")
            if current is None:
                txn.update(ref, {"request_id": request_id, "claimed_at_ms": now_ms})
                return True
            if isinstance(claimed_at, int) and claimed_at < cutoff:
                txn.update(ref, {"request_id": request_id, "claimed_at_ms": now_ms})
                return True
            return False

        claim_txn = cast(
            Callable[
                [firestore.AsyncTransaction, firestore.AsyncDocumentReference], Awaitable[bool]
            ],
            firestore.async_transactional(_claim_body),
        )
        return bool(await claim_txn(transaction, doc_ref))

    async def release(self, session_id: str, request_id: str) -> None:
        doc_ref = self._doc(session_id)
        transaction = self._client.transaction()

        async def _release_body(
            txn: firestore.AsyncTransaction,
            ref: firestore.AsyncDocumentReference,
        ) -> None:
            snapshot = await ref.get(transaction=txn)
            if not snapshot.exists:
                return
            data = snapshot.to_dict() or {}
            if data.get("request_id") != request_id:
                return
            txn.update(ref, {"request_id": None, "claimed_at_ms": None})

        release_txn = cast(
            Callable[
                [firestore.AsyncTransaction, firestore.AsyncDocumentReference], Awaitable[None]
            ],
            firestore.async_transactional(_release_body),
        )
        await release_txn(transaction, doc_ref)

    async def is_busy(self, session_id: str) -> bool:
        snapshot = await self._doc(session_id).get()
        if not snapshot.exists:
            return False
        data = snapshot.to_dict() or {}
        return data.get("request_id") is not None


class FirestoreOutboxStore:
    def __init__(self, client: AsyncClient, prefix: str) -> None:
        self._client = client
        self._col = _memory_outbox_collection(client, prefix)

    def _ref(self, row_id: str) -> Any:
        return self._col.document(row_id)

    def _row_from_data(self, row_id: str, data: dict[str, Any]) -> Any:
        return OutboxRow(
            id=row_id,
            thread_id=str(data.get("thread_id") or ""),
            turn_id=str(data.get("turn_id") or ""),
            message_id=str(data.get("message_id") or ""),
            role=str(data.get("role") or ""),
            content=data.get("content"),
            workspace_id=data.get("workspace_id"),
            wing=str(data.get("wing") or "main"),
            room=str(data.get("room") or "conversation"),
            created_at=str(data.get("created_at") or ""),
            status=str(data.get("status") or "pending"),
            attempts=int(data.get("attempts") or 0),
            next_attempt_at=data.get("next_attempt_at"),
            last_error=data.get("last_error"),
            traceparent=data.get("traceparent"),
            lease_owner=data.get("lease_owner"),
            lease_expires_at=data.get("lease_expires_at"),
            agent_id=str(data.get("agent_id") or ""),
            palace_id=str(data.get("palace_id") or ""),
        )

    async def insert_pending(
        self,
        *,
        agent_id: str,
        thread_id: str,
        turn_id: str,
        message_id: str,
        role: str,
        content: str,
        workspace_id: str | None,
        wing: str,
        room: str,
        created_at: str | None = None,
        traceparent: str | None = None,
        palace_id: str = "",
        commit: bool = True,
    ) -> str | None:
        del commit
        row_id = outbox_id(agent_id=agent_id, thread_id=thread_id, message_id=message_id, role=role)
        snap = await self._ref(row_id).get()
        if snap.exists:
            data = snap.to_dict() or {}
            return None if str(data.get("status")) == STATUS_COMMITTED else row_id
        await self._ref(row_id).set(
            {
                "id": row_id,
                "agent_id": agent_id,
                "thread_id": thread_id,
                "turn_id": turn_id,
                "message_id": message_id,
                "role": role,
                "content": content,
                "workspace_id": workspace_id,
                "wing": wing,
                "room": room,
                "created_at": created_at or utc_now_iso(),
                "status": "pending",
                "attempts": 0,
                "next_attempt_at": None,
                "last_error": None,
                "traceparent": traceparent,
                "lease_owner": None,
                "lease_expires_at": None,
                "palace_id": palace_id,
            }
        )
        return row_id

    async def claim_batch(
        self,
        *,
        agent_id: str,
        lease_owner: str,
        limit: int = 16,
        lease_seconds: int = 30,
        palace_id: str = "",
    ) -> list[Any]:
        now = datetime.now(UTC)
        now_iso = now.isoformat(timespec="seconds")
        expires = (now + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        query = self._col.where(filter=FieldFilter("agent_id", "==", agent_id)).where(
            filter=FieldFilter("status", "==", "pending")
        )
        if palace_id:
            query = query.where(filter=FieldFilter("palace_id", "in", [palace_id, ""]))
        query = query.order_by("created_at").limit(limit * 4)
        docs = [doc async for doc in query.stream()]
        claimed: list[Any] = []
        for doc in docs:
            if len(claimed) >= limit:
                break
            transaction = self._client.transaction()

            async def _claim_body(
                txn: firestore.AsyncTransaction,
                ref: firestore.AsyncDocumentReference,
            ) -> Any | None:
                snapshot = await ref.get(transaction=txn)
                if not snapshot.exists:
                    return None
                data = snapshot.to_dict() or {}
                if str(data.get("status")) != "pending":
                    return None
                row_palace = str(data.get("palace_id") or "")
                if palace_id and row_palace and row_palace != palace_id:
                    return None
                next_at = data.get("next_attempt_at")
                if next_at and str(next_at) > now_iso:
                    return None
                txn.update(
                    ref,
                    {
                        "status": "processing",
                        "lease_owner": lease_owner,
                        "lease_expires_at": expires,
                        "attempts": int(data.get("attempts") or 0) + 1,
                        "palace_id": row_palace or palace_id,
                    },
                )
                return self._row_from_data(ref.id, data)

            claim_txn = cast(
                Callable[
                    [firestore.AsyncTransaction, firestore.AsyncDocumentReference],
                    Awaitable[Any | None],
                ],
                firestore.async_transactional(_claim_body),
            )
            row = await claim_txn(transaction, doc.reference)
            if row is not None:
                claimed.append(row)
        expired_q = (
            self._col.where(filter=FieldFilter("agent_id", "==", agent_id))
            .where(filter=FieldFilter("status", "==", "processing"))
            .where(filter=FieldFilter("lease_expires_at", "<", now_iso))
        )
        async for doc in expired_q.stream():
            transaction = self._client.transaction()

            async def _release_body(
                txn: firestore.AsyncTransaction,
                ref: firestore.AsyncDocumentReference,
            ) -> None:
                snapshot = await ref.get(transaction=txn)
                if not snapshot.exists:
                    return
                data = snapshot.to_dict() or {}
                if str(data.get("status")) != "processing":
                    return
                expires_at = data.get("lease_expires_at")
                if not expires_at or str(expires_at) >= now_iso:
                    return
                txn.update(
                    ref,
                    {"status": "pending", "lease_owner": None, "lease_expires_at": None},
                )

            release_txn = cast(
                Callable[
                    [firestore.AsyncTransaction, firestore.AsyncDocumentReference],
                    Awaitable[None],
                ],
                firestore.async_transactional(_release_body),
            )
            await release_txn(transaction, doc.reference)
        return claimed

    async def mark_committed(self, row_ids: list[str], *, lease_owner: str | None = None) -> int:
        n = 0
        for row_id in row_ids:
            transaction = self._client.transaction()

            async def _commit_body(
                txn: firestore.AsyncTransaction,
                ref: firestore.AsyncDocumentReference,
            ) -> bool:
                snapshot = await ref.get(transaction=txn)
                if not snapshot.exists:
                    return False
                data = snapshot.to_dict() or {}
                if lease_owner and str(data.get("lease_owner") or "") != lease_owner:
                    return False
                txn.update(
                    ref,
                    {
                        "status": "committed",
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "last_error": None,
                        "next_attempt_at": None,
                    },
                )
                return True

            commit_txn = cast(
                Callable[
                    [firestore.AsyncTransaction, firestore.AsyncDocumentReference],
                    Awaitable[bool],
                ],
                firestore.async_transactional(_commit_body),
            )
            if await commit_txn(transaction, self._ref(row_id)):
                n += 1
        return n

    async def mark_retry(
        self,
        row_id: str,
        *,
        error_class: str,
        attempts: int,
        permanent: bool | None = None,
        lease_owner: str | None = None,
    ) -> int:
        dead = bool(permanent) if permanent is not None else is_permanent_error(error_class)
        status = STATUS_DEAD if dead else STATUS_PENDING
        next_at = None if status == STATUS_DEAD else backoff_iso(attempts)
        transaction = self._client.transaction()

        async def _retry_body(
            txn: firestore.AsyncTransaction,
            ref: firestore.AsyncDocumentReference,
        ) -> bool:
            snapshot = await ref.get(transaction=txn)
            if not snapshot.exists:
                return False
            data = snapshot.to_dict() or {}
            if lease_owner and str(data.get("lease_owner") or "") != lease_owner:
                return False
            txn.update(
                ref,
                {
                    "status": status,
                    "last_error": error_class,
                    "next_attempt_at": next_at,
                    "lease_owner": None,
                    "lease_expires_at": None,
                },
            )
            return True

        retry_txn = cast(
            Callable[
                [firestore.AsyncTransaction, firestore.AsyncDocumentReference],
                Awaitable[bool],
            ],
            firestore.async_transactional(_retry_body),
        )
        return 1 if await retry_txn(transaction, self._ref(row_id)) else 0

    async def release_processing(self, *, lease_owner: str) -> int:
        n = 0
        query = self._col.where(filter=FieldFilter("status", "==", "processing"))
        async for doc in query.stream():
            data = doc.to_dict() or {}
            if str(data.get("lease_owner") or "") != lease_owner:
                continue
            transaction = self._client.transaction()

            async def _release_body(
                txn: firestore.AsyncTransaction,
                ref: firestore.AsyncDocumentReference,
            ) -> bool:
                snapshot = await ref.get(transaction=txn)
                if not snapshot.exists:
                    return False
                current = snapshot.to_dict() or {}
                if str(current.get("status") or "") != "processing":
                    return False
                if str(current.get("lease_owner") or "") != lease_owner:
                    return False
                txn.update(
                    ref,
                    {"status": "pending", "lease_owner": None, "lease_expires_at": None},
                )
                return True

            release_txn = cast(
                Callable[
                    [firestore.AsyncTransaction, firestore.AsyncDocumentReference],
                    Awaitable[bool],
                ],
                firestore.async_transactional(_release_body),
            )
            if await release_txn(transaction, doc.reference):
                n += 1
        return n

    async def gc_committed(self, *, days: int = 7) -> int:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
        query = self._col.where(filter=FieldFilter("status", "==", "committed"))
        n = 0
        async for doc in query.stream():
            data = doc.to_dict() or {}
            created = str(data.get("created_at") or "")
            if created and created < cutoff:
                await doc.reference.delete()
                n += 1
        return n

    async def pending_depth(self, *, agent_id: str | None = None) -> tuple[int, float]:
        query: Any = self._col.where(filter=FieldFilter("status", "in", ["pending", "processing"]))
        if agent_id:
            query = query.where(filter=FieldFilter("agent_id", "==", agent_id))
        count = 0
        oldest: str | None = None
        async for doc in query.stream():
            data = doc.to_dict() or {}
            count += 1
            created = str(data.get("created_at") or "")
            if created and (oldest is None or created < oldest):
                oldest = created
        age = 0.0
        if oldest:
            try:
                created_dt = datetime.fromisoformat(oldest)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=UTC)
                age = max(0.0, (datetime.now(UTC) - created_dt).total_seconds())
            except ValueError:
                age = 0.0
        return count, age

    async def dead_depth(self, *, agent_id: str | None = None) -> int:
        query: Any = self._col.where(filter=FieldFilter("status", "==", "dead"))
        if agent_id:
            query = query.where(filter=FieldFilter("agent_id", "==", agent_id))
        return len([doc async for doc in query.stream()])

    async def total_count(self) -> int:
        agg = await self._col.count().get()
        return int(agg[0][0].value) if agg and agg[0] else 0

    async def close(self) -> None:
        return


_FIRESTORE_IN_LIMIT = 30
_FIRESTORE_BATCH_LIMIT = 400


def _branch_to_fs(agent_scope: str, record: BranchRecord) -> dict[str, Any]:
    return {"agent_scope": agent_scope, **{col: getattr(record, col) for col in BRANCH_COLUMNS}}


class FirestoreBranchStore:
    def __init__(self, client: AsyncClient, prefix: str, agent_scope: str = "") -> None:
        self._client = client
        self._collection = _collection_name(prefix, "session_branches")
        self._agent_scope = agent_scope

    def _doc(self, session_id: str, branch_id: str) -> firestore.AsyncDocumentReference:
        key = "\0".join((self._agent_scope, session_id, branch_id))
        return self._client.collection(self._collection).document(
            hashlib.sha256(key.encode()).hexdigest()
        )

    def _session_query(self, session_id: str) -> Any:
        return (
            self._client.collection(self._collection)
            .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
            .where(filter=FieldFilter("session_id", "==", session_id))
        )

    async def _run_txn(self, body: Callable[[firestore.AsyncTransaction], Awaitable[None]]) -> None:
        run = cast(
            Callable[[firestore.AsyncTransaction], Awaitable[None]],
            firestore.async_transactional(body),
        )
        await run(self._client.transaction())

    async def list(self, session_id: str) -> builtins.list[BranchRecord]:
        rows = [
            record_from_mapping(doc.to_dict() or {})
            async for doc in self._session_query(session_id).stream()
        ]
        rows.sort(key=lambda rec: (rec.created_at, rec.branch_id))
        return rows

    async def get_active(self, session_id: str) -> BranchRecord | None:
        query = (
            self._session_query(session_id)
            .where(filter=FieldFilter("is_active", "==", True))
            .limit(1)
        )
        async for doc in query.stream():
            return record_from_mapping(doc.to_dict() or {})
        return None

    async def create(self, record: BranchRecord) -> BranchRecord:
        stored = replace(record, is_active=True)

        async def _body(txn: firestore.AsyncTransaction) -> None:
            docs = [
                doc async for doc in self._session_query(record.session_id).stream(transaction=txn)
            ]
            if not any((doc.to_dict() or {}).get("branch_id") == ROOT_BRANCH_ID for doc in docs):
                root = implicit_root(record)
                txn.set(
                    self._doc(record.session_id, ROOT_BRANCH_ID),
                    _branch_to_fs(self._agent_scope, root),
                )
            for doc in docs:
                if (doc.to_dict() or {}).get("is_active"):
                    txn.update(doc.reference, {"is_active": False})
            txn.set(
                self._doc(record.session_id, record.branch_id),
                _branch_to_fs(self._agent_scope, stored),
            )

        await self._run_txn(_body)
        return stored

    async def set_active(self, session_id: str, branch_id: str) -> BranchRecord | None:
        now = int(time.time() * 1000)
        target = self._doc(session_id, branch_id)
        updated: BranchRecord | None = None

        async def _body(txn: firestore.AsyncTransaction) -> None:
            nonlocal updated
            snapshot = await target.get(transaction=txn)
            if not snapshot.exists:
                updated = None
                return
            current = record_from_mapping(snapshot.to_dict() or {})
            async for doc in self._session_query(session_id).stream(transaction=txn):
                data = doc.to_dict() or {}
                if data.get("is_active") and data.get("branch_id") != branch_id:
                    txn.update(doc.reference, {"is_active": False})
            txn.update(target, {"is_active": True, "last_active_at": now})
            updated = replace(current, is_active=True, last_active_at=now)

        await self._run_txn(_body)
        return updated

    async def touch(self, session_id: str, branch_id: str) -> None:
        try:
            await self._doc(session_id, branch_id).update(
                {"last_active_at": int(time.time() * 1000)}
            )
        except google_exceptions.NotFound:
            return

    async def active_non_root(self, session_ids: Sequence[str]) -> dict[str, BranchRecord]:
        ids = builtins.list(dict.fromkeys(session_ids))
        out: dict[str, BranchRecord] = {}
        for start in range(0, len(ids), _FIRESTORE_IN_LIMIT):
            query = (
                self._client.collection(self._collection)
                .where(filter=FieldFilter("agent_scope", "==", self._agent_scope))
                .where(filter=FieldFilter("is_active", "==", True))
                .where(
                    filter=FieldFilter("session_id", "in", ids[start : start + _FIRESTORE_IN_LIMIT])
                )
            )
            async for doc in query.stream():
                record = record_from_mapping(doc.to_dict() or {})
                if record.branch_id != ROOT_BRANCH_ID:
                    out[record.session_id] = record
        return out

    async def delete_session(self, session_id: str) -> builtins.list[BranchRecord]:
        docs = [doc async for doc in self._session_query(session_id).stream()]
        for start in range(0, len(docs), _FIRESTORE_BATCH_LIMIT):
            batch = self._client.batch()
            for doc in docs[start : start + _FIRESTORE_BATCH_LIMIT]:
                batch.delete(doc.reference)
            await batch.commit()
        return [record_from_mapping(doc.to_dict() or {}) for doc in docs]


class FirestoreSessionFlagsStore:
    def __init__(self, client: AsyncClient, prefix: str) -> None:
        self._client = client
        self._collection = _collection_name(prefix, "session_tool_flags")

    def _doc(self, session_id: str, key: str) -> Any:
        doc_id = hashlib.sha256(f"{session_id}\x00{key}".encode()).hexdigest()
        return self._client.collection(self._collection).document(doc_id)

    async def get_flag(self, session_id: str, key: str) -> bool:
        snapshot = await self._doc(session_id, key).get()
        if not snapshot.exists:
            return False
        data = snapshot.to_dict() or {}
        return bool(data.get("flag_value", False))

    async def set_flag(self, session_id: str, key: str, value: bool) -> None:
        await self._doc(session_id, key).set(
            {
                "session_id": session_id,
                "flag_key": key,
                "flag_value": bool(value),
                "updated_at_ms": int(time.time() * 1000),
            }
        )

    async def delete_session(self, session_id: str) -> None:
        query = self._client.collection(self._collection).where(
            filter=FieldFilter("session_id", "==", session_id)
        )
        docs = [doc async for doc in query.stream()]
        for start in range(0, len(docs), _FIRESTORE_BATCH_LIMIT):
            batch = self._client.batch()
            for doc in docs[start : start + _FIRESTORE_BATCH_LIMIT]:
                batch.delete(doc.reference)
            await batch.commit()


class FirestoreStorageBackend:
    shares_outbox = True

    def __init__(self, config: FirestoreConfig, agent_scope: str = "") -> None:
        self._config = config
        self._agent_scope = agent_scope
        self._client: AsyncClient | None = None
        self._history_store: FirestoreHistoryStore | None = None
        self._usage_store: FirestoreUsageStore | None = None
        self._runs_store: FirestoreRunStore | None = None
        self._scheduled_loops_store: FirestoreScheduledLoopStore | None = None
        self._session_turn_lock_store: FirestoreSessionTurnLockStore | None = None
        self._session_flags_store: FirestoreSessionFlagsStore | None = None
        self._branch_store: FirestoreBranchStore | None = None
        self._outbox_store: FirestoreOutboxStore | None = None

    async def open(self, *, run_schema: bool = True) -> None:
        self._client = AsyncClient(
            project=self._config.project,
            database=self._config.database,
        )
        if self._agent_scope:
            _warn_legacy_unscoped_history_possible()
        prefix = self._config.prefix
        self._history_store = FirestoreHistoryStore(self._client, prefix, self._agent_scope)
        self._usage_store = FirestoreUsageStore(self._client, prefix)
        self._runs_store = FirestoreRunStore(self._client, prefix)
        self._scheduled_loops_store = FirestoreScheduledLoopStore(self._client, prefix)
        self._session_turn_lock_store = FirestoreSessionTurnLockStore(self._client, prefix)
        self._session_flags_store = FirestoreSessionFlagsStore(self._client, prefix)
        self._branch_store = FirestoreBranchStore(self._client, prefix, self._agent_scope)
        self._outbox_store = FirestoreOutboxStore(self._client, prefix)

    async def close(self) -> None:
        if self._client is not None:
            close_fn = cast(Callable[[], None], self._client.close)
            close_fn()
            self._client = None
            self._history_store = None
            self._usage_store = None
            self._runs_store = None
            self._scheduled_loops_store = None
            self._session_turn_lock_store = None
            self._session_flags_store = None
            self._branch_store = None
            self._outbox_store = None

    def history(self) -> FirestoreHistoryStore:
        if self._history_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._history_store

    def usage(self) -> FirestoreUsageStore:
        if self._usage_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._usage_store

    def runs(self) -> FirestoreRunStore:
        if self._runs_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._runs_store

    def scheduled_loops(self) -> FirestoreScheduledLoopStore:
        if self._scheduled_loops_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._scheduled_loops_store

    def goal_ledger(self) -> None:
        return None

    def swarms(self) -> None:
        return None

    def session_turns(self) -> FirestoreSessionTurnLockStore:
        if self._session_turn_lock_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._session_turn_lock_store

    def session_flags(self) -> FirestoreSessionFlagsStore:
        if self._session_flags_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._session_flags_store

    def branches(self) -> FirestoreBranchStore:
        if self._branch_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._branch_store

    def outbox(self) -> FirestoreOutboxStore:
        if self._outbox_store is None:
            raise RuntimeError("FirestoreStorageBackend.open() has not been called")
        return self._outbox_store
