from __future__ import annotations

import contextvars
import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from browser_mcp.tabs import TabRegistry

logger = logging.getLogger(__name__)

IDLE_SECONDS = 15 * 60
_SWEEP_INTERVAL_SECONDS = 30
_NAME_SAFE = re.compile(r"[^A-Za-z0-9_-]+")

current_context: contextvars.ContextVar[ChatContext | None] = contextvars.ContextVar(
    "browser_mcp_chat_context", default=None
)
current_daemon: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "browser_mcp_daemon_name", default=None
)


@dataclass
class ChatContext:
    key: str
    isolated: bool
    daemon_name: str | None
    thread_id: str | None
    registry: TabRegistry = field(default_factory=TabRegistry)
    lock: threading.RLock = field(default_factory=threading.RLock)
    bh: tuple[Any, Any] | None = None
    bound_cdp: str | None = None
    announced: bool = False
    announce_unsupported: bool = False
    daemon_released: bool = False
    active_calls: int = 0
    last_used: float = field(default_factory=time.monotonic)


_shared: ChatContext | None = None
_isolated: dict[str, ChatContext] = {}
_guard = threading.Lock()
_stopping_daemons: set[str] = set()
_router_installed = False
_sweeper_started = False

_harness_helpers: Any = None
_harness_ipc: Any = None
_harness_import_error: BaseException | None = None
try:
    import browser_harness.helpers as _imported_helpers
    from browser_harness import _ipc as _imported_ipc

    _harness_helpers = _imported_helpers
    _harness_ipc = _imported_ipc
except Exception as exc:  # pragma: no cover - dependency is required
    _harness_import_error = exc


def shared() -> ChatContext:
    global _shared
    current = _shared
    if current is not None:
        return current
    with _guard:
        if _shared is None:
            _shared = ChatContext(key="shared", isolated=False, daemon_name=None, thread_id=None)
        return _shared


def active() -> ChatContext:
    return current_context.get() or shared()


def deactivate() -> None:
    current_context.set(None)
    current_daemon.set(None)


def enter(
    ctx: ChatContext,
) -> tuple[contextvars.Token[ChatContext | None], contextvars.Token[str | None]]:
    with _guard:
        ctx.active_calls += 1
        ctx.last_used = time.monotonic()
    return current_context.set(ctx), current_daemon.set(ctx.daemon_name)


def leave(
    tokens: tuple[contextvars.Token[ChatContext | None], contextvars.Token[str | None]],
) -> None:
    ctx = current_context.get()
    current_daemon.reset(tokens[1])
    current_context.reset(tokens[0])
    if ctx is not None:
        with _guard:
            ctx.active_calls = max(0, ctx.active_calls - 1)
            ctx.last_used = time.monotonic()


def daemon_name_for(run_id: str, thread_id: str) -> str:
    raw = (os.environ.get("BU_NAME") or "monkeybot").strip() or "monkeybot"
    base = _NAME_SAFE.sub("_", raw)[:40] or "monkeybot"
    digest = hashlib.sha1(f"{run_id}|{thread_id}".encode()).hexdigest()[:16]
    return f"{base}-{digest}"[:64]


def _in_app_isolated() -> bool:
    from browser_mcp import in_app_cdp

    if in_app_cdp._env_set_from_in_app_file:
        return True
    url = in_app_cdp._read_in_app_cdp_file()
    if not url:
        return False
    from urllib.parse import urlparse

    return in_app_cdp._is_loopback_host(urlparse(url).hostname)


def context_for_call(thread_id: str | None) -> ChatContext:
    _ensure_idle_sweeper()
    tid = (thread_id or "").strip()
    if tid and _in_app_isolated():
        run_id = (os.environ.get("MONKEYBOT_RUN_ID") or "").strip()
        key = f"{run_id}|{tid}"
        name = daemon_name_for(run_id, tid)
        while True:
            with _guard:
                if name not in _stopping_daemons:
                    ctx = _isolated.get(key)
                    if ctx is None:
                        ctx = ChatContext(
                            key=key,
                            isolated=True,
                            daemon_name=name,
                            thread_id=tid or None,
                        )
                        _isolated[key] = ctx
                    ctx.thread_id = tid or None
                    ctx.last_used = time.monotonic()
                    ctx.daemon_released = False
                    return ctx
            time.sleep(0.05)
    ctx = shared()
    ctx.last_used = time.monotonic()
    return ctx


def active_registry() -> TabRegistry:
    return active().registry


def clear_announced() -> None:
    shared().announced = False
    with _guard:
        contexts = list(_isolated.values())
    for ctx in contexts:
        ctx.announced = False


