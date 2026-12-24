"""Stdio MCP server: browser-harness tools + agent-writable site playbooks."""

from __future__ import annotations

import atexit
import asyncio
import contextlib
import logging
import signal
import sys

from browser_mcp.app import mcp
from browser_mcp import backend, in_app_cdp
from browser_mcp.tools import *  # noqa: F401,F403

logger = logging.getLogger(__name__)


def tool_surface() -> dict[str, object]:
    """Public tool names, docs, and input schemas (no MCP instructions blob)."""
    tools = asyncio.run(mcp.list_tools())
    return {
        "tools": [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None),
            }
            for t in sorted(tools, key=lambda t: t.name)
        ],
    }


def _use_per_chat_async_tools() -> None:
    """FastMCP must await tools so one chat's browser call cannot block another's.

    The exported functions stay synchronous for direct test calls. The
    registered tool is the async entry, which reads the thread id on the
    event loop and resolves the chat on a worker thread. ``Tool.run`` awaits
    only when ``is_async`` is set; both the function and that flag have to move
    together.
    """
    for tool in mcp._tool_manager.list_tools():
        entry = getattr(tool.fn, "_async_entry", None)
        if entry is None:
            continue
        tool.fn = entry
        tool.is_async = True


_use_per_chat_async_tools()


def _stop_daemon_for_shutdown() -> None:
    """Best-effort backend stop on process exit (SIGTERM/SIGINT/atexit).

    A crashed turn, abandoned conversation, or container SIGTERM can end this
    stdio process without the model ever calling ``browser_stop``. Closing this
    process's own stdio pipes never reaches a detached browser-harness daemon
    (started via ``start_new_session=True``) or a live AgentCore session, so
    without this hook a remote Browser Use Cloud / AgentCore session -- and its
    billing -- would keep running indefinitely. Always attempts the stop, even
    if this process never itself bound a backend (see
    ``backend.stop_active_backend_best_effort``'s docstring). Idempotent.
    """
    try:
        backend.stop_all_backends_best_effort()
    except Exception as exc:
        logger.warning(
            "browser-mcp shutdown: failed to stop browser backend: %s",
            in_app_cdp._redact_cdp_token(str(exc)),
        )
    backend.mark_unbound()


def _install_shutdown_handlers() -> None:
    """Register atexit + SIGTERM/SIGINT hooks so daemon teardown survives process exit.

    SIGKILL cannot be intercepted by any process (OS-level guarantee) -- this
    only closes the gap for SIGTERM, which orchestrators (Kubernetes, Docker,
    ECS) send first with a grace period before escalating to SIGKILL.
    """
    atexit.register(_stop_daemon_for_shutdown)

    def _handle_signal(signum: int, _frame: object) -> None:
        _stop_daemon_for_shutdown()
        sys.exit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        # Not the main thread, or unsupported on this platform -- atexit still
        # covers normal interpreter shutdown in that case.
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _handle_signal)


def main() -> None:
    _install_shutdown_handlers()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
