from __future__ import annotations

import inspect
import json
import logging
import uuid
from collections.abc import Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from typing import Any, cast

from monkeybot.core.attachments.config import IMAGE_MIME_TYPES
from monkeybot.core.attachments.text import parse_attachment_descriptor_text
from monkeybot.core.coding.verification_gate import last_proven_verification
from monkeybot.core.context import TurnContext
from monkeybot.core.llm.context_overflow import is_context_overflow
from monkeybot.core.llm.provider import (
    Done,
    Message,
    Provider,
    ProviderCallHints,
    TextDelta,
    ThinkingDelta,
    UsageEvent,
    provider_stream,
)
from monkeybot.core.logging_utils import kv
from monkeybot.core.messages.tool_integrity import interrupted_tool_result_text
from monkeybot.core.messages.transform_context import (
    _PROVIDER_EXCLUDED_BLOCKS,
    is_provider_visible,
)
from monkeybot.core.persistence.backends import HistoryStore
from monkeybot.core.persistence.row_ids import new_row_id
from monkeybot.core.persistence.thread_summary import CONTEXT_SUMMARY_PREFIX
from monkeybot.core.persistence.transcript import TranscriptWriter
from monkeybot.core.runtime.context_budget import (
    _CHARS_PER_TOKEN,
    _head_and_tail,
    estimate_tokens,
    estimate_tokens_from_char_count,
    summary_input_budget,
)
from monkeybot.core.types.content_blocks import (
    IMAGE_TOKEN_ESTIMATE,
    AttachmentRef,
    ContentBlock,
    File,
    Image,
    RedactedThinking,
    SystemNotification,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)

from .loop_messages import _summary_line_for_message

logger = logging.getLogger("monkeybot.core.runtime.loop.history_compaction")


@dataclass(frozen=True, slots=True)
class _SummaryTranscript:
    writer: TranscriptWriter
    request_id: str
    inner_turn: int


_summary_transcript: ContextVar[_SummaryTranscript | None] = ContextVar(
    "monkeybot_summary_transcript",
    default=None,
)


def bind_summary_transcript(
    writer: TranscriptWriter, *, request_id: str, inner_turn: int
) -> Token[_SummaryTranscript | None]:
    return _summary_transcript.set(
        _SummaryTranscript(writer=writer, request_id=request_id, inner_turn=inner_turn)
    )


def reset_summary_transcript(token: Token[_SummaryTranscript | None]) -> None:
    _summary_transcript.reset(token)


def _intent_facts_from_ctx(ctx: TurnContext) -> str | None:
    ledger = ctx.goal_ledger
    if ledger is None:
        return None
    try:
        return ledger.compaction_facts(ctx.thread_id)
    except Exception:
        logger.warning(
            "goal_ledger compaction facts failed %s",
            kv(thread_id=ctx.thread_id, request_id=ctx.request_id),
            exc_info=True,
        )
        return None


_WORKSPACE_STATE_HEADING = "## Workspace state (harness-generated)"
_TRAILER_MAX_FILES = 25


def _workspace_trailer_from_ctx(ctx: TurnContext) -> str | None:
    ledger = ctx.read_ledger
    if ledger is None:
        return None
    lines: list[str] = []
    written = sorted(ledger.written)
    if written:
        shown = ", ".join(written[:_TRAILER_MAX_FILES])
        if len(written) > _TRAILER_MAX_FILES:
            shown += f", +{len(written) - _TRAILER_MAX_FILES} more"
        lines.append(f"- Files written this session: {shown}")
    config = ctx.config
    patterns = config.coding.verification_gate.verify_commands if config is not None else ()
    verify = last_proven_verification(ledger.recent_commands, patterns) if patterns else None
    if verify is not None:
        outcome = "passed" if verify.exit_code == 0 else "FAILED"
        lines.append(
            f"- Last verification run: `{verify.command}` → exit {verify.exit_code} ({outcome})"
        )
    if not lines:
        return None
    lines.append(
        "- File contents read before this point are no longer in context: "
        "`read_file` again before editing."
    )
    return "\n".join([_WORKSPACE_STATE_HEADING, *lines])


