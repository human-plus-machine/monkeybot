from __future__ import annotations

import base64
import difflib
import json
import logging
from pathlib import Path
from typing import Any

from browser_mcp.tabs import TabHandle, as_handle, registry, reset_registry

logger = logging.getLogger(__name__)

_ASSETS_DIR = Path(__file__).resolve().parent / "assets"

_DOM_TREE_JS = (_ASSETS_DIR / "dom_tree.js").read_text(encoding="utf-8")
_DRIVER_JS = (_ASSETS_DIR / "pa_driver.js").read_text(encoding="utf-8")

_DRIVER_SOURCE = _DOM_TREE_JS + "\n" + _DRIVER_JS

_INJECT_CHUNK_CHARS = 24_000
_CDP_SOURCE_JSON_LIMIT = 60_000
_FILL_MODES = frozenset({"auto", "keys", "fast"})
_STALE_INDEX_MSG = (
    "Element index not found (stale or navigated). "
    "Call browser_get_elements again after navigation."
)
_FOOTER_BELOW = (
    "… {n} more interactive elements below the viewport (scroll or pass viewport_only=false)"
)
_FOOTER_TRUNCATED = "… truncated, {k} elements omitted; use contains= or scroll"
_IPC_WAIT_CHUNK_S = 4.0
_NAVIGATED_MARKERS = (
    "context destroyed",
    "inspected target navigated",
    "execution context was destroyed",
)

_INJECT_EVAL_JS = (
    "(() => {"
    "if (window.__bmcp) return;"
    "try {"
    "const src = atob(window.__bmcpChunks.join(''));"
    "delete window.__bmcpChunks;"
    "(0, eval)(src);"
    "} catch (e) {"
    "window.__bmcpInjectError = String((e && e.message) || e);"
    "}"
    "})()"
)

_CDP_JOIN_SCRIPT = (
    "(function(){"
    "if (window.__bmcp) return;"
    "try {"
    "const src = atob((window.__bmcpChunks || []).join(''));"
    "delete window.__bmcpChunks;"
    "(0, eval)(src);"
    "} catch (e) {"
    "window.__bmcpInjectError = String((e && e.message) || e);"
    "}"
    "})()"
)


class ElementNotFoundError(RuntimeError): ...


def _b64_chunks(source: str, size: int = _INJECT_CHUNK_CHARS) -> list[str]:
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    return [encoded[i : i + size] for i in range(0, len(encoded), size)]


def _has_helper(helpers: Any, name: str) -> bool:
    return callable(getattr(helpers, name, None))


def _handle_for_driver(target: Any) -> TabHandle:
    handle = as_handle(target)
    if handle.state is not None:
        return handle
    helpers = handle.helpers
    if not _has_helper(helpers, "current_tab"):
        return handle
    try:
        tab = helpers.current_tab()
    except Exception:
        logger.debug("current_tab failed during driver register", exc_info=True)
        return handle
    if not isinstance(tab, dict):
        return handle
    tid = tab.get("targetId") or tab.get("target_id")
    if not tid:
        return handle
    state = registry().ensure(
        str(tid),
        url=str(tab.get("url") or ""),
        title=str(tab.get("title") or ""),
    )
    return TabHandle(helpers, state, focused=handle.focused)


def _mark_registered(handle: TabHandle) -> None:
    if handle.state is not None:
        handle.state.driver_registered = True


def clear_registered_targets() -> None:
    reset_registry()


def mark_driver_stale(target: Any | None = None) -> None:
    if target is None:
        focused = registry().focused()
        if focused is not None:
            focused.driver_registered = False
        return
    handle = _handle_for_driver(target)
    if handle.state is not None:
        handle.state.driver_registered = False


def _cdp_chunk_script(chunk: str) -> str:
    return (
        "(function(){"
        "if (window.__bmcp) return;"
        "window.__bmcpChunks = window.__bmcpChunks || [];"
        f"window.__bmcpChunks.push({json.dumps(chunk)});"
        "})()"
    )


def _wrapped_driver_source() -> str:
    return (
        "(function(){\n"
        "if (window.__bmcp) return;\n"
        "try {\n"
        f"{_DRIVER_SOURCE}\n"
        "} catch (e) { window.__bmcpInjectError = String((e && e.message) || e); }\n"
        "})();"
    )


