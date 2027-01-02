from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from browser_mcp import backend, chat_context, dom_indexing, server, tabs


def setup_function() -> None:
    chat_context.shared().bh = None
    chat_context.shared().bound_cdp = None
    dom_indexing.clear_registered_targets()
    tabs.reset_registry()


def teardown_function() -> None:
    chat_context.shared().bh = None
    chat_context.shared().bound_cdp = None
    dom_indexing.clear_registered_targets()
    tabs.reset_registry()


def _patch_harness(helpers: MagicMock):
    return patch.object(backend, "browser_harness", return_value=(helpers, MagicMock()))


def test_browser_wait_for_uses_one_js_call_not_wait_for_element() -> None:
    helpers = MagicMock(spec=["js"])
    helpers.js.return_value = {"found": True}
    with _patch_harness(helpers):
        result = json.loads(server.browser_wait_for("#page-2"))

    assert result == {"ok": True, "found": True}
    helpers.js.assert_called_once()
    expr = helpers.js.call_args.args[0]
    assert "MutationObserver" in expr
    assert "querySelector" in expr
    assert "#page-2" in expr
    assert not hasattr(helpers, "wait_for_element")


def test_browser_wait_for_visible_uses_check_visibility() -> None:
    helpers = MagicMock(spec=["js"])
    helpers.js.return_value = {"found": True}
    with _patch_harness(helpers):
        json.loads(server.browser_wait_for("#x", visible=True))

    expr = helpers.js.call_args.args[0]
    assert "checkVisibility" in expr


def test_browser_wait_for_uses_single_call_for_long_timeout() -> None:
    helpers = MagicMock(spec=["js"])
    helpers.js.return_value = {"found": False}
    with _patch_harness(helpers):
        result = json.loads(server.browser_wait_for("#missing", timeout=10.0))

    assert result == {"ok": False, "found": False}
    helpers.js.assert_called_once()
    expr = helpers.js.call_args.args[0]
    assert "timeoutMs=10000" in expr
    assert not hasattr(helpers, "wait_for_element")


def test_browser_wait_for_passes_response_timeout_over_cdp() -> None:
    helpers = MagicMock(spec=["cdp", "js"])
    helpers.cdp.return_value = {"result": {"value": {"found": True}}}
    with _patch_harness(helpers):
        result = json.loads(server.browser_wait_for("#slow", timeout=45.0))

    assert result == {"ok": True, "found": True}
    helpers.js.assert_not_called()
    helpers.cdp.assert_called_once()
    args, kwargs = helpers.cdp.call_args
    assert args == ("Runtime.evaluate",)
    assert kwargs["session_id"] is None
    assert kwargs["awaitPromise"] is True
    assert kwargs["returnByValue"] is True
    assert kwargs["_response_timeout"] == 50.0
    assert "timeoutMs=45000" in kwargs["expression"]


def test_wait_for_selector_background_tab_passes_response_timeout_over_cdp() -> None:
    helpers = MagicMock(spec=["cdp", "js"])

    def cdp(method: str, **kwargs: object) -> dict:
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-bg"}
        if method == "Runtime.evaluate":
            return {"result": {"value": {"found": True}}}
        return {}

    helpers.cdp.side_effect = cdp
    state = tabs.TabState(target_id="target-bg", tab="t2", alias="t2")
    handle = tabs.TabHandle(helpers, state, focused=False)

    result = dom_indexing.wait_for_selector(handle, "#bg", timeout=30.0)

    assert result == {"found": True}
    helpers.js.assert_not_called()
    eval_calls = [call for call in helpers.cdp.call_args_list if call.args == ("Runtime.evaluate",)]
    assert len(eval_calls) == 1
    assert eval_calls[0].kwargs["session_id"] == "sid-bg"
    assert eval_calls[0].kwargs["_response_timeout"] == 35.0
    assert "timeoutMs=30000" in eval_calls[0].kwargs["expression"]


def test_browser_wait_for_invalid_selector() -> None:
    helpers = MagicMock(spec=["js"])
    helpers.js.return_value = {"found": False, "error": "invalid selector"}
    with _patch_harness(helpers):
        result = json.loads(server.browser_wait_for("["))

    assert result == {"ok": False, "found": False}
    helpers.js.assert_called_once()


def test_browser_wait_idle_settles_after_network() -> None:
    helpers = MagicMock(spec=["wait_for_network_idle"])
    helpers.wait_for_network_idle.return_value = True
    with (
        _patch_harness(helpers),
        patch.object(
            dom_indexing, "settle", return_value={"quiet": True, "navigated": False}
        ) as settle,
    ):
        result = json.loads(server.browser_wait_idle(timeout=2.0, idle_ms=200))

    helpers.wait_for_network_idle.assert_called_once_with(timeout=2.0, idle_ms=200)
    settle.assert_called_once()
    assert result == {
        "ok": True,
        "idle": True,
        "quiet": True,
        "navigated": False,
    }


def test_browser_wait_idle_skips_settle_on_network_timeout() -> None:
    helpers = MagicMock(spec=["wait_for_network_idle"])
    helpers.wait_for_network_idle.return_value = False
    with (
        _patch_harness(helpers),
        patch.object(dom_indexing, "settle") as settle,
    ):
        result = json.loads(server.browser_wait_idle())

    settle.assert_not_called()
    assert result == {
        "ok": False,
        "idle": False,
        "quiet": False,
        "navigated": False,
    }


def test_wait_for_selector_navigation_returns_not_found() -> None:
    helpers = MagicMock(spec=["js"])
    helpers.js.side_effect = RuntimeError("Execution context was destroyed")
    result = dom_indexing.wait_for_selector(helpers, "#x", timeout=1.0)
    assert result == {"found": False, "navigated": True}
