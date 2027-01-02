from __future__ import annotations

import pytest

from monkeybot.core.llm.provider import Message
from monkeybot.core.messages import convert_to_provider, transform_context
from monkeybot.core.types.content_blocks import (
    ActionRequired,
    AttachmentDescriptor,
    FrontendToolRequest,
    FrozenAttachmentMetadata,
    SystemNotification,
    Text,
    Thinking,
    ToolConfirmationAction,
    ToolConfirmationRequest,
    ToolRequest,
    ToolResponse,
)
from monkeybot.providers._bedrock_converse import messages_to_converse


def test_transform_strips_ui_only_blocks() -> None:
    msgs = [
        Message(
            role="user",
            content=[
                Text(text="hi"),
                AttachmentDescriptor(
                    attachment_id="a1",
                    mime_type="image/png",
                    description="shot",
                ),
                SystemNotification(notification_type="inlineMessage", msg="note"),
            ],
        )
    ]
    out = transform_context(msgs)
    assert len(out) == 1
    assert len(out[0].content) == 1
    assert isinstance(out[0].content[0], Text)
    assert out[0].content[0].text == "hi"


def test_transform_drops_ui_only_turns() -> None:
    msgs = [
        Message(
            role="assistant",
            content=[
                SystemNotification(notification_type="thinkingMessage", msg="…"),
            ],
        ),
        Message(role="user", content=[Text(text="ok")]),
    ]
    out = transform_context(msgs)
    assert len(out) == 1
    assert out[0].role == "user"


def test_transform_coalesces_roles_after_dropping_interior_ui_only_turn() -> None:
    msgs = [
        Message(role="user", content=[Text(text="hi")]),
        Message(role="assistant", content=[Text(text="first")]),
        Message(
            role="user",
            content=[
                SystemNotification(notification_type="inlineMessage", msg="ui only"),
            ],
        ),
        Message(role="assistant", content=[Text(text="second")]),
    ]
    out = transform_context(msgs)
    roles = [m.role for m in out]
    assert roles == ["user", "assistant"]
    assert all(a != b for a, b in zip(roles, roles[1:]))
    assert [b.text for b in out[1].content if isinstance(b, Text)] == ["first", "second"]


def test_transform_repairs_missing_tool_result() -> None:
    msgs = [
        Message(
            role="assistant",
            content=[ToolRequest(id="c1", name="read_file", args={"path": "a"})],
        ),
        Message(role="user", content=[Text(text="continue")]),
    ]
    out = transform_context(msgs)
    tool_results = [b for m in out for b in m.content if isinstance(b, ToolResponse)]
    assert any(b.id == "c1" for b in tool_results)


def test_transform_strips_thinking_from_final_assistant_turns() -> None:
    msgs = [
        Message(role="user", content=[Text(text="hi")]),
        Message(
            role="assistant",
            content=[
                Thinking(thinking=" prior ", signature="sig-final"),
                Text(text="hello"),
            ],
        ),
        Message(role="user", content=[Text(text="use a tool")]),
        Message(
            role="assistant",
            content=[
                Thinking(thinking=" need tool ", signature="sig-tool"),
                ToolRequest(id="c1", name="run_command", args={"command": "ls"}),
            ],
        ),
        Message(
            role="user",
            content=[
                ToolResponse(
                    id="c1",
                    tool_name="run_command",
                    result=[Text(text="ok")],
                )
            ],
        ),
    ]
    out = transform_context(msgs)
    assert [m.role for m in out] == ["user", "assistant", "user", "assistant", "user"]
    final = out[1]
    assert all(not isinstance(b, Thinking) for b in final.content)
    assert [b.text for b in final.content if isinstance(b, Text)] == ["hello"]
    tool_turn = out[3]
    thinking = [b for b in tool_turn.content if isinstance(b, Thinking)]
    assert len(thinking) == 1
    assert thinking[0].thinking == " need tool "
    assert thinking[0].signature == "sig-tool"


def _tool_pair_with_gap(gap: Message) -> list[Message]:
    return [
        Message(role="user", content=[Text(text="hi")]),
        Message(role="assistant", content=[ToolRequest(id="t1", name="run_command", args={})]),
        gap,
        Message(
            role="user",
            content=[
                ToolResponse(id="t1", tool_name="run_command", result=[Text(text="ok")]),
            ],
        ),
    ]


def _tool_result_ids(messages: list[Message]) -> list[str]:
    return [
        block.id
        for message in messages
        for block in message.content
        if isinstance(block, ToolResponse)
    ]


