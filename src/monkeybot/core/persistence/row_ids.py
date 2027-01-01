from __future__ import annotations

import uuid
from collections.abc import Iterable

from monkeybot.core.llm.provider import Message

LEGACY_ROW_ID_PREFIX = "legacy:"


def new_row_id() -> str:
    return uuid.uuid4().hex


def row_id_for_insert(message: Message) -> str:
    return message.row_id or new_row_id()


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
