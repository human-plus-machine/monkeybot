from __future__ import annotations

import importlib
import pkgutil

from regression.drivers.bundles.protocol import Bundle


def discover() -> tuple[Bundle, ...]:
    found: list[Bundle] = []
    for info in pkgutil.iter_modules(__path__):
        if info.name == "protocol":
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        bundle = getattr(module, "BUNDLE", None)
        if isinstance(bundle, Bundle):
            found.append(bundle)
    found.sort(key=lambda bundle: bundle.order)
    return tuple(found)


def registered_hooks() -> frozenset[str]:
    return frozenset(name for bundle in discover() for name in bundle.hooks)
