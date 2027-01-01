from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

from monkeybot.core.attachments.catalog import SessionAttachmentCatalog
from monkeybot.core.attachments.freeze import freeze_attachments_in_history
from monkeybot.core.context import (
    PendingResponseBusPort,
    TurnContext,
    refresh_memory_index,
    refresh_tools_after_loops_change,
    refresh_tools_after_mcp_change,
)
from monkeybot.core.hooks import HookEvent, HookManager, HookPayload
from monkeybot.core.llm.provider import Message, Provider, ToolCall, normalize_tool_call_args
from monkeybot.core.llm.realtime_provider import RealtimeToolCall
from monkeybot.core.logging_utils import kv
from monkeybot.core.mcp.session_visibility import servers_used_by_calls
from monkeybot.core.memory.ingest import persist_message
from monkeybot.core.messages.tool_integrity import cancelled_tool_result_text
from monkeybot.core.persistence.backends import HistoryStore
from monkeybot.core.persistence.row_ids import new_row_id
from monkeybot.core.persistence.transcript import TranscriptWriter
from monkeybot.core.runtime.events import (
    ActionRequiredEvent,
    AgentEvent,
    AssistantDelta,
    AssistantTextEnded,
    AttachmentDescriptorEvent,
    Error,
    Thinking,
    ToolCallResult,
    ToolCallStarted,
    ToolConfirmationRequestEvent,
    TurnComplete,
    UsageTotals,
)
from monkeybot.core.tools.inspector import InspectorToolCall, format_denial
from monkeybot.core.tools.permission import (
    grant_session_access,
    remember_always_approval,
    resource_for_call,
)
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.types.content_blocks import (
    ActionRequired,
    ContentBlock,
    ElicitationAction,
    Text,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.verifier.binding import bind_verifier_session, reset_verifier_session

from .loop_ports import ToolExecutorPort
from .tool_batch import (
    _MAX_CONCURRENT_SUBAGENTS,
    _await_user_response_any,
    _chunk_tool_calls,
    _note_registry_mutation,
    _parallel_safe_names,
    _parallel_tool_concurrency,
    _rejected_tool_batch_error,
    _should_reject_tool_batch,
    confirm_wait_stopped_by_user,
)
from .tool_dispatch import file_change_events

logger = logging.getLogger("monkeybot.core.runtime.realtime_loop")


_HOOK_PRE_TOOL_TIMEOUT_S = 1.5

_REALTIME_MCP_NEW_SESSION_NOTE = (
    "MCP registry updated on the harness. Newly enabled MCP tool schemas are not "
    "pushed into the live voice session; start a new realtime session to advertise "
    "them to the model (v1 has no reconnect/resume)."
)

_REALTIME_LOOPS_NEW_SESSION_NOTE = (
    "Scheduled-loop tool advertisement updated on the harness. Newly enabled loop "
    "tool schemas are not pushed into the live voice session; start a new realtime "
    "session to advertise them to the model (v1 has no reconnect/resume)."
)


def _record_realtime_mcp_use(
    ctx: TurnContext,
    tool_executor: Any,
    calls: Sequence[ToolCall],
) -> None:
    visibility = ctx.mcp_visibility
    if visibility is None or not calls:
        return
    mcp = getattr(tool_executor, "mcp", None)
    names = getattr(mcp, "known_server_names", None)
    known = list(names()) if callable(names) else []
    for server in servers_used_by_calls([(call.name, call.args) for call in calls], known):
        visibility.record_use(server)


def _user_text_from_content(blocks: Sequence[ContentBlock]) -> str:
    return " ".join(b.text.strip() for b in blocks if isinstance(b, Text) and b.text.strip())


def _elicitation_user_data_text(user_data: object) -> str:
    if user_data is None:
        return ""
    if isinstance(user_data, str):
        return user_data
    try:
        return json.dumps(user_data, sort_keys=True)
    except (TypeError, ValueError):
        return str(user_data)


async def _resolve_elicitation_blocks(
    blocks: Sequence[ContentBlock],
    *,
    ctx: TurnContext,
    pending_bus: PendingResponseBusPort | None,
) -> AsyncIterator[AgentEvent | list[ContentBlock]]:
    out: list[ContentBlock] = []
    for block in blocks:
        if not (isinstance(block, ActionRequired) and isinstance(block.data, ElicitationAction)):
            out.append(block)
            continue
        action = block.data
        elicitation_id = action.id.strip() or str(uuid.uuid4())
        if pending_bus is None:
            logger.warning(
                "realtime elicitation unavailable %s",
                kv(
                    request_id=ctx.request_id,
                    thread_id=ctx.thread_id,
                    elicitation_id=elicitation_id,
                ),
            )
            out.append(Text(text=f"{action.message} (elicitation unavailable)"))
            continue
        fut = pending_bus.register_pending(elicitation_id)
        yield ActionRequiredEvent(
            request_id=ctx.request_id,
            action_type="elicitation",
            id=elicitation_id,
            payload={
                "message": action.message,
                "requestedSchema": dict(action.requested_schema or {}),
            },
        )
        try:
            payload = await _await_user_response_any(
                pending_bus, fut, elicitation_id, config=ctx.config
            )
        except asyncio.CancelledError:
            raise
        if payload.get("_timeout"):
            out.append(Text(text="User did not respond to elicitation in time"))
            continue
        if payload.get("cancelled"):
            out.append(Text(text="User cancelled elicitation"))
            continue
        out.append(Text(text=_elicitation_user_data_text(payload.get("user_data"))))
    yield out


async def _fire_hook(
    hook_manager: HookManager | None,
    *,
    event: HookEvent,
    ctx: TurnContext,
    timeout_s: float,
    user_message: str | None = None,
    user_row_id: str | None = None,
    tool_name: str | None = None,
    tool_args: dict[str, Any] | None = None,
    tool_result: str | None = None,
    tool_error: str | None = None,
) -> HookPayload | None:
    if hook_manager is None:
        return None
    payload = HookPayload(
        event=event,
        thread_id=ctx.thread_id,
        request_id=ctx.request_id,
        ctx=ctx,
        user_message=user_message,
        user_row_id=user_row_id,
        tool_name=tool_name,
        tool_args=tool_args,
        tool_result=tool_result,
        tool_error=tool_error,
    )
    return await hook_manager.fire(payload, timeout_s=timeout_s)


def _blocks_to_sse_summary(blocks: Sequence[ContentBlock]) -> str:
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, Text):
            parts.append(block.text)
        else:
            parts.append(f"[{type(block).__name__}]")
    return "\n".join(parts)


