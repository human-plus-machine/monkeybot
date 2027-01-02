from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict, deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace

from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.llm.provider import Provider
from monkeybot.core.logging_utils import kv
from monkeybot.core.persistence.goal_ledger import (
    Channel,
    Classification,
    Constraint,
    ConstraintKind,
    GoalEntry,
    GoalLedgerStore,
    Intent,
    Provenance,
    ResolvedIntent,
    Status,
    empty_resolved,
    new_entry_id,
    now_ms,
    resolve_intent,
    retargeted_copies,
)
from monkeybot.core.verifier.binding import (
    bind_verifier_session,
    current_verifier_binding,
    reset_verifier_session,
)
from monkeybot.core.verifier.classify import ClassifierPort, fail_open_classification

logger = logging.getLogger(__name__)

_THREAD_STATE_CAP = 256
_IDLE_SLOT_S = 16.0
_IDLE_CEILING_S = 64.0
_RECORD_INTENTS = (Intent.CORRECTION, Intent.ANSWER, Intent.NOISE)
_TERMINAL_STATUSES = (Status.SATISFIED, Status.SUPERSEDED, Status.ABANDONED)
_RELATED_STATUS = {
    Intent.PREEMPT: Status.DEFERRED,
    Intent.SCOPE_CHANGE: Status.SUPERSEDED,
    Intent.NEW_GOAL: Status.SUPERSEDED,
}


def _queue_unfinished(queue: asyncio.Queue[_Job]) -> int:
    unfinished = getattr(queue, "_unfinished_tasks", None)
    return unfinished if isinstance(unfinished, int) else queue.qsize()


def _all_idle_timeout_s(queues: tuple[asyncio.Queue[_Job], ...]) -> float:
    depth = max((_queue_unfinished(queue) for queue in queues), default=0)
    return min(_IDLE_CEILING_S, max(1, depth) * _IDLE_SLOT_S)


@dataclass(frozen=True)
class _Job:
    thread_id: str
    verbatim: str
    provenance: Provenance
    channel: Channel | None
    model: str = ""
    provider: Provider | None = None
    source_row_id: str | None = None
    generation: int = 0


def statuses_without_dropped(
    kept: Sequence[GoalEntry], dropped: Sequence[GoalEntry]
) -> list[tuple[str, Status]]:
    touched = {
        row.relates_to for row in dropped if row.relates_to and row.intent in _RELATED_STATUS
    }
    ordered = sorted(kept, key=lambda row: row.seq)
    fixes: list[tuple[str, Status]] = []
    for row in ordered:
        if row.entry_id not in touched:
            continue
        status = Status.SATISFIED if row.intent in _RECORD_INTENTS else Status.ACTIVE
        for later in ordered:
            if later.relates_to == row.entry_id and later.intent in _RELATED_STATUS:
                status = _RELATED_STATUS[later.intent]
        if status != row.status:
            fixes.append((row.entry_id, status))
    return fixes


def _split_at_dropped(
    entries: Sequence[GoalEntry], dropped_row_ids: Collection[str]
) -> tuple[list[GoalEntry], list[GoalEntry]]:
    ordered = sorted(entries, key=lambda row: row.seq)
    cut = next(
        (i for i, row in enumerate(ordered) if row.source_row_id in dropped_row_ids),
        len(ordered),
    )
    return ordered[:cut], ordered[cut:]


def _split_jobs_at_dropped(jobs: Sequence[_Job], dropped_row_ids: Collection[str]) -> list[_Job]:
    cut = next(
        (i for i, job in enumerate(jobs) if job.source_row_id in dropped_row_ids),
        len(jobs),
    )
    return [job for job in jobs[:cut] if job.source_row_id not in dropped_row_ids]


