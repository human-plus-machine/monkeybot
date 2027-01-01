from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace

from monkeybot.core.llm.provider import Message
from monkeybot.core.logging_utils import kv
from monkeybot.core.messages.tool_integrity import repair_tool_turn_integrity
from monkeybot.core.types.content_blocks import (
    ActionRequired,
    AttachmentDescriptor,
    ContentBlock,
    FrontendToolRequest,
    RedactedThinking,
    SystemNotification,
    Thinking,
    ToolConfirmationRequest,
    ToolRequest,
)

logger = logging.getLogger(__name__)

_PROVIDER_EXCLUDED_BLOCKS: tuple[type[ContentBlock], ...] = (
    AttachmentDescriptor,
    ToolConfirmationRequest,
    FrontendToolRequest,
    ActionRequired,
    SystemNotification,
)


def provider_visible_blocks(msg: Message) -> list[ContentBlock]:
    has_tool_request = any(isinstance(b, ToolRequest) for b in msg.content)
    drop_thinking = msg.role == "assistant" and not has_tool_request
    return [
        b
        for b in msg.content
        if not isinstance(b, _PROVIDER_EXCLUDED_BLOCKS)
        and not (drop_thinking and isinstance(b, (Thinking, RedactedThinking)))
    ]


def is_provider_visible(msg: Message) -> bool:
    return bool(provider_visible_blocks(msg)) or not msg.content


def _strip_non_provider_blocks(messages: Sequence[Message]) -> list[Message]:
    out: list[Message] = []
    for msg in messages:
        kept = provider_visible_blocks(msg)
        if not kept and msg.content:
            logger.debug(
                "transform_context drop_non_provider_turn %s",
                kv(action="drop_non_provider_turn", role=msg.role, blocks=len(msg.content)),
            )
            continue
        out.append(msg if len(kept) == len(msg.content) else replace(msg, content=kept))
    return out


def _coalesce_adjacent_same_role(messages: Sequence[Message]) -> list[Message]:
    if not messages:
        return []
    out: list[Message] = [messages[0]]
    for msg in messages[1:]:
        prev = out[-1]
        if msg.role == prev.role:
            out[-1] = replace(prev, content=[*prev.content, *msg.content])
        else:
            out.append(msg)
    return out


def transform_context(messages: Sequence[Message]) -> list[Message]:
    visible = _coalesce_adjacent_same_role(_strip_non_provider_blocks(list(messages)))
    return _coalesce_adjacent_same_role(repair_tool_turn_integrity(visible))
