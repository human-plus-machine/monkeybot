from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from monkeybot.core.llm.provider import (
    Done,
    Message,
    ProviderCallHints,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolInputDelta,
    UsageEvent,
)
from monkeybot.core.runtime.loop_messages import _send_tail
from monkeybot.core.types.content_blocks import (
    IMAGE_TOKEN_ESTIMATE,
    ContentBlock,
    File,
    Image,
    RedactedThinking,
    Text,
    Thinking,
    ToolRequest,
    ToolResponse,
)
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.providers._bedrock_converse import (
    _reasoning_delta,
    bedrock_vendor,
    converse_request_kwargs,
    converse_tools,
    estimate_converse_input_tokens,
    iter_converse_stream,
    messages_to_converse,
    uses_anthropic_bedrock,
)
from monkeybot.providers._utils import reset_anthropic_token_estimate_correction
from monkeybot.providers.bedrock import BedrockProvider
from monkeybot.providers.model_capabilities import supports_param
from testkit.conversations import make_anthropic_stream_mock

_ECHO = ToolDef(
    name="echo",
    description="echo a value",
    input_schema={"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]},
)

_GROK = "us.xai.grok-4.6"
_NOVA = "us.amazon.nova-pro-v1:0"
_CLAUDE = "us.anthropic.claude-sonnet-4-6"


def _count_cache_points(obj: object) -> int:
    n = 0
    if isinstance(obj, dict):
        if "cachePoint" in obj:
            n += 1
        for value in obj.values():
            n += _count_cache_points(value)
    elif isinstance(obj, list):
        for item in obj:
            n += _count_cache_points(item)
    return n


def _long_user_history(n_user_turns: int) -> list[Message]:
    messages: list[Message] = [Message.text("system", "You are helpful.")]
    for i in range(n_user_turns):
        messages.append(Message.text("user", f"turn-{i}"))
        messages.append(Message.text("assistant", f"reply-{i}"))
    messages.append(Message.text("user", "latest"))
    return messages


@pytest.mark.parametrize(
    ("model_id", "vendor"),
    [
        ("us.anthropic.claude-sonnet-4-6", "anthropic"),
        ("anthropic.claude-3-5-sonnet-20241022-v1:0", "anthropic"),
        ("claude-3-5-sonnet-20241022", "anthropic"),
        ("bedrock/us.anthropic.claude-sonnet-4-6", "anthropic"),
        ("anthropic/claude-sonnet-4-6", "anthropic"),
        ("us.xai.grok-4.6", "xai"),
        ("xai.grok-4.6", "xai"),
        ("xai/grok-4.6", "xai"),
        ("bedrock/us.xai.grok-4.6", "xai"),
        ("us.amazon.nova-pro-v1:0", "amazon"),
        ("amazon.nova-lite-v1:0", "amazon"),
        ("us.meta.llama3-3-70b-instruct-v1:0", "meta"),
        ("meta.llama3-70b-instruct-v1:0", "meta"),
    ],
)
def test_vendor_parse(model_id: str, vendor: str) -> None:
    assert bedrock_vendor(model_id) == vendor
    assert uses_anthropic_bedrock(model_id) is (vendor == "anthropic")


def test_toolspec_shape_not_openai_or_anthropic() -> None:
    config = converse_tools([_ECHO])
    assert config is not None
    spec = config["tools"][0]["toolSpec"]
    assert spec["name"] == "echo"
    assert spec["description"] == "echo a value"
    assert spec["inputSchema"] == {"json": _ECHO.input_schema}
    dumped = str(config)
    assert "input_schema" not in dumped
    assert '"type": "function"' not in dumped
    assert "function" not in spec


def test_grok_kwargs_omit_temperature_nova_keeps_it() -> None:
    messages = [Message.text("user", "hi")]
    grok = converse_request_kwargs(
        model=_GROK,
        messages=messages,
        tools=[],
        max_tokens=2048,
        temperature=0.2,
    )
    nova = converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[],
        max_tokens=2048,
        temperature=0.2,
    )
    assert grok["inferenceConfig"] == {"maxTokens": 2048}
    assert "temperature" not in grok["inferenceConfig"]
    assert supports_param(_GROK, "temperature") is False
    assert nova["inferenceConfig"]["maxTokens"] == 2048
    assert nova["inferenceConfig"]["temperature"] == 0.2
    assert supports_param(_NOVA, "temperature") is True