HISTORY_LOAD_MAX = 5000

SUMMARY_KEEP_HEAD_COUNT = 1
SUMMARY_KEEP_TAIL_RATIO = 0.20
SUMMARY_KEEP_TAIL_MIN = 2

_COMPACTION_SUMMARY_SYSTEM = """\
Output exactly the Markdown structure shown inside <template> and keep the \
section order unchanged. Do not include the <template> tags in your response.
<template>
## Objective
- [one or two brief sentences describing what the user is trying to accomplish]

## Important Details
- [constraints/preferences, decisions and why, important facts/assumptions, \
exact context needed to continue, or "(none)"]
- [answer-format / output contract from the user, verbatim when present \
(e.g. `Qxx:` / `Evidence:` lines); otherwise omit this bullet]

## Work State
### Completed
- [finished work, verified facts, or changes made; otherwise "(none)"]
- [explicit task-progress ranges when present, verbatim \
(e.g. "Q01–Q22 answered with evidence; Q23–Q48 remaining")]

### Active
- [current work, partial changes, or investigation state; otherwise "(none)"]

### Blocked
- [blockers, failing commands, or unknowns; otherwise "(none)"]

## Next Move
1. [immediate concrete action, or "(none)"]
2. [next action if known, or "(none)"]

## Relevant Files
- [file or directory path: why it matters, or "(none)"]
</template>

Rules:
- Keep every section, even when empty.
- Use terse bullets, not prose paragraphs.
- Preserve exact file paths, symbols, commands, error strings, URLs, and \
identifiers when known.
- Preserve, verbatim, any explicit task-progress state and any answer-format \
contract stated by the user.
- Preserve tool-strategy commitments under Important Details or Work State \
(e.g. search-first for codebase Q&A; glob for locate-a-file / assets).
- Do not mention the summary process or that context was compacted.\
"""

_POST_COMPACTION_STANDING_HEADING = "## Standing instructions (still in effect after compaction)"
_POST_COMPACTION_STANDING = f"""\
{_POST_COMPACTION_STANDING_HEADING}
Harness rules still apply: prefer `grep` / `glob` before broad exploration for codebase Q&A; \
`read_file` (or `glob` for binary assets) before `Evidence:` citations; keep incremental \
answers in a workspace file for long multi-item tasks; preserve any user answer-format \
contract verbatim. File contents seen before this point are gone from context: `read_file` \
again before editing.\
"""


def _raw_block_char_count(block: ContentBlock) -> int:
    if isinstance(block, Text):
        return len(block.text)
    if isinstance(block, ToolRequest):
        return len(json.dumps(block.args, sort_keys=True))
    if isinstance(block, ToolResponse):
        return sum(_raw_block_char_count(b) for b in block.result)
    if isinstance(block, Image):
        return IMAGE_TOKEN_ESTIMATE * _CHARS_PER_TOKEN
    if isinstance(block, File):
        return len(block.data) + len(block.mime_type)
    if isinstance(block, Thinking):
        return len(block.thinking) + len(block.signature)
    if isinstance(block, RedactedThinking):
        return len(block.data)
    if isinstance(block, AttachmentRef):
        if block.mime_type in IMAGE_MIME_TYPES:
            return IMAGE_TOKEN_ESTIMATE * _CHARS_PER_TOKEN
        recorded = (block.metadata or {}).get("base64_chars")
        if isinstance(recorded, int) and not isinstance(recorded, bool) and recorded >= 0:
            return recorded + len(block.mime_type)
        return len(block.attachment_id) + len(block.mime_type)
    return len(type(block).__name__)


def _raw_message_char_count(message: Message) -> int:
    content = message.content
    if not content:
        return 0
    has_tool_request = any(isinstance(b, ToolRequest) for b in content)
    drop_thinking = message.role == "assistant" and not has_tool_request
    total = 0
    for block in content:
        if isinstance(block, _PROVIDER_EXCLUDED_BLOCKS):
            continue
        if drop_thinking and isinstance(block, (Thinking, RedactedThinking)):
            continue
        total += _raw_block_char_count(block)
    return total


