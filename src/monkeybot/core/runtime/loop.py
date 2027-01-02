from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator

from monkeybot.core.attachments.catalog import SessionAttachmentCatalog
from monkeybot.core.attachments.store import AttachmentStore
from monkeybot.core.context import TurnContext
from monkeybot.core.hooks import HookManager
from monkeybot.core.llm.provider import Provider
from monkeybot.core.llm.usage import Usage
from monkeybot.core.logging_utils import kv
from monkeybot.core.persistence.backends import HistoryStore
from monkeybot.core.persistence.transcript import TranscriptWriter
from monkeybot.core.tools.inspector import ToolInspector
from monkeybot.core.types.content_blocks import ContentBlock
from monkeybot.core.verifier.binding import bind_verifier_session, reset_verifier_session

from .context_budget import SUMMARY_TRIGGER_RATIO
from .error_text import client_error_text
from .events import AgentEvent, Error, TurnComplete
from .input_admission import InputAdmission
from .loop_hooks import _drain_hook_settlement
from .loop_messages import _normalize_user_content
from .loop_ports import ToolExecutorPort
from .loop_usage import _effective_max_turns, _usage_to_totals
from .provider_retry import RetryPolicy
from .turn_loop import _drain_verdicts, _run_inner, _verdict_grace_s

__all__ = [
    "SUMMARY_TRIGGER_RATIO",
    "ToolExecutorPort",
    "run",
]

logger = logging.getLogger("monkeybot.core.runtime.loop")


async def run(
    user_content: str | list[ContentBlock],
    ctx: TurnContext,
    *,
    provider: Provider,
    history: HistoryStore,
    inspectors: list[ToolInspector],
    tool_executor: ToolExecutorPort,
    cancelled: asyncio.Event | None = None,
    max_turns: int | None = None,
    hook_manager: HookManager | None = None,
    attachment_store: AttachmentStore | None = None,
    attachment_catalog: SessionAttachmentCatalog | None = None,
    transcript_writer: TranscriptWriter | None = None,
    vertex_google_search: bool = False,
    input_admission: InputAdmission | None = None,
    input_provenance: str = "human",
    retry_policy: RetryPolicy | None = None,
    stream_idle_timeout_s: float | None = None,
) -> AsyncIterator[AgentEvent]:
    usage = Usage()
    t0 = time.monotonic()
    trace_id_capture: list[str | None] = [None]
    blocks = _normalize_user_content(user_content)
    effective_max = _effective_max_turns(max_turns, ctx.config)
    mailbox = ctx.verdict_mailbox
    if mailbox is not None:
        mailbox.open_request(ctx.thread_id, ctx.request_id)
    token = bind_verifier_session(provider, ctx.model)
    logger.debug(
        "harness run start %s",
        kv(
            request_id=ctx.request_id,
            thread_id=ctx.thread_id,
            model=ctx.model,
            max_turns=effective_max,
        ),
    )
    terminal_error: str | None = None
    try:
        async for evt in _run_inner(
            blocks,
            ctx,
            provider=provider,
            history=history,
            inspectors=inspectors,
            tool_executor=tool_executor,
            cancelled=cancelled,
            max_turns=max_turns,
            usage=usage,
            hook_manager=hook_manager,
            trace_id_out=trace_id_capture,
            attachment_store=attachment_store,
            attachment_catalog=attachment_catalog,
            transcript_writer=transcript_writer,
            vertex_google_search=vertex_google_search,
            input_admission=input_admission,
            input_provenance=input_provenance,
            retry_policy=retry_policy,
            stream_idle_timeout_s=stream_idle_timeout_s,
        ):
            yield evt
    except asyncio.CancelledError:
        try:
            cur = asyncio.current_task()
            if cur is not None and getattr(cur, "uncancel", None):
                cur.uncancel()
        except Exception:
            logger.warning(
                "uncancel cleanup failed %s",
                kv(request_id=ctx.request_id, thread_id=ctx.thread_id),
                exc_info=True,
            )
        terminal_error = "Request cancelled"
    except Exception as exc:
        logger.exception(
            "harness turn failed %s",
            kv(request_id=ctx.request_id, thread_id=ctx.thread_id),
        )
        terminal_error = client_error_text(exc, request_id=ctx.request_id)
    finally:
        try:
            await _drain_hook_settlement(hook_manager)
            async for verdict_evt in _drain_verdicts(ctx, history, grace_s=_verdict_grace_s(ctx)):
                yield verdict_evt
            mailbox = ctx.verdict_mailbox
            if mailbox is not None:
                mailbox.clear_request(ctx.thread_id, ctx.request_id)
            if terminal_error is not None:
                yield Error(request_id=ctx.request_id, error=terminal_error)
            usage.duration_ms = int((time.monotonic() - t0) * 1000)
            logger.debug(
                "harness run end %s",
                kv(
                    request_id=ctx.request_id,
                    thread_id=ctx.thread_id,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    duration_ms=usage.duration_ms,
                ),
            )
            yield TurnComplete(
                request_id=ctx.request_id,
                usage=_usage_to_totals(usage),
                trace_id=trace_id_capture[0],
            )
        finally:
            reset_verifier_session(token)
