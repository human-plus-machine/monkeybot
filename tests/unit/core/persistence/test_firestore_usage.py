from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("google.cloud.firestore")

from monkeybot.core.llm.usage import Usage  # noqa: E402
from monkeybot.core.persistence.firestore import FirestoreUsageStore  # noqa: E402


def _ms(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(datetime(year, month, day, hour, tzinfo=UTC).timestamp() * 1000)


@pytest.mark.asyncio
async def test_firestore_breakdown_uses_daily_rollups_and_bounded_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FirestoreUsageStore(None, "prefix")  # type: ignore[arg-type]
    rows = [
        {
            "model": "gemini-2.5-flash",
            "input_tokens": 10,
            "output_tokens": 5,
            "cost_usd": 0.02,
            "created_at": _ms(2026, 7, 26, 9),
        },
        {
            "model": "claude-sonnet-4",
            "input_tokens": 20,
            "output_tokens": 5,
            "cost_usd": 0.08,
            "created_at": _ms(2026, 7, 26, 18),
        },
        {
            "model": "gemini-2.5-flash",
            "input_tokens": 5,
            "output_tokens": 2,
            "cost_usd": 0.01,
            "created_at": _ms(2026, 8, 3, 12),
        },
    ]
    rollups = [
        {
            "day": "2026-07-26",
            "day_start_ms": _ms(2026, 7, 26, 0),
            "model": "gemini-2.5-flash",
            "turns": 1,
            "input_tokens": 10,
            "output_tokens": 5,
            "cost_usd": 0.02,
        },
        {
            "day": "2026-07-26",
            "day_start_ms": _ms(2026, 7, 26, 0),
            "model": "claude-sonnet-4",
            "turns": 1,
            "input_tokens": 20,
            "output_tokens": 5,
            "cost_usd": 0.08,
        },
        {
            "day": "2026-08-03",
            "day_start_ms": _ms(2026, 8, 3, 0),
            "model": "gemini-2.5-flash",
            "turns": 1,
            "input_tokens": 5,
            "output_tokens": 2,
            "cost_usd": 0.01,
        },
    ]

    async def _fake_fetch(
        thread_id: str | None,
        since_ms: int | None,
        *,
        until_ms: int | None = None,
    ) -> list[dict[str, object]]:
        del thread_id
        out = rows
        if since_ms is not None:
            out = [row for row in out if int(row["created_at"]) >= since_ms]
        if until_ms is not None:
            out = [row for row in out if int(row["created_at"]) < until_ms]
        return out

    async def _fake_rollups(since_day_ms: int | None) -> list[dict[str, object]]:
        if since_day_ms is None:
            return rollups
        return [r for r in rollups if int(r["day_start_ms"]) >= since_day_ms]

    monkeypatch.setattr(store, "_fetch_usage_rows", _fake_fetch)
    monkeypatch.setattr(store, "_fetch_daily_rollups", _fake_rollups)

    hourly = await store.breakdown(since_ms=_ms(2026, 7, 25, 0), bucket="hour")
    assert [p.bucket for p in hourly.by_bucket_model] == [
        "2026-07-26T09",
        "2026-07-26T18",
        "2026-08-03T12",
    ]

    weekly = await store.breakdown(bucket="week")
    assert [p.bucket for p in weekly.by_bucket_model] == [
        "2026-07-20",
        "2026-07-20",
        "2026-08-03",
    ]
    assert {p.model for p in weekly.by_bucket_model if p.bucket == "2026-07-20"} == {
        "gemini-2.5-flash",
        "claude-sonnet-4",
    }

    partial = await store.breakdown(since_ms=_ms(2026, 7, 26, 12), bucket="day")
    assert {(p.bucket, p.model) for p in partial.by_bucket_model} == {
        ("2026-07-26", "claude-sonnet-4"),
        ("2026-08-03", "gemini-2.5-flash"),
    }


@pytest.mark.asyncio
async def test_firestore_record_writes_raw_and_daily_rollup_in_batch() -> None:
    writes: list[tuple[str, dict[str, Any], bool]] = []

    class _Batch:
        def set(self, ref: Any, data: dict[str, Any], merge: bool = False) -> None:
            writes.append((ref.collection, data, merge))

        async def commit(self) -> None:
            return None

    class _Col:
        def __init__(self, name: str) -> None:
            self.name = name

        def document(self, doc_id: str | None = None) -> Any:
            return SimpleNamespace(collection=self.name, id=doc_id or "auto")

    class _Client:
        def collection(self, name: str) -> _Col:
            return _Col(name)

        def batch(self) -> _Batch:
            return _Batch()

    store = FirestoreUsageStore(_Client(), "pfx")  # type: ignore[arg-type]
    await store.record("t1", "gemini-2.5-flash", Usage(input_tokens=10, output_tokens=5))
    assert len(writes) == 2
    assert writes[0][0].endswith("turn_usage")
    assert writes[0][2] is False
    assert writes[1][0].endswith("turn_usage_daily")
    assert writes[1][2] is True


@pytest.mark.asyncio
async def test_firestore_summary_uses_server_aggregation(monkeypatch: pytest.MonkeyPatch) -> None:
    store = FirestoreUsageStore(None, "pfx")  # type: ignore[arg-type]

    class _Doc:
        def __init__(self, data: dict[str, Any]) -> None:
            self._data = data

        def to_dict(self) -> dict[str, Any]:
            return self._data

    class _Query:
        def __init__(self, *, desc: bool = False) -> None:
            self._desc = desc

        def count(self, alias: str) -> _Query:
            return self

        def sum(self, field: str, alias: str) -> _Query:
            return self

        async def get(self) -> list[list[Any]]:
            return [
                [
                    SimpleNamespace(alias="turns", value=2),
                    SimpleNamespace(alias="input_tokens", value=30),
                    SimpleNamespace(alias="output_tokens", value=12),
                    SimpleNamespace(alias="cached_tokens", value=0),
                    SimpleNamespace(alias="cost_usd", value=0.25),
                    SimpleNamespace(alias="cache_read_tokens", value=4),
                    SimpleNamespace(alias="cache_creation_tokens", value=1),
                ]
            ]

        def order_by(self, field: str, direction: Any = None) -> _Query:
            return _Query(desc=str(direction).endswith("DESCENDING"))

        def limit(self, n: int) -> _Query:
            return self

        async def stream(self):
            if self._desc:
                yield _Doc({"created_at": 2000, "input_tokens": 20, "estimated_prompt_tokens": 22})
            else:
                yield _Doc({"created_at": 1000, "input_tokens": 10, "estimated_prompt_tokens": 11})

    monkeypatch.setattr(store, "_base_usage_query", lambda *a, **k: _Query())
    summary = await store.summary(thread_id="t1")
    assert summary.turns == 2
    assert summary.input_tokens == 30
    assert summary.output_tokens == 12
    assert summary.period_start_ms == 1000
    assert summary.period_end_ms == 2000
    assert summary.last_prompt_tokens == 20
    assert summary.last_estimated_prompt_tokens == 22