def _estimate_message_tokens(message: Message) -> int:
    return estimate_tokens_from_char_count(_raw_message_char_count(message))


_PINNED_NOTIFICATION_TYPES = frozenset({"verifierVerdict"})


def _is_pinned_block(block: ContentBlock) -> bool:
    if isinstance(block, SystemNotification):
        return block.notification_type in _PINNED_NOTIFICATION_TYPES
    return isinstance(block, Text) and parse_attachment_descriptor_text(block.text) is not None


def _is_pinned_history_row(msg: Message) -> bool:
    return bool(msg.content) and all(_is_pinned_block(block) for block in msg.content)


def _message_tool_ids(message: Message) -> tuple[set[str], set[str]]:
    requests: set[str] = set()
    responses: set[str] = set()
    for block in message.content:
        if isinstance(block, ToolRequest) and block.id:
            requests.add(block.id)
        elif isinstance(block, ToolResponse) and block.id and not _is_unpersisted_repair(block):
            responses.add(block.id)
    return requests, responses


def _is_unpersisted_repair(block: ToolResponse) -> bool:
    expected = interrupted_tool_result_text(block.tool_name)
    return block.is_error and any(
        isinstance(part, Text) and part.text == expected for part in block.result
    )


def _extend_tail_to_keep_tool_pairs(
    messages: Sequence[Message], tail: list[Message]
) -> list[Message]:
    if not tail:
        return tail
    start = len(messages) - len(tail)
    if start <= 0:
        return tail
    before = next((m for m in reversed(messages[:start]) if is_provider_visible(m)), None)
    in_split_turn = before is not None and before.role == "assistant"
    wanted: set[str] = set()
    for message in tail:
        if not is_provider_visible(message):
            continue
        if message.role == "assistant":
            if in_split_turn:
                continue
            break
        in_split_turn = False
        wanted |= _message_tool_ids(message)[1]
    if not wanted:
        return tail
    keep_from: int | None = None
    in_assistant_turn = False
    for index in range(start - 1, -1, -1):
        message = messages[index]
        if not is_provider_visible(message):
            continue
        if message.role == "assistant":
            in_assistant_turn = True
            if _message_tool_ids(message)[0] & wanted:
                keep_from = index
        elif in_assistant_turn:
            break
    if keep_from is None:
        return tail
    return list(messages[keep_from:])


def _split_accountable(
    messages: Sequence[Message],
    *,
    window_tokens: int,
    keep_tail_tokens: int | None = None,
) -> tuple[list[Message], list[Message], list[Message]]:
    n = len(messages)
    visible = [is_provider_visible(m) for m in messages]
    min_for_middle = SUMMARY_KEEP_HEAD_COUNT + SUMMARY_KEEP_TAIL_MIN + 1
    if sum(visible) < min_for_middle:
        return list(messages), [], []

    head_end = 0
    seen = 0
    for i, is_visible in enumerate(visible):
        if is_visible:
            seen += 1
            if seen == SUMMARY_KEEP_HEAD_COUNT:
                head_end = i + 1
                break
    inline_tail_budget = max(1, int(max(1, window_tokens) * SUMMARY_KEEP_TAIL_RATIO))
    tail_budget = inline_tail_budget if keep_tail_tokens is None else max(1, keep_tail_tokens)
    head = list(messages[:head_end])
    head_tokens = sum(
        _estimate_message_tokens(msg)
        for msg, is_visible in zip(head, visible[:head_end], strict=True)
        if is_visible
    )
    if head_tokens > inline_tail_budget:
        head = []
        head_end = 0
    max_tail = n - head_end - 1

    tail_rev: list[Message] = []
    visible_in_tail = 0
    used = 0
    for i in range(n - 1, head_end - 1, -1):
        if len(tail_rev) >= max_tail:
            break
        msg = messages[i]
        if visible[i]:
            tok = _estimate_message_tokens(msg)
            if visible_in_tail >= 1 and used + tok > tail_budget:
                break
            used += tok
            visible_in_tail += 1
        tail_rev.append(msg)

    tail = _extend_tail_to_keep_tool_pairs(messages, list(reversed(tail_rev)))
    tail_start = n - len(tail)
    if tail_start < head_end:
        head = list(messages[:tail_start])
        middle = []
    else:
        middle = list(messages[head_end:tail_start])
    return head, middle, tail