def test_converse_cache_points_default_retention() -> None:
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "first"),
        Message.text("assistant", "ok"),
        Message.text("user", "second"),
    ]
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    assert kwargs["system"][-1] == {"cachePoint": {"type": "default"}}
    assert [block for block in kwargs["system"] if "text" in block] == [
        {"text": "You are helpful."}
    ]
    assert kwargs["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}
    user_msgs = [m for m in kwargs["messages"] if m["role"] == "user"]
    assert user_msgs[-2]["content"][-1] == {"cachePoint": {"type": "default"}}
    assert user_msgs[-1]["content"][-1] == {"cachePoint": {"type": "default"}}
    assert _count_cache_points(kwargs) == 4


_TAIL = (
    "## System context update\n"
    "The following replaces the prior current-request section for this conversation.\n\n"
    "## Current request\nfix it"
)


def test_converse_cache_point_sits_before_context_tail() -> None:
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "first"),
        Message(role="assistant", content=[ToolRequest(id="c1", name="echo", args={})]),
        Message(
            role="user",
            content=[
                ToolResponse(id="c1", tool_name="echo", result=[Text(text="ok")], is_error=False),
                Text(text=_TAIL),
            ],
        ),
    ]
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    content = kwargs["messages"][-1]["content"]
    assert "toolResult" in content[0]
    assert content[1] == {"cachePoint": {"type": "default"}}
    assert content[2]["text"] == _TAIL


def test_converse_cache_point_sits_before_a_note_only_tail() -> None:
    tail = _send_tail("", "Read the file before editing.")
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "first"),
        Message(role="assistant", content=[ToolRequest(id="c1", name="echo", args={})]),
        Message(
            role="user",
            content=[
                ToolResponse(id="c1", tool_name="echo", result=[Text(text="ok")], is_error=False),
                Text(text=tail),
            ],
        ),
    ]
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    content = kwargs["messages"][-1]["content"]
    assert "toolResult" in content[0]
    assert content[1] == {"cachePoint": {"type": "default"}}
    assert "Read the file before editing." in content[2]["text"]
    assert content[2]["text"].startswith("## System context update")


def test_converse_cache_point_sits_before_a_tail_that_also_carries_a_note() -> None:
    tail = _send_tail(_TAIL, "Read the file before editing.")
    assert tail.index("## Current request") < tail.index("## Runtime notes")
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "first"),
        Message.text("assistant", "ok"),
        Message(role="user", content=[Text(text="second"), Text(text=tail)]),
    ]
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    content = kwargs["messages"][-1]["content"]
    assert content[0]["text"] == "second"
    assert content[1] == {"cachePoint": {"type": "default"}}
    assert "## Current request" in content[2]["text"]
    assert "Read the file before editing." in content[2]["text"]


def test_converse_cache_point_skips_a_tail_only_user_message() -> None:
    messages = [
        Message.text("system", "You are helpful."),
        Message.text("user", "first"),
        Message.text("assistant", "ok"),
        Message.text("user", _TAIL),
    ]
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    user_msgs = [m for m in kwargs["messages"] if m["role"] == "user"]
    assert user_msgs[0]["content"][-1] == {"cachePoint": {"type": "default"}}
    assert all("cachePoint" not in block for block in user_msgs[-1]["content"])
    assert user_msgs[-1]["content"][-1]["text"] == _TAIL


def test_converse_cache_points_cap_with_long_history() -> None:
    kwargs = converse_request_kwargs(
        model=_GROK,
        messages=_long_user_history(20),
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    assert _count_cache_points(kwargs) == 4


def test_converse_cache_retention_none() -> None:
    text = "You are helpful.\n\n## Skills\nread_file"
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=[
            Message.text("system", text),
            Message.text("user", "hi"),
        ],
        tools=[_ECHO],
        max_tokens=64,
        temperature=0.2,
        cache_retention="none",
    )
    assert _count_cache_points(kwargs) == 0
    assert kwargs["system"] == [{"text": text}]


def test_converse_system_cache_point_follows_the_stable_prefix() -> None:
    stable = "You are helpful."
    skills = "\n\n## Skills\nread_file"
    changed = "\n\n## Skills\ngrep"
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=[Message.text("system", stable + skills), Message.text("user", "hi")],
        tools=[_ECHO],
        max_tokens=64,
        temperature=0.2,
    )
    later = converse_request_kwargs(
        model=_NOVA,
        messages=[Message.text("system", stable + changed), Message.text("user", "hi")],
        tools=[_ECHO],
        max_tokens=64,
        temperature=0.2,
    )
    assert kwargs["system"] == [
        {"text": stable},
        {"cachePoint": {"type": "default"}},
        {"text": skills},
    ]
    assert later["system"][0] == kwargs["system"][0]
    assert later["system"][2] == {"text": changed}
    assert _count_cache_points(kwargs) <= 4


