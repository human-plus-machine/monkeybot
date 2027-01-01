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
    for tool in mcp._tool_manager.list_tools():
        entry = getattr(tool.fn, "_async_entry", None)
        if entry is None:
            continue
        tool.fn = entry
        tool.is_async = True


_use_per_chat_async_tools()


def _stop_daemon_for_shutdown() -> None:
    try:
        backend.stop_all_backends_best_effort()
    except Exception as exc:
        logger.warning(
            "browser-mcp shutdown: failed to stop browser backend: %s",
            in_app_cdp._redact_cdp_token(str(exc)),
        )
    backend.mark_unbound()


def _install_shutdown_handlers() -> None:
    atexit.register(_stop_daemon_for_shutdown)

    def _handle_signal(signum: int, _frame: object) -> None:
        _stop_daemon_for_shutdown()
        sys.exit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _handle_signal)


def main() -> None:
    _install_shutdown_handlers()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