def split_messages_for_compaction(
    messages: Sequence[Message],
    *,
    window_tokens: int,
    keep_tail_tokens: int | None = None,
) -> tuple[list[Message], list[Message], list[Message]]:
    accountable = [msg for msg in messages if not _is_pinned_history_row(msg)]
    return _split_accountable(
        accountable,
        window_tokens=window_tokens,
        keep_tail_tokens=keep_tail_tokens,
    )


def _message_match_key(msg: Message) -> str | int:
    return msg.row_id if msg.row_id else id(msg)


def rebuild_compacted_history(
    original: Sequence[Message],
    *,
    head: Sequence[Message],
    summary: Message,
    tail: Sequence[Message],
) -> list[Message]:
    head_keys = {_message_match_key(msg) for msg in head}
    tail_keys = {_message_match_key(msg) for msg in tail}
    result: list[Message] = []
    summary_placed = False
    for msg in original:
        if _is_pinned_history_row(msg):
            result.append(msg)
            continue
        key = _message_match_key(msg)
        if key in head_keys:
            result.append(msg)
            continue
        if key in tail_keys:
            if not summary_placed:
                result.append(summary)
                summary_placed = True
            result.append(msg)
            continue
        if not summary_placed:
            result.append(summary)
            summary_placed = True
    if not summary_placed:
        result.append(summary)
    return result


def protect_recent_count(
    messages: Sequence[Message],
    *,
    window_tokens: int,
) -> int:
    _, _, tail = split_messages_for_compaction(messages, window_tokens=window_tokens)
    if not tail:
        return min(len(messages), SUMMARY_KEEP_TAIL_MIN)
    tail_ids = {id(msg) for msg in tail}
    for i, msg in enumerate(messages):
        if id(msg) in tail_ids:
            return len(messages) - i
    return len(tail)


def truncate_history_preserving_pins(
    messages: Sequence[Message],
    *,
    max_rows: int,
) -> list[Message]:
    if max_rows <= 0:
        return []
    if len(messages) <= max_rows:
        return list(messages)
    pinned = [msg for msg in messages if _is_pinned_history_row(msg)]
    accountable = [msg for msg in messages if not _is_pinned_history_row(msg)]
    keep_accountable_n = max(0, max_rows - len(pinned))
    keep_accountable = accountable[-keep_accountable_n:] if keep_accountable_n else []
    keep_ids = {id(msg) for msg in keep_accountable}
    keep_ids.update(id(msg) for msg in pinned)
    kept = [msg for msg in messages if id(msg) in keep_ids]
    if len(kept) <= max_rows:
        return kept
    overflow = len(kept) - max_rows
    pinned_ids = {id(msg) for msg in pinned}
    dropped = 0
    trimmed: list[Message] = []
    for msg in kept:
        if dropped < overflow and id(msg) in pinned_ids:
            dropped += 1
            continue
        trimmed.append(msg)
    return trimmed


def _middle_summary_lines(middle: Sequence[Message], *, window_tokens: int) -> list[str]:
    return [
        line for m in middle if (line := _summary_line_for_message(m, window_tokens=window_tokens))
    ]


def _summarization_viable(
    messages: Sequence[Message],
    *,
    window_tokens: int,
) -> bool:
    _, middle, _ = split_messages_for_compaction(messages, window_tokens=window_tokens)
    return bool(_middle_summary_lines(middle, window_tokens=window_tokens))


_SUMMARY_LEAD = "Create a structured summary from the conversation segment below.\n\n"
_SUMMARY_SEPARATOR = "\n\n---\n\n"
_MAX_SUMMARY_HALVINGS = 3


