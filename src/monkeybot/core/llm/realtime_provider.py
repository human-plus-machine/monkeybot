from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, TypeAlias

from monkeybot.core.types.types_tools import ToolDef


@dataclass(frozen=True)
class AudioFormat:
    encoding: str
    sample_rate_hz: int
    channels: int
    frame_ms: int

    def __str__(self) -> str:
        return f"{self.encoding}_{self.sample_rate_hz}hz_{self.channels}ch_{self.frame_ms}ms"


@dataclass(frozen=True)
class RealtimeSessionConfig:
    model: str
    system_prompt: str
    tools: Sequence[ToolDef]
    preferred_input_format: AudioFormat = AudioFormat(
        encoding="pcm_s16le", sample_rate_hz=24000, channels=1, frame_ms=200
    )
    preferred_output_format: AudioFormat = AudioFormat(
        encoding="pcm_s16le", sample_rate_hz=24000, channels=1, frame_ms=200
    )
    voice: str | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class RealtimePartialTranscript:
    kind: Literal["RealtimePartialTranscript"] = "RealtimePartialTranscript"
    text: str = ""
    is_final: bool = False


@dataclass(frozen=True)
class RealtimeAudioDelta:
    kind: Literal["RealtimeAudioDelta"] = "RealtimeAudioDelta"
    chunk: bytes = b""


@dataclass(frozen=True)
class RealtimeTextDelta:
    kind: Literal["RealtimeTextDelta"] = "RealtimeTextDelta"
    text: str = ""


@dataclass(frozen=True)
class RealtimeTurnBoundary:
    kind: Literal["RealtimeTurnBoundary"] = "RealtimeTurnBoundary"
    role: Literal["user", "assistant"] = "user"


@dataclass(frozen=True)
class RealtimeToolCall:
    kind: Literal["RealtimeToolCall"] = "RealtimeToolCall"
    call_id: str = ""
    name: str = ""
    args: dict[str, object] = field(default_factory=dict)
    parse_error: str | None = None


@dataclass(frozen=True)
class RealtimeInterrupted:
    kind: Literal["RealtimeInterrupted"] = "RealtimeInterrupted"


@dataclass(frozen=True)
class RealtimeUsage:
    kind: Literal["RealtimeUsage"] = "RealtimeUsage"
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class RealtimeError:
    kind: Literal["RealtimeError"] = "RealtimeError"
    error: str = ""


@dataclass(frozen=True)
class RealtimeDone:
    kind: Literal["RealtimeDone"] = "RealtimeDone"


RealtimeEvent: TypeAlias = (
    RealtimePartialTranscript
    | RealtimeAudioDelta
    | RealtimeTextDelta
    | RealtimeTurnBoundary
    | RealtimeToolCall
    | RealtimeInterrupted
    | RealtimeUsage
    | RealtimeError
    | RealtimeDone
)


class RealtimeSession(Protocol):
    @property
    def input_format(self) -> AudioFormat: ...

    @property
    def output_format(self) -> AudioFormat: ...

    async def send_audio(self, chunk: bytes) -> None: ...

    async def end_audio_turn(self) -> None: ...

    async def send_text(self, text: str) -> None: ...

    async def send_context(self, text: str) -> None: ...

    async def send_tool_results(
        self,
        results: Sequence[tuple[str, str, dict[str, object], bool]],
    ) -> None: ...

    async def interrupt(self) -> None: ...

    def events(self) -> AsyncIterator[RealtimeEvent]: ...

    async def close(self, *, reason: str = "session_end") -> None: ...


class RealtimeProvider(Protocol):
    @property
    def name(self) -> str: ...

    async def connect(self, *, config: RealtimeSessionConfig) -> RealtimeSession: ...


__all__ = [
    "AudioFormat",
    "RealtimeDone",
    "RealtimeError",
    "RealtimeEvent",
    "RealtimeInterrupted",
    "RealtimePartialTranscript",
    "RealtimeProvider",
    "RealtimeSession",
    "RealtimeSessionConfig",
    "RealtimeToolCall",
    "RealtimeTextDelta",
    "RealtimeTurnBoundary",
    "RealtimeUsage",
    "RealtimeAudioDelta",
]
