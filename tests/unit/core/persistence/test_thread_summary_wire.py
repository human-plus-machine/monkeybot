import json
import logging

import pytest

from monkeybot.core.llm.provider import Message
from monkeybot.core.persistence.thread_summary import CONTEXT_SUMMARY_PREFIX, messages_to_wire
from monkeybot.core.tools.tool_hint import DETAIL_MAX
from monkeybot.core.types.content_blocks import (
    AttachmentRef,
    File,
    FrozenAttachmentMetadata,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)


def test_messages_to_wire_includes_thinking_before_assistant_text() -> None:
    wire = messages_to_wire(
        [
            Message(role="user", content=[Text(text="hi")]),
            Message(
                role="assistant",
                content=[
                    Thinking(thinking="weigh options"),
                    Text(text="final answer"),
                ],
            ),
        ]
    )
    assert wire == [
        {"role": "user", "text": "hi"},
        {"role": "thinking", "text": "weigh options"},
        {"role": "assistant", "text": "final answer"},
    ]


def test_messages_to_wire_redacted_thinking() -> None:
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[RedactedThinking(data="opaque"), Text(text="ok")],
            )
        ]
    )
    assert wire[0] == {"role": "thinking", "text": "(redacted thinking)"}
    assert wire[1] == {"role": "assistant", "text": "ok"}


def test_messages_to_wire_includes_tool_rows_with_results() -> None:
    wire = messages_to_wire(
        [
            Message(role="user", content=[Text(text="list files")]),
            Message(
                role="assistant",
                content=[
                    Thinking(thinking="need to list"),
                    Text(text="I'll list the directory."),
                    ToolRequest(
                        id="call_1",
                        name="run_command",
                        args={"command": "ls"},
                    ),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="call_1",
                        tool_name="run_command",
                        result=[Text(text="a.txt\nb.txt")],
                    )
                ],
            ),
            Message(role="assistant", content=[Text(text="Found two files.")]),
        ]
    )
    assert wire == [
        {"role": "user", "text": "list files"},
        {"role": "thinking", "text": "need to list"},
        {"role": "assistant", "text": "I'll list the directory."},
        {
            "role": "tool",
            "text": "Shell  ls",
            "tool": "run_command",
            "call_id": "call_1",
            "args": {"command": "ls"},
            "result": "a.txt\nb.txt",
        },
        {"role": "assistant", "text": "Found two files."},
    ]


def test_messages_to_wire_tool_error() -> None:
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(id="c2", name="read_file", args={"path": "x.py"}),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c2",
                        tool_name="read_file",
                        result=[Text(text="not found")],
                        is_error=True,
                    )
                ],
            ),
        ]
    )
    assert wire[0]["role"] == "tool"
    assert wire[0]["error"] == "not found"
    assert "result" not in wire[0]


def test_messages_to_wire_includes_image_rows_from_load_file() -> None:
    from monkeybot.core.types.content_blocks import Image

    wire = messages_to_wire(
        [
            Message(role="user", content=[Text(text="make a cat")]),
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="c_img",
                        name="load_file",
                        args={"path": "./generated-media/images/cat.png"},
                    ),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c_img",
                        tool_name="load_file",
                        result=[
                            Image(
                                mime_type="image/png",
                                data="aW1n",
                                metadata={
                                    "path": "./generated-media/images/cat.png",
                                    "filename": "cat.png",
                                },
                            )
                        ],
                    )
                ],
            ),
            Message(role="assistant", content=[Text(text="Here is your cat.")]),
        ]
    )
    assert wire[0]["role"] == "user"
    assert wire[1]["role"] == "tool"
    assert wire[1]["tool"] == "load_file"
    assert wire[2] == {
        "role": "image",
        "text": "cat.png",
        "mime_type": "image/png",
        "path": "./generated-media/images/cat.png",
        "filename": "cat.png",
    }
    assert "data" not in wire[2]
    assert wire[3] == {"role": "assistant", "text": "Here is your cat."}


