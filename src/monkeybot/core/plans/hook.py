"""Lifecycle hook injecting durable plan progress into volatile notes and optional completion gating."""

from __future__ import annotations

import logging
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING

from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.plans.store import PlanStore, PlanSummary

if TYPE_CHECKING:
    from monkeybot.core.config.settings import PlansConfig

logger = logging.getLogger(__name__)
_THREAD_STATE_CAP = 256


class PlanContextHook:
    """Injects active plan progress via ``PRE_TURN`` and optionally gates unchecked completion."""

    def __init__(self, config: PlansConfig, *, max_rejections: int = 1) -> None:
        self._config = config
        self._max_rejections = max(0, max_rejections)
        self._rejections_by_thread: OrderedDict[str, int] = OrderedDict()

    def register(self, manager: HookManager) -> None:
        """Register enabled plan hooks on ``manager``."""
        if self._config.inject_active_summary:
            manager.register(HookEvent.PRE_TURN, self.on_pre_turn)
        if self._config.gate_unchecked_on_complete:
            manager.register(HookEvent.USER_MESSAGE, self.on_user_message)
            manager.register(HookEvent.BEFORE_PROVIDER_REQUEST, self.on_before_provider)
            manager.register(HookEvent.PRE_FINAL_ANSWER, self.on_pre_final_answer)

    def _rejections(self, thread_id: str) -> int:
        count = self._rejections_by_thread.get(thread_id, 0)
        if thread_id in self._rejections_by_thread:
            self._rejections_by_thread.move_to_end(thread_id)
        return count

    def _set_rejections(self, thread_id: str, value: int) -> None:
        self._rejections_by_thread[thread_id] = value
        self._rejections_by_thread.move_to_end(thread_id)
        while len(self._rejections_by_thread) > _THREAD_STATE_CAP:
            self._rejections_by_thread.popitem(last=False)

    def _active_plan(self, payload: HookPayload) -> PlanSummary | None:
        root = payload.ctx.workspace_root
        if root is None:
            return None
        try:
            store = PlanStore(Path(root), self._config.directory)
        except ValueError:
            logger.warning("invalid plans directory %r", self._config.directory, exc_info=True)
            return None
        return store.get_active_plan(payload.ctx.active_plan_path)

    async def on_user_message(self, payload: HookPayload) -> None:
        self._set_rejections(payload.thread_id, 0)

    async def on_pre_turn(self, payload: HookPayload) -> None:
        plan = self._active_plan(payload)
        if plan is None:
            return
        note = PlanStore.format_prompt_summary(plan)
        payload.inject_text = f"{payload.inject_text}\n{note}" if payload.inject_text else note

    def _should_skip_gate(self, payload: HookPayload) -> bool:
        if payload.ctx.tool_scope.mode == "read_only":
            return True
        if payload.ctx.verification_gate_override is False:
            return True
        if payload.reject_final_answer:
            return True
        return self._rejections(payload.thread_id) >= self._max_rejections

    async def on_before_provider(self, payload: HookPayload) -> None:
        if self._should_skip_gate(payload):
            return
        plan = self._active_plan(payload)
        if plan is not None and plan.next_item is not None:
            payload.hold_assistant_text = True

    async def on_pre_final_answer(self, payload: HookPayload) -> None:
        if self._should_skip_gate(payload):
            return
        plan = self._active_plan(payload)
        if plan is None or plan.next_item is None:
            return
        count = self._rejections(payload.thread_id)
        self._set_rejections(payload.thread_id, count + 1)
        payload.reject_final_answer = (
            f"[Harness] Active plan `{plan.path}` still has unchecked items "
            f"({plan.done}/{plan.total} done; next: #{plan.next_item.index} "
            f"{plan.next_item.text}). Finish and check off the remaining items, "
            "or explain clearly why they remain unchecked."
        )
