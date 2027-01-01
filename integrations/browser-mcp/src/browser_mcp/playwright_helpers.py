from __future__ import annotations

import contextlib
import functools
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

_CONNECT_TIMEOUT_MS = 30_000

_executor: ThreadPoolExecutor | None = None

_state: dict[str, Any] = {"playwright": None, "browser": None, "context": None, "page": None}
_tab_ids: dict[int, Any] = {}

_reconnect_hook: Callable[[], tuple[str, dict[str, str]]] | None = None


def set_reconnect_hook(hook: Callable[[], tuple[str, dict[str, str]]] | None) -> None:
    global _reconnect_hook
    _reconnect_hook = hook


def _ensure_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agentcore-playwright")
    return _executor


def _is_connection_error(exc: BaseException) -> bool:
    try:
        from playwright.sync_api import Error as PlaywrightError
    except ImportError:
        return False
    if not isinstance(exc, PlaywrightError):
        return False
    msg = str(exc).lower()
    return "closed" in msg or "disconnected" in msg


def _run(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return _ensure_executor().submit(fn, *args, **kwargs).result()
    except Exception as exc:
        if not _is_connection_error(exc) or _reconnect_hook is None:
            raise
        ws_url, headers = _reconnect_hook()
        _ensure_executor().submit(_connect_impl, ws_url, headers).result()
        return _ensure_executor().submit(fn, *args, **kwargs).result()


def _marshalled(fn: Callable[..., Any]) -> Callable[..., Any]:

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _run(fn, *args, **kwargs)

    return wrapper


def _connect_impl(ws_url: str, headers: dict[str, str]) -> None:
    from playwright.sync_api import sync_playwright

    if _state["browser"] is not None:
        _disconnect_impl()

    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(
        ws_url, headers=headers or None, timeout=_CONNECT_TIMEOUT_MS
    )
    context = browser.contexts[0] if browser.contexts else browser.new_context()
    page = context.pages[0] if context.pages else context.new_page()

    _state["playwright"] = pw
    _state["browser"] = browser
    _state["context"] = context
    _state["page"] = page
    _tab_ids.clear()
    _tab_ids[id(page)] = page


def _disconnect_impl() -> None:
    browser = _state["browser"]
    pw = _state["playwright"]
    _state["playwright"] = None
    _state["browser"] = None
    _state["context"] = None
    _state["page"] = None
    _tab_ids.clear()
    if browser is not None:
        with contextlib.suppress(Exception):
            browser.close()
    if pw is not None:
        with contextlib.suppress(Exception):
            pw.stop()


def connect(ws_url: str, headers: dict[str, str]) -> None:
    _run(_connect_impl, ws_url, headers)


def disconnect() -> None:
    global _executor
    _run(_disconnect_impl)
    set_reconnect_hook(None)
    executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False)


def _page() -> Any:
    page = _state["page"]
    if page is None:
        raise RuntimeError("playwright_helpers: not connected -- call connect() first")
    return page


def _page_for(target_id: str | None = None) -> Any:
    if target_id is None:
        return _page()
    try:
        key = int(target_id)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"unknown target_id {target_id!r}") from exc
    page = _tab_ids.get(key)
    if page is None:
        raise RuntimeError(f"unknown target_id {target_id!r}")
    return page


@_marshalled
def new_tab(url: str = "about:blank", background: bool = False) -> str:
    context = _state["context"]
    if context is None:
        raise RuntimeError("playwright_helpers: not connected -- call connect() first")
    page = _state["page"]
    blank = page is None or page.url in ("", "about:blank") or page.url.startswith("about:blank#")
    reuse = not background and page is not None and not (url != "about:blank" and not blank)
    if not reuse:
        try:
            page = context.new_page()
        except Exception as exc:
            raise RuntimeError("this browser backend supports a single tab") from exc
        _tab_ids[id(page)] = page
        if not background:
            _state["page"] = page
    elif not background:
        _state["page"] = page
    if url and url != "about:blank":
        page.goto(url)
    return str(id(page))


@_marshalled
def goto_url(url: str, target_id: str | None = None) -> str:
    page = _page_for(target_id)
    page.goto(url)
    return page.url


@_marshalled
def current_tab() -> dict:
    page = _page()
    tid = str(id(page))
    return {"targetId": tid, "target_id": tid, "url": page.url, "title": page.title()}


@_marshalled
def add_init_script(source: str) -> None:
    context = _state["context"]
    if context is None:
        raise RuntimeError("playwright_helpers: not connected -- call connect() first")
    context.add_init_script(source)


@_marshalled
def wait_for_load() -> bool:
    try:
        _page().wait_for_load_state("load")
        return True
    except Exception:
        return False


