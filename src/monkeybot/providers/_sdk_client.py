from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import threading
import weakref
from collections.abc import Callable
from typing import Any

from monkeybot.core.llm.provider import ProviderCallHints

_log = logging.getLogger(__name__)

_lock = threading.Lock()
_MAX_CLIENTS_PER_KEY = 4
_clients: dict[tuple[Any, ...], list[_Slot]] = {}


class _Slot:
    def __init__(self, loop: asyncio.AbstractEventLoop, fingerprint: str, client: Any) -> None:
        self.client = client
        self.fingerprint = fingerprint
        self._loop = weakref.ref(loop)

    def loop(self) -> asyncio.AbstractEventLoop | None:
        loop = self._loop()
        if loop is None or loop.is_closed():
            return None
        return loop


def _digest(values: tuple[Any, ...]) -> str:
    return hashlib.sha256(repr(values).encode()).hexdigest()


def sdk_env(*prefixes: str) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith(prefixes)))


def cached_sdk_client(
    key: tuple[Any, ...],
    factory: Callable[[], Any],
    *,
    fingerprint: tuple[Any, ...] = (),
) -> Any:
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        return factory()
    digest = _digest(fingerprint)
    with _lock:
        slots = _clients.get(key, [])
        for slot in slots:
            if slot.loop() is current and slot.fingerprint == digest:
                slots.remove(slot)
                slots.append(slot)
                return slot.client
    client = factory()
    with _lock:
        live = [slot for slot in _clients.get(key, ()) if slot.loop() is not None]
        others = [slot for slot in live if slot.loop() is not current]
        mine = [slot for slot in live if slot.loop() is current]
        recent = mine[max(0, len(mine) - _MAX_CLIENTS_PER_KEY + 1) :]
        _clients[key] = [*others, *recent, _Slot(current, digest, client)]
    return client


def _take_clients() -> list[Any]:
    with _lock:
        clients = [slot.client for slots in _clients.values() for slot in slots]
        _clients.clear()
        return clients


async def _aclose_client(client: Any) -> None:
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        result = aclose()
        if inspect.isawaitable(result):
            await result
        return
    close = getattr(client, "close", None)
    if not callable(close):
        return
    result = close()
    if inspect.isawaitable(result):
        await result


async def _aclose_all(clients: list[Any]) -> None:
    for client in clients:
        try:
            await _aclose_client(client)
        except Exception:
            _log.warning("SDK client close failed: %s", type(client).__name__, exc_info=True)


async def aclose_sdk_clients() -> None:
    await _aclose_all(_take_clients())


def clear_sdk_clients() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "clear_sdk_clients cannot run inside an event loop; await aclose_sdk_clients"
        )
    clients = _take_clients()
    if clients:
        asyncio.run(_aclose_all(clients))


def _cache_session_id(hints: ProviderCallHints | None) -> str | None:
    if hints is None or not hints.session_id or hints.cache_retention == "none":
        return None
    return hints.session_id


def session_affinity_headers(hints: ProviderCallHints | None) -> dict[str, str] | None:
    session_id = _cache_session_id(hints)
    if session_id is None:
        return None
    return {"x-session-affinity": session_id}


def prompt_cache_key(hints: ProviderCallHints | None) -> str | None:
    return _cache_session_id(hints)