def test_messages_to_wire_includes_image_rows_from_attachment_ref() -> None:
    from monkeybot.core.types.content_blocks import AttachmentRef

    wire = messages_to_wire(
        [
            Message(role="user", content=[Text(text="make a cat")]),
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="c_img",
                        name="load_file",
                        args={"path": "./generated-media/images/cat.png"},
                    ),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c_img",
                        tool_name="load_file",
                        result=[
                            AttachmentRef(
                                attachment_id="att_cat",
                                mime_type="image/png",
                                metadata={
                                    "path": "./generated-media/images/cat.png",
                                    "filename": "cat.png",
                                    "attachment_id": "att_cat",
                                },
                            )
                        ],
                    )
                ],
            ),
            Message(role="assistant", content=[Text(text="Here is your cat.")]),
        ]
    )
    assert wire[1]["role"] == "tool"
    assert wire[1]["tool"] == "load_file"
    assert "result" not in wire[1]
    assert wire[2] == {
        "role": "image",
        "text": "cat.png",
        "mime_type": "image/png",
        "path": "./generated-media/images/cat.png",
        "filename": "cat.png",
    }
    assert "data" not in wire[2]


def test_messages_to_wire_image_without_path_uses_attachment_layout() -> None:
    from monkeybot.core.types.content_blocks import Image

    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[ToolRequest(id="c1", name="load_file", args={"attachment_id": "att_1"})],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c1",
                        tool_name="load_file",
                        result=[
                            Image(
                                mime_type="image/png",
                                data="aW1n",
                                metadata={"filename": "shot.png", "attachment_id": "att_1"},
                            )
                        ],
                    )
                ],
            ),
        ],
        thread_id="sess-9",
    )
    assert wire[1] == {
        "role": "image",
        "text": "shot.png",
        "mime_type": "image/png",
        "path": ".monkeybot/attachments/sess-9/att_1",
        "filename": "att_1",
    }
    assert "data" not in wire[1]
    assert "attachment_id" not in wire[1]


def test_messages_to_wire_recovers_image_from_freeze_stub_and_path() -> None:
    from monkeybot.core.attachments.text import render_tool_media_freeze_text

    path = "./generated-media/images/car.png"
    stub = render_tool_media_freeze_text(
        tool_name="load_file",
        attachment_id="att_abc",
        kind="image",
        path=path,
    )
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[ToolRequest(id="c_img", name="load_file", args={"path": path})],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c_img",
                        tool_name="load_file",
                        result=[Text(text=stub)],
                    )
                ],
            ),
            Message(role="assistant", content=[Text(text="Here is your car.")]),
        ]
    )
    assert wire[0]["role"] == "tool"
    assert wire[1] == {
        "role": "image",
        "text": path,
        "mime_type": "image/png",
        "path": path,
        "filename": "car.png",
    }
    assert "data" not in wire[1]
    assert "attachment_id" not in wire[1]
    assert wire[2] == {"role": "assistant", "text": "Here is your car."}


def test_messages_to_wire_includes_file_rows_from_file_block(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="monkeybot.core.persistence.thread_summary"):
        wire = messages_to_wire(
            [
                Message(
                    role="assistant",
                    content=[
                        ToolRequest(
                            id="c_pdf", name="load_file", args={"path": "./docs/report.pdf"}
                        )
                    ],
                ),
                Message(
                    role="user",
                    content=[
                        ToolResponse(
                            id="c_pdf",
                            tool_name="load_file",
                            result=[
                                File(
                                    mime_type="application/pdf",
                                    data="JVBERi0=",
                                    metadata={
                                        "path": "./docs/report.pdf",
                                        "filename": "report.pdf",
                                    },
                                )
                            ],
                        )
                    ],
                ),
            ]
        )
    assert caplog.records == []
    assert wire[0]["role"] == "tool"
    assert "result" not in wire[0]
    assert wire[1] == {
        "role": "file",
        "text": "report.pdf",
        "mime_type": "application/pdf",
        "filename": "report.pdf",
        "path": "./docs/report.pdf",
    }
    assert "data" not in wire[1]


def test_messages_to_wire_includes_file_rows_without_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="monkeybot.core.persistence.thread_summary"):
        wire = messages_to_wire(
            [
                Message(
                    role="assistant",
                    content=[ToolRequest(id="c_pdf", name="load_file", args={})],
                ),
                Message(
                    role="user",
                    content=[
                        ToolResponse(
                            id="c_pdf",
                            tool_name="load_file",
                            result=[
                                File(
                                    mime_type="application/pdf",
                                    data="JVBERi0=",
                                    metadata={"filename": "notes.pdf"},
                                )
                            ],
                        )
                    ],
                ),
            ]
        )
    assert caplog.records == []
    assert wire[1] == {
        "role": "file",
        "text": "notes.pdf",
        "mime_type": "application/pdf",
        "filename": "notes.pdf",
    }
    assert "path" not in wire[1]