def _register_via_cdp(handle: TabHandle) -> None:
    for chunk in _b64_chunks(_DRIVER_SOURCE):
        source = _cdp_chunk_script(chunk)
        payload = json.dumps({"source": source})
        if len(payload) >= _CDP_SOURCE_JSON_LIMIT:
            raise RuntimeError("DOM driver registration chunk exceeds IPC JSON limit")
        handle.cdp("Page.addScriptToEvaluateOnNewDocument", source=source)
    handle.cdp("Page.addScriptToEvaluateOnNewDocument", source=_CDP_JOIN_SCRIPT)


def _register_via_init_script(handle: TabHandle) -> None:
    helpers = handle.helpers
    helpers.add_init_script(_wrapped_driver_source())
    registry().init_script_registered = True


def _inject_current(target: Any) -> None:
    handle = as_handle(target)
    handle.evaluate("window.__bmcpChunks = []")
    for chunk in _b64_chunks(_DRIVER_SOURCE):
        handle.evaluate(f"window.__bmcpChunks.push({json.dumps(chunk)})")
    handle.evaluate(_INJECT_EVAL_JS)


def _register_driver_for_new_documents(target: Any) -> None:
    handle = _handle_for_driver(target)
    if handle.state is not None and handle.state.driver_registered:
        return

    helpers = handle.helpers
    persisted = False
    if _has_helper(helpers, "cdp"):
        _register_via_cdp(handle)
        persisted = True
    elif _has_helper(helpers, "add_init_script"):
        if not registry().init_script_registered:
            _register_via_init_script(handle)
        persisted = True

    if persisted:
        _inject_current(handle)
        _mark_registered(handle)
        return

    try:
        present = handle.evaluate("!!window.__bmcp") is True
    except Exception:
        logger.debug("driver presence probe failed", exc_info=True)
        present = False
    if present:
        _mark_registered(handle)
        return
    _inject_current(handle)
    _mark_registered(handle)


def _ensure_driver(target: Any) -> None:
    _register_driver_for_new_documents(target)


def _call(target: Any, expression: str) -> Any:
    handle = as_handle(target)
    try:
        return handle.evaluate(expression)
    except RuntimeError as exc:
        if "No element at index" in str(exc) or "window.__bmcp" in str(exc):
            raise ElementNotFoundError(_STALE_INDEX_MSG) from exc
        raise


def _inject_error(target: Any) -> str | None:
    handle = as_handle(target)
    try:
        err = handle.evaluate("window.__bmcpInjectError || null")
    except RuntimeError:
        return None
    return str(err) if err else None


def get_tree_expr(
    viewport_only: bool,
    *,
    kind: str | None = None,
    contains: str | None = None,
    max_elements: int = 150,
) -> str:
    payload = {
        "viewportOnly": bool(viewport_only),
        "kind": kind,
        "contains": contains,
        "maxElements": max(1, int(max_elements)),
    }
    return f"window.__bmcp.getTree({json.dumps(payload)})"


def tree_lines(tree: str) -> list[str]:
    return list((tree or "").splitlines())


def diff_tree_lines(previous: list[str], current: list[str]) -> dict[str, Any]:
    matcher = difflib.SequenceMatcher(a=previous, b=current, autojunk=False)
    added: list[str] = []
    removed: list[str] = []
    unchanged = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            unchanged += i2 - i1
        elif tag == "insert":
            added.extend(current[j1:j2])
        elif tag == "delete":
            removed.extend(previous[i1:i2])
        elif tag == "replace":
            removed.extend(previous[i1:i2])
            added.extend(current[j1:j2])
    return {"added": added, "removed": removed, "unchanged": unchanged}


def attach_tree_footers(
    tree: str,
    *,
    viewport_only: bool,
    below_viewport: int,
    truncated: bool,
    omitted: int,
) -> str:
    parts: list[str] = []
    if tree:
        parts.append(tree)
    if viewport_only and below_viewport > 0:
        parts.append(_FOOTER_BELOW.format(n=below_viewport))
    if truncated:
        parts.append(_FOOTER_TRUNCATED.format(k=omitted))
    return "\n".join(parts)


