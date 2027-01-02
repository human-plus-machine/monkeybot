from __future__ import annotations

from monkeybot.core.attachments.text import render_attachment_descriptor_text
from monkeybot.core.llm.provider import Message
from monkeybot.core.messages.transform_context import transform_context
from monkeybot.core.runtime.history_compaction import (
    SUMMARY_KEEP_HEAD_COUNT,
    SUMMARY_KEEP_TAIL_MIN,
    SUMMARY_KEEP_TAIL_RATIO,
    _estimate_message_tokens,
    _is_pinned_history_row,
    protect_recent_count,
    rebuild_compacted_history,
    split_messages_for_compaction,
    truncate_history_preserving_pins,
)
from monkeybot.core.tools.spill_inventory import spill_budgets_from_window
from monkeybot.core.types.content_blocks import (
    IMAGE_TOKEN_ESTIMATE,
    File,
    Image,
    SystemNotification,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)


def _msgs(n: int, *, chars: int = 40) -> list[Message]:
    return [
        Message(
            role="user" if i % 2 == 0 else "assistant",
            content=[Text(text=("x" * chars) + f"-{i}")],
        )
        for i in range(n)
    ]


def test_split_requires_room_for_middle() -> None:
    head, middle, tail = split_messages_for_compaction(
        _msgs(SUMMARY_KEEP_HEAD_COUNT + SUMMARY_KEEP_TAIL_MIN),
        window_tokens=100_000,
    )
    assert middle == []
    assert len(head) + len(tail) == SUMMARY_KEEP_HEAD_COUNT + SUMMARY_KEEP_TAIL_MIN


