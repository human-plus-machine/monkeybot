from __future__ import annotations

import signal
from unittest.mock import MagicMock, patch

import pytest
from browser_mcp import chat_context, server


@pytest.fixture(autouse=True)
def _reset_bh_state():
    original = chat_context.shared().bh
    original_bound = chat_context.shared().bound_cdp
    chat_context.shared().bh = None
    chat_context.shared().bound_cdp = None
    yield
    chat_context.shared().bh = original
    chat_context.shared().bound_cdp = original_bound


def test_stop_daemon_for_shutdown_still_stops_daemon_when_never_bound_here() -> None:
    chat_context.shared().bh = None
    with patch("browser_harness.admin.restart_daemon") as mock_restart:
        server._stop_daemon_for_shutdown()
    mock_restart.assert_called_once()


def test_stop_daemon_for_shutdown_stops_running_daemon() -> None:
    chat_context.shared().bh = (MagicMock(), MagicMock())
    with patch("browser_harness.admin.restart_daemon") as mock_restart:
        server._stop_daemon_for_shutdown()
    mock_restart.assert_called_once()
    assert chat_context.shared().bh is None


def test_stop_daemon_for_shutdown_swallows_errors() -> None:
    chat_context.shared().bh = (MagicMock(), MagicMock())
    with patch("browser_harness.admin.restart_daemon", side_effect=RuntimeError("boom")):
        server._stop_daemon_for_shutdown()
    assert chat_context.shared().bh is None


def test_stop_daemon_for_shutdown_is_idempotent() -> None:
    chat_context.shared().bh = (MagicMock(), MagicMock())
    with patch("browser_harness.admin.restart_daemon") as mock_restart:
        server._stop_daemon_for_shutdown()
        server._stop_daemon_for_shutdown()
    assert mock_restart.call_count == 2


def test_install_shutdown_handlers_registers_sigterm_and_sigint() -> None:
    with (
        patch("browser_mcp.server.atexit.register") as mock_atexit,
        patch("browser_mcp.server.signal.signal") as mock_signal,
    ):
        server._install_shutdown_handlers()

    mock_atexit.assert_called_once_with(server._stop_daemon_for_shutdown)
    registered_signals = {call.args[0] for call in mock_signal.call_args_list}
    assert registered_signals == {signal.SIGTERM, signal.SIGINT}


def test_signal_handler_stops_daemon_and_exits_with_signal_code() -> None:
    chat_context.shared().bh = (MagicMock(), MagicMock())
    captured_handler = {}

    def _capture_signal(sig, handler):
        captured_handler[sig] = handler

    with (
        patch("browser_mcp.server.atexit.register"),
        patch("browser_mcp.server.signal.signal", side_effect=_capture_signal),
    ):
        server._install_shutdown_handlers()

    handler = captured_handler[signal.SIGTERM]
    with (
        patch("browser_harness.admin.restart_daemon") as mock_restart,
        patch("browser_mcp.server.sys.exit") as mock_exit,
    ):
        handler(signal.SIGTERM, None)

    mock_restart.assert_called_once()
    mock_exit.assert_called_once_with(128 + signal.SIGTERM)


def test_install_shutdown_handlers_tolerates_non_main_thread() -> None:
    with (
        patch("browser_mcp.server.atexit.register"),
        patch("browser_mcp.server.signal.signal", side_effect=ValueError("not main thread")),
    ):
        server._install_shutdown_handlers()