def _summary_user_text(lines: Sequence[str], intent_facts: str | None) -> str:
    user_text = _SUMMARY_LEAD + _SUMMARY_SEPARATOR.join(lines)
    if intent_facts:
        user_text = intent_facts + "\n\n" + user_text
    return user_text


def _summary_request_tokens(lines: Sequence[str], intent_facts: str | None) -> int:
    return estimate_tokens(_COMPACTION_SUMMARY_SYSTEM) + estimate_tokens(
        _summary_user_text(lines, intent_facts)
    )


def _summary_fits(lines: Sequence[str], intent_facts: str | None, budget: int) -> bool:
    return _summary_request_tokens(lines, intent_facts) <= budget


def _trim_line_to_budget(
    prefix: Sequence[str],
    line: str,
    *,
    budget: int,
    intent_facts: str | None,
) -> str:
    if _summary_fits([*prefix, line], intent_facts, budget):
        return line
    lo = 1
    hi = len(line)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        trimmed = _head_and_tail(line, mid)
        if trimmed and _summary_fits([*prefix, trimmed], intent_facts, budget):
            best = trimmed
            lo = mid + 1
        else:
            hi = mid - 1
    if best:
        return best
    return line[:1] or line


def _carry_line(summary: str) -> str:
    return f"assistant: {CONTEXT_SUMMARY_PREFIX}\n{summary}"


def _pack_summary_chunk(
    lines: list[str],
    index: int,
    *,
    carry: str | None,
    budget: int,
    intent_facts: str | None,
) -> tuple[list[str], int]:
    chunk: list[str] = []
    if carry:
        chunk.append(_carry_line(carry))
        if not _summary_fits(chunk, intent_facts, budget):
            chunk[0] = _trim_line_to_budget([], chunk[0], budget=budget, intent_facts=intent_facts)
    start = index
    while index < len(lines):
        if _summary_fits([*chunk, lines[index]], intent_facts, budget):
            chunk.append(lines[index])
            index += 1
            continue
        if index > start:
            break
        lines[index] = _trim_line_to_budget(
            chunk, lines[index], budget=budget, intent_facts=intent_facts
        )
        chunk.append(lines[index])
        index += 1
        break
    if index == start:
        raise RuntimeError("summary packing did not advance")
    return chunk, index


async def _generate_summary_text(
    provider: Provider,
    model: str,
    middle: Sequence[Message],
    *,
    window_tokens: int,
    intent_facts: str | None = None,
) -> str | None:
    source = _middle_summary_lines(middle, window_tokens=window_tokens)
    if not source:
        return None
    budget = summary_input_budget(window_tokens)
    summary: str | None = None
    index = 0
    halvings = 0
    while index < len(source):
        call_budget = budget
        while True:
            working = list(source)
            chunk, next_index = _pack_summary_chunk(
                working,
                index,
                carry=summary,
                budget=call_budget,
                intent_facts=intent_facts,
            )
            try:
                summary = await _summarize_chunk(provider, model, chunk, intent_facts=intent_facts)
            except Exception as exc:
                if not is_context_overflow(exc) or halvings >= _MAX_SUMMARY_HALVINGS:
                    raise
                halvings += 1
                call_budget = max(1, call_budget // 2)
                logger.warning(
                    "summary call exceeded the window; halving the chunk %s",
                    kv(halving=halvings, budget=call_budget),
                )
                continue
            index = next_index
            break
    return summary


async def _summarize_chunk(
    provider: Provider,
    model: str,
    lines: Sequence[str],
    *,
    intent_facts: str | None,
) -> str:
    summarize_messages = [
        Message(
            role="system",
            content=[Text(text=_COMPACTION_SUMMARY_SYSTEM)],
        ),
        Message(
            role="user",
            content=[Text(text=_summary_user_text(lines, intent_facts))],
        ),
    ]
    binding = _summary_transcript.get()
    exchange_id = uuid.uuid4().hex if binding is not None else None
    summary_text = ""
    thinking_text = ""
    usage: dict[str, object] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }
    recorded = False
    try:
        if binding is not None and exchange_id is not None:
            await binding.writer.write_provider_request(
                request_id=binding.request_id,
                inner_turn=binding.inner_turn,
                model=model,
                messages=[message.to_dict() for message in summarize_messages],
                tools=[],
                thinking_budget=None,
                exchange_id=exchange_id,
            )
            recorded = True
        summary_text, thinking_text, usage = await _stream_summary(
            provider, summarize_messages, model=model
        )
        return summary_text.strip() or "(empty summary)"
    finally:
        if recorded and binding is not None and exchange_id is not None:
            await binding.writer.write_provider_response(
                request_id=binding.request_id,
                inner_turn=binding.inner_turn,
                model=model,
                text=summary_text,
                thinking=thinking_text,
                tool_requests=[],
                usage=usage,
                exchange_id=exchange_id,
            )