def test_converse_system_that_starts_volatile_stays_one_block() -> None:
    text = "\n\n## Skills\nread_file"
    kwargs = converse_request_kwargs(
        model=_NOVA,
        messages=[Message.text("system", text), Message.text("user", "hi")],
        tools=[],
        max_tokens=64,
        temperature=0.2,
    )
    assert [block for block in kwargs["system"] if "text" in block] == [{"text": text}]
    assert kwargs["system"][-1] == {"cachePoint": {"type": "default"}}


def test_converse_skills_split_stays_within_the_cache_point_cap() -> None:
    messages = _long_user_history(20)
    messages[0] = Message.text("system", "You are helpful.\n\n## Skills\nread_file")
    kwargs = converse_request_kwargs(
        model=_GROK,
        messages=messages,
        tools=[_ECHO],
        max_tokens=256,
        temperature=0.2,
    )
    assert _count_cache_points(kwargs) == 4
    assert kwargs["system"][0] == {"text": "You are helpful."}
    assert kwargs["system"][1] == {"cachePoint": {"type": "default"}}
    assert kwargs["system"][2]["text"].startswith("\n\n## Skills\n")


def test_converse_request_kwargs_does_not_mutate_messages() -> None:
    messages = [
        Message.text("system", "sys"),
        Message.text("user", "one"),
        Message.text("assistant", "two"),
        Message.text("user", "three"),
    ]
    before = repr(messages)
    converse_request_kwargs(
        model=_NOVA,
        messages=messages,
        tools=[_ECHO],
        max_tokens=64,
        temperature=0.2,
    )
    assert repr(messages) == before


def test_tool_round_trip_tooluse_and_toolresult() -> None:
    messages = [
        Message.text("user", "hi"),
        Message(
            role="assistant",
            content=[
                Text(text="ok"),
                ToolRequest(id="c1", name="echo", args={"x": 1}),
            ],
        ),
        Message(
            role="user",
            content=[
                ToolResponse(id="c1", tool_name="echo", result=[Text(text="done")]),
            ],
        ),
    ]
    system, converse_msgs = messages_to_converse(messages)
    assert system == ""
    assert converse_msgs[0] == {"role": "user", "content": [{"text": "hi"}]}
    assert converse_msgs[1]["role"] == "assistant"
    assert converse_msgs[1]["content"][0] == {"text": "ok"}
    assert converse_msgs[1]["content"][1] == {
        "toolUse": {"toolUseId": "c1", "name": "echo", "input": {"x": 1}},
    }
    assert converse_msgs[2] == {
        "role": "user",
        "content": [
            {
                "toolResult": {
                    "toolUseId": "c1",
                    "content": [{"text": "done"}],
                }
            }
        ],
    }


def test_consecutive_user_messages_merge() -> None:
    messages = [
        Message.text("user", "first"),
        Message.text("user", "second"),
        Message.text("assistant", "reply"),
    ]
    _, converse_msgs = messages_to_converse(messages)
    assert converse_msgs == [
        {"role": "user", "content": [{"text": "first"}, {"text": "second"}]},
        {"role": "assistant", "content": [{"text": "reply"}]},
    ]


def test_reasoning_delta_reads_flat_streaming_members() -> None:
    assert _reasoning_delta({"reasoningContent": {"text": "let me think"}}) == ThinkingDelta(
        text="let me think",
        signature=None,
    )
    assert _reasoning_delta({"reasoningContent": {"signature": "abc"}}) == ThinkingDelta(
        text="",
        signature="abc",
    )
    assert _reasoning_delta({"reasoningContent": {"reasoningText": {"text": "unused"}}}) is None


def test_redacted_thinking_is_omitted_from_converse_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    messages = [
        Message.text("user", "hi"),
        Message(
            role="assistant",
            content=[RedactedThinking(data="opaque"), Text(text="visible")],
        ),
    ]
    with caplog.at_level("WARNING", logger="monkeybot.providers._bedrock_converse"):
        _, converse_msgs = messages_to_converse(messages)
    assert converse_msgs[1]["content"] == [{"text": "visible"}]
    assert any("RedactedThinking omitted" in rec.message for rec in caplog.records)


def test_thinking_mapped_to_reasoning_content() -> None:
    messages = [
        Message.text("user", "hi"),
        Message(
            role="assistant",
            content=[Thinking(thinking="secret", signature="sig"), Text(text="visible")],
        ),
    ]
    _, converse_msgs = messages_to_converse(messages)
    assert converse_msgs[1]["content"][0] == {
        "reasoningContent": {"reasoningText": {"text": "secret", "signature": "sig"}},
    }
    assert converse_msgs[1]["content"][1] == {"text": "visible"}