def _tool_outcome(
    call: ToolCall,
    request_id: str,
    result: ToolExecutionResult,
) -> tuple[ToolCallResult, ToolResponse]:
    is_error = result.error is not None
    body = "" if is_error else _blocks_to_sse_summary(result.blocks)
    text = result.error if is_error else body
    response_blocks: list[ContentBlock] = (
        list(result.blocks) if not is_error else [Text(text=text or "")]
    )
    event = ToolCallResult(
        request_id=request_id,
        tool=call.name,
        result=body,
        error=result.error,
        call_id=call.call_id,
    )
    response = ToolResponse(
        id=call.call_id,
        tool_name=call.name,
        result=response_blocks,
        is_error=is_error,
    )
    return event, response


@dataclasses.dataclass
class _RealtimeInspectorGate:
    allowed: bool = True
    denial_message: str | None = None
    denial_code: str | None = None
    denial_kind: str | None = None
    aborted: bool = False
    settled_responses: list[ToolResponse] = dataclasses.field(default_factory=list)


async def _resolve_realtime_inspector_decision(
    *,
    call: ToolCall,
    call_index: int,
    pending_calls: Sequence[ToolCall],
    ctx: TurnContext,
    inspectors: Sequence[Any] | None,
    pending_bus: PendingResponseBusPort | None,
    outcome: _RealtimeInspectorGate,
) -> AsyncIterator[AgentEvent]:
    inspector_call = InspectorToolCall(call_id=call.call_id, name=call.name, args=dict(call.args))
    confirms = 0
    approved_stamps: set[tuple[str | None, str]] = set()
    for insp in inspectors or []:
        while True:
            decision = await insp.check(inspector_call, ctx)
            if decision.kind == "allow":
                break
            if decision.kind == "deny":
                outcome.allowed = False
                outcome.denial_message = decision.message
                outcome.denial_code = decision.error_code
                outcome.denial_kind = decision.error_kind
                return
            grant_resource = decision.grant_key or resource_for_call(inspector_call)
            stamp = (decision.grant_kind, grant_resource)
            if stamp in approved_stamps:
                break
            confirms += 1
            if confirms > 8:
                outcome.allowed = False
                outcome.denial_message = "Too many approval prompts for one tool call."
                return
            if pending_bus is None:
                outcome.allowed = False
                outcome.denial_message = (
                    decision.message or "Confirmation required but realtime HITL is unavailable"
                )
                logger.warning(
                    "realtime HITL unavailable %s",
                    kv(
                        request_id=ctx.request_id,
                        thread_id=ctx.thread_id,
                        call_id=call.call_id,
                        tool=call.name,
                    ),
                )
                return
            fut = pending_bus.register_pending(call.call_id)
            yield ToolConfirmationRequestEvent(
                request_id=ctx.request_id,
                tool_call_id=call.call_id,
                tool_name=call.name,
                arguments=dict(call.args),
                prompt=decision.message,
            )
            try:
                payload = await _await_user_response_any(
                    pending_bus, fut, call.call_id, config=ctx.config
                )
            except asyncio.CancelledError:
                if not confirm_wait_stopped_by_user(
                    pending_bus, call.call_id, cancelled=ctx.cancelled
                ):
                    raise
                yield Error(request_id=ctx.request_id, error="Request cancelled")
                remaining = pending_calls[call_index:]
                logger.info(
                    "realtime HITL cancelled %s",
                    kv(
                        request_id=ctx.request_id,
                        thread_id=ctx.thread_id,
                        call_id=call.call_id,
                        approved=False,
                        reason="cancelled",
                        cancelled_count=len(remaining),
                    ),
                )
                outcome.aborted = True
                for pending in remaining:
                    event, response = _tool_outcome(
                        pending,
                        ctx.request_id,
                        ToolExecutionResult.err(cancelled_tool_result_text(pending.name)),
                    )
                    yield event
                    outcome.settled_responses.append(response)
                if ctx.cancelled is not None:
                    ctx.cancelled.clear()
                return
            if payload.get("_timeout"):
                outcome.allowed = False
                outcome.denial_message = "user did not respond in time"
                logger.info(
                    "realtime HITL timeout %s",
                    kv(
                        request_id=ctx.request_id,
                        thread_id=ctx.thread_id,
                        call_id=call.call_id,
                        approved=False,
                        reason="timeout",
                    ),
                )
                return
            if not payload.get("approved"):
                outcome.allowed = False
                reason_raw = payload.get("reason")
                outcome.denial_message = (
                    (reason_raw if isinstance(reason_raw, str) else None)
                    or decision.message
                    or "denied by user"
                )
                logger.info(
                    "realtime HITL denied %s",
                    kv(
                        request_id=ctx.request_id,
                        thread_id=ctx.thread_id,
                        call_id=call.call_id,
                        approved=False,
                        reason=outcome.denial_message,
                    ),
                )
                return
            outcome.allowed = True
            approved_stamps.add(stamp)
            grant_session_access(ctx, kind=decision.grant_kind, resource=grant_resource)
            if payload.get("always"):
                grant_persist = (
                    ctx.grants_persist if decision.grant_kind is not None else ctx.approvals_persist
                )
                remember_always_approval(
                    pending_bus,
                    call.name,
                    grant_resource,
                    persist=grant_persist,
                    grant_kind=decision.grant_kind,
                )
                logger.debug(
                    "realtime HITL always %s",
                    kv(
                        request_id=ctx.request_id,
                        thread_id=ctx.thread_id,
                        call_id=call.call_id,
                        tool=call.name,
                        decision="confirm_always",
                    ),
                )


