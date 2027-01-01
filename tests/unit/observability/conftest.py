from __future__ import annotations

import os

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from monkeybot.observability import _state
from monkeybot.observability import shutdown_observability as _shutdown

_OTEL_ENV_PREFIXES = ("OTEL_", "MONKEYBOT_OTEL")


def _otel_env_snapshot() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith(_OTEL_ENV_PREFIXES)}


def _restore_otel_env(snapshot: dict[str, str]) -> None:
    for key in [k for k in os.environ if k.startswith(_OTEL_ENV_PREFIXES)]:
        if key not in snapshot:
            os.environ.pop(key, None)
    os.environ.update(snapshot)


_OTEL_ENV_BEFORE: dict[str, dict[str, str]] = {}


def _reset_global_tracer_provider() -> None:
    trace._TRACER_PROVIDER_SET_ONCE._done = False  # type: ignore[attr-defined]
    trace._TRACER_PROVIDER = None  # type: ignore[attr-defined]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item: pytest.Item):
    _OTEL_ENV_BEFORE[item.nodeid] = _otel_env_snapshot()
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item: pytest.Item):
    yield
    before = _OTEL_ENV_BEFORE.pop(item.nodeid, None)
    if before is None:
        return
    after = _otel_env_snapshot()
    if after != before:
        _restore_otel_env(before)
        raise AssertionError(f"observability test leaked OTEL env: before={before} after={after}")


@pytest.fixture
def reset_observability_state() -> None:
    _reset_global_tracer_provider()
    _state._initialized = False
    _state._enabled = False
    yield
    _shutdown()
    _reset_global_tracer_provider()
    _state._initialized = False
    _state._enabled = False


@pytest.fixture
def otel_memory_exporter(reset_observability_state: None) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _state._initialized = True
    _state._enabled = True
    yield exporter
    exporter.clear()
    _shutdown()
    _reset_global_tracer_provider()