def test_messages_to_wire_includes_file_rows_from_attachment_ref() -> None:
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(id="c_pdf", name="load_file", args={"attachment_id": "att_pdf"})
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c_pdf",
                        tool_name="load_file",
                        result=[
                            AttachmentRef(
                                attachment_id="att_pdf",
                                mime_type="application/pdf",
                                metadata={"filename": "spec.pdf"},
                            )
                        ],
                    )
                ],
            ),
        ],
        thread_id="sess-7",
    )
    assert wire[1] == {
        "role": "file",
        "text": "spec.pdf",
        "mime_type": "application/pdf",
        "filename": "spec.pdf",
        "path": ".monkeybot/attachments/sess-7/att_pdf",
    }


def test_messages_to_wire_recovers_image_and_file_from_frozen_metadata() -> None:
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[ToolRequest(id="c_mix", name="custom_tool", args={})],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c_mix",
                        tool_name="custom_tool",
                        result=[
                            Text(text="non-matching custom summary text"),
                            FrozenAttachmentMetadata(
                                kind="image",
                                mime_type="image/webp",
                                attachment_id="att_img",
                                filename="preview.webp",
                            ),
                            FrozenAttachmentMetadata(
                                kind="pdf",
                                mime_type="application/pdf",
                                path="./docs/manual.pdf",
                                filename="manual.pdf",
                            ),
                        ],
                    )
                ],
            ),
        ],
        thread_id="sess-4",
    )
    assert wire[0]["role"] == "tool"
    assert wire[0]["result"] == "non-matching custom summary text"
    assert wire[1] == {
        "role": "image",
        "text": "preview.webp",
        "mime_type": "image/webp",
        "path": ".monkeybot/attachments/sess-4/att_img",
        "filename": "att_img",
    }
    assert wire[2] == {
        "role": "file",
        "text": "manual.pdf",
        "mime_type": "application/pdf",
        "filename": "manual.pdf",
        "path": "./docs/manual.pdf",
    }


def test_messages_to_wire_no_image_row_for_non_image_tool_with_png_path_arg() -> None:
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="c1",
                        name="write_file",
                        args={"path": "notes/summary.png", "content": "not an image"},
                    ),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c1",
                        tool_name="write_file",
                        result=[Text(text="Wrote 30 bytes to notes/summary.png")],
                    )
                ],
            ),
        ]
    )
    assert not any(row.get("role") == "image" for row in wire)


def test_messages_to_wire_no_image_row_for_run_command_with_png_path_arg() -> None:
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="c1",
                        name="run_command",
                        args={
                            "path": "./generated-media/images/foo.png",
                            "command": "ls -la ./generated-media/images/foo.png",
                        },
                    ),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c1",
                        tool_name="run_command",
                        result=[Text(text="-rw-r--r-- 1 user staff 1234 foo.png")],
                    )
                ],
            ),
        ]
    )
    assert not any(row.get("role") == "image" for row in wire)


