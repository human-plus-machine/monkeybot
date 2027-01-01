from __future__ import annotations

from collections.abc import Callable

_INVALIDATORS: list[Callable[[], None]] = []


def register_config_cache_invalidator(fn: Callable[[], None]) -> None:
    if fn not in _INVALIDATORS:
        _INVALIDATORS.append(fn)


def invalidate_config_caches() -> None:
    for invalidator in list(_INVALIDATORS):
        invalidator()