def test_assistant_first_history_prepends_user() -> None:
    _, converse_msgs = messages_to_converse([Message.text("assistant", "prior")])
    assert converse_msgs[0] == {"role": "user", "content": [{"text": "(continued)"}]}
    assert converse_msgs[1] == {"role": "assistant", "content": [{"text": "prior"}]}


def test_document_name_sanitizes_and_deduplicates() -> None:
    shared_prefix = "a" * 250
    messages = [
        Message(
            role="user",
            content=[
                File(
                    mime_type="application/pdf",
                    data="QQ==",
                    metadata={"filename": "quarterly_report_v2.pdf"},
                ),
                File(
                    mime_type="application/pdf",
                    data="QQ==",
                    metadata={"filename": "report  v2.pdf"},
                ),
                File(mime_type="application/pdf", data="QQ=="),
                File(mime_type="application/pdf", data="QQ=="),
                File(
                    mime_type="application/pdf",
                    data="QQ==",
                    metadata={"filename": f"{shared_prefix}one.pdf"},
                ),
                File(
                    mime_type="application/pdf",
                    data="QQ==",
                    metadata={"filename": f"{shared_prefix}two.pdf"},
                ),
            ],
        )
    ]
    _, converse_msgs = messages_to_converse(messages)
    names = [block["document"]["name"] for block in converse_msgs[0]["content"]]
    assert names[0] == "quarterlyreportv2"
    assert names[1] == "report v2"
    assert len(set(names)) == len(names)
    assert all(len(name) <= 200 for name in names)


def test_empty_tool_result_uses_placeholder() -> None:
    messages = [
        Message.text("user", "hi"),
        Message(
            role="assistant",
            content=[ToolRequest(id="c1", name="echo", args={"x": 1})],
        ),
        Message(
            role="user",
            content=[ToolResponse(id="c1", tool_name="echo", result=[])],
        ),
    ]
    _, converse_msgs = messages_to_converse(messages)
    tool_result = converse_msgs[-1]["content"][0]["toolResult"]
    assert tool_result["content"] == [{"text": "(no output)"}]


@pytest.mark.asyncio
async def test_stream_flushes_truncated_tooluse(caplog: pytest.LogCaptureFixture) -> None:
    stream_events: list[dict[str, object]] = [
        {
            "contentBlockStart": {
                "contentBlockIndex": 0,
                "start": {"toolUse": {"toolUseId": "t1", "name": "echo"}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"toolUse": {"input": '{"x":'}},
            }
        },
        {"messageStop": {"stopReason": "max_tokens"}},
        {"metadata": {"usage": {"inputTokens": 1, "outputTokens": 1}}},
    ]
    client = MagicMock()
    client.converse_stream.return_value = {"stream": iter(stream_events)}
    with caplog.at_level("WARNING", logger="monkeybot.providers._bedrock_converse"):
        events = [
            e
            async for e in iter_converse_stream(
                client,
                {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 8}},
                provider="bedrock",
                error_message="err %s",
            )
        ]
    calls = [e for e in events if isinstance(e, ToolCall)]
    assert len(calls) == 1
    assert calls[0].parse_error is not None
    assert any("buffered toolUse" in rec.message for rec in caplog.records)


def _converse_events() -> list[dict[str, object]]:
    return [
        {
            "contentBlockStart": {
                "contentBlockIndex": 0,
                "start": {"toolUse": {"toolUseId": "t1", "name": "echo"}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"toolUse": {"input": '{"x":'}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"toolUse": {"input": "1}"}},
            }
        },
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_use"}},
        {"metadata": {"usage": {"inputTokens": 9, "outputTokens": 4}}},
    ]


@pytest.mark.asyncio
async def test_stream_emits_reasoning_delta_from_converse_events() -> None:
    stream_events: list[dict[str, object]] = [
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"reasoningContent": {"text": "plan step"}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"reasoningContent": {"signature": "sig-1"}},
            }
        },
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 2, "outputTokens": 1}}},
    ]
    client = MagicMock()
    client.converse_stream.return_value = {"stream": iter(stream_events)}
    events = [
        e
        async for e in iter_converse_stream(
            client,
            {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 16}},
            provider="bedrock",
            error_message="err %s",
        )
    ]
    thinking = [e for e in events if isinstance(e, ThinkingDelta)]
    assert thinking == [
        ThinkingDelta(text="plan step", signature=None),
        ThinkingDelta(text="", signature="sig-1"),
    ]