async def _execute_tool(
    call: ToolCall,
    ctx: TurnContext,
    *,
    tool_executor: ToolExecutorPort,
    hook_manager: HookManager | None,
    request_id: str,
) -> tuple[ToolExecutionResult, str | None]:
    logger.debug(
        "realtime tool execute %s",
        kv(
            request_id=request_id,
            thread_id=ctx.thread_id,
            tool=call.name,
            call_id=call.call_id,
        ),
    )
    pre_tool_payload = await _fire_hook(
        hook_manager,
        event=HookEvent.PRE_TOOL,
        ctx=ctx,
        timeout_s=_HOOK_PRE_TOOL_TIMEOUT_S,
        tool_name=call.name,
        tool_args=dict(call.args),
    )
    inject_text: str | None = None
    if pre_tool_payload is not None and pre_tool_payload.inject_text:
        inject_text = pre_tool_payload.inject_text
    try:
        result = await tool_executor.execute(call=call, ctx=ctx)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "realtime tool execution failed %s",
            kv(
                request_id=request_id,
                thread_id=ctx.thread_id,
                tool=call.name,
                call_id=call.call_id,
            ),
            exc_info=True,
        )
        result = ToolExecutionResult.err(str(exc))
    result_summary = _blocks_to_sse_summary(result.blocks) if result.error is None else None
    await _fire_hook(
        hook_manager,
        event=HookEvent.POST_TOOL,
        ctx=ctx,
        timeout_s=0,
        tool_name=call.name,
        tool_args=dict(call.args),
        tool_result=result_summary,
        tool_error=result.error,
    )
    return result, inject_text