def get_elements(
    target: Any,
    viewport_only: bool = True,
    *,
    kind: str | None = None,
    contains: str | None = None,
    max_elements: int = 150,
) -> dict:
    handle = as_handle(target)
    _ensure_driver(handle)
    expr = get_tree_expr(viewport_only, kind=kind, contains=contains, max_elements=max_elements)
    try:
        result = handle.evaluate(expr)
    except RuntimeError:
        err = _inject_error(handle)
        if err:
            return {"error": err, "tree": "", "elementCount": 0}
        _inject_current(handle)
        try:
            result = handle.evaluate(expr)
        except RuntimeError:
            err = _inject_error(handle)
            if err:
                return {"error": err, "tree": "", "elementCount": 0}
            raise
    if isinstance(result, dict):
        result.setdefault("truncated", False)
        result.setdefault("below_viewport", 0)
        result.setdefault("omitted", 0)
        return result
    return {"tree": "", "elementCount": 0, "truncated": False, "below_viewport": 0, "omitted": 0}


def get_rect(target: Any, index: int) -> dict:
    return _call(target, f"window.__bmcp.getRect({json.dumps(index)})")


def get_rects(
    target: Any,
    indices: list[int] | None = None,
    *,
    scroll: bool = False,
    full: bool = False,
) -> dict:
    expr = (
        f"window.__bmcp.getRects({json.dumps(indices)}, "
        f"{json.dumps({'scroll': scroll, 'full': full})})"
    )
    result = _call(target, expr)
    if isinstance(result, dict) and isinstance(result.get("rects"), dict):
        return result
    return {"rects": {}, "cssWidth": 0, "cssHeight": 0, "dpr": 1}


def get_input_info(target: Any, index: int) -> dict:
    return _call(target, f"window.__bmcp.getInputInfo({json.dumps(index)})")


def select_option(target: Any, index: int, option_text: str) -> bool:
    return _call(
        target, f"window.__bmcp.selectOption({json.dumps(index)}, {json.dumps(option_text)})"
    )


def fill(
    target: Any,
    index: int,
    text: str,
    clear_first: bool = True,
    mode: str = "auto",
) -> dict:
    handle = as_handle(target)
    if mode not in _FILL_MODES:
        mode = "auto"
    _ensure_driver(handle)
    if mode != "keys":
        result = _try_fast_fill(handle, index, text, clear_first)
        if result is not None:
            if mode == "fast" or (not result.get("needsKeys") and result.get("value") == text):
                result["mode_used"] = "fast"
                return result
    info = get_input_info(handle, index)
    handle.helpers.fill_input(info["selector"], text, clear_first=clear_first)
    return {
        "ok": True,
        "value": text,
        "tagName": info.get("tagName"),
        "mode_used": "keys",
    }


def _try_fast_fill(target: Any, index: int, text: str, clear_first: bool) -> dict | None:
    handle = as_handle(target)
    opts = json.dumps({"clear": clear_first})
    expr = f"window.__bmcp.fill({json.dumps(index)}, {json.dumps(text)}, {opts})"
    try:
        result = handle.evaluate(expr)
    except RuntimeError as exc:
        if "No element at index" in str(exc) or "window.__bmcp" in str(exc):
            raise ElementNotFoundError(_STALE_INDEX_MSG) from exc
        return None
    return result if isinstance(result, dict) else None


def settle(target: Any, quiet_ms: int = 150, max_ms: int = 1500) -> dict:
    handle = as_handle(target)
    _ensure_driver(handle)
    expr = f"window.__bmcp.settle({json.dumps(quiet_ms)}, {json.dumps(max_ms)})"
    try:
        result = handle.evaluate(expr)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if any(marker in msg for marker in _NAVIGATED_MARKERS):
            return {"quiet": True, "navigated": True}
        if "window.__bmcp" in str(exc):
            _inject_current(handle)
            result = handle.evaluate(expr)
        else:
            raise
    if isinstance(result, dict):
        result.setdefault("navigated", False)
        return result
    return {"quiet": True, "navigated": False}