@pytest.mark.asyncio
async def test_stream_emits_toolcall_from_converse_events() -> None:
    client = MagicMock()
    client.converse_stream.return_value = {"stream": iter(_converse_events())}
    events = [
        e
        async for e in iter_converse_stream(
            client,
            {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 16}},
            provider="bedrock",
            error_message="err %s",
        )
    ]
    deltas = [e for e in events if isinstance(e, ToolInputDelta)]
    calls = [e for e in events if isinstance(e, ToolCall)]
    assert [d.delta for d in deltas] == ['{"x":', "1}"]
    assert len(calls) == 1
    assert calls[0].call_id == "t1"
    assert calls[0].name == "echo"
    assert calls[0].args == {"x": 1}
    assert isinstance(events[-2], UsageEvent)
    assert events[-2].input_tokens == 9
    assert isinstance(events[-1], Done)


def _text_stream() -> list[dict[str, object]]:
    return [
        {"contentBlockDelta": {"delta": {"text": "ok"}}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 2, "outputTokens": 1}}},
    ]


@pytest.mark.asyncio
async def test_grok_stream_calls_converse_not_anthropic() -> None:
    provider = BedrockProvider(temperature=0.2, max_tokens=2048, aws_region="us-east-1")
    runtime = MagicMock()
    runtime.converse_stream.return_value = {"stream": iter(_text_stream())}
    provider._runtime = runtime
    anthropic = MagicMock()
    provider._client = lambda: anthropic  # type: ignore[method-assign]

    events = [e async for e in provider.stream([Message.text("user", "hi")], [], model=_GROK)]

    anthropic.messages.stream.assert_not_called()
    runtime.converse_stream.assert_called_once()
    kwargs = runtime.converse_stream.call_args.kwargs
    assert kwargs["modelId"] == _GROK
    assert "temperature" not in kwargs["inferenceConfig"]
    assert kwargs["inferenceConfig"]["maxTokens"] == 2048
    assert any(isinstance(e, TextDelta) and e.text == "ok" for e in events)


@pytest.mark.asyncio
async def test_grok_stream_honors_hints_max_tokens() -> None:
    provider = BedrockProvider(temperature=0.2, max_tokens=2048, aws_region="us-east-1")
    runtime = MagicMock()
    runtime.converse_stream.return_value = {"stream": iter(_text_stream())}
    provider._runtime = runtime

    async for _ in provider.stream(
        [Message.text("user", "hi")],
        [],
        model=_GROK,
        hints=ProviderCallHints(max_tokens=16_384),
    ):
        pass

    kwargs = runtime.converse_stream.call_args.kwargs
    assert kwargs["inferenceConfig"]["maxTokens"] == 16_384


@pytest.mark.asyncio
async def test_grok_stream_keeps_configured_cap_when_hint_is_unset() -> None:
    provider = BedrockProvider(temperature=0.2, max_tokens=2048, aws_region="us-east-1")
    runtime = MagicMock()
    runtime.converse_stream.return_value = {"stream": iter(_text_stream())}
    provider._runtime = runtime

    async for _ in provider.stream(
        [Message.text("user", "hi")],
        [],
        model=_GROK,
        hints=ProviderCallHints(),
    ):
        pass

    kwargs = runtime.converse_stream.call_args.kwargs
    assert kwargs["inferenceConfig"]["maxTokens"] == 2048


@pytest.mark.asyncio
async def test_claude_stream_still_uses_anthropic_mock() -> None:
    provider = BedrockProvider(temperature=0.2, max_tokens=8192, aws_region="us-east-1")
    events = [
        SimpleNamespace(
            type="message_start",
            message=SimpleNamespace(usage=SimpleNamespace(input_tokens=1)),
        ),
        SimpleNamespace(type="message_delta", usage=SimpleNamespace(output_tokens=1)),
    ]
    client = make_anthropic_stream_mock(events)
    provider._client = lambda: client  # type: ignore[method-assign]
    runtime = MagicMock()
    provider._runtime = runtime

    async for _ in provider.stream([Message.text("user", "hi")], [], model=_CLAUDE):
        pass

    runtime.converse_stream.assert_not_called()
    kwargs = client.messages.stream.call_args.kwargs
    assert kwargs["temperature"] == 0.2
    assert kwargs["max_tokens"] == 8192


