from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator

from monkeybot.core.attachments.refs import tool_media_to_refs
from monkeybot.core.attachments.store import AttachmentStore
from monkeybot.core.context import TurnContext
from monkeybot.core.context.epoch import ContextEpochTracker
from monkeybot.core.hooks import HookEvent, HookManager
from monkeybot.core.llm.provider import Message, Provider
from monkeybot.core.llm.usage import Usage
from monkeybot.core.logging_utils import kv
from monkeybot.core.persistence.backends import HistoryStore
from monkeybot.core.runtime.context_budget import ContextBudgeter
from monkeybot.core.runtime.read_dedupe import remember_stored_reads, replace_repeated_reads
from monkeybot.core.types.content_blocks import ContentBlock

from .background_summary import apply_pending_summary
from .compaction_core import (
    _COMPACTION_SUMMARY_SYSTEM,
    _MAX_SUMMARY_HALVINGS,
    _PINNED_NOTIFICATION_TYPES,
    _POST_COMPACTION_STANDING,
    _POST_COMPACTION_STANDING_HEADING,
    _SUMMARY_LEAD,
    _SUMMARY_SEPARATOR,
    _TRAILER_MAX_FILES,
    _WORKSPACE_STATE_HEADING,
    HISTORY_LOAD_MAX,
    SUMMARY_KEEP_HEAD_COUNT,
    SUMMARY_KEEP_TAIL_MIN,
    SUMMARY_KEEP_TAIL_RATIO,
    _carry_line,
    _estimate_message_tokens,
    _extend_tail_to_keep_tool_pairs,
    _finalize_summary_row,
    _generate_summary_text,
    _intent_facts_from_ctx,
    _is_pinned_block,
    _is_pinned_history_row,
    _is_unpersisted_repair,
    _message_tool_ids,
    _middle_summary_lines,
    _pack_summary_chunk,
    _raw_block_char_count,
    _raw_message_char_count,
    _split_accountable,
    _stamp_summary,
    _stream_summary,
    _summarization_viable,
    _summarize_chunk,
    _summary_fits,
    _summary_request_tokens,
    _summary_transcript,
    _SummaryTranscript,
    _summary_user_text,
    _trim_line_to_budget,
    _workspace_trailer_from_ctx,
    bind_summary_transcript,
    protect_recent_count,
    rebuild_compacted_history,
    replace_history_archiving,
    reset_summary_transcript,
    split_messages_for_compaction,
    truncate_history_preserving_pins,
)
from .events import AgentEvent, ContextSummarized, ContextSummarizing, ContextUsage
from .loop_hooks import _HOOK_READ_TIMEOUT_S, _fire_hook
from .loop_messages import _load_agent_chat_history
from .loop_usage import _prompt_input_tokens_for_history
from .prompt_ledger import PromptTokenLedger

logger = logging.getLogger("monkeybot.core.runtime.loop.history_compaction")


