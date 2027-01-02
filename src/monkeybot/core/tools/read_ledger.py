from __future__ import annotations

import re
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Stamp = tuple[int, int]
WriteProblem = Literal["read_before_write", "stale_read"]

_RECENT_COMMANDS = 20


def stamp_of(path: Path) -> Stamp | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


@dataclass(frozen=True)
class CommandRecord:
    command: str
    exit_code: int


ShownReadKey = tuple[str, str, int, int, int]


@dataclass(frozen=True)
class ShownRead:
    call_id: str
    text_hash: str
    stubbed: bool


class FileReadLedger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, Stamp] = {}
        self._written: set[str] = set()
        self._commands: deque[CommandRecord] = deque(maxlen=_RECENT_COMMANDS)
        self._shown: dict[ShownReadKey, ShownRead] = {}

    @property
    def written(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._written)

    def record_read(self, key: str, stamp: Stamp | None) -> None:
        if stamp is None:
            return
        with self._lock:
            self._seen[key] = stamp

    def record_write(self, key: str, stamp: Stamp | None) -> None:
        with self._lock:
            self._written.add(key)
            if stamp is not None:
                self._seen[key] = stamp

    def forget(self, key: str) -> None:
        with self._lock:
            self._seen.pop(key, None)
            self._written.add(key)

    def check_write(self, key: str, current: Stamp | None) -> WriteProblem | None:
        with self._lock:
            seen = self._seen.get(key)
            if seen is None:
                return "read_before_write"
            if current is not None and current != seen:
                return "stale_read"
            return None

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()
            self._shown.clear()

    def shown_read(
        self, thread_id: str, path: str, start_line: int, end_line: int, char_offset: int = 0
    ) -> ShownRead | None:
        with self._lock:
            return self._shown.get((thread_id, path, start_line, end_line, char_offset))

    def record_shown_read(
        self,
        thread_id: str,
        path: str,
        start_line: int,
        end_line: int,
        *,
        call_id: str,
        text_hash: str,
        stubbed: bool,
        char_offset: int = 0,
    ) -> None:
        shown = ShownRead(call_id=call_id, text_hash=text_hash, stubbed=stubbed)
        with self._lock:
            self._shown[(thread_id, path, start_line, end_line, char_offset)] = shown

    def mark_shown_stubbed(
        self, thread_id: str, path: str, start_line: int, end_line: int, char_offset: int = 0
    ) -> None:
        key = (thread_id, path, start_line, end_line, char_offset)
        with self._lock:
            current = self._shown.get(key)
            if current is None or current.stubbed:
                return
            self._shown[key] = ShownRead(
                call_id=current.call_id,
                text_hash=current.text_hash,
                stubbed=True,
            )

    def forget_shown_read(
        self, thread_id: str, path: str, start_line: int, end_line: int, char_offset: int = 0
    ) -> None:
        with self._lock:
            self._shown.pop((thread_id, path, start_line, end_line, char_offset), None)

    @property
    def recent_commands(self) -> tuple[CommandRecord, ...]:
        with self._lock:
            return tuple(self._commands)

    def record_command(self, command: str, exit_code: int) -> None:
        with self._lock:
            self._commands.append(CommandRecord(command=command, exit_code=exit_code))

    def last_command_matching(self, patterns: tuple[str, ...]) -> CommandRecord | None:
        compiled = [re.compile(p) for p in patterns]
        with self._lock:
            records = tuple(self._commands)
        for record in reversed(records):
            if any(rx.search(record.command) for rx in compiled):
                return record
        return None