class GoalLedger:
    def __init__(
        self,
        store: GoalLedgerStore,
        classifier: ClassifierPort,
        *,
        max_entries_per_thread: int = 64,
        thread_cap: int = _THREAD_STATE_CAP,
        worker_idle_timeout_s: float = 30.0,
    ) -> None:
        self._store = store
        self._classifier = classifier
        self._max_entries = max(1, max_entries_per_thread)
        self._thread_cap = max(1, thread_cap)
        self._worker_idle_timeout_s = worker_idle_timeout_s
        self._queues: dict[str, asyncio.Queue[_Job]] = {}
        self._queued: dict[str, deque[_Job]] = {}
        self._in_flight: dict[str, _Job] = {}
        self._in_flight_committed: dict[str, bool] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._pending: dict[str, int] = {}
        self._cache: OrderedDict[str, ResolvedIntent] = OrderedDict()
        self._dropped_rows: dict[str, set[str]] = {}
        self._generations: dict[str, int] = {}
        self._closed = False

    def register(
        self,
        manager: HookManager,
        *,
        priority: int = 0,
        settle: bool = False,
        settle_timeout_s: float = 5.0,
    ) -> None:
        if not settle:
            manager.register(HookEvent.USER_MESSAGE, self.on_user_message, priority=priority)
            return

        async def _on_user_message_settled(payload: HookPayload) -> None:
            await self.on_user_message(payload)
            await self.wait_idle(payload.thread_id, timeout_s=settle_timeout_s)

        manager.register(HookEvent.USER_MESSAGE, _on_user_message_settled, priority=priority)

    async def on_user_message(self, payload: HookPayload) -> None:
        text = (payload.user_message or "").strip()
        if not text:
            return
        self.admit(
            payload.thread_id,
            text,
            provenance=Provenance.HUMAN,
            channel=Channel.MESSAGE,
            source_row_id=payload.user_row_id,
        )

    def _enqueue_job(self, job: _Job) -> None:
        thread_id = job.thread_id
        queue = self._ensure_worker(thread_id)
        self._pending[thread_id] = self._pending.get(thread_id, 0) + 1
        self._queued.setdefault(thread_id, deque()).append(job)
        self._touch_pending_view(thread_id)
        queue.put_nowait(job)

    def admit(
        self,
        thread_id: str,
        verbatim: str,
        *,
        provenance: Provenance,
        channel: Channel | None,
        source_row_id: str | None = None,
    ) -> None:
        if self._closed or not verbatim.strip():
            return
        binding = current_verifier_binding()
        self._enqueue_job(
            _Job(
                thread_id=thread_id,
                verbatim=verbatim.strip(),
                provenance=provenance,
                channel=channel,
                model=binding.model,
                provider=binding.provider,
                source_row_id=source_row_id,
                generation=self._generations.get(thread_id, 0),
            )
        )

    def resolved_intent(self, thread_id: str) -> ResolvedIntent | None:
        view = self._cache.get(thread_id)
        pending = self._pending.get(thread_id, 0) > 0
        if view is None:
            return empty_resolved(pending=pending) if pending else None
        if pending and not view.pending_classification:
            return replace(view, pending_classification=True)
        self._cache.move_to_end(thread_id)
        return view

    def compaction_facts(self, thread_id: str) -> str | None:
        view = self.resolved_intent(thread_id)
        if view is None:
            return None
        if view.pending_classification and view.active_goal is None:
            return None
        return format_compaction_facts(view)

    def subagent_context(self, thread_id: str) -> str | None:
        view = self.resolved_intent(thread_id)
        if view is None or (view.active_goal is None and not view.standing_constraints):
            return None
        return format_subagent_context(view)

    async def wait_idle(self, thread_id: str, *, timeout_s: float = 5.0) -> None:
        queue = self._queues.get(thread_id)
        if queue is None:
            return
        await asyncio.wait_for(queue.join(), timeout=timeout_s)

    async def wait_all_idle(self) -> int:
        queues = tuple(self._queues.values())
        if not queues:
            return 0
        jobs = sum(_queue_unfinished(queue) for queue in queues)
        await asyncio.wait_for(
            asyncio.gather(*(queue.join() for queue in queues)),
            timeout=_all_idle_timeout_s(queues),
        )
        return jobs

    def snapshot_views(self) -> OrderedDict[str, ResolvedIntent]:
        return OrderedDict(self._cache)

    def restore_views(self, views: OrderedDict[str, ResolvedIntent]) -> int:
        self._cache = OrderedDict(views)
        self._trim_cache()
        return len(self._cache)

    async def _cancel_and_collect_pending(
        self, thread_id: str, *, expected_generation: int | None = None
    ) -> list[_Job]:
        gen = (
            self._generations.get(thread_id, 0)
            if expected_generation is None
            else expected_generation
        )
        in_flight = self._in_flight.get(thread_id)
        committed = self._in_flight_committed.get(thread_id, False)
        queued_snapshot = list(self._queued.get(thread_id) or ())
        worker = self._workers.pop(thread_id, None)
        queue = self._queues.pop(thread_id, None)
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.warning(
                    "goal_ledger worker cancelled with error %s",
                    kv(thread_id=thread_id),
                    exc_info=True,
                )
        committed = committed or self._in_flight_committed.pop(thread_id, False)
        self._in_flight.pop(thread_id, None)
        self._queued.pop(thread_id, None)
        if queue is not None:
            while not queue.empty():
                try:
                    queue.get_nowait()
                    queue.task_done()
                except asyncio.QueueEmpty:
                    break
        collected: list[_Job] = []
        if in_flight is not None and not committed and in_flight.generation == gen:
            dropped = self._dropped_rows.get(thread_id, set())
            if in_flight.source_row_id is None or in_flight.source_row_id not in dropped:
                collected.append(in_flight)
        dropped = self._dropped_rows.get(thread_id, set())
        for job in queued_snapshot:
            if job.generation == gen and (
                job.source_row_id is None or job.source_row_id not in dropped
            ):
                collected.append(job)
        self._pending.pop(thread_id, None)
        self._dropped_rows.pop(thread_id, None)
        return collected

    async def copy_branch(
        self, source_thread: str, target_thread: str, dropped_row_ids: Collection[str]
    ) -> int:
        pending_jobs = await self._cancel_and_collect_pending(source_thread)
        kept, dropped = _split_at_dropped(
            await self._store.list_entries(source_thread), dropped_row_ids
        )
        fixes = dict(statuses_without_dropped(kept, dropped))
        copies = [
            replace(copy, status=fixes[row.entry_id]) if row.entry_id in fixes else copy
            for row, copy in zip(kept, retargeted_copies(kept, target_thread), strict=True)
        ]
        if copies:
            await self._store.insert_entries(copies)
        source_gen = self._generations.get(source_thread, 0)
        for job in pending_jobs:
            self._enqueue_job(replace(job, generation=source_gen))
        kept_jobs = _split_jobs_at_dropped(pending_jobs, dropped_row_ids)
        target_gen = self._generations.get(target_thread, 0)
        for job in kept_jobs:
            self._enqueue_job(replace(job, thread_id=target_thread, generation=target_gen))
        await self._refresh_view(target_thread)
        logger.info(
            "goal_ledger branch copy %s",
            kv(
                source=source_thread,
                target=target_thread,
                copied=len(copies),
                left_out=len(dropped),
                restored=len(fixes),
                replayed=len(kept_jobs),
            ),
        )
        return len(copies)

    async def drop_rows(self, thread_id: str, dropped_row_ids: Collection[str]) -> int:
        if not dropped_row_ids:
            return 0
        prior_gen = self._generations.get(thread_id, 0)
        pending_jobs = await self._cancel_and_collect_pending(
            thread_id, expected_generation=prior_gen
        )
        next_gen = prior_gen + 1
        self._generations[thread_id] = next_gen
        kept_jobs = _split_jobs_at_dropped(
            [replace(j, generation=next_gen) for j in pending_jobs],
            dropped_row_ids,
        )
        kept, dropped = _split_at_dropped(
            await self._store.list_entries(thread_id), dropped_row_ids
        )
        deleted = 0
        if dropped:
            deleted = await self._store.truncate_entries(
                thread_id, dropped[0].seq, status_updates=statuses_without_dropped(kept, dropped)
            )
        for job in kept_jobs:
            self._enqueue_job(job)
        await self._refresh_view(thread_id)
        return deleted

    async def clear_thread(self, thread_id: str) -> int:
        self._generations[thread_id] = self._generations.get(thread_id, 0) + 1
        await self._cancel_and_collect_pending(thread_id)
        deleted = await self._store.truncate_entries(thread_id, 0)
        self._cache.pop(thread_id, None)
        return deleted

    def _is_stale(self, job: _Job) -> bool:
        if job.generation != self._generations.get(job.thread_id, 0):
            return True
        dropped = self._dropped_rows.get(job.thread_id, set())
        return job.source_row_id is not None and job.source_row_id in dropped

    def close(self) -> None:
        self._closed = True
        for task in self._workers.values():
            task.cancel()
        self._workers.clear()
        self._queues.clear()
        self._queued.clear()
        self._in_flight.clear()
        self._in_flight_committed.clear()
        self._pending.clear()
        self._dropped_rows.clear()

    def _ensure_worker(self, thread_id: str) -> asyncio.Queue[_Job]:
        existing = self._queues.get(thread_id)
        worker_task = self._workers.get(thread_id)
        if existing is not None and worker_task is not None and not worker_task.done():
            return existing
        queue: asyncio.Queue[_Job] = asyncio.Queue()
        worker = self._run_worker(thread_id, queue)
        try:
            task = asyncio.create_task(
                worker,
                name=f"goal-ledger-{thread_id[:12]}",
            )
        except Exception:
            worker.close()
            raise
        self._queues[thread_id] = queue
        self._workers[thread_id] = task
        return queue

    async def _run_worker(self, thread_id: str, queue: asyncio.Queue[_Job]) -> None:
        while True:
            if self._worker_idle_timeout_s > 0:
                try:
                    job = await asyncio.wait_for(queue.get(), timeout=self._worker_idle_timeout_s)
                except TimeoutError:
                    if (
                        queue.empty()
                        and self._pending.get(thread_id, 0) <= 0
                        and self._queues.get(thread_id) is queue
                    ):
                        self._queues.pop(thread_id, None)
                        self._workers.pop(thread_id, None)
                        return
                    continue
            else:
                job = await queue.get()
            queued = self._queued.get(thread_id)
            if queued:
                queued.popleft()
            self._in_flight[thread_id] = job
            self._in_flight_committed[thread_id] = False
            try:
                if self._closed:
                    return
                if not self._is_stale(job):
                    await self._classify_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "goal_ledger worker failed %s",
                    kv(thread_id=thread_id),
                    exc_info=True,
                )
            finally:
                is_current = self._workers.get(thread_id) is asyncio.current_task()
                if is_current:
                    self._in_flight.pop(thread_id, None)
                    self._in_flight_committed.pop(thread_id, None)
                    pending = self._pending.get(thread_id, 0) - 1
                    if pending <= 0:
                        self._pending.pop(thread_id, None)
                        self._dropped_rows.pop(thread_id, None)
                        self._generations.pop(thread_id, None)
                    else:
                        self._pending[thread_id] = pending
                try:
                    if not self._closed:
                        await self._refresh_view(thread_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "goal_ledger refresh failed %s",
                        kv(thread_id=thread_id),
                        exc_info=True,
                    )
                finally:
                    queue.task_done()

    async def _classify_job(self, job: _Job) -> None:
        token = bind_verifier_session(job.provider, job.model)
        try:
            if job.provenance != Provenance.HUMAN:
                await self._persist_non_human(job)
                return
            entries = await self._store.list_entries(job.thread_id)
            open_entries = [
                e for e in entries if e.provenance == Provenance.HUMAN and e.status == Status.ACTIVE
            ]
            try:
                result = await self._classifier.classify(
                    job.verbatim, open_entries, thread_id=job.thread_id
                )
            except Exception:
                logger.warning(
                    "goal_ledger classify raised %s",
                    kv(thread_id=job.thread_id),
                    exc_info=True,
                )
                result = fail_open_classification(open_entries)
            if self._is_stale(job):
                return
            await self._apply_classification(job, result, entries)
        finally:
            reset_verifier_session(token)

    async def _persist_non_human(self, job: _Job) -> None:
        entry = GoalEntry(
            entry_id=new_entry_id(),
            thread_id=job.thread_id,
            seq=0,
            verbatim=job.verbatim,
            provenance=job.provenance,
            channel=job.channel,
            intent=Intent.NOISE,
            status=Status.SATISFIED,
            relates_to=None,
            constraints=(),
            done_when=(),
            created_at_ms=now_ms(),
            source_row_id=job.source_row_id,
        )
        await self._store.commit_classified(entry)
        self._in_flight_committed[job.thread_id] = True

    async def _apply_classification(
        self,
        job: _Job,
        result: Classification,
        entries: list[GoalEntry],
    ) -> None:
        entry_id = new_entry_id()
        constraints = tuple(
            Constraint(
                kind=draft.kind,
                pattern=draft.pattern,
                source_entry_id=entry_id,
                verbatim=draft.verbatim,
            )
            for draft in result.constraints
        )
        relates_to = result.relates_to
        if relates_to and not any(e.entry_id == relates_to for e in entries):
            relates_to = None
        if relates_to is None and result.intent in (
            Intent.REFINEMENT,
            Intent.SCOPE_CHANGE,
            Intent.PREEMPT,
            Intent.CORRECTION,
        ):
            active = next(
                (
                    e
                    for e in reversed(entries)
                    if e.provenance == Provenance.HUMAN and e.status == Status.ACTIVE
                ),
                None,
            )
            if active is not None:
                relates_to = active.entry_id
        status_updates: list[tuple[str, Status]] = []
        if result.intent == Intent.PREEMPT and relates_to:
            status_updates.append((relates_to, Status.DEFERRED))
        elif result.intent in (Intent.SCOPE_CHANGE, Intent.NEW_GOAL) and relates_to:
            status_updates.append((relates_to, Status.SUPERSEDED))
        elif result.intent == Intent.NEW_GOAL and not relates_to:
            active = next(
                (
                    e
                    for e in reversed(entries)
                    if e.provenance == Provenance.HUMAN and e.status == Status.ACTIVE
                ),
                None,
            )
            if active is not None:
                status_updates.append((active.entry_id, Status.SUPERSEDED))
                relates_to = active.entry_id
        status = Status.SATISFIED if result.intent in _RECORD_INTENTS else Status.ACTIVE
        entry = GoalEntry(
            entry_id=entry_id,
            thread_id=job.thread_id,
            seq=0,
            verbatim=job.verbatim,
            provenance=job.provenance,
            channel=job.channel,
            intent=result.intent,
            status=status,
            relates_to=relates_to,
            constraints=constraints,
            done_when=result.done_when,
            created_at_ms=now_ms(),
            source_row_id=job.source_row_id,
        )
        stamped = await self._store.commit_classified(entry, status_updates=status_updates)
        self._in_flight_committed[job.thread_id] = True
        await self._prune(job.thread_id)
        typed = sum(1 for c in constraints if c.kind != ConstraintKind.FREE_TEXT)
        logger.info(
            "goal_ledger classified %s",
            kv(
                thread_id=job.thread_id,
                seq=stamped.seq,
                intent=result.intent.value,
                typed_constraints=typed,
                free_text_constraints=len(constraints) - typed,
            ),
        )

    async def _prune(self, thread_id: str) -> None:
        entries = await self._store.list_entries(thread_id)
        if len(entries) <= self._max_entries:
            return
        extra = len(entries) - self._max_entries
        unconstrained = [e for e in entries if e.status in _TERMINAL_STATUSES and not e.constraints]
        constrained = [e for e in entries if e.status in _TERMINAL_STATUSES and e.constraints]
        droppable = unconstrained + constrained
        for entry in droppable[:extra]:
            await self._store.delete_entry(entry.entry_id)

    async def _refresh_view(self, thread_id: str) -> None:
        entries = await self._store.list_entries(thread_id)
        pending = self._pending.get(thread_id, 0) > 0
        view = resolve_intent(entries, pending_classification=pending)
        self._cache[thread_id] = view
        self._cache.move_to_end(thread_id)
        self._trim_cache()

    def _touch_pending_view(self, thread_id: str) -> None:
        view = self._cache.get(thread_id)
        if view is None:
            self._cache[thread_id] = empty_resolved(pending=True)
        elif not view.pending_classification:
            self._cache[thread_id] = replace(view, pending_classification=True)
        self._cache.move_to_end(thread_id)
        self._trim_cache()

    def _trim_cache(self) -> None:
        while len(self._cache) > self._thread_cap:
            self._cache.popitem(last=False)


def format_compaction_facts(view: ResolvedIntent) -> str:
    lines = [
        "Ledger facts (authoritative; do not contradict these in Objective or Important Details):",
    ]
    if view.active_goal is not None:
        lines.append(f"- Objective: {view.active_goal.verbatim}")
    for constraint in view.standing_constraints:
        lines.append(
            f"- Constraint ({constraint.kind.value} `{constraint.pattern}`): {constraint.verbatim}"
        )
    for deferred in view.deferred_stack:
        lines.append(f"- Deferred: {deferred.verbatim}")
    if view.active_goal is None and not view.standing_constraints:
        lines.append("- (none)")
    return "\n".join(lines)


def format_subagent_context(view: ResolvedIntent) -> str:
    lines = ["Parent goal ledger:"]
    if view.active_goal is not None:
        lines.append(f"Active goal: {view.active_goal.verbatim}")
    for constraint in view.standing_constraints:
        lines.append(
            f"Constraint: {constraint.verbatim} ({constraint.kind.value} {constraint.pattern})"
        )
    return "\n".join(lines)