async def _execute_realtime_batch(
    allowed_exec: Sequence[ToolCall],
    *,
    ctx: TurnContext,
    safe_names: frozenset[str],
    tool_executor: ToolExecutorPort,
    hook_manager: HookManager | None,
) -> list[tuple[ToolCall, ToolExecutionResult, str | None]]:
    parallel_chunk = all(c.name == "task" for c in allowed_exec) or (
        len(allowed_exec) > 1 and all(c.name in safe_names for c in allowed_exec)
    )
    if not parallel_chunk:
        serial_out: list[tuple[ToolCall, ToolExecutionResult, str | None]] = []
        for call in allowed_exec:
            result, inject_text = await _execute_tool(
                call,
                ctx,
                tool_executor=tool_executor,
                hook_manager=hook_manager,
                request_id=ctx.request_id,
            )
            serial_out.append((call, result, inject_text))
        return serial_out

    concurrency = (
        _MAX_CONCURRENT_SUBAGENTS
        if all(c.name == "task" for c in allowed_exec)
        else _parallel_tool_concurrency()
    )
    sem = asyncio.Semaphore(concurrency)

    async def _run_one(call: ToolCall) -> tuple[ToolCall, ToolExecutionResult, str | None]:
        async with sem:
            result, inject_text = await _execute_tool(
                call,
                ctx,
                tool_executor=tool_executor,
                hook_manager=hook_manager,
                request_id=ctx.request_id,
            )
            return call, result, inject_text

    tasks = [asyncio.create_task(_run_one(call)) for call in allowed_exec]
    try:
        outcomes = list(await asyncio.gather(*tasks, return_exceptions=True))
    except asyncio.CancelledError:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    out: list[tuple[ToolCall, ToolExecutionResult, str | None]] = []
    for call, outcome in zip(allowed_exec, outcomes, strict=True):
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome
            out.append((call, ToolExecutionResult.err(str(outcome)), None))
        else:
            out.append(outcome)
    return out


def _realtime_tool_call_to_tool_call(call: RealtimeToolCall) -> ToolCall:
    return ToolCall(
        call_id=call.call_id,
        name=call.name,
        args=dict(call.args),
        parse_error=call.parse_error,
    )


def _thread_write_lock(history: HistoryStore, thread_id: str) -> Any:
    import contextlib

    lock_fn = getattr(history, "thread_write_lock", None)
    return lock_fn(thread_id) if callable(lock_fn) else contextlib.nullcontext()


