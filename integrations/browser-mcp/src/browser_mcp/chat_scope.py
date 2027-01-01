from __future__ import annotations

from contextvars import ContextVar, Token
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_REQUEST_META: ContextVar[object] = ContextVar("browser_mcp_request_meta", default=None)


def enter_request_meta(meta: object) -> Token[object]:
    return _REQUEST_META.set(meta)


def leave_request_meta(token: Token[object]) -> None:
    _REQUEST_META.reset(token)


_JSONRPC_METHOD_NOT_FOUND = -32601
_CDP_ERROR_CODE_RE = re.compile(r"""['"]code['"]\s*:\s*(-?\d+)""")


def reset(*, every_chat: bool = False) -> None:
    from browser_mcp import chat_context

    if every_chat:
        chat_context.clear_announced()
        chat_context.clear_unsupported()
        return
    ctx = chat_context.active()
    ctx.announced = False
    ctx.announce_unsupported = False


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


def _cdp_error_code(exc: BaseException) -> int | None:
    payload = exc.args[0] if exc.args else None
    if isinstance(payload, dict):
        code = payload.get("code")
        if isinstance(code, int):
            return code
    match = _CDP_ERROR_CODE_RE.search(str(exc))
    if match:
        return int(match.group(1))
    return None


def _looks_like_unknown_method(exc: BaseException) -> bool:
    if _cdp_error_code(exc) == _JSONRPC_METHOD_NOT_FOUND:
        return True
    text = str(exc).lower()
    return "unknown method" in text or "method not found" in text


def announce_current(helpers: object) -> None:
    announce(helpers, current_thread_id())


def announce(helpers: object, thread_id: str | None) -> None:
    from browser_mcp import chat_context

    ctx = chat_context.active()
    if ctx.announce_unsupported:
        return
    cdp = getattr(helpers, "cdp", None)
    if not callable(cdp):
        ctx.announce_unsupported = True
        logger.warning("browser-mcp: helpers have no cdp(); disabling setChatScope")
        return
    try:
        cdp("Monkeybot.setChatScope", chatKey=thread_id)
    except Exception as exc:
        if _looks_like_unknown_method(exc):
            ctx.announce_unsupported = True
            logger.warning(
                "browser-mcp: Monkeybot.setChatScope unsupported; disabling for this connection"
            )
        else:
            logger.warning("browser-mcp: Monkeybot.setChatScope failed", exc_info=True)