def test_split_summarizes_a_huge_response_behind_a_newer_row_with_its_request() -> None:
    older = _msgs(6, chars=400)
    request = Message(
        role="assistant",
        content=[ToolRequest(id="cut", name="read_file", args={"path": "a.txt"})],
    )
    response = Message(
        role="user",
        content=[
            ToolResponse(
                id="cut",
                tool_name="read_file",
                result=[Text(text="R" * 5000)],
            )
        ],
    )
    newest = Message(role="user", content=[Text(text="go")])
    messages = [*older, request, response, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert tail == [newest]
    assert request in middle
    assert response in middle
    assert head + middle + tail == messages


def test_split_keeps_the_request_when_the_tail_also_holds_an_orphan_result() -> None:
    older = _msgs(6, chars=400)
    request = Message(
        role="assistant",
        content=[ToolRequest(id="real", name="write_file", args={"content": "c" * 6000})],
    )
    response = Message(
        role="user",
        content=[ToolResponse(id="real", tool_name="write_file", result=[Text(text="ok")])],
    )
    noted = Message(role="assistant", content=[Text(text="noted")])
    orphan = Message(
        role="user",
        content=[ToolResponse(id="orphan", tool_name="write_file", result=[Text(text="leftover")])],
    )
    newest = Message(role="assistant", content=[Text(text="go")])
    messages = [*older, request, response, noted, orphan, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert request in tail
    assert response in tail
    assert orphan in tail
    assert middle
    assert head + middle + tail == messages
    summary = Message(role="assistant", content=[Text(text="[Context Summary]: mid")])
    view = transform_context([*head, summary, *tail])
    real = [
        block
        for message in view
        for block in message.content
        if isinstance(block, ToolRequest) and block.id == "real"
    ]
    assert len(real) == 1
    assert real[0].args == {"content": "c" * 6000}


def test_split_keeps_the_request_when_the_cut_splits_its_assistant_turn() -> None:
    older = _msgs(6, chars=400)
    request = Message(
        role="assistant",
        content=[ToolRequest(id="real", name="write_file", args={"content": "c" * 6000})],
    )
    bridge = Message(role="assistant", content=[Text(text="n" * 3000)])
    response = Message(
        role="user",
        content=[ToolResponse(id="real", tool_name="write_file", result=[Text(text="ok")])],
    )
    newest = Message(role="assistant", content=[Text(text="go")])
    messages = [*older, request, bridge, response, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert request in tail
    assert bridge in tail
    assert response in tail
    assert newest in tail
    assert middle
    assert head + middle + tail == messages


def test_split_keeps_a_split_turn_request_when_the_tail_also_holds_an_orphan() -> None:
    older = _msgs(6, chars=400)
    request = Message(
        role="assistant",
        content=[ToolRequest(id="real", name="write_file", args={"content": "c" * 6000})],
    )
    bridge = Message(role="assistant", content=[Text(text="n" * 3000)])
    response = Message(
        role="user",
        content=[ToolResponse(id="real", tool_name="write_file", result=[Text(text="ok")])],
    )
    noted = Message(role="assistant", content=[Text(text="noted")])
    orphan = Message(
        role="user",
        content=[ToolResponse(id="orphan", tool_name="write_file", result=[Text(text="leftover")])],
    )
    newest = Message(role="assistant", content=[Text(text="go")])
    messages = [*older, request, bridge, response, noted, orphan, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert request in tail
    assert bridge in tail
    assert response in tail
    assert orphan in tail
    assert middle
    assert head + middle + tail == messages


def test_split_does_not_extend_the_tail_when_the_pair_is_already_inside_it() -> None:
    head_row = Message(role="user", content=[Text(text="goal")])
    bulky = _msgs(7, chars=4000)
    preface = Message(role="assistant", content=[Text(text="preface")])
    request = Message(
        role="assistant",
        content=[ToolRequest(id="inside", name="read_file", args={"path": "a.txt"})],
    )
    response = Message(
        role="user",
        content=[ToolResponse(id="inside", tool_name="read_file", result=[Text(text="body")])],
    )
    newest = Message(role="assistant", content=[Text(text="go")])
    messages = [head_row, *bulky, preface, request, response, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert tail == [preface, request, response, newest]
    assert bulky[-1] in middle
    assert head + middle + tail == messages


def test_split_does_not_pull_an_already_answered_request_into_the_tail() -> None:
    head_row = Message(role="user", content=[Text(text="goal")])
    old_request = Message(
        role="assistant",
        content=[ToolRequest(id="dup", name="read_file", args={"path": "a.txt"})],
    )
    old_response = Message(
        role="user",
        content=[ToolResponse(id="dup", tool_name="read_file", result=[Text(text="body")])],
    )
    bulky = _msgs(6, chars=4000)
    stale = Message(
        role="user",
        content=[ToolResponse(id="dup", tool_name="read_file", result=[Text(text="again")])],
    )
    newest = Message(role="assistant", content=[Text(text="go")])
    messages = [head_row, old_request, old_response, *bulky, stale, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert tail == [stale, newest]
    assert old_request in middle
    assert old_response in middle
    assert head + middle + tail == messages


def test_split_keeps_the_request_across_a_ui_row_at_the_cut() -> None:
    older = _msgs(6, chars=400)
    request = Message(
        role="assistant",
        content=[ToolRequest(id="cut", name="read_file", args={"pad": "p" * 6000})],
    )
    ui = Message(
        role="user",
        content=[SystemNotification(notification_type="inline", msg="n")],  # type: ignore[arg-type]
    )
    response = Message(
        role="user",
        content=[ToolResponse(id="cut", tool_name="read_file", result=[Text(text="R" * 20)])],
    )
    messages = [*older, request, ui, response]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert request in tail
    assert ui in tail
    assert response in tail
    assert middle
    assert head + middle + tail == messages


def test_split_leaves_the_tail_unchanged_when_it_opens_on_an_orphan_result() -> None:
    head_row = Message(role="user", content=[Text(text="goal")])
    bulky = _msgs(6, chars=4000)
    orphan = Message(
        role="user",
        content=[ToolResponse(id="orphan", tool_name="echo", result=[Text(text="leftover")])],
    )
    newest = Message(role="assistant", content=[Text(text="go")])
    messages = [head_row, *bulky, orphan, newest]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=4000)
    assert tail == [orphan, newest]
    assert bulky[-1] in middle
    assert head + middle + tail == messages


def test_split_keeps_a_huge_newest_response_with_its_request() -> None:
    older = _msgs(6, chars=40)
    request = Message(
        role="assistant",
        content=[ToolRequest(id="cut", name="read_file", args={"path": "a.txt"})],
    )
    response = Message(
        role="user",
        content=[
            ToolResponse(
                id="cut",
                tool_name="read_file",
                result=[Text(text="R" * 20_000)],
            )
        ],
    )
    messages = [*older, request, response]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=10_000)
    assert response in tail
    assert request in tail
    assert head + middle + tail == messages
    assert middle


def test_split_pins_attachment_descriptor_text() -> None:
    descriptor = Message(
        role="user",
        content=[
            Text(
                text=render_attachment_descriptor_text(
                    attachment_id="att-pin",
                    filename="photo.png",
                    mime_type="image/png",
                    description="pinned photo",
                )
            )
        ],
    )
    messages = [*_msgs(4, chars=80), descriptor, *_msgs(8, chars=80)]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=100)
    assert descriptor not in head + middle + tail
    summary = Message(role="assistant", content=[Text(text="[Context Summary]: mid")])
    rebuilt = rebuild_compacted_history(messages, head=head, summary=summary, tail=tail)
    assert descriptor in rebuilt


def test_split_keeps_only_the_newest_row_when_every_row_exceeds_the_budget() -> None:
    messages = _msgs(20, chars=400)
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=100)
    assert head == []
    assert tail == [messages[-1]]
    assert messages[0] in middle
    assert head + middle + tail == messages


def test_larger_window_keeps_more_recent_tail() -> None:
    messages = _msgs(40, chars=200)
    _, _, small_tail = split_messages_for_compaction(messages, window_tokens=2_000)
    _, _, large_tail = split_messages_for_compaction(messages, window_tokens=200_000)
    assert len(large_tail) >= len(small_tail)
    assert len(large_tail) > 6


def test_tail_stays_within_ratio_budget_when_possible() -> None:
    messages = _msgs(30, chars=100)
    window = 10_000
    _, _, tail = split_messages_for_compaction(messages, window_tokens=window)
    budget = int(window * SUMMARY_KEEP_TAIL_RATIO)
    used = sum(_estimate_message_tokens(m) for m in tail)
    if len(tail) > SUMMARY_KEEP_TAIL_MIN:
        assert used <= budget + _estimate_message_tokens(tail[0])


def test_protect_recent_count_tracks_tail() -> None:
    messages = _msgs(25, chars=80)
    _, _, tail = split_messages_for_compaction(messages, window_tokens=50_000)
    assert protect_recent_count(messages, window_tokens=50_000) == len(tail)


def test_estimate_ignores_summary_truncation_cap_for_large_tool_results() -> None:
    cap = spill_budgets_from_window(200_000).summary_max_chars
    huge_result_chars = cap * 5
    message = Message(
        role="assistant",
        content=[
            ToolResponse(
                id="call-1",
                tool_name="read_file",
                result=[Text(text="y" * huge_result_chars)],
            )
        ],
    )
    tokens = _estimate_message_tokens(message)
    assert tokens > (cap // 4) * 2


def test_estimate_counts_image_thinking_and_file_payloads() -> None:
    image_data = "A" * 40_000
    thinking_text = "r" * 20_000
    file_data = "B" * 30_000
    message = Message(
        role="assistant",
        content=[
            Image(mime_type="image/png", data=image_data),
            Thinking(thinking=thinking_text, signature="sig"),
            File(mime_type="application/pdf", data=file_data),
            ToolRequest(id="c1", name="echo", args={}),
        ],
    )
    tokens = _estimate_message_tokens(message)
    text_floor = (len(thinking_text) + len(file_data)) // 4
    assert tokens >= text_floor + IMAGE_TOKEN_ESTIMATE
    assert tokens < text_floor + IMAGE_TOKEN_ESTIMATE + len(image_data) // 4


def _load_file_image(data: str) -> Message:
    return Message(
        role="user",
        content=[
            ToolResponse(
                id="load-1",
                tool_name="load_file",
                result=[Image(mime_type="image/png", data=data)],
            )
        ],
    )


def test_image_estimate_ignores_base64_length() -> None:
    small = _estimate_message_tokens(_load_file_image("A" * 1_000))
    large = _estimate_message_tokens(_load_file_image("A" * 500_000))
    assert small == IMAGE_TOKEN_ESTIMATE
    assert large == IMAGE_TOKEN_ESTIMATE


def test_large_image_stays_in_the_tail() -> None:
    image = _load_file_image("A" * 500_000)
    newest = Message(role="assistant", content=[Text(text="seen")])
    messages = [*_msgs(6, chars=40), image, newest]
    _, _, tail = split_messages_for_compaction(messages, window_tokens=200_000)
    assert image in tail


def test_estimate_ignores_completed_reply_thinking_and_ui_blocks() -> None:
    message = Message(
        role="assistant",
        content=[
            Thinking(thinking="r" * 20_000, signature="sig"),
            SystemNotification(notification_type="verifierVerdict", msg="m" * 5_000),
            Text(text="ok"),
        ],
    )
    assert _estimate_message_tokens(message) < 10


def test_split_head_and_tail_slots_skip_ui_only_rows() -> None:
    ui = Message(
        role="user",
        content=[SystemNotification(notification_type="inline", msg="n")],  # type: ignore[arg-type]
    )
    body = _msgs(20, chars=40)
    messages = [ui, *body, ui]
    head, middle, tail = split_messages_for_compaction(messages, window_tokens=100_000)
    assert body[0] in head
    assert any(m is body[-1] for m in tail)
    assert middle


def test_split_ignores_pinned_notification_for_tail_floor() -> None:
    messages = _msgs(20, chars=40)
    verdict = Message(
        role="system",
        content=[
            SystemNotification(
                notification_type="verifierVerdict",
                msg="constraint_touch",
            )
        ],
    )
    with_verdict = [*messages, verdict]
    head, middle, tail = split_messages_for_compaction(with_verdict, window_tokens=100)
    assert verdict not in head + middle + tail
    assert len(tail) >= SUMMARY_KEEP_TAIL_MIN
    summary = Message(role="assistant", content=[Text(text="[Context Summary]: x")])
    rebuilt = rebuild_compacted_history(with_verdict, head=head, summary=summary, tail=tail)
    assert rebuilt[-1] is verdict
    assert any(isinstance(block, SystemNotification) for msg in rebuilt for block in msg.content)


def test_rebuild_keeps_middle_notification_typed() -> None:
    messages = _msgs(12, chars=40)
    verdict = Message(
        role="system",
        content=[SystemNotification(notification_type="verifierVerdict", msg="done_unmet")],
    )
    original = [*messages[:5], verdict, *messages[5:]]
    head, middle, tail = split_messages_for_compaction(original, window_tokens=100)
    summary = Message(role="assistant", content=[Text(text="[Context Summary]: mid")])
    rebuilt = rebuild_compacted_history(original, head=head, summary=summary, tail=tail)
    pinned = [m for m in rebuilt if _is_pinned_history_row(m)]
    assert len(pinned) == 1
    assert isinstance(pinned[0].content[0], SystemNotification)
    assert pinned[0].content[0].notification_type == "verifierVerdict"


def test_inline_and_thinking_notifications_are_not_pinned() -> None:
    messages = _msgs(12, chars=40)
    inline = Message(
        role="system",
        content=[SystemNotification(notification_type="inlineMessage", msg="note")],
    )
    thinking = Message(
        role="system",
        content=[SystemNotification(notification_type="thinkingMessage", msg="…")],
    )
    mixed = [*messages[:4], inline, thinking, *messages[4:]]
    assert not _is_pinned_history_row(inline)
    assert not _is_pinned_history_row(thinking)
    head, middle, tail = split_messages_for_compaction(mixed, window_tokens=100)
    assert inline in head + middle + tail
    assert thinking in head + middle + tail
    summary = Message(role="assistant", content=[Text(text="[Context Summary]: x")])
    rebuilt = rebuild_compacted_history(mixed, head=head, summary=summary, tail=tail)
    assert not any(_is_pinned_history_row(m) for m in rebuilt)


def test_protect_recent_count_covers_pinned_rows_in_tail_span() -> None:
    messages = _msgs(20, chars=40)
    pinned = Message(
        role="system",
        content=[SystemNotification(notification_type="verifierVerdict", msg="x")],
    )
    mixed = [*messages[:-2], pinned, *messages[-2:]]
    _, _, tail = split_messages_for_compaction(mixed, window_tokens=50_000)
    protected = protect_recent_count(mixed, window_tokens=50_000)
    assert protected >= len(tail)
    window = mixed[-protected:]
    assert pinned in window
    assert all(msg in window for msg in tail)


def test_rebuild_matches_head_and_tail_by_row_id_across_distinct_objects() -> None:
    original = [
        Message(role="user", content=[Text(text="head")], row_id="r-head"),
        Message(role="assistant", content=[Text(text="mid-1")], row_id="r-mid-1"),
        Message(role="user", content=[Text(text="mid-2")], row_id="r-mid-2"),
        Message(role="assistant", content=[Text(text="tail")], row_id="r-tail"),
    ]
    reloaded_original = [
        Message(role=m.role, content=list(m.content), row_id=m.row_id) for m in original
    ]
    summary = Message(role="assistant", content=[Text(text="[Context Summary]: s")])

    rebuilt = rebuild_compacted_history(
        reloaded_original,
        head=[original[0]],
        summary=summary,
        tail=[original[3]],
    )
    assert [m.row_id for m in rebuilt] == ["r-head", None, "r-tail"]
    assert rebuilt[0] is reloaded_original[0]
    assert rebuilt[1] is summary
    assert rebuilt[2] is reloaded_original[3]


def test_truncate_history_keeps_pinned_verdicts() -> None:
    messages = _msgs(10, chars=20)
    pinned = Message(
        role="system",
        content=[SystemNotification(notification_type="verifierVerdict", msg="keep")],
    )
    mixed = [pinned, *messages]
    truncated = truncate_history_preserving_pins(mixed, max_rows=4)
    assert len(truncated) == 4
    assert pinned in truncated
    assert truncated[-1] is messages[-1]
    assert messages[0] not in truncated


def test_summary_line_skips_ui_only_rows_and_keeps_tool_request_thinking() -> None:
    from monkeybot.core.runtime.loop_messages import _summary_line_for_message

    ui_only = Message(
        role="user",
        content=[SystemNotification(notification_type="inline", msg="n")],  # type: ignore[arg-type]
    )
    assert _summary_line_for_message(ui_only) == ""
    thinking_only = Message(role="assistant", content=[Thinking(thinking="t", signature="s")])
    assert _summary_line_for_message(thinking_only) == ""
    with_tool = Message(
        role="assistant",
        content=[Thinking(thinking="t", signature="s"), ToolRequest(id="c", name="echo", args={})],
    )
    line = _summary_line_for_message(with_tool)
    assert "[tool_call: echo" in line and "[Thinking]" in line