async def run_realtime_turn(
    user_content: str | list[ContentBlock],
    assistant_text: str,
    assistant_tool_calls: Sequence[RealtimeToolCall],
    ctx: TurnContext,
    *,
    history: HistoryStore,
    tool_executor: ToolExecutorPort,
    inspectors: Sequence[Any] | None = None,
    hook_manager: HookManager | None = None,
    attachment_catalog: SessionAttachmentCatalog | None = None,
    transcript_writer: TranscriptWriter | None = None,
    tool_results_out: list[ContentBlock] | None = None,
    inject_texts_out: list[str] | None = None,
    pending_bus: PendingResponseBusPort | None = None,
    provider: Provider | None = None,
) -> AsyncIterator[AgentEvent]:
    usage = UsageTotals()
    blocks = [Text(text=user_content)] if isinstance(user_content, str) else list(user_content)
    user_text = _user_text_from_content(blocks)

    logger.debug(
        "realtime turn start %s",
        kv(
            request_id=ctx.request_id,
            thread_id=ctx.thread_id,
            model=ctx.model,
            user_text_len=len(user_text),
            n_tool_calls=len(assistant_tool_calls),
        ),
    )
    token = bind_verifier_session(provider, ctx.model)
    try:
        if user_text or any(not isinstance(b, Text) for b in blocks):
            user_row_id = new_row_id()
            async with _thread_write_lock(history, ctx.thread_id):
                await persist_message(
                    history,
                    Message(role="user", content=list(blocks), row_id=user_row_id),
                    thread_id=ctx.thread_id,
                    turn_id=ctx.request_id,
                    memory=ctx.memory,
                    ingest=True,
                )
            await _fire_hook(
                hook_manager,
                event=HookEvent.USER_MESSAGE,
                ctx=ctx,
                timeout_s=0,
                user_message=user_text,
                user_row_id=user_row_id,
            )

            if transcript_writer is not None:
                await transcript_writer.write_user_message(
                    request_id=ctx.request_id,
                    content=user_text,
                )

            ctx = await refresh_memory_index(ctx)

        yield Thinking(request_id=ctx.request_id)

        schemas = {t.name: t.input_schema for t in ctx.tools}
        assistant_blocks: list[ContentBlock] = []
        if assistant_text.strip():
            assistant_blocks.append(Text(text=assistant_text.strip()))
            yield AssistantDelta(request_id=ctx.request_id, delta=assistant_text.strip())
            yield AssistantTextEnded(request_id=ctx.request_id, text=assistant_text.strip())

        tool_results: list[ContentBlock] = []
        normalized_calls: list[RealtimeToolCall] = []
        for rtc in assistant_tool_calls:
            norm_args = (
                normalize_tool_call_args(rtc.args, schemas.get(rtc.name))
                if rtc.parse_error is None
                else dict(rtc.args)
            )
            normalized_calls.append(dataclasses.replace(rtc, args=norm_args))
            assistant_blocks.append(
                ToolRequest(
                    id=rtc.call_id,
                    name=rtc.name,
                    args=dict(norm_args),
                    parse_error=rtc.parse_error,
                )
            )

        if assistant_blocks:
            async with _thread_write_lock(history, ctx.thread_id):
                await persist_message(
                    history,
                    Message(role="assistant", content=assistant_blocks),
                    thread_id=ctx.thread_id,
                    turn_id=ctx.request_id,
                    memory=ctx.memory,
                    ingest=bool(assistant_text.strip()) and not normalized_calls,
                )

        mcp_registry_mutated = False
        loops_registry_mutated = False
        pending_calls = [_realtime_tool_call_to_tool_call(rtc) for rtc in normalized_calls]
        _record_realtime_mcp_use(ctx, tool_executor, pending_calls)
        reject_batch = _should_reject_tool_batch(pending_calls, truncated=False)
        if reject_batch:
            logger.warning(
                "rejecting incomplete realtime tool batch %s",
                kv(
                    request_id=ctx.request_id,
                    thread_id=ctx.thread_id,
                    n_calls=len(pending_calls),
                ),
            )
            for call in pending_calls:
                err = _rejected_tool_batch_error(call, truncated=False)
                yield ToolCallStarted(
                    request_id=ctx.request_id,
                    tool=call.name,
                    label=call.name,
                    args=dict(call.args),
                    parse_error=call.parse_error,
                )
                event, response = _tool_outcome(call, ctx.request_id, ToolExecutionResult.err(err))
                yield event
                tool_results.append(response)
        else:
            safe_names = _parallel_safe_names(ctx.tools)
            chunks = _chunk_tool_calls(pending_calls, parallel_safe=safe_names)
            call_offset = 0
            aborted = False
            for chunk in chunks:
                allowed_exec: list[ToolCall] = []
                for offset, call in enumerate(chunk):
                    if call.parse_error:
                        yield ToolCallStarted(
                            request_id=ctx.request_id,
                            tool=call.name,
                            label=call.name,
                            args=dict(call.args),
                            parse_error=call.parse_error,
                            call_id=call.call_id,
                        )
                        event, response = _tool_outcome(
                            call, ctx.request_id, ToolExecutionResult.err(call.parse_error)
                        )
                        yield event
                        tool_results.append(response)
                        continue

                    inspector_gate = _RealtimeInspectorGate()
                    async for evt in _resolve_realtime_inspector_decision(
                        call=call,
                        call_index=call_offset + offset,
                        pending_calls=pending_calls,
                        ctx=ctx,
                        inspectors=inspectors,
                        pending_bus=pending_bus,
                        outcome=inspector_gate,
                    ):
                        yield evt
                    if inspector_gate.aborted:
                        tool_results.extend(inspector_gate.settled_responses)
                        aborted = True
                        break

                    if not inspector_gate.allowed:
                        denial = ToolExecutionResult.err(
                            format_denial(
                                inspector_gate.denial_message,
                                code=inspector_gate.denial_code,
                                error_kind=inspector_gate.denial_kind,
                            )
                        )
                        event, response = _tool_outcome(call, ctx.request_id, denial)
                        yield event
                        tool_results.append(response)
                        continue

                    yield ToolCallStarted(
                        request_id=ctx.request_id,
                        tool=call.name,
                        label=call.name,
                        args=dict(call.args),
                        call_id=call.call_id,
                    )
                    allowed_exec.append(call)

                call_offset += len(chunk)
                if aborted:
                    break
                if not allowed_exec:
                    continue

                executed = await _execute_realtime_batch(
                    allowed_exec,
                    ctx=ctx,
                    safe_names=safe_names,
                    tool_executor=tool_executor,
                    hook_manager=hook_manager,
                )
                for call, result, inject_text in executed:
                    if result.error is None and result.blocks:
                        resolved_blocks: list[ContentBlock] | None = None
                        async for item in _resolve_elicitation_blocks(
                            result.blocks,
                            ctx=ctx,
                            pending_bus=pending_bus,
                        ):
                            if isinstance(item, ActionRequiredEvent):
                                yield item
                            elif isinstance(item, list):
                                resolved_blocks = item
                        if resolved_blocks is not None:
                            result = dataclasses.replace(result, blocks=resolved_blocks)
                    mcp_registry_mutated, loops_registry_mutated = _note_registry_mutation(
                        call,
                        result,
                        mcp_mutated=mcp_registry_mutated,
                        loops_mutated=loops_registry_mutated,
                    )
                    if inject_text and inject_texts_out is not None:
                        inject_texts_out.append(inject_text)

                    event, response = _tool_outcome(call, ctx.request_id, result)
                    yield event
                    for change_evt in file_change_events(ctx.request_id, result):
                        yield change_evt
                    tool_results.append(response)

        if mcp_registry_mutated:
            mcp_client = getattr(tool_executor, "mcp", None)
            if mcp_client is None:
                logger.error(
                    "MCP registry mutated but tool executor has no mcp client %s",
                    kv(request_id=ctx.request_id, thread_id=ctx.thread_id),
                )
                raise RuntimeError("tool executor missing mcp client after MCP registry mutation")
            ctx = refresh_tools_after_mcp_change(ctx, mcp_client)
            logger.info(
                "refreshed ctx.tools after MCP registry change (realtime) %s",
                kv(
                    request_id=ctx.request_id,
                    thread_id=ctx.thread_id,
                    tool_count=len(ctx.tools),
                ),
            )
            if inject_texts_out is not None:
                inject_texts_out.append(_REALTIME_MCP_NEW_SESSION_NOTE)

        if loops_registry_mutated:
            advertised = bool(getattr(tool_executor, "loops_advertised", False))
            ctx = refresh_tools_after_loops_change(ctx, loops_advertised=advertised)
            logger.info(
                "refreshed ctx.tools after loops registry change (realtime) %s",
                kv(
                    request_id=ctx.request_id,
                    thread_id=ctx.thread_id,
                    loops_advertised=advertised,
                    tool_count=len(ctx.tools),
                ),
            )
            if inject_texts_out is not None:
                inject_texts_out.append(_REALTIME_LOOPS_NEW_SESSION_NOTE)

        if tool_results:
            async with _thread_write_lock(history, ctx.thread_id):
                await history.append(
                    ctx.thread_id,
                    Message(role="user", content=tool_results),
                )

        descriptor_events = await freeze_attachments_in_history(
            thread_id=ctx.thread_id,
            history=history,
            catalog=attachment_catalog,
            last_assistant_text=assistant_text.strip(),
        )
        for desc in descriptor_events:
            yield AttachmentDescriptorEvent(
                request_id=ctx.request_id,
                attachment_id=desc.attachment_id,
                mime_type=desc.mime_type,
                filename=desc.filename,
                description=desc.description,
            )

        await _fire_hook(
            hook_manager,
            event=HookEvent.POST_TURN,
            ctx=ctx,
            timeout_s=0,
        )

        logger.debug(
            "realtime turn end %s",
            kv(
                request_id=ctx.request_id,
                thread_id=ctx.thread_id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                tool_results=len(tool_results),
            ),
        )

        if tool_results_out is not None:
            tool_results_out.extend(tool_results)
    except asyncio.CancelledError:
        yield Error(request_id=ctx.request_id, error="Realtime turn cancelled")
        raise
    except Exception as exc:
        logger.exception(
            "realtime turn failed %s",
            kv(request_id=ctx.request_id, thread_id=ctx.thread_id),
        )
        yield Error(request_id=ctx.request_id, error=str(exc))
        raise
    finally:
        reset_verifier_session(token)
        yield TurnComplete(request_id=ctx.request_id, usage=usage)
