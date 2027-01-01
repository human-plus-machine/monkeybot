from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from monkeybot.core.context import TurnContext
    from monkeybot.core.llm.provider import Message
    from monkeybot.core.types.types_tools import ToolDef

_log = logging.getLogger(__name__)


class HookEvent(StrEnum):
    USER_MESSAGE = "user_message"
    PRE_TURN = "pre_turn"
    PRE_TOOL = "pre_tool"
    POST_TOOL = "post_tool"
    POST_TURN = "post_turn"
    SESSION_END = "session_end"
    TOOL_DEFINITION = "tool.definition"
    BEFORE_PROVIDER_REQUEST = "before_provider_request"
    AFTER_PROVIDER_RESPONSE = "after_provider_response"
    PRE_FINAL_ANSWER = "pre_final_answer"
    HISTORY_COMPACTED = "history_compacted"


@dataclass
class HookPayload:
    event: HookEvent
    thread_id: str
    request_id: str
    ctx: "TurnContext"

    user_message: str | None = None
    user_row_id: str | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] | None = None
    tool_result: str | None = None
    tool_error: str | None = None

    tools: list["ToolDef"] | None = None
    provider_messages: list["Message"] | None = None
    inner_turn: int | None = None

    assistant_text: str | None = None
    thinking_text: str | None = None
    tool_requests: list[dict[str, Any]] | None = None
    usage: dict[str, int] | None = None
    provider_error: str | None = None

    inject_text: str | None = None
    inject_memory_lines: list[str] = field(default_factory=list)

    hold_assistant_text: bool = False
    reject_final_answer: str | None = None
    turns_summarized: int | None = None


HookFn = Callable[[HookPayload], Awaitable[None]]


_in_hook: contextvars.ContextVar[bool] = contextvars.ContextVar("monkeybot_in_hook", default=False)


_DEFAULT_TIMEOUT_S = 2.0


class HookManager:
    def __init__(self) -> None:
        self._handlers: dict[HookEvent, list[tuple[int, int, HookFn]]] = {}
        self._seq = 0
        self._pending: set[asyncio.Task[None]] = set()

    def register(self, event: HookEvent, fn: HookFn, *, priority: int = 0) -> None:
        self._handlers.setdefault(event, []).append((priority, self._seq, fn))
        self._seq += 1

    def _ordered_handlers(self, event: HookEvent) -> list[HookFn]:
        entries = self._handlers.get(event)
        if not entries:
            return []
        return [fn for _, _, fn in sorted(entries, key=lambda item: (item[0], item[1]))]

    def clear(self, event: HookEvent | None = None) -> None:
        if event is None:
            self._handlers.clear()
        else:
            self._handlers.pop(event, None)

    async def fire(
        self,
        payload: HookPayload,
        *,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
    ) -> HookPayload:
        if _in_hook.get():
            _log.debug("hook re-entrancy blocked for event=%s", payload.event)
            return payload

        handlers = self._ordered_handlers(payload.event)
        if not handlers:
            return payload

        if timeout_s == 0:
            for fn in handlers:
                self._schedule_background(fn, payload)
            return payload

        token = _in_hook.set(True)
        try:
            for fn in handlers:
                await self._run_one(fn, payload, timeout_s)
        finally:
            _in_hook.reset(token)
        return payload

    async def drain_settlement(self, *, timeout_s: float = _DEFAULT_TIMEOUT_S) -> None:
        pending = [t for t in self._pending if not t.done()]
        if not pending:
            return
        _done, still = await asyncio.wait(pending, timeout=max(0.0, timeout_s))
        if still:
            _log.warning(
                "hook settlement timed out pending=%d timeout_s=%.2f",
                len(still),
                timeout_s,
            )

    @staticmethod
    async def _run_one(fn: HookFn, payload: HookPayload, timeout_s: float) -> None:
        try:
            await asyncio.wait_for(fn(payload), timeout=timeout_s)
        except asyncio.TimeoutError:
            _log.warning(
                "hook timed out event=%s fn=%s timeout_s=%.2f",
                payload.event,
                getattr(fn, "__qualname__", repr(fn)),
                timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning(
                "hook error event=%s fn=%s err=%r",
                payload.event,
                getattr(fn, "__qualname__", repr(fn)),
                exc,
            )

    def _schedule_background(self, fn: HookFn, payload: HookPayload) -> None:
        async def _wrap() -> None:
            token = _in_hook.set(True)
            try:
                await fn(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log.warning(
                    "background hook error event=%s fn=%s err=%r",
                    payload.event,
                    getattr(fn, "__qualname__", repr(fn)),
                    exc,
                )
            finally:
                _in_hook.reset(token)

        task = asyncio.create_task(_wrap())
        self._pending.add(task)

        def _done(t: asyncio.Task[None]) -> None:
            self._pending.discard(t)

        task.add_done_callback(_done)


__all__ = ["HookEvent", "HookPayload", "HookFn", "HookManager"]