@pytest.mark.asyncio
async def test_retry_strips_temperature_after_validation_exception() -> None:
    calls: list[dict[str, object]] = []

    def converse_stream(**kwargs: object) -> dict[str, object]:
        calls.append(dict(kwargs))
        infer = kwargs["inferenceConfig"]  # type: ignore[index]
        if isinstance(infer, dict) and "temperature" in infer:
            raise Exception(
                "ValidationException: This model doesn't support the temperature field."
            )
        return {"stream": iter(_text_stream())}

    client = MagicMock()
    client.converse_stream.side_effect = converse_stream
    events = [
        e
        async for e in iter_converse_stream(
            client,
            {
                "modelId": _NOVA,
                "messages": [{"role": "user", "content": [{"text": "hi"}]}],
                "inferenceConfig": {"maxTokens": 32, "temperature": 0.2},
            },
            provider="bedrock",
            error_message="err %s",
        )
    ]
    assert len(calls) == 2
    assert calls[0]["inferenceConfig"] == {"maxTokens": 32, "temperature": 0.2}
    assert calls[1]["inferenceConfig"] == {"maxTokens": 32}
    assert any(isinstance(e, TextDelta) and e.text == "ok" for e in events)


class CacheValidationError(Exception): ...


@pytest.mark.asyncio
async def test_iter_converse_stream_retries_without_cache_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "monkeybot.providers._bedrock_converse._CACHEPOINT_UNSUPPORTED",
        set(),
    )
    calls: list[dict[str, object]] = []

    def converse_stream(**kwargs: object) -> dict[str, object]:
        calls.append(dict(kwargs))
        if _count_cache_points(kwargs) > 0:
            raise CacheValidationError("cachePoint is not supported for this model")
        return {"stream": iter(_text_stream())}

    client = MagicMock()
    client.converse_stream.side_effect = converse_stream
    stream_kwargs = converse_request_kwargs(
        model=_GROK,
        messages=[Message.text("system", "sys"), Message.text("user", "hi")],
        tools=[_ECHO],
        max_tokens=32,
        temperature=0.2,
    )
    assert _count_cache_points(stream_kwargs) > 0
    events = [
        e
        async for e in iter_converse_stream(
            client,
            stream_kwargs,
            provider="bedrock",
            error_message="err %s",
        )
    ]
    assert len(calls) == 2
    assert _count_cache_points(calls[0]) > 0
    assert _count_cache_points(calls[1]) == 0
    assert any(isinstance(e, TextDelta) and e.text == "ok" for e in events)

    calls.clear()
    async for _ in iter_converse_stream(
        client,
        stream_kwargs,
        provider="bedrock",
        error_message="err %s",
    ):
        pass
    assert len(calls) == 1
    assert _count_cache_points(calls[0]) == 0


@pytest.mark.asyncio
async def test_cache_point_retry_keeps_both_system_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "monkeybot.providers._bedrock_converse._CACHEPOINT_UNSUPPORTED",
        set(),
    )
    calls: list[dict[str, object]] = []

    def converse_stream(**kwargs: object) -> dict[str, object]:
        calls.append(dict(kwargs))
        if _count_cache_points(kwargs) > 0:
            raise CacheValidationError("cachePoint is not supported for this model")
        return {"stream": iter(_text_stream())}

    client = MagicMock()
    client.converse_stream.side_effect = converse_stream
    stable = "You are helpful."
    skills = "\n\n## Skills\nread_file"
    stream_kwargs = converse_request_kwargs(
        model=_GROK,
        messages=[Message.text("system", stable + skills), Message.text("user", "hi")],
        tools=[_ECHO],
        max_tokens=32,
        temperature=0.2,
    )
    events = [
        event
        async for event in iter_converse_stream(
            client,
            stream_kwargs,
            provider="bedrock",
            error_message="err %s",
        )
    ]
    assert calls[1]["system"] == [{"text": stable}, {"text": skills}]
    assert any(isinstance(event, TextDelta) and event.text == "ok" for event in events)


@pytest.mark.asyncio
async def test_iter_converse_stream_reraises_cache_error_mid_stream() -> None:
    class _Stream:
        def __init__(self) -> None:
            self._events = iter(
                [
                    {"contentBlockDelta": {"delta": {"text": "partial"}}},
                ]
            )

        def __iter__(self) -> _Stream:
            return self

        def __next__(self) -> dict[str, object]:
            try:
                return next(self._events)
            except StopIteration as exc:
                raise CacheValidationError("invalid cachePoint block") from exc

    client = MagicMock()
    client.converse_stream.return_value = {"stream": _Stream()}
    with pytest.raises(CacheValidationError, match="cachePoint"):
        async for _ in iter_converse_stream(
            client,
            converse_request_kwargs(
                model=_GROK,
                messages=[Message.text("user", "hi")],
                tools=[],
                max_tokens=8,
                temperature=0.2,
            ),
            provider="bedrock",
            error_message="err %s",
        ):
            pass


