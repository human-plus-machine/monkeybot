from __future__ import annotations

import logging


def normalize_log_level(raw: str | None, *, default: str = "INFO") -> int:
    name = (raw or default).strip().upper()
    level = logging.getLevelName(name)
    if isinstance(level, int):
        return level
    raise ValueError(f"invalid log level: {raw!r}")


def kv(**fields: object) -> str:
    parts: list[str] = []
    for key, value in fields.items():
        if value is None:
            continue
        parts.append(f"{key}={value}")
    return " ".join(parts)
