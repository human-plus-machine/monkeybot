"""Targeted unit tests for parallel-agent CPU and memory optimizations."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from monkeybot.core.llm.provider import Message
from monkeybot.core.runtime.prompt_ledger import _tools_fingerprint, request_chars
from monkeybot.core.tools.terminal import _MAX_CAPTURE_OUTPUT_BYTES, _pump_stream
from monkeybot.core.tools.workspace_service import WorkspaceFileService
from monkeybot.core.types.content_blocks import (
    AttachmentRef,
    File,
    Image,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.core.verifier.classify import fail_open_classification
from monkeybot.core.verifier.ledger import GoalLedger
from monkeybot.providers.request_budget import _REQUEST_OVERHEAD_BYTES, _block_bytes, _request_bytes


def _reference_json_bytes(value: object) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")
    )


def _reference_request_bytes(
    messages: list[Message],
    tools: list[ToolDef],
    *,
    count_file_data: bool = True,
) -> int:
    def _ref_msg(msg: Message) -> int:
        if count_file_data:
            return _reference_json_bytes(msg.to_dict())
        d = msg.to_dict()
        # Strip file data fields mirroring count_file_data=False
        content = []
        for b in d["content"]:
            if isinstance(b, dict) and b.get("type") == "file":
                b = {**b, "data": ""}
            elif isinstance(b, dict) and b.get("type") == "toolResponse":
                b = {
                    **b,
                    "result": [
                        {**r, "data": ""} if isinstance(r, dict) and r.get("type") == "file" else r
                        for r in b["result"]
                    ],
                }
            content.append(b)
        return _reference_json_bytes({**d, "content": content})

    payload_msgs = sum(_ref_msg(m) for m in messages) + max(0, len(messages) - 1) + 2
    payload_tools = (
        sum(_reference_json_bytes(t.to_model_schema()) for t in tools) + max(0, len(tools) - 1) + 2
    )
    empty = _reference_json_bytes({"messages": [], "tools": []}) - 4
    return _REQUEST_OVERHEAD_BYTES + empty + payload_msgs + payload_tools


def test_request_budget_fast_path_is_byte_exact() -> None:
    blocks = [
        Text(text='hello "world"\nline2\tunicode:\u00e9 🚀 \\ backslash'),
        Text(text=""),
        Image(mime_type="image/png", data="AAAA" * 100, metadata={"filename": "a.png"}),
        File(mime_type="application/pdf", data="BBBB" * 100),
        AttachmentRef(attachment_id="att_1", mime_type="image/jpeg", metadata={"k": "v"}),
        Thinking(thinking="plan", signature="sig"),
        RedactedThinking(data="opaque"),
        ToolRequest(id="c1", name="read_file", args={"path": "a.py", "offset": 1}),
    ]
    messages = [
        Message(role="system", content=[Text(text="sys")]),
        Message(role="assistant", content=blocks),
        Message(
            role="user",
            content=[
                ToolResponse(
                    id="c1",
                    tool_name="read_file",
                    is_error=True,
                    result=[
                        Text(text="result\nwith\nnewlines"),
                        File(mime_type="application/pdf", data="CCCC" * 50, metadata={"n": 1}),
                    ],
                )
            ],
        ),
    ]
    tools = [ToolDef(name="read_file", description="Read a file", input_schema={"type": "object"})]

    for count_file in (True, False):
        assert _request_bytes(messages, tools, count_file_data=count_file) == (
            _reference_request_bytes(messages, tools, count_file_data=count_file)
        )
    for blk in blocks:
        assert _block_bytes(blk, count_file_data=True) == _reference_json_bytes(blk.to_dict())


def test_prompt_ledger_tools_fingerprint_matches_request_chars() -> None:
    tools = [
        ToolDef(name="a", description="Tool A", input_schema={"type": "object"}),
        ToolDef(name="b", description="Tool B", input_schema={"type": "object"}),
    ]
    msgs = [Message(role="user", content=[Text(text="hello")])]
    _digest, tools_chars = _tools_fingerprint(tools)
    assert request_chars(msgs, tools) == request_chars(msgs, []) + tools_chars


@pytest.mark.asyncio
async def test_pump_stream_bounds_retained_bytes_and_tracks_total() -> None:
    reader = asyncio.StreamReader()
    payload = b"A" * (_MAX_CAPTURE_OUTPUT_BYTES + 250_000)
    reader.feed_data(payload)
    reader.feed_eof()

    chunks: list[bytes] = []
    total = [0]
    await _pump_stream(
        reader,
        chunks,
        max_bytes=_MAX_CAPTURE_OUTPUT_BYTES,
        total_counter=total,
    )
    assert total[0] == len(payload)
    assert sum(len(c) for c in chunks) == _MAX_CAPTURE_OUTPUT_BYTES


def test_read_file_streaming_matches_small_file_semantics(tmp_path: Path) -> None:
    svc = WorkspaceFileService(tmp_path)
    base_lines = [f"line-{i:05d}:" + ("x" * 90) for i in range(6000)]

    for name, body in (
        ("big_no_nl.txt", "\r\n".join(base_lines)),
        ("big_with_nl.txt", "\r\n".join(base_lines) + "\r\n"),
    ):
        path = tmp_path / name
        path.write_bytes(body.encode("utf-8"))
        assert path.stat().st_size > 512 * 1024
        ref_lines = body.splitlines()
        ref_total = len(ref_lines)
        assert ref_total == 6000

        for offset, limit in (
            (1, 10),
            (50, 10),
            (5000, 10),
            (6000, 10),
            (6001, 10),
            (7000, 10),
        ):
            res = svc.read_file(name, offset=offset, limit=limit)
            start_idx = offset - 1
            assert res["ok"] is True
            assert res["total_lines"] == ref_total
            if start_idx > ref_total:
                assert res["content"] == ""
                assert res["start_line"] == offset
                assert res["end_line"] == offset - 1
                assert res["truncated"] is False
            else:
                end_idx = min(start_idx + limit, ref_total)
                width = max(6, len(str(ref_total)))
                expected = "\n".join(
                    f"{i + 1:{width}d}|{ref_lines[i]}" for i in range(start_idx, end_idx)
                )
                assert res["content"] == expected
                assert res["start_line"] == offset
                assert res["end_line"] == end_idx
                assert res["truncated"] is (end_idx < ref_total)
                if end_idx < ref_total:
                    assert res["next_offset"] == end_idx + 1
                assert "\r" not in res["content"]

        sliced = svc.read_file(name, offset=1, limit=5, max_chars=25)
        assert sliced["truncated"] is True
        assert sliced["end_line"] == 1
        assert sliced["next_offset"] == 2


@pytest.mark.asyncio
async def test_goal_ledger_idle_worker_exits_and_respawns() -> None:
    class _FakeStore:
        async def list_entries(self, thread_id: str) -> list[Any]:
            del thread_id
            return []

        async def commit_classified(self, entry: Any, status_updates: Any = ()) -> Any:
            del status_updates
            return entry

        async def delete_entry(self, entry_id: str) -> None:
            del entry_id

    class _FakeClassifier:
        async def classify(self, verbatim: str, open_entries: Any, *, thread_id: str) -> Any:
            del verbatim, thread_id
            return fail_open_classification(open_entries)

    ledger = GoalLedger(
        _FakeStore(),  # type: ignore[arg-type]
        _FakeClassifier(),  # type: ignore[arg-type]
        worker_idle_timeout_s=0.05,
    )
    ledger.admit(
        "t1",
        "first task",
        provenance="human",  # type: ignore[arg-type]
        channel="message",  # type: ignore[arg-type]
    )
    await ledger.wait_all_idle()
    await asyncio.sleep(0.15)
    assert "t1" not in ledger._workers
    assert "t1" not in ledger._queues

    ledger.admit(
        "t1",
        "second task",
        provenance="human",  # type: ignore[arg-type]
        channel="message",  # type: ignore[arg-type]
    )
    assert "t1" in ledger._workers
    await ledger.wait_all_idle()
    ledger.close()