@pytest.mark.asyncio
async def test_converse_usage_maps_cache_token_fields() -> None:
    stream_events: list[dict[str, object]] = [
        {"messageStop": {"stopReason": "end_turn"}},
        {
            "metadata": {
                "usage": {
                    "inputTokens": 10,
                    "outputTokens": 3,
                    "cacheReadInputTokens": 80,
                    "cacheWriteInputTokens": 20,
                }
            }
        },
    ]
    client = MagicMock()
    client.converse_stream.return_value = {"stream": iter(stream_events)}
    events = [
        e
        async for e in iter_converse_stream(
            client,
            {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 8}},
            provider="bedrock",
            error_message="err %s",
        )
    ]
    usage = next(e for e in events if isinstance(e, UsageEvent))
    assert usage.cache_read_tokens == 80
    assert usage.cache_creation_tokens == 20
    assert usage.cached_tokens == 100


@pytest.mark.asyncio
async def test_unexpected_stream_event_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    client = MagicMock()
    client.converse_stream.return_value = {"stream": iter(["not-a-dict", *_text_stream()])}
    with caplog.at_level("WARNING", logger="monkeybot.providers._bedrock_converse"):
        events = [
            e
            async for e in iter_converse_stream(
                client,
                {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 8}},
                provider="bedrock",
                error_message="err %s",
            )
        ]
    assert any("unexpected converse stream event" in rec.message for rec in caplog.records)
    assert any(isinstance(e, TextDelta) and e.text == "ok" for e in events)


def test_estimate_with_image_does_not_raise() -> None:
    n = estimate_converse_input_tokens(
        [
            Message(
                role="user",
                content=[
                    Text(text="see"),
                    Image(mime_type="image/png", data="QQ=="),
                    File(mime_type="application/pdf", data="QQ=="),
                ],
            )
        ],
        [],
    )
    assert n >= 1


def _converse_tokens(content: list[ContentBlock]) -> int:
    reset_anthropic_token_estimate_correction()
    return estimate_converse_input_tokens([Message(role="user", content=content)], [])


def test_converse_image_estimate_is_fixed_at_top_level_and_in_a_tool_result() -> None:
    text: list[ContentBlock] = [Text(text="see")]
    small = _converse_tokens([*text, Image(mime_type="image/png", data="A" * 100)])
    large = _converse_tokens([*text, Image(mime_type="image/png", data="A" * 500_000)])
    assert small == large
    added = small - _converse_tokens(text)
    assert IMAGE_TOKEN_ESTIMATE <= added < IMAGE_TOKEN_ESTIMATE + 50

    def result(data: str | None) -> list[ContentBlock]:
        nested: list[ContentBlock] = [Text(text="ok")]
        if data is not None:
            nested.append(Image(mime_type="image/png", data=data))
        return [ToolResponse(id="c1", tool_name="load_file", result=nested)]

    nested_small = _converse_tokens(result("A" * 100))
    assert nested_small == _converse_tokens(result("A" * 500_000))
    nested_added = nested_small - _converse_tokens(result(None))
    assert IMAGE_TOKEN_ESTIMATE <= nested_added < IMAGE_TOKEN_ESTIMATE + 50


def test_estimate_attachment_uses_char_count_not_payload() -> None:
    big = "A" * 1_000_000
    n = estimate_converse_input_tokens(
        [Message(role="user", content=[File(mime_type="application/pdf", data=big)])],
        [],
    )
    assert n < 400_000


@pytest.mark.asyncio
async def test_converse_count_skips_count_tokens_api() -> None:
    provider = BedrockProvider(aws_region="us-east-1")
    runtime = MagicMock()
    provider._runtime = runtime
    n = await provider.count_input_tokens([Message.text("user", "hi")], [], model=_GROK)
    assert n >= 1
    runtime.count_tokens.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_client_is_cached() -> None:
    provider = BedrockProvider(aws_region="us-east-1")
    runtime = MagicMock()
    builds: list[int] = []

    def _build() -> MagicMock:
        builds.append(1)
        return runtime

    provider._new_runtime_client = _build  # type: ignore[method-assign]
    assert await provider._runtime_client() is runtime
    assert await provider._runtime_client() is runtime
    assert builds == [1]