def _accepts_hints_kwarg(provider: Provider) -> bool:
    try:
        params = inspect.signature(provider.stream).parameters
    except (TypeError, ValueError):
        return False
    return "hints" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


async def _stream_summary(
    provider: Provider,
    messages: Sequence[Message],
    *,
    model: str,
) -> tuple[str, str, dict[str, object]]:
    summary_text = ""
    thinking_text = ""
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    hints = ProviderCallHints(purpose="compaction_summary")
    if _accepts_hints_kwarg(provider):
        stream = cast(Any, provider).stream(messages, [], model=model, hints=hints)
    else:
        stream = cast(Any, provider_stream(provider, messages, [], model=model, hints=hints))
    try:
        async for ev in stream:
            if isinstance(ev, TextDelta):
                summary_text += ev.text
            elif isinstance(ev, ThinkingDelta):
                thinking_text += ev.text
            elif isinstance(ev, UsageEvent):
                input_tokens += ev.input_tokens
                output_tokens += ev.output_tokens
                cached_tokens += ev.cached_tokens
                cache_read_tokens += ev.cache_read_tokens
                cache_creation_tokens += ev.cache_creation_tokens
            elif isinstance(ev, Done):
                break
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()
    return (
        summary_text,
        thinking_text,
        {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_creation_tokens": cache_creation_tokens,
        },
    )


def _stamp_summary(
    messages: list[Message], summary: Message | None
) -> tuple[list[Message], str | None]:
    if summary is None:
        return list(messages), None
    row_id = summary.row_id or new_row_id()
    stamped = summary if summary.row_id == row_id else replace(summary, row_id=row_id)
    found = False
    out: list[Message] = []
    for message in messages:
        if message is summary:
            out.append(stamped)
            found = True
        else:
            out.append(message)
    if not found:
        logger.warning("compaction summary was not in the replacement history")
        return list(messages), None
    return out, row_id


async def replace_history_archiving(
    history: HistoryStore,
    thread_id: str,
    messages: list[Message],
    *,
    reason: str,
    summary: Message | None = None,
) -> int:
    stamped, summary_row_id = _stamp_summary(messages, summary)
    archive = getattr(history, "reset_archiving", None)
    if not callable(archive):
        logger.warning(
            "history store has no archive; dropped rows will not be recoverable %s",
            kv(thread_id=thread_id, reason=reason),
        )
        await history.reset(thread_id, stamped)
        return 0
    archived: int = await archive(
        thread_id,
        stamped,
        reason=reason,
        summary_row_id=summary_row_id,
    )
    return archived


def _finalize_summary_row(text: str, workspace_trailer: str | None) -> Message:
    summary_text = text.strip() or "(empty summary)"
    if workspace_trailer:
        summary_text = summary_text.split(_WORKSPACE_STATE_HEADING)[0].rstrip() or "(empty summary)"
        summary_text = f"{summary_text}\n\n{workspace_trailer}"
    if _POST_COMPACTION_STANDING_HEADING in summary_text:
        summary_body = f"{CONTEXT_SUMMARY_PREFIX}\n{summary_text}"
    else:
        summary_body = f"{CONTEXT_SUMMARY_PREFIX}\n{summary_text}\n\n{_POST_COMPACTION_STANDING}"
    return Message(
        role="assistant",
        content=[Text(text=summary_body)],
    )