async def _await_history_write(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    try:
        await task
    except Exception:
        logger.exception("background assistant history write failed")


async def _fire_history_compacted(
    hook_manager: HookManager | None, ctx: TurnContext, *, turns_summarized: int
) -> None:
    if turns_summarized <= 0:
        return
    ledger = ctx.read_ledger
    if ledger is not None:
        ledger.clear()
    await _fire_hook(
        hook_manager,
        event=HookEvent.HISTORY_COMPACTED,
        ctx=ctx,
        timeout_s=_HOOK_READ_TIMEOUT_S,
        turns_summarized=turns_summarized,
    )


async def _compact_history_if_needed(
    *,
    thread_id: str,
    history: HistoryStore,
    provider: Provider,
    model: str,
    window_tokens: int,
    intent_facts: str | None = None,
    workspace_trailer: str | None = None,
) -> int:
    applied = await apply_pending_summary(
        thread_id=thread_id,
        history=history,
        model=model,
        window_tokens=window_tokens,
        workspace_trailer=workspace_trailer,
    )
    if applied is not None:
        return applied
    return await _summarize_history(
        thread_id,
        history,
        provider,
        model,
        window_tokens=window_tokens,
        intent_facts=intent_facts,
        workspace_trailer=workspace_trailer,
    )


async def _append_budgeted_tool_responses(
    *,
    chunk_responses: list[ContentBlock],
    ctx: TurnContext,
    history: HistoryStore,
    usage: Usage,
    budgeter: ContextBudgeter,
    provider: Provider,
    vertex_google_search: bool = False,
    epoch: ContextEpochTracker | None = None,
    hook_manager: HookManager | None = None,
    prompt_ledger: PromptTokenLedger | None = None,
    attachment_store: AttachmentStore | None = None,
) -> AsyncIterator[AgentEvent]:
    prepared, decisions = await replace_repeated_reads(
        chunk_responses,
        history=history,
        thread_id=ctx.thread_id,
        ledger=ctx.read_ledger,
    )
    trimmed, needs_compaction = budgeter.fit_content_blocks(prepared)
    stored = tool_media_to_refs(
        trimmed,
        attachment_store=attachment_store,
        session_id=ctx.session_id,
    )
    await history.append(
        ctx.thread_id,
        Message(role="user", content=stored),
    )
    remember_stored_reads(trimmed, decisions, ctx.read_ledger)
    usage.estimated_prompt_tokens = max(usage.estimated_prompt_tokens, budgeter.used_tokens)
    current = budgeter.used_tokens
    if needs_compaction:
        yield ContextSummarizing(
            request_id=ctx.request_id,
            estimated_tokens=current,
            context_window_tokens=ctx.context_window_tokens,
        )
        try:
            turns_summarized = await _compact_history_if_needed(
                thread_id=ctx.thread_id,
                history=history,
                provider=provider,
                model=ctx.model,
                window_tokens=ctx.context_window_tokens,
                intent_facts=_intent_facts_from_ctx(ctx),
                workspace_trailer=_workspace_trailer_from_ctx(ctx),
            )
        except Exception:
            logger.warning(
                "post-tool summarization failed %s; continuing",
                kv(request_id=ctx.request_id, thread_id=ctx.thread_id),
                exc_info=True,
            )
            turns_summarized = 0
        await _fire_history_compacted(hook_manager, ctx, turns_summarized=turns_summarized)
        yield ContextSummarized(
            request_id=ctx.request_id,
            turns_summarized=turns_summarized,
        )
        if turns_summarized > 0:
            if epoch is not None:
                epoch.begin_new_epoch()
            if prompt_ledger is not None:
                prompt_ledger.invalidate()
            chat_messages = await _load_agent_chat_history(history, ctx.thread_id)
            post = await _prompt_input_tokens_for_history(
                ctx=ctx,
                chat_messages=chat_messages,
                provider=provider,
                attachment_store=attachment_store,
                attachment_catalog=None,
                vertex_google_search=vertex_google_search,
                epoch=epoch,
            )
            usage.estimated_prompt_tokens = max(usage.estimated_prompt_tokens, post)
            current = post
    yield ContextUsage(
        request_id=ctx.request_id,
        estimated_tokens=current,
        context_window_tokens=ctx.context_window_tokens,
    )


async def _summarize_history(
    thread_id: str,
    history: HistoryStore,
    provider: Provider,
    model: str,
    *,
    window_tokens: int,
    intent_facts: str | None = None,
    workspace_trailer: str | None = None,
) -> int:
    messages = await history.load(thread_id)
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=window_tokens)
    if not _middle_summary_lines(middle, window_tokens=window_tokens):
        return 0
    logger.debug(
        "history compaction split %s",
        kv(
            thread_id=thread_id,
            window_tokens=window_tokens,
            head=len(head),
            middle=len(middle),
            tail=len(tail),
            tail_budget=max(1, int(max(1, window_tokens) * SUMMARY_KEEP_TAIL_RATIO)),
        ),
    )
    summary_text = await _generate_summary_text(
        provider,
        model,
        middle,
        window_tokens=window_tokens,
        intent_facts=intent_facts,
    )
    if not summary_text:
        return 0
    summary_row = _finalize_summary_row(summary_text, workspace_trailer)
    merged = rebuild_compacted_history(messages, head=head, summary=summary_row, tail=tail)
    await replace_history_archiving(
        history,
        thread_id,
        merged,
        reason="compaction",
        summary=summary_row,
    )
    logger.debug(
        "history compaction reset %s",
        kv(
            thread_id=thread_id,
            turns_summarized=len(middle),
            kept_rows=len(merged),
        ),
    )
    return len(middle)


__all__ = [
    "HISTORY_LOAD_MAX",
    "SUMMARY_KEEP_HEAD_COUNT",
    "SUMMARY_KEEP_TAIL_MIN",
    "SUMMARY_KEEP_TAIL_RATIO",
    "_COMPACTION_SUMMARY_SYSTEM",
    "_MAX_SUMMARY_HALVINGS",
    "_PINNED_NOTIFICATION_TYPES",
    "_POST_COMPACTION_STANDING",
    "_POST_COMPACTION_STANDING_HEADING",
    "_SUMMARY_LEAD",
    "_SUMMARY_SEPARATOR",
    "_SummaryTranscript",
    "_TRAILER_MAX_FILES",
    "_WORKSPACE_STATE_HEADING",
    "_append_budgeted_tool_responses",
    "_await_history_write",
    "_carry_line",
    "_compact_history_if_needed",
    "_estimate_message_tokens",
    "_extend_tail_to_keep_tool_pairs",
    "_finalize_summary_row",
    "_fire_history_compacted",
    "_generate_summary_text",
    "_intent_facts_from_ctx",
    "_is_pinned_block",
    "_is_pinned_history_row",
    "_is_unpersisted_repair",
    "_message_tool_ids",
    "_middle_summary_lines",
    "_pack_summary_chunk",
    "_raw_block_char_count",
    "_raw_message_char_count",
    "_split_accountable",
    "_stamp_summary",
    "_stream_summary",
    "_summarization_viable",
    "_summarize_chunk",
    "_summarize_history",
    "_summary_fits",
    "_summary_request_tokens",
    "_summary_transcript",
    "_summary_user_text",
    "_trim_line_to_budget",
    "_workspace_trailer_from_ctx",
    "bind_summary_transcript",
    "protect_recent_count",
    "rebuild_compacted_history",
    "replace_history_archiving",
    "reset_summary_transcript",
    "split_messages_for_compaction",
    "truncate_history_preserving_pins",
]
