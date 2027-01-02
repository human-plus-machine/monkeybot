from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from browser_mcp import app, backend, chat_context, chat_scope, in_app_cdp, tabs
from mcp.types import RequestParamsMeta


@pytest.fixture(autouse=True)
def _reset_chat_scope_state() -> None:
    original_bh = chat_context.shared().bh
    original_bound = chat_context.shared().bound_cdp
    original_flag = in_app_cdp._env_set_from_in_app_file
    tabs.reset_registry()
    yield
    tabs.reset_registry()
    chat_context.shared().bh = original_bh
    chat_context.shared().bound_cdp = original_bound
    in_app_cdp._env_set_from_in_app_file = original_flag


def _install_in_app_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    cdp_file = tmp_path / "in-app-cdp-url"
    cdp_file.write_text("http://127.0.0.1:9333", encoding="utf-8")
    monkeypatch.setattr(in_app_cdp, "_IN_APP_CDP_URL_FILE", cdp_file)
    in_app_cdp._env_set_from_in_app_file = False
    chat_context.shared().bh = None
    chat_context.shared().bound_cdp = None

    admin = MagicMock()
    helpers = MagicMock()
    admin.daemon_alive.return_value = False
    mod = ModuleType("browser_harness")
    mod.admin = admin
    mod.helpers = helpers
    monkeypatch.setitem(sys.modules, "browser_harness", mod)
    return helpers


def test_current_thread_id_from_meta_attribute() -> None:
    meta: RequestParamsMeta = {
        "monkeybot": {"thread_id": "sess-1", "request_id": "r", "run_id": None}
    }  # type: ignore[typeddict-unknown-key]
    token = chat_scope.enter_request_meta(meta)
    try:
        assert chat_scope.current_thread_id() == "sess-1"
    finally:
        chat_scope.leave_request_meta(token)


def test_current_thread_id_absent_is_none() -> None:
    token = chat_scope.enter_request_meta(SimpleNamespace())
    try:
        assert chat_scope.current_thread_id() is None
    finally:
        chat_scope.leave_request_meta(token)


def test_current_thread_id_outside_request_is_none() -> None:
    assert chat_scope.current_thread_id() is None


def test_public_tool_keeps_each_chat_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_in_app_harness(monkeypatch, tmp_path)
    monkeypatch.delenv("MONKEYBOT_RUN_ID", raising=False)
    seen: list[str] = []

    def thread_id() -> str:
        return seen[-1]

    monkeypatch.setattr(chat_scope, "current_thread_id", thread_id)

    @app._public_tool
    def browse() -> str:
        backend.browser_harness()
        tabs.registry().ensure(f"target-{seen[-1]}", url="https://example.test")
        return "ok"

    seen.append("chat-a")
    assert browse() == "ok"
    seen.append("chat-a")
    assert browse() == "ok"
    seen.append("chat-b")
    assert browse() == "ok"

    chat_a = chat_context.context_for_call("chat-a")
    chat_b = chat_context.context_for_call("chat-b")
    assert chat_a is not chat_b
    assert chat_a.daemon_name != chat_b.daemon_name
    assert chat_a.registry.get("target-chat-a") is not None
    assert chat_a.registry.get("target-chat-b") is None
    assert chat_b.registry.get("target-chat-b") is not None
    assert chat_b.registry.get("target-chat-a") is None


def test_in_app_bind_uses_ws_query_without_set_chat_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    helpers = _install_in_app_harness(monkeypatch, tmp_path)
    monkeypatch.delenv("MONKEYBOT_RUN_ID", raising=False)
    monkeypatch.setattr(chat_scope, "current_thread_id", lambda: "sess-bind")

    backend.browser_harness()
    helpers.cdp.assert_not_called()
    assert backend.in_app_backend_active()
    ctx = chat_context.context_for_call("sess-bind")
    assert ctx.bound_cdp is not None
    assert "chat=sess-bind" in ctx.bound_cdp
