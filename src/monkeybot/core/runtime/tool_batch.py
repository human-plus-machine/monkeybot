from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from typing import Any

from monkeybot.core.config.snapshot import RuntimeConfig, env_value, get_config_store
from monkeybot.core.context import (
    LOOPS_REGISTRY_MUTATING_TOOLS,
    MCP_REGISTRY_MUTATING_TOOLS,
    PendingResponseBusPort,
)
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.types.types_tools import ToolDef

_MAX_CONCURRENT_SUBAGENTS = 10
_MAX_CONCURRENT_PARALLEL_TOOLS = 10


def _should_reject_tool_batch(
    calls: Sequence[ToolCall],
    *,
    truncated: bool,
) -> bool:
    if not calls:
        return False
    if truncated:
        return True
    return all(c.parse_error for c in calls)


def _rejected_tool_batch_error(
    call: ToolCall,
    *,
    truncated: bool,
) -> str:
    if truncated:
        return (
            f'Tool call "{call.name}" was not executed: the response hit the '
            "output token limit, so its arguments may be truncated. Re-issue "
            "the tool call with complete arguments."
        )
    return call.parse_error or (
        f'Tool call "{call.name}" was not executed: incomplete tool arguments '
        "in this batch. Re-issue with complete arguments."
    )


def _note_registry_mutation(
    call: ToolCall,
    tool_result: ToolExecutionResult,
    *,
    mcp_mutated: bool,
    loops_mutated: bool,
) -> tuple[bool, bool]:
    if tool_result.error is not None:
        return mcp_mutated, loops_mutated
    if call.name in MCP_REGISTRY_MUTATING_TOOLS or tool_result.mcp_registry_mutated:
        mcp_mutated = True
    if call.name in LOOPS_REGISTRY_MUTATING_TOOLS:
        loops_mutated = True
    return mcp_mutated, loops_mutated


def _parallel_tool_concurrency() -> int:
    raw = os.environ.get("MONKEYBOT_PARALLEL_TOOL_CONCURRENCY")
    if raw is None or raw.strip() == "":
        return _MAX_CONCURRENT_PARALLEL_TOOLS
    try:
        return max(1, int(raw))
    except ValueError:
        return _MAX_CONCURRENT_PARALLEL_TOOLS


def _parallel_safe_names(tools: Sequence[ToolDef]) -> frozenset[str]:
    return frozenset(t.name for t in tools if t.parallel_safe)


def _chunk_tool_calls(
    ordered: Sequence[ToolCall],
    *,
    parallel_safe: frozenset[str] | None = None,
) -> list[list[ToolCall]]:
    safe = parallel_safe or frozenset()
    seq = list(ordered)
    chunks: list[list[ToolCall]] = []
    i = 0
    n = len(seq)
    while i < n:
        name = seq[i].name
        if name == "task":
            j = i + 1
            while j < n and seq[j].name == "task":
                j += 1
            chunks.append(seq[i:j])
            i = j
        elif name in safe:
            j = i + 1
            while j < n and seq[j].name in safe and seq[j].name != "task":
                j += 1
            chunks.append(seq[i:j])
            i = j
        else:
            chunks.append([seq[i]])
            i += 1
    return chunks


async def _await_user_response_any(
    bus: object,
    fut: asyncio.Future[Any],
    pending_key: str,
    *,
    timeout_sec: float | None = None,
    config: RuntimeConfig | None = None,
) -> dict[str, Any]:
    snap = config if config is not None else get_config_store().current_or_none()
    t = (
        timeout_sec
        if timeout_sec is not None
        else float(env_value(snap, "PENDING_RESPONSE_TIMEOUT_SEC", "300"))
    )
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout=t)
    except TimeoutError:
        ap = getattr(bus, "abandon_pending_timeout", None)
        if callable(ap):
            ap(pending_key)
        return {"_timeout": True}


def confirm_wait_stopped_by_user(
    bus: PendingResponseBusPort | None,
    pending_key: str,
    *,
    cancelled: asyncio.Event | None = None,
) -> bool:
    if bus is None or cancelled is None or not cancelled.is_set():
        return False
    return bus.is_pending_or_terminal(pending_key) == "terminated"
