from __future__ import annotations

from contextvars import ContextVar, Token
import logging
from typing import Any

logger = logging.getLogger(__name__)

_REQUEST_META: ContextVar[object] = ContextVar("browser_mcp_request_meta", default=None)


def enter_request_meta(meta: object) -> Token[object]:
    return _REQUEST_META.set(meta)


def leave_request_meta(token: Token[object]) -> None:
    _REQUEST_META.reset(token)


def current_thread_id() -> str | None:
    try:
        meta = _REQUEST_META.get()
        if meta is not None:
            return _thread_id_from_meta(meta)
        return None
    except Exception:
        logger.debug("browser-mcp: current_thread_id failed", exc_info=True)
        return None


def _thread_id_from_meta(meta: object) -> str | None:
    if meta is None:
        return None
    if isinstance(meta, dict):
        monkeybot: Any = meta.get("monkeybot")
    else:
        monkeybot = getattr(meta, "monkeybot", None)
    if not isinstance(monkeybot, dict):
        return None
    thread_id = monkeybot.get("thread_id")
    if thread_id is None:
        return None
    text = str(thread_id).strip()
    return text or None