@pytest.mark.asyncio
async def test_empty_tool_use_id_logs_and_emits_toolcall(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stream_events: list[dict[str, object]] = [
        {
            "contentBlockStart": {
                "contentBlockIndex": 0,
                "start": {"toolUse": {"toolUseId": "", "name": "echo"}},
            }
        },
        {
            "contentBlockDelta": {
                "contentBlockIndex": 0,
                "delta": {"toolUse": {"input": "{}"}},
            }
        },
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_use"}},
    ]
    client = MagicMock()
    client.converse_stream.return_value = {"stream": iter(stream_events)}
    with caplog.at_level("WARNING", logger="monkeybot.providers._bedrock_converse"):
        events = [
            e
            async for e in iter_converse_stream(
                client,
                {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 8}},
                provider="bedrock",
                error_message="err %s",
            )
        ]
    assert any("missing toolUseId" in rec.message for rec in caplog.records)
    calls = [e for e in events if isinstance(e, ToolCall)]
    assert len(calls) == 1
    assert calls[0].name == "echo"


@pytest.mark.asyncio
async def test_converse_stream_is_closed() -> None:
    class _Stream:
        def __init__(self) -> None:
            self.closed = False
            self._it = iter(_text_stream())

        def __iter__(self) -> _Stream:
            return self

        def __next__(self) -> dict[str, object]:
            return next(self._it)

        def close(self) -> None:
            self.closed = True

    stream = _Stream()
    client = MagicMock()
    client.converse_stream.return_value = {"stream": stream}
    async for _ in iter_converse_stream(
        client,
        {"modelId": _GROK, "messages": [], "inferenceConfig": {"maxTokens": 8}},
        provider="bedrock",
        error_message="err %s",
    ):
        pass
    assert stream.closed


def test_converse_request_kwargs_forwards_reasoning_fields_by_vendor() -> None:
    msgs = [Message.text("user", "think")]
    nova2 = converse_request_kwargs(
        model="us.amazon.nova-2-lite-v1:0",
        messages=msgs,
        tools=[],
        max_tokens=4096,
        temperature=0.5,
        reasoning_effort="high",
    )
    assert nova2["additionalModelRequestFields"] == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "high"}
    }
    assert "temperature" not in nova2["inferenceConfig"]

    nova1 = converse_request_kwargs(
        model="us.amazon.nova-pro-v1:0",
        messages=msgs,
        tools=[],
        max_tokens=4096,
        temperature=0.5,
        reasoning_effort="high",
    )
    assert "additionalModelRequestFields" not in nova1

    oai = converse_request_kwargs(
        model="openai.gpt-oss-120b-1:0",
        messages=msgs,
        tools=[],
        max_tokens=4096,
        temperature=0.5,
        thinking_budget=4096,
    )
    assert oai["additionalModelRequestFields"] == {"reasoning_effort": "medium"}

    anth = converse_request_kwargs(
        model="us.anthropic.claude-sonnet-4-20250514-v1:0",
        messages=msgs,
        tools=[],
        max_tokens=4096,
        temperature=0.5,
        thinking_budget=2048,
    )
    assert anth["additionalModelRequestFields"] == {
        "thinking": {"type": "enabled", "budget_tokens": 2048}
    }
    assert "temperature" not in anth["inferenceConfig"]

    qwen = converse_request_kwargs(
        model="qwen.qwen3-32b-v1:0",
        messages=msgs,
        tools=[],
        max_tokens=4096,
        temperature=0.5,
        reasoning_effort="low",
    )
    assert qwen["additionalModelRequestFields"] == {"reasoning_config": "low"}


@pytest.mark.asyncio
async def test_converse_stream_retries_without_rejected_additional_model_request_fields() -> None:
    class _ValidationException(Exception):
        pass

    seen: list[dict[str, object]] = []

    def _converse_stream(**kw: object) -> dict[str, object]:
        seen.append(dict(kw))
        if "additionalModelRequestFields" in kw:
            raise _ValidationException("Model does not support reasoningConfig field")
        return {"stream": iter(_text_stream())}

    client = MagicMock()
    client.converse_stream.side_effect = _converse_stream
    events = [
        e
        async for e in iter_converse_stream(
            client,
            {
                "modelId": "us.amazon.nova-2-lite-v1:0",
                "messages": [],
                "inferenceConfig": {"maxTokens": 128},
                "additionalModelRequestFields": {
                    "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "low"}
                },
            },
            provider="bedrock",
            error_message="err %s",
        )
    ]
    assert len(seen) == 2
    assert "additionalModelRequestFields" in seen[0]
    assert "additionalModelRequestFields" not in seen[1]
    assert any(isinstance(e, TextDelta) for e in events)