def _wait_for_expr(selector: str, visible: bool, timeout_s: float) -> str:
    sel = json.dumps(selector)
    vis = "true" if visible else "false"
    ms = int(max(timeout_s, 0.0) * 1000)
    return (
        "(function(){"
        f"const sel={sel};const wantVisible={vis};const timeoutMs={ms};"
        "const check=()=>{"
        "try{"
        "const e=document.querySelector(sel);if(!e)return {found:false};"
        "if(!wantVisible)return {found:true};"
        "if(typeof e.checkVisibility==='function')"
        "return {found:e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})};"
        "const s=getComputedStyle(e);"
        "return {found:s.display!=='none'&&s.visibility!=='hidden'&&s.opacity!=='0'};"
        "}catch(err){return {found:false,error:'invalid selector'};}"
        "};"
        "const first=check();"
        "if(first.error||first.found)return first;"
        "if(timeoutMs<=0)return {found:false};"
        "return new Promise((resolve)=>{"
        "let done=false;let observer;"
        "const finish=(value)=>{if(done)return;done=true;"
        "if(observer)observer.disconnect();clearTimeout(timer);resolve(value);};"
        "observer=new MutationObserver(()=>{"
        "const next=check();if(next.error||next.found)finish(next);"
        "});"
        "const timer=setTimeout(()=>finish({found:false}),timeoutMs);"
        "observer.observe(document,{subtree:true,childList:true,attributes:true,characterData:true});"
        "});"
        "})()"
    )


def _as_wait_result(result: Any) -> dict:
    if isinstance(result, dict):
        out: dict[str, Any] = {"found": bool(result.get("found"))}
        if result.get("error"):
            out["error"] = str(result["error"])
        if result.get("navigated"):
            out["navigated"] = True
        return out
    return {"found": bool(result)}


def wait_for_selector(
    target: Any,
    selector: str,
    visible: bool = False,
    timeout: float = 10.0,
) -> dict:
    handle = as_handle(target)
    remaining = max(float(timeout), 0.0)
    last: dict[str, Any] = {"found": False}
    while True:
        chunk_s = min(remaining, _IPC_WAIT_CHUNK_S) if remaining > 0 else 0.0
        try:
            result = handle.evaluate(_wait_for_expr(selector, visible, chunk_s))
        except RuntimeError as exc:
            msg = str(exc).lower()
            if any(marker in msg for marker in _NAVIGATED_MARKERS):
                return {"found": False, "navigated": True}
            raise
        last = _as_wait_result(result)
        if last.get("found") or last.get("error") or remaining <= 0:
            return last
        remaining -= chunk_s
        if remaining <= 0:
            return last


def _ensure_call(target: Any, expression: str) -> Any:
    handle = as_handle(target)
    _ensure_driver(handle)
    return _call(handle, expression)


def resolve_field(target: Any, label: str) -> dict:
    result = _ensure_call(target, f"window.__bmcp.resolveField({json.dumps(label)})")
    if isinstance(result, dict):
        return result
    return {"index": None, "how": None}


def set_checked(target: Any, index: int, on: bool) -> dict:
    result = _ensure_call(
        target, f"window.__bmcp.setChecked({json.dumps(index)}, {json.dumps(bool(on))})"
    )
    if isinstance(result, dict):
        return result
    return {"ok": True, "index": index, "checked": bool(on)}


def find_by_text(
    target: Any,
    text: str,
    *,
    role: str | None = None,
    exact: bool = False,
    nth: int = 0,
) -> dict:
    opts = {"role": role, "exact": bool(exact), "nth": int(nth)}
    result = _ensure_call(
        target, f"window.__bmcp.findByText({json.dumps(text)}, {json.dumps(opts)})"
    )
    if isinstance(result, dict):
        return result
    return {"ok": False, "nearMisses": []}


def find_form_submit(target: Any, index: int) -> dict:
    result = _ensure_call(target, f"window.__bmcp.findFormSubmit({json.dumps(index)})")
    if isinstance(result, dict):
        return result
    return {"ok": False}


def extract_rows(
    target: Any,
    selector: str,
    fields: dict[str, str],
    limit: int = 50,
) -> dict:
    lim = max(1, int(limit))
    result = _ensure_call(
        target,
        f"window.__bmcp.extract({json.dumps(selector)}, {json.dumps(fields)}, {json.dumps(lim)})",
    )
    if isinstance(result, dict):
        result.setdefault("rows", [])
        result.setdefault("truncated", False)
        return result
    return {"rows": [], "truncated": False}
