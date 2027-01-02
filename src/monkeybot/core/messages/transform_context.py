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
    FrozenAttachmentMetadata,
    RedactedThinking,
    SystemNotification,
    Thinking,
    ToolConfirmationRequest,
    ToolRequest,
    ToolResponse,
)

logger = logging.getLogger(__name__)

_PROVIDER_EXCLUDED_BLOCKS: tuple[type[ContentBlock], ...] = (
    AttachmentDescriptor,
    FrozenAttachmentMetadata,
    ToolConfirmationRequest,
    FrontendToolRequest,
    ActionRequired,
    SystemNotification,
)


def _visible_tool_response(block: ToolResponse) -> ToolResponse:
    kept = [b for b in block.result if not isinstance(b, _PROVIDER_EXCLUDED_BLOCKS)]
    if len(kept) == len(block.result):
        return block
    return replace(block, result=kept)


def provider_visible_blocks(msg: Message) -> list[ContentBlock]:
    has_tool_request = any(isinstance(b, ToolRequest) for b in msg.content)
    drop_thinking = msg.role == "assistant" and not has_tool_request
    out: list[ContentBlock] = []
    for block in msg.content:
        if isinstance(block, _PROVIDER_EXCLUDED_BLOCKS):
            continue
        if drop_thinking and isinstance(block, (Thinking, RedactedThinking)):
            continue
        if isinstance(block, ToolResponse):
            out.append(_visible_tool_response(block))
        else:
            out.append(block)
    return out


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
        unchanged = len(kept) == len(msg.content) and all(
            a is b for a, b in zip(kept, msg.content, strict=True)
        )
        out.append(msg if unchanged else replace(msg, content=kept))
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
