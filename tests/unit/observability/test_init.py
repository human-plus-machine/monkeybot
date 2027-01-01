from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

from monkeybot.observability import (
    get_tracer,
    init_observability,
    is_observability_enabled,
    shutdown_observability,
)


def test_init_observability_noop_when_master_disabled(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "false")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "console")
    assert init_observability() is False
    assert is_observability_enabled() is False


def test_init_observability_noop_when_otel_missing(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "console")

    real_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> object:
        if name.startswith("opentelemetry"):
            raise ImportError("simulated missing otel")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)
    assert init_observability() is False
    assert is_observability_enabled() is False


def test_init_observability_idempotent(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()

    def _test_processor(exporter_kind: str) -> SimpleSpanProcessor:
        del exporter_kind
        return SimpleSpanProcessor(exporter)

    monkeypatch.setattr("monkeybot.observability._create_span_processor", _test_processor)
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "console")
    assert init_observability() is True
    assert init_observability() is True
    assert is_observability_enabled() is True


def test_init_observability_otlp_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")

    def _raise(_kind: str) -> object:
        raise RuntimeError("bad endpoint")

    monkeypatch.setattr("monkeybot.observability._create_span_processor", _raise)
    assert init_observability() is False
    assert is_observability_enabled() is False


def _otlp_batch_size(monkeypatch: pytest.MonkeyPatch) -> object:
    import opentelemetry.sdk.trace.export as export_mod

    from monkeybot.observability import _create_span_processor

    captured: dict[str, object] = {}

    def _fake_bsp(_exporter: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(export_mod, "BatchSpanProcessor", _fake_bsp)
    _create_span_processor("otlp")
    return captured["max_export_batch_size"]


def test_otlp_processor_uses_small_batch_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", raising=False)
    assert _otlp_batch_size(monkeypatch) == 8


def test_otlp_processor_honors_positive_batch_size_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", "64")
    assert _otlp_batch_size(monkeypatch) == 64


@pytest.mark.parametrize("raw", ["nope", "0", "-1", "   "])
def test_otlp_processor_keeps_default_batch_on_invalid_env(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("OTEL_BSP_MAX_EXPORT_BATCH_SIZE", raw)
    assert _otlp_batch_size(monkeypatch) == 8


def test_sqlite_processor_uses_small_batch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import opentelemetry.sdk.trace.export as export_mod

    from monkeybot.observability import _create_span_processor

    captured: dict[str, object] = {}

    def _fake_bsp(_exporter: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setenv("MONKEYBOT_TRACES_DB", str(tmp_path / "traces.db"))
    monkeypatch.setattr(export_mod, "BatchSpanProcessor", _fake_bsp)
    assert _create_span_processor("sqlite") is not None
    assert captured["max_export_batch_size"] == 8


def test_shutdown_observability_flushes_and_resets(otel_memory_exporter) -> None:
    from opentelemetry import trace

    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("probe"):
        pass
    finished = otel_memory_exporter.get_finished_spans()
    assert any(s.name == "probe" for s in finished)
    shutdown_observability()
    assert is_observability_enabled() is False


def test_shutdown_observability_noop_when_never_init(reset_observability_state: None) -> None:
    shutdown_observability()


def test_get_tracer_returns_noop_when_disabled(reset_observability_state: None) -> None:
    tracer = get_tracer()
    with tracer.start_as_current_span("x") as span:
        assert span.is_recording() is False


def test_import_runtime_loop_with_observability_disabled(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "false")
    import monkeybot.core.runtime.loop as loop_mod

    assert loop_mod.run is not None
    assert is_observability_enabled() is False


def test_init_observability_sqlite_enabled(
    monkeypatch: pytest.MonkeyPatch,
    reset_observability_state: None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "traces.db"
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "sqlite")
    monkeypatch.setenv("MONKEYBOT_TRACES_DB", str(db_path))
    with caplog.at_level("INFO"):
        assert init_observability() is True
    assert is_observability_enabled() is True
    assert any(f"sqlite span exporter db={db_path}" in r.getMessage() for r in caplog.records)
    shutdown_observability()


def test_init_observability_sqlite_missing_db_returns_false(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "sqlite")
    monkeypatch.delenv("MONKEYBOT_TRACES_DB", raising=False)
    assert init_observability() is False
    assert is_observability_enabled() is False


def test_init_observability_rejects_unknown_exporter(
    monkeypatch: pytest.MonkeyPatch, reset_observability_state: None
) -> None:
    monkeypatch.setenv("MONKEYBOT_OTEL_ENABLED", "true")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "jaeger")
    assert init_observability() is False
    assert is_observability_enabled() is False


def test_import_loop_without_observability_extra() -> None:
    script = (
        "import os, sys\n"
        "from importlib.abc import MetaPathFinder\n"
        "class _BlockOtel(MetaPathFinder):\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'opentelemetry' or fullname.startswith('opentelemetry.'):\n"
        "            raise ModuleNotFoundError(f'No module named {fullname!r}', name=fullname)\n"
        "        return None\n"
        "os.environ['MONKEYBOT_OTEL_ENABLED'] = 'true'\n"
        "os.environ['OTEL_TRACES_EXPORTER'] = 'console'\n"
        "sys.meta_path.insert(0, _BlockOtel())\n"
        "import monkeybot.core.runtime.loop as loop_mod\n"
        "from monkeybot.observability import get_tracer, init_observability, is_observability_enabled\n"
        "assert loop_mod.run is not None\n"
        "assert init_observability() is False\n"
        "assert is_observability_enabled() is False\n"
        "with get_tracer().start_as_current_span('probe') as span:\n"
        "    assert span.is_recording() is False\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