@_marshalled
def page_info(target_id: str | None = None) -> dict:
    page = _page_for(target_id)
    expression = (
        "JSON.stringify({url:location.href,title:document.title,w:innerWidth,"
        "h:innerHeight,sx:scrollX,sy:scrollY,"
        "pw:document.documentElement.scrollWidth,ph:document.documentElement.scrollHeight})"
    )
    return json.loads(page.evaluate(expression))


@_marshalled
def click_at_xy(x: float, y: float, button: str = "left", clicks: int = 1) -> None:
    _page().mouse.click(x, y, button=button, click_count=clicks)


def _wait_for_element(selector: str, timeout: float, visible: bool) -> bool:
    page = _page()
    try:
        page.wait_for_selector(
            selector, timeout=timeout * 1000, state="visible" if visible else "attached"
        )
        return True
    except Exception:
        return False


@_marshalled
def fill_input(selector: str, text: str, clear_first: bool = True, timeout: float = 0.0) -> None:
    page = _page()
    if timeout > 0 and not _wait_for_element(selector, timeout, False):
        raise RuntimeError(f"fill_input: element not found: {selector!r}")
    locator = page.locator(selector)
    try:
        locator.wait_for(state="attached", timeout=1000)
    except Exception as exc:
        raise RuntimeError(f"fill_input: element not found: {selector!r}") from exc
    locator.click()
    if clear_first:
        locator.press("Control+A")
        locator.press("Backspace")
    locator.press_sequentially(text)
    page.evaluate(
        "(()=>{const e=document.activeElement;if(!e)return;"
        "e.dispatchEvent(new Event('input',{bubbles:true}));"
        "e.dispatchEvent(new Event('change',{bubbles:true}));})();"
    )


_MODIFIER_NAMES = {1: "Alt", 2: "Control", 4: "Meta", 8: "Shift"}


def _key_combo(key: str, modifiers: int) -> str:
    parts = [name for bit, name in _MODIFIER_NAMES.items() if modifiers & bit]
    parts.append(key)
    return "+".join(parts)


@_marshalled
def press_key(key: str, modifiers: int = 0) -> None:
    _page().keyboard.press(_key_combo(key, modifiers))


@_marshalled
def scroll(x: float, y: float, dy: float = -300, dx: float = 0) -> None:
    page = _page()
    page.mouse.move(x, y)
    page.mouse.wheel(dx, dy)


@_marshalled
def js(expression: str, target_id: str | None = None) -> Any:
    try:
        return _page_for(target_id).evaluate(expression)
    except Exception as exc:
        try:
            from playwright.sync_api import Error as PlaywrightError
        except ImportError:
            raise
        if isinstance(exc, PlaywrightError):
            raise RuntimeError(str(exc)) from exc
        raise


@_marshalled
def wait_for_element(selector: str, visible: bool = False, timeout: float = 10.0) -> bool:
    return _wait_for_element(selector, timeout, visible)


@_marshalled
def wait_for_network_idle(timeout: float = 10.0, idle_ms: float = 500) -> bool:
    page = _page()
    try:
        page.wait_for_load_state("networkidle", timeout=timeout * 1000)
        return True
    except Exception:
        return False


@_marshalled
def list_tabs(include_chrome: bool = True) -> list[dict]:
    context = _state["context"]
    if context is None:
        raise RuntimeError("playwright_helpers: not connected -- call connect() first")
    _tab_ids.clear()
    out = []
    for page in context.pages:
        url = page.url
        if not include_chrome and url.startswith(
            ("chrome://", "chrome-untrusted://", "devtools://", "about:")
        ):
            continue
        _tab_ids[id(page)] = page
        out.append(
            {
                "targetId": str(id(page)),
                "target_id": str(id(page)),
                "title": page.title(),
                "url": url,
            }
        )
    return out


@_marshalled
def switch_tab(target_id: str) -> str:
    try:
        key = int(target_id)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"switch_tab: unknown target_id {target_id!r}") from exc
    page = _tab_ids.get(key)
    if page is None:
        raise RuntimeError(f"switch_tab: unknown target_id {target_id!r}")
    page.bring_to_front()
    _state["page"] = page
    return target_id


@_marshalled
def close_tab(target_id: str) -> None:
    page = _page_for(target_id)
    was_current = _state["page"] is page
    page.close()
    _tab_ids.pop(id(page), None)
    if was_current:
        context = _state["context"]
        remaining = list(context.pages) if context is not None else []
        _state["page"] = remaining[0] if remaining else None


@_marshalled
def upload_file(selector: str, path: str) -> None:
    _page().set_input_files(selector, path)


@_marshalled
def capture_screenshot(
    path: str | None = None,
    full: bool = False,
    max_dim: int | None = None,
    target_id: str | None = None,
) -> str:
    page = _page_for(target_id)
    path = path or "shot.png"
    page.screenshot(path=path, full_page=full)
    if max_dim:
        from PIL import Image

        img = Image.open(path)
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim))
            img.save(path)
    return path