def clear_unsupported() -> None:
    shared().announce_unsupported = False
    with _guard:
        contexts = list(_isolated.values())
    for ctx in contexts:
        ctx.announce_unsupported = False


def _stop_named_daemon(ctx: ChatContext) -> None:
    name = ctx.daemon_name
    if not name:
        return
    with _guard:
        if any(other is not ctx and other.daemon_name == name for other in _isolated.values()):
            return
        _stopping_daemons.add(name)
    try:
        _stop_daemon(ctx)
    finally:
        with _guard:
            _stopping_daemons.discard(name)


def _release_daemon(ctx: ChatContext, *, reset_tabs: bool) -> None:
    ctx.bh = None
    ctx.bound_cdp = None
    ctx.announced = False
    if reset_tabs:
        ctx.registry.reset()
        ctx.daemon_released = False
    else:
        ctx.daemon_released = True
    _stop_named_daemon(ctx)


def drop(ctx: ChatContext) -> None:
    if not ctx.isolated:
        return
    _release_daemon(ctx, reset_tabs=True)


def discard_isolated() -> None:
    deactivate()
    with _guard:
        _isolated.clear()


def stop_all_isolated() -> None:
    with _guard:
        contexts = list(_isolated.values())
        _isolated.clear()
    for ctx in contexts:
        _release_daemon(ctx, reset_tabs=True)


def _stop_daemon(ctx: ChatContext) -> None:
    if not ctx.daemon_name:
        return
    try:
        from browser_harness import admin

        admin.restart_daemon(ctx.daemon_name)
    except Exception:
        logger.warning("browser-mcp: failed to stop daemon %s", ctx.daemon_name, exc_info=True)


def _sweep_idle(now: float | None = None) -> None:
    moment = time.monotonic() if now is None else now
    stale: list[tuple[ChatContext, float]] = []
    with _guard:
        for ctx in list(_isolated.values()):
            if ctx.daemon_released and ctx.bh is None:
                continue
            if ctx.active_calls > 0:
                continue
            if moment - ctx.last_used < IDLE_SECONDS:
                continue
            stale.append((ctx, ctx.last_used))
    for ctx, seen_used in stale:
        with _guard:
            if ctx.active_calls > 0:
                continue
            if ctx.last_used != seen_used or moment - ctx.last_used < IDLE_SECONDS:
                continue
        logger.info("browser-mcp: stopping idle chat daemon %s", ctx.daemon_name)
        _release_daemon(ctx, reset_tabs=False)


def _idle_loop() -> None:
    while True:
        time.sleep(_SWEEP_INTERVAL_SECONDS)
        try:
            _sweep_idle()
        except Exception:
            logger.warning("browser-mcp: idle sweep failed", exc_info=True)


def _ensure_idle_sweeper() -> None:
    global _sweeper_started
    with _guard:
        if _sweeper_started:
            return
        _sweeper_started = True
    threading.Thread(target=_idle_loop, name="browser-mcp-idle-sweep", daemon=True).start()


def install_send_router() -> None:
    global _router_installed
    if _router_installed:
        return
    if _harness_helpers is None or _harness_ipc is None:
        raise RuntimeError(
            "browser-mcp: per-chat daemon routing requires browser_harness._ipc"
        ) from _harness_import_error
    helpers = _harness_helpers
    ipc = _harness_ipc
    if getattr(helpers, "_monkeybot_send_routed", False):
        _router_installed = True
        return

    connect_timeout = float(getattr(helpers, "IPC_CONNECT_TIMEOUT_SECONDS", 5.0))
    default_response_timeout = float(
        getattr(helpers, "DEFAULT_IPC_RESPONSE_TIMEOUT_SECONDS", connect_timeout)
    )
    timeout_error = getattr(helpers, "_IPCResponseTimeout", TimeoutError)

    def _send(
        req: object,
        response_timeout: float = default_response_timeout,
    ) -> dict[str, Any]:
        name = current_daemon.get() or helpers.NAME
        connection, token = ipc.connect(name, timeout=connect_timeout)
        try:
            set_timeout = getattr(connection, "settimeout", None)
            if callable(set_timeout):
                set_timeout(response_timeout)
            try:
                response = ipc.request(connection, token, req)
            except TimeoutError as exc:
                label = "request"
                if isinstance(req, dict):
                    label = req.get("method") or req.get("meta") or label
                raise timeout_error(
                    f"{label} timed out after {float(response_timeout):g}s waiting for the daemon"
                ) from exc
        finally:
            connection.close()
        if "error" in response:
            raise RuntimeError(response["error"])
        return response

    helpers._send = _send
    helpers._monkeybot_send_routed = True
    _router_installed = True