def test_messages_to_wire_truncates_large_tool_payloads() -> None:
    huge = "x" * 10_000
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="c3",
                        name="write_file",
                        args={"path": "big.txt", "content": huge},
                    ),
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c3",
                        tool_name="write_file",
                        result=[Text(text=huge)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["role"] == "tool"
    assert len(row["args"]["content"]) == 8001
    assert row["args"]["content"].endswith("…")
    assert len(row["result"]) == 8001
    assert row["result"].endswith("…")
    assert row["args"]["path"] == "big.txt"


def test_messages_to_wire_task_elevates_linkage_fields() -> None:
    result = json.dumps(
        {
            "ok": True,
            "final_message": "done",
            "run_id": "run-1",
            "child_thread_id": "subagent:s:abc1234567",
            "subagent_type": "researcher",
        }
    )
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="t1",
                        name="task",
                        args={"task": "research X", "subagent_type": "researcher"},
                    )
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="t1",
                        tool_name="task",
                        result=[Text(text=result)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["tool"] == "task"
    assert row["run_id"] == "run-1"
    assert row["child_thread_id"] == "subagent:s:abc1234567"
    assert row["subagent_type"] == "researcher"
    assert row["result"] == result


def test_messages_to_wire_task_omits_linkage_on_bad_json() -> None:
    result = "not-json{{"
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="t1",
                        name="task",
                        args={"task": "research X"},
                    )
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="t1",
                        tool_name="task",
                        result=[Text(text=result)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["tool"] == "task"
    assert row["result"] == result
    assert "run_id" not in row
    assert "child_thread_id" not in row
    assert "subagent_type" not in row


def test_messages_to_wire_task_omits_missing_linkage_keys() -> None:
    result = json.dumps({"ok": True, "final_message": "hi"})
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="t1",
                        name="task",
                        args={"task": "research X"},
                    )
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="t1",
                        tool_name="task",
                        result=[Text(text=result)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["tool"] == "task"
    assert row["result"] == result
    assert "run_id" not in row
    assert "child_thread_id" not in row
    assert "subagent_type" not in row


def test_messages_to_wire_task_partial_linkage_only_present_keys() -> None:
    result = json.dumps({"ok": True, "run_id": "run-only", "final_message": "hi"})
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="t1",
                        name="task",
                        args={"task": "research X"},
                    )
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="t1",
                        tool_name="task",
                        result=[Text(text=result)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["tool"] == "task"
    assert row["run_id"] == "run-only"
    assert "child_thread_id" not in row
    assert "subagent_type" not in row


def test_messages_to_wire_non_task_tool_unchanged_with_linkage_shaped_json() -> None:
    result = json.dumps(
        {
            "ok": True,
            "run_id": "run-should-not-elevate",
            "child_thread_id": "subagent:s:shouldnot",
            "subagent_type": "researcher",
            "final_message": "done",
        }
    )
    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="c1",
                        name="run_command",
                        args={"command": "ls"},
                    )
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="c1",
                        tool_name="run_command",
                        result=[Text(text=result)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["tool"] == "run_command"
    assert row["role"] == "tool"
    assert row["call_id"] == "c1"
    assert "args" in row
    assert row["result"] == result
    assert "run_id" not in row
    assert "child_thread_id" not in row
    assert "subagent_type" not in row


def test_messages_to_wire_task_elevates_from_pre_truncation_parse() -> None:
    payload = {
        "ok": True,
        "run_id": "run-abc",
        "child_thread_id": "subagent:sess:deadbeef01",
        "subagent_type": "researcher",
        "final_message": "x" * (DETAIL_MAX + 500),
    }
    result_text = json.dumps(payload)
    assert len(result_text) > DETAIL_MAX

    wire = messages_to_wire(
        [
            Message(
                role="assistant",
                content=[
                    ToolRequest(
                        id="t1",
                        name="task",
                        args={"task": "research X", "subagent_type": "researcher"},
                    )
                ],
            ),
            Message(
                role="user",
                content=[
                    ToolResponse(
                        id="t1",
                        tool_name="task",
                        result=[Text(text=result_text)],
                    )
                ],
            ),
        ]
    )
    row = wire[0]
    assert row["tool"] == "task"
    assert len(row["result"]) == DETAIL_MAX + 1
    assert row["result"].endswith("…")
    assert row["run_id"] == "run-abc"
    assert row["child_thread_id"] == "subagent:sess:deadbeef01"
    assert row["subagent_type"] == "researcher"


def test_messages_to_wire_rewritable_is_false_only_through_the_summary() -> None:
    wire = messages_to_wire(
        [
            Message(role="user", content=[Text(text="old")], row_id="u1"),
            Message(role="assistant", content=[Text(text="old reply")], row_id="a1"),
            Message(
                role="assistant",
                content=[Text(text=f"{CONTEXT_SUMMARY_PREFIX}\nfolded")],
                row_id="s1",
            ),
            Message(role="user", content=[Text(text="new")], row_id="u2"),
            Message(
                role="assistant",
                content=[Thinking(thinking="hmm"), Text(text="new reply")],
                row_id="a2",
            ),
        ],
        include_anchors=True,
    )
    flags = ("rewritable", "editable", "restorable", "rewindable")
    assert [(row["role"], *(row[flag] for flag in flags)) for row in wire] == [
        ("user", False, False, False, False),
        ("assistant", False, False, False, True),
        ("assistant", False, False, False, True),
        ("user", True, True, True, True),
        ("thinking", True, False, False, True),
        ("assistant", True, False, False, True),
    ]
    assert wire[5]["anchor"] == {"row_id": "a2"}


def test_messages_to_wire_mid_turn_compaction_keeps_the_continuation_read_only() -> None:
    wire = messages_to_wire(
        [
            Message(role="user", content=[Text(text="old")], row_id="u1"),
            Message(
                role="assistant",
                content=[Text(text=f"{CONTEXT_SUMMARY_PREFIX}\nfolded")],
                row_id="s1",
            ),
            Message(role="assistant", content=[Text(text="continued")], row_id="a1"),
        ],
        include_anchors=True,
    )
    assert [row["rewritable"] for row in wire] == [False, False, False]
    assert [row["editable"] for row in wire] == [False, False, False]
    assert [row["rewindable"] for row in wire] == [False, True, True]
