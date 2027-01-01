from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import replace

from monkeybot.core.llm.provider import Message

LEGACY_ROW_ID_PREFIX = "legacy:"


def new_row_id() -> str:
    return uuid.uuid4().hex


def row_id_for_insert(message: Message) -> str:
    return message.row_id or new_row_id()


def ensure_unique_row_ids(messages: Sequence[Message]) -> list[Message]:
    seen: set[str] = set()
    out: list[Message] = []
    for message in messages:
        row_id = message.row_id
        if not row_id or row_id in seen:
            row_id = new_row_id()
            while row_id in seen:
                row_id = new_row_id()
            out.append(replace(message, row_id=row_id))
        else:
            out.append(message)
        seen.add(row_id)
    return out


def loaded_row_id(stored: object, storage_key: object) -> str:
    if isinstance(stored, str) and stored:
        return stored
    return f"{LEGACY_ROW_ID_PREFIX}{storage_key}"


def split_row_ids(row_ids: Iterable[str]) -> tuple[list[str], list[str]]:
    stored: list[str] = []
    legacy_keys: list[str] = []
    for row_id in dict.fromkeys(row_ids):
        stored.append(row_id)
        if row_id.startswith(LEGACY_ROW_ID_PREFIX):
            legacy_keys.append(row_id[len(LEGACY_ROW_ID_PREFIX) :])
    return stored, legacy_keys