@pytest.mark.parametrize(
    "gap",
    [
        Message(
            role="assistant",
            content=[
                ToolConfirmationRequest(id="t1", tool_name="run_command", arguments={}),
            ],
        ),
        Message(
            role="user",
            content=[SystemNotification(notification_type="inlineMessage", msg="approved")],
        ),
        Message(
            role="system",
            content=[SystemNotification(notification_type="verifierVerdict", msg="nudge")],
        ),
        Message(
            role="assistant",
            content=[FrontendToolRequest(id="t1", name="run_command", args={})],
        ),
        Message(
            role="user",
            content=[
                ActionRequired(
                    data=ToolConfirmationAction(
                        id="t1",
                        tool_name="run_command",
                        arguments={},
                    )
                )
            ],
        ),
        Message(
            role="user",
            content=[
                AttachmentDescriptor(
                    attachment_id="a1",
                    mime_type="image/png",
                    description="shot",
                )
            ],
        ),
    ],
)
def test_transform_keeps_one_tool_result_when_ui_row_splits_the_pair(gap: Message) -> None:
    out = transform_context(_tool_pair_with_gap(gap))
    results = [
        block for message in out for block in message.content if isinstance(block, ToolResponse)
    ]
    assert [block.id for block in results] == ["t1"]
    assert results[0].is_error is False
    assert isinstance(results[0].result[0], Text)
    assert results[0].result[0].text == "ok"
    _, converse = messages_to_converse(out)
    tool_results = [block for block in converse[-1]["content"] if "toolResult" in block]
    tool_uses = [
        block["toolUse"]["toolUseId"]
        for message in converse
        for block in message["content"]
        if "toolUse" in block
    ]
    assert tool_uses == ["t1"]
    assert len(tool_results) == 1
    assert tool_results[0]["toolResult"]["toolUseId"] == "t1"
    assert "status" not in tool_results[0]["toolResult"]


def test_transform_keeps_both_results_when_confirmation_splits_their_arrival() -> None:
    out = transform_context(
        [
            Message(role="user", content=[Text(text="hi")]),
            Message(
                role="assistant",
                content=[
                    ToolRequest(id="t1", name="run_command", args={}),
                    ToolRequest(id="t2", name="read_file", args={}),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(id="t1", tool_name="run_command", result=[Text(text="real-a")]),
                ],
            ),
            Message(
                role="assistant",
                content=[
                    ToolConfirmationRequest(id="t2", tool_name="read_file", arguments={}),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(id="t2", tool_name="read_file", result=[Text(text="real-b")]),
                ],
            ),
        ]
    )
    results = [
        block for message in out for block in message.content if isinstance(block, ToolResponse)
    ]
    assert [(block.id, block.is_error) for block in results] == [("t1", False), ("t2", False)]
    assert isinstance(results[0].result[0], Text)
    assert isinstance(results[1].result[0], Text)
    assert results[0].result[0].text == "real-a"
    assert results[1].result[0].text == "real-b"


def test_transform_synthesizes_one_result_when_a_ui_row_has_no_result() -> None:
    out = transform_context(
        [
            Message(role="user", content=[Text(text="hi")]),
            Message(role="assistant", content=[ToolRequest(id="t1", name="run_command", args={})]),
            Message(
                role="assistant",
                content=[
                    ToolConfirmationRequest(id="t1", tool_name="run_command", arguments={}),
                ],
            ),
            Message(role="user", content=[Text(text="never mind")]),
        ]
    )
    results = [
        block for message in out for block in message.content if isinstance(block, ToolResponse)
    ]
    assert len(results) == 1
    assert results[0].id == "t1"
    assert results[0].is_error is True
    texts = [block.text for message in out for block in message.content if isinstance(block, Text)]
    assert "never mind" in texts
    assert texts.count("never mind") == 1


def test_transform_keeps_one_result_per_call_when_ui_row_splits_a_batch() -> None:
    out = transform_context(
        [
            Message(role="user", content=[Text(text="hi")]),
            Message(
                role="assistant",
                content=[
                    ToolRequest(id="t1", name="run_command", args={}),
                    ToolRequest(id="t2", name="read_file", args={}),
                ],
            ),
            Message(
                role="assistant",
                content=[
                    ToolConfirmationRequest(id="t1", tool_name="run_command", arguments={}),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(id="t1", tool_name="run_command", result=[Text(text="ok")]),
                    ToolResponse(id="t2", tool_name="read_file", result=[Text(text="file")]),
                ],
            ),
        ]
    )
    assert _tool_result_ids(out) == ["t1", "t2"]


def test_transform_strips_frozen_attachment_metadata_from_tool_response() -> None:
    msgs = [
        Message(role="user", content=[Text(text="show it")]),
        Message(
            role="assistant",
            content=[ToolRequest(id="c1", name="load_file", args={"path": "./cat.png"})],
        ),
        Message(
            role="user",
            content=[
                ToolResponse(
                    id="c1",
                    tool_name="load_file",
                    result=[
                        Text(text="shown earlier"),
                        FrozenAttachmentMetadata(
                            kind="image",
                            mime_type="image/png",
                            attachment_id="att_1",
                            path="./cat.png",
                            filename="cat.png",
                        ),
                    ],
                )
            ],
        ),
    ]
    out = transform_context(msgs)
    tool_resp = next(
        block for message in out for block in message.content if isinstance(block, ToolResponse)
    )
    assert tool_resp.result == [Text(text="shown earlier")]
    _, converse = messages_to_converse(out)
    assert converse[-1]["content"][0]["toolResult"]["content"] == [{"text": "shown earlier"}]


def test_convert_to_provider_passthrough_without_store() -> None:
    msgs = [Message(role="user", content=[Text(text="x")])]
    out = convert_to_provider(msgs, attachment_store=None, session_id="s1")
    assert out == msgs
