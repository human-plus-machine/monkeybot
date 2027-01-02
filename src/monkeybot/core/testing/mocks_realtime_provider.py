from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence

from monkeybot.core.llm.realtime_provider import (
    AudioFormat,
    RealtimeEvent,
    RealtimeSession,
    RealtimeSessionConfig,
    RealtimeTextDelta,
    RealtimeTurnBoundary,
)

_STOP_SIGNALS = frozenset({"interrupt", "close"})


class ScriptedRealtimeSession:
    def __init__(
        self,
        events: Sequence[RealtimeEvent] = (),
        *,
        turns: Sequence[Sequence[RealtimeEvent]] | None = None,
        pause_after_text: bool = False,
        input_format: AudioFormat | None = None,
        output_format: AudioFormat | None = None,
    ) -> None:
        self._turns: list[list[RealtimeEvent]] | None = (
            [list(turn) for turn in turns] if turns is not None else None
        )
        self._events = (
            [event for turn in self._turns for event in turn]
            if self._turns is not None
            else list(events)
        )
        self._pause_after_text = pause_after_text
        self._pace_queue: asyncio.Queue[str] | None = None
        self._interrupted = False
        self._finished_turns = 0
        self._input_format = input_format or AudioFormat(
            encoding="pcm_s16le", sample_rate_hz=24000, channels=1, frame_ms=200
        )
        self._output_format = output_format or AudioFormat(
            encoding="pcm_s16le", sample_rate_hz=24000, channels=1, frame_ms=200
        )
        self._audio_sent: list[bytes] = []
        self._text_sent: list[str] = []
        self._context_sent: list[str] = []
        self._tool_results_sent: list[tuple[str, str, dict[str, object], bool]] = []
        self._audio_turn_ends = 0
        self._interrupt_count = 0
        self._closed = False
        self._close_reason: str | None = None

    @classmethod
    def paced(
        cls,
        turns: Sequence[Sequence[RealtimeEvent]],
        *,
        pause_after_text: bool = False,
        input_format: AudioFormat | None = None,
        output_format: AudioFormat | None = None,
    ) -> ScriptedRealtimeSession:
        return cls(
            turns=turns,
            pause_after_text=pause_after_text,
            input_format=input_format,
            output_format=output_format,
        )

    def _queue(self) -> asyncio.Queue[str]:
        if self._pace_queue is None:
            self._pace_queue = asyncio.Queue()
        return self._pace_queue

    @property
    def finished_turns(self) -> int:
        return self._finished_turns

    @property
    def remaining_turns(self) -> int:
        if self._turns is None:
            return 0
        return max(0, len(self._turns) - self._finished_turns)

    @property
    def input_format(self) -> AudioFormat:
        return self._input_format

    @property
    def output_format(self) -> AudioFormat:
        return self._output_format

    async def send_audio(self, chunk: bytes) -> None:
        self._audio_sent.append(chunk)

    async def end_audio_turn(self) -> None:
        self._audio_turn_ends += 1

    async def send_text(self, text: str) -> None:
        self._text_sent.append(text)
        if self._turns is not None:
            await self._queue().put("text")

    async def send_context(self, text: str) -> None:
        self._context_sent.append(text)

    async def send_tool_results(
        self,
        results: Sequence[tuple[str, str, dict[str, object], bool]],
    ) -> None:
        self._tool_results_sent.extend(results)
        if self._turns is not None:
            await self._queue().put("tools")

    async def interrupt(self) -> None:
        self._interrupt_count += 1
        self._interrupted = True
        if self._turns is not None:
            await self._queue().put("interrupt")

    def events(self) -> AsyncIterator[RealtimeEvent]:
        if self._turns is None:

            async def _gen() -> AsyncIterator[RealtimeEvent]:
                for ev in list(self._events):
                    yield ev

            return _gen()

        turns = self._turns

        async def _paced_gen() -> AsyncIterator[RealtimeEvent]:
            while True:
                signal = await self._queue().get()
                if signal in _STOP_SIGNALS or self._interrupted:
                    return
                if self._finished_turns >= len(turns):
                    continue
                for event in turns[self._finished_turns]:
                    if isinstance(event, RealtimeTurnBoundary):
                        self._finished_turns += 1
                    yield event
                    if not self._pause_after_text or not isinstance(event, RealtimeTextDelta):
                        continue
                    nxt = await self._queue().get()
                    if nxt in _STOP_SIGNALS or self._interrupted:
                        return

        return _paced_gen()

    async def close(self, *, reason: str = "session_end") -> None:
        self._closed = True
        self._close_reason = reason
        if self._turns is not None:
            await self._queue().put("close")

    def audio_sent(self) -> list[bytes]:
        return list(self._audio_sent)

    def audio_turn_ends(self) -> int:
        return self._audio_turn_ends

    def text_sent(self) -> list[str]:
        return list(self._text_sent)

    def context_sent(self) -> list[str]:
        return list(self._context_sent)

    def tool_results_sent(self) -> list[tuple[str, str, dict[str, object], bool]]:
        return list(self._tool_results_sent)

    def interrupt_count(self) -> int:
        return self._interrupt_count

    def is_closed(self) -> bool:
        return self._closed

    def close_reason(self) -> str | None:
        return self._close_reason


class ScriptedRealtimeProvider:
    def __init__(
        self,
        *,
        name: str = "fake-realtime",
        sessions: list[ScriptedRealtimeSession] | None = None,
    ) -> None:
        self._name = name
        self._sessions = sessions or []
        self._calls: list[tuple[str, RealtimeSessionConfig]] = []

    @property
    def name(self) -> str:
        return self._name

    async def connect(
        self,
        *,
        config: RealtimeSessionConfig,
    ) -> RealtimeSession:
        self._calls.append((config.model, config))
        if not self._sessions:
            return ScriptedRealtimeSession([])
        return self._sessions.pop(0)

    def connect_calls(self) -> list[tuple[str, RealtimeSessionConfig]]:
        return list(self._calls)


__all__ = ["ScriptedRealtimeProvider", "ScriptedRealtimeSession"]
