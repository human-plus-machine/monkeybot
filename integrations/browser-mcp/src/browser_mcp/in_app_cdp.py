from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from typing import NoReturn
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from browser_mcp import chat_scope

logger = logging.getLogger(__name__)

_IN_APP_CDP_URL_FILE = Path.home() / ".monkeybot" / "runtime" / "in-app-cdp-url"

_env_set_from_in_app_file = False
_saved_operator_env: tuple[str | None, str | None] | None = None
_env_lock = threading.RLock()

_IN_APP_BROWSER_WS_PATH = "/devtools/browser/monkeybot"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_IN_APP_CDP_REJECTED = (
    "in-app browser CDP rejected the connection. This is the Spaces browser, "
    "not Google Chrome — there is no Allow-remote-debugging popup to click. "
    "Open the Browser panel in Spaces and retry."
)
_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s]*", re.IGNORECASE)


def _read_in_app_cdp_file() -> str | None:
    try:
        raw = _IN_APP_CDP_URL_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning(
            "browser-mcp: failed reading in-app CDP URL file %s",
            _IN_APP_CDP_URL_FILE,
            exc_info=True,
        )
        return None
    return raw or None


def _read_in_app_cdp_token() -> str | None:
    token_file = _IN_APP_CDP_URL_FILE.parent / "in-app-cdp-token"
    try:
        raw = token_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning(
            "browser-mcp: failed reading in-app CDP token file %s",
            token_file,
            exc_info=True,
        )
        return None
    return raw or None


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    return host.lower().strip("[]") in _LOOPBACK_HOSTS


def _query_token(query: str) -> str | None:
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key == "token":
            return value or None
    return None


def _with_query_token(url: str, token: str | None) -> str:
    if not token:
        return url
    parsed = urlparse(url)
    pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key != "token"
    ]
    pairs.append(("token", token))
    return urlunparse(parsed._replace(query=urlencode(pairs)))


def _run_id() -> str | None:
    value = (os.environ.get("MONKEYBOT_RUN_ID") or "").strip()
    return value or None


def _run_label() -> str:
    value = os.environ.get("MONKEYBOT_RUN_LABEL")
    return value.strip() if value and value.strip() else "Chat"


def _active_thread_id() -> str | None:
    from browser_mcp import chat_context

    ctx = chat_context.current_context.get()
    if ctx is None or not ctx.thread_id:
        return None
    return ctx.thread_id


def _run_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    run_id = _run_id()
    if run_id:
        headers["X-Monkeybot-Run"] = run_id
        headers["X-Monkeybot-Run-Label"] = _run_label()
    thread_id = _active_thread_id()
    if thread_id:
        headers["X-Monkeybot-Chat"] = thread_id
    return headers


def _with_query_param(url: str, name: str, value: str | None) -> str:
    if not value:
        return url
    parsed = urlparse(url)
    pairs = [
        (key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True) if key != name
    ]
    pairs.append((name, value))
    return urlunparse(parsed._replace(query=urlencode(pairs)))


def _with_run_param(url: str, run_id: str | None) -> str:
    return _with_query_param(url, "run", run_id)


def daemon_cdp_endpoint(thread_id: str | None) -> str | None:
    base = _apply_in_app_cdp_url()
    if not base or not _env_set_from_in_app_file:
        return base
    return _with_query_param(base, "chat", thread_id)


def _in_app_ws_url(url: str, token: str | None) -> str:
    parsed = urlparse(url)
    if not _is_loopback_host(parsed.hostname):
        return url
    attached = _query_token(parsed.query) or token
    if parsed.scheme in {"http", "https"}:
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        url = f"{scheme}://{host}:{port}{_IN_APP_BROWSER_WS_PATH}"
    return _with_run_param(_with_query_token(url, attached), _run_id())


def _redact_cdp_token(message: str) -> str:
    return _TOKEN_QUERY_RE.sub(r"\1[redacted]", message)


def _bind_in_app_endpoint(url: str, token: str | None) -> str:
    with _env_lock:
        return _bind_in_app_endpoint_locked(url, token)


def _bind_in_app_endpoint_locked(url: str, token: str | None) -> str:
    global _env_set_from_in_app_file, _saved_operator_env
    if not _env_set_from_in_app_file:
        _saved_operator_env = (os.environ.get("BU_CDP_URL"), os.environ.get("BU_CDP_WS"))
    endpoint = _in_app_ws_url(url, token)
    prev = os.environ.get("BU_CDP_WS")
    os.environ["BU_CDP_WS"] = endpoint
    os.environ.pop("BU_CDP_URL", None)
    _env_set_from_in_app_file = True
    if prev != endpoint:
        chat_scope.reset(every_chat=True)
    return endpoint


def _looks_like_in_app_cdp_rejection(message: str) -> bool:
    lower = message.lower()
    if "permission-blocked" in lower or "allow remote debugging" in lower:
        return True
    return "ws handshake failed" in lower and "403" in lower


def _raise_rewritten_in_app_cdp_error(exc: BaseException) -> None:
    if not _looks_like_in_app_cdp_rejection(str(exc)):
        return
    if not (_read_in_app_cdp_file() or _env_set_from_in_app_file):
        return
    raise RuntimeError(_IN_APP_CDP_REJECTED) from None


def _reraise_public_harness_error(exc: BaseException) -> NoReturn:
    _raise_rewritten_in_app_cdp_error(exc)
    message = _redact_cdp_token(str(exc))
    if message != str(exc):
        raise RuntimeError(message) from None
    raise


def _apply_in_app_cdp_url() -> str | None:
    with _env_lock:
        return _apply_in_app_cdp_url_locked()


def _apply_in_app_cdp_url_locked() -> str | None:
    global _env_set_from_in_app_file, _saved_operator_env

    file_url = _read_in_app_cdp_file()
    token = _read_in_app_cdp_token()
    if file_url and _is_loopback_host(urlparse(file_url).hostname):
        return _bind_in_app_endpoint(file_url, token)

    if _env_set_from_in_app_file:
        saved_url, saved_ws = _saved_operator_env or (None, None)
        if saved_url is not None:
            os.environ["BU_CDP_URL"] = saved_url
        else:
            os.environ.pop("BU_CDP_URL", None)
        if saved_ws is not None:
            os.environ["BU_CDP_WS"] = saved_ws
        else:
            os.environ.pop("BU_CDP_WS", None)
        _saved_operator_env = None
        _env_set_from_in_app_file = False

    ws = (os.environ.get("BU_CDP_WS") or "").strip()
    http = (os.environ.get("BU_CDP_URL") or "").strip()
    if ws:
        return ws
    if http:
        return http
    return None
