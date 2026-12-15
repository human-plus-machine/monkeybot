"""Paired change against a baseline, and guards that must not get worse.

Ported from wsp_harness's ``stats.paired_change`` and ``Guard`` (MIT). Every score is a
change from the baseline on the same scenarios, in percentage points, with a 95%
percentile bootstrap interval. Scenarios that share a cluster are resampled together.

A guard names a score (``passed`` or a judge metric), the direction that is bad, and how
far it may move. It is judged two ways:

* **strict**: the point change moved past the limit (noisy; reported as a warning);
* **evidence**: the interval bound nearest to "no harm" is still past the limit, so the
  data shows real harm (a hard failure).

A guard that matches no scenarios fails, so a renamed or dropped scenario cannot pass
silently.
"""

from __future__ import annotations

import fnmatch
import math
import random
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from regression.t4.persistence import ScenarioAggregate

PASSED = "passed"


@dataclass(frozen=True)
class PairedChange:
    n: int
    clusters: int
    baseline_pct: float
    candidate_pct: float
    change_pp: float
    ci95_pp: tuple[float, float]
    items_better: int
    items_worse: int

    @property
    def degenerate(self) -> bool:
        """One cluster: every resample is the same data, so the interval has no width."""
        return self.clusters < 2

    def describe(self) -> str:
        lo, hi = self.ci95_pp
        note = "; one cluster, no interval" if self.degenerate else ""
        return (
            f"{self.change_pp:+.1f} pp (95% CI {lo:+.1f} to {hi:+.1f}; "
            f"{self.items_better} better, {self.items_worse} worse, n={self.n}{note})"
        )


def paired_change(
    base: Sequence[float],
    cand: Sequence[float],
    clusters: Sequence[str] | None = None,
    *,
    seed: int = 42,
    resamples: int = 2000,
) -> PairedChange | None:
    """Candidate minus baseline on the same items (values in [0, 1]); ``None`` when empty."""
    if len(base) != len(cand):
        raise ValueError(f"paired_change needs equal lengths, got {len(base)} and {len(cand)}")
    if not base:
        return None
    b = [float(x) for x in base]
    c = [float(x) for x in cand]
    keys = list(clusters) if clusters is not None else [str(i) for i in range(len(b))]
    groups: dict[str, list[float]] = defaultdict(list)
    for key, x, y in zip(keys, b, c, strict=True):
        groups[key].append(y - x)
    order = sorted(groups)
    rng = random.Random(seed)
    stats: list[float] = []
    for _ in range(resamples):
        draw = [groups[order[rng.randrange(len(order))]] for _ in order]
        n = sum(len(d) for d in draw)
        stats.append(100.0 * sum(sum(d) for d in draw) / n)
    stats.sort()
    diffs = [y - x for x, y in zip(b, c, strict=True)]
    return PairedChange(
        n=len(b),
        clusters=len(order),
        baseline_pct=round(100.0 * sum(b) / len(b), 2),
        candidate_pct=round(100.0 * sum(c) / len(c), 2),
        change_pp=round(100.0 * sum(diffs) / len(diffs), 2),
        ci95_pp=(
            round(stats[int(0.025 * resamples)], 2),
            round(stats[int(0.975 * resamples) - 1], 2),
        ),
        items_better=sum(1 for d in diffs if d > 0),
        items_worse=sum(1 for d in diffs if d < 0),
    )


def _score(scenario: ScenarioAggregate, metric: str) -> float | None:
    if metric == PASSED:
        return 1.0 if scenario.status == "passed" else 0.0
    value = scenario.quality_scores.get(metric)
    return None if value is None else float(value)


def scenario_pairs(
    baseline: Sequence[ScenarioAggregate],
    current: Sequence[ScenarioAggregate],
    metric: str,
    patterns: Sequence[str] = (),
) -> tuple[list[str], list[float], list[float]]:
    """``(scenario ids, baseline scores, current scores)`` for scenarios scored in both."""
    base_by_id = {s.scenario_id: s for s in baseline}
    ids: list[str] = []
    base_vals: list[float] = []
    cur_vals: list[float] = []
    for scenario in current:
        sid = scenario.scenario_id
        if patterns and not any(fnmatch.fnmatchcase(sid, p) for p in patterns):
            continue
        before = base_by_id.get(sid)
        if before is None:
            continue
        b, c = _score(before, metric), _score(scenario, metric)
        if b is None or c is None:
            continue
        ids.append(sid)
        base_vals.append(b)
        cur_vals.append(c)
    return ids, base_vals, cur_vals


def _cluster_ids(ids: Sequence[str], cluster_by: str) -> list[str] | None:
    """``scenario`` keeps each scenario on its own; ``category`` groups by the id prefix."""
    if cluster_by == "category":
        return [sid.split("/", 1)[0] for sid in ids]
    return None


def paired_table(
    baseline: Sequence[ScenarioAggregate],
    current: Sequence[ScenarioAggregate],
    *,
    cluster_by: str = "scenario",
) -> list[str]:
    """Markdown lines: paired change for ``passed`` and every judge metric in both runs."""
    metrics = [PASSED]
    metrics += sorted(
        {m for s in current for m in s.quality_scores}
        & {m for s in baseline for m in s.quality_scores}
    )
    lines = [
        "### Paired change vs baseline",
        "",
        "| metric | n | baseline | current | change (pp) | 95% CI (pp) | better / worse |",
        "|---|---:|---:|---:|---:|---|---:|",
    ]
    for metric in metrics:
        ids, base_vals, cur_vals = scenario_pairs(baseline, current, metric)
        change = paired_change(base_vals, cur_vals, _cluster_ids(ids, cluster_by))
        if change is None:
            lines.append(f"| {metric} | 0 | — | — | — | — | — |")
            continue
        lo, hi = change.ci95_pp
        interval = "— (one cluster)" if change.degenerate else f"{lo:+.1f} to {hi:+.1f}"
        lines.append(
            f"| {metric} | {change.n} | {change.baseline_pct:.1f}% | {change.candidate_pct:.1f}% "
            f"| {change.change_pp:+.1f} | {interval} "
            f"| {change.items_better} / {change.items_worse} |"
        )
    lines += [
        "",
        "_An interval that spans 0 means this run cannot tell the change from noise._",
        "",
    ]
    return lines


@dataclass(frozen=True)
class Guard:
    """A score that must not get worse. ``bad='fall'`` (e.g. pass rate) or ``'rise'``."""

    name: str
    metric: str
    limit_pp: float
    bad: Literal["fall", "rise"] = "fall"
    scenarios: tuple[str, ...] = ()

    def harm(self, change_pp: float) -> float:
        return -change_pp if self.bad == "fall" else change_pp


@dataclass(frozen=True)
class GuardResult:
    guard: Guard
    change: PairedChange | None
    strict_fail: bool
    evidence_fail: bool
    reason: str


def load_guards(path: Path) -> list[Guard]:
    """Read guards from YAML: a list, or a mapping with a ``guards:`` list.

    Raises ``OSError`` when the file cannot be read and ``ValueError`` for any other
    problem, malformed YAML included.
    """
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: not valid YAML: {exc}") from exc
    if isinstance(raw, dict):
        raw = raw.get("guards")
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{path}: expected a non-empty list of guards")
    guards: list[Guard] = []
    for i, item in enumerate(raw):
        where = f"{path}: guards[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} must be a mapping")
        name, metric = item.get("name"), item.get("metric")
        limit, bad = item.get("limit_pp"), item.get("bad", "fall")
        patterns = item.get("scenarios", [])
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where}.name must be a non-empty string")
        if not isinstance(metric, str) or not metric.strip():
            raise ValueError(f"{where}.metric must be 'passed' or a judge metric name")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, (int, float))
            or not math.isfinite(limit)
            or limit < 0
        ):
            raise ValueError(f"{where}.limit_pp must be a finite number >= 0")
        if bad not in ("fall", "rise"):
            raise ValueError(f"{where}.bad must be 'fall' or 'rise'")
        if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
            raise ValueError(f"{where}.scenarios must be a list of glob strings")
        guards.append(
            Guard(
                name=name.strip(),
                metric=metric.strip(),
                limit_pp=float(limit),
                bad=bad,
                scenarios=tuple(patterns),
            )
        )
    return guards


def evaluate_guards(
    guards: Sequence[Guard],
    baseline: Sequence[ScenarioAggregate],
    current: Sequence[ScenarioAggregate],
    *,
    cluster_by: str = "scenario",
) -> list[GuardResult]:
    results: list[GuardResult] = []
    for guard in guards:
        ids, base_vals, cur_vals = scenario_pairs(baseline, current, guard.metric, guard.scenarios)
        change = paired_change(base_vals, cur_vals, _cluster_ids(ids, cluster_by))
        if change is None:
            results.append(
                GuardResult(guard, None, True, True, "no scenarios scored in both runs match it")
            )
            continue
        lo, hi = change.ci95_pp
        # The bound closest to "no harm": the best case the data still allows.
        best_case_harm = min(guard.harm(lo), guard.harm(hi))
        strict = guard.harm(change.change_pp) > guard.limit_pp
        evidence = best_case_harm > guard.limit_pp
        if evidence:
            reason = f"harm is past the {guard.limit_pp:g} pp limit even at the interval bound"
        elif strict:
            reason = f"point change is past the {guard.limit_pp:g} pp limit, but within noise"
        else:
            reason = "within limit"
        if change.degenerate:
            # The evidence rule collapses into the strict one; say so instead of hiding it.
            reason += (
                " (only one cluster matched, so the interval has no width; "
                "use --cluster-by scenario or widen the guard's scenarios)"
            )
        results.append(GuardResult(guard, change, strict, evidence, reason))
    return results


def guard_messages(results: Sequence[GuardResult]) -> tuple[list[str], list[str]]:
    """``(hard, warn)`` lines for the regression gate."""
    hard: list[str] = []
    warn: list[str] = []
    for r in results:
        detail = f"{r.guard.metric}: {r.change.describe()}" if r.change else r.guard.metric
        line = f"guard '{r.guard.name}' ({detail}): {r.reason}"
        if r.evidence_fail:
            hard.append(line)
        elif r.strict_fail or (r.change is not None and r.change.degenerate):
            warn.append(line)
    return hard, warn


def guard_table(results: Sequence[GuardResult]) -> list[str]:
    lines = [
        "### Guards",
        "",
        "| guard | metric | bad | limit (pp) | change | strict | evidence |",
        "|---|---|---|---:|---|---|---|",
    ]
    for r in results:
        change = r.change.describe() if r.change else "no matching scenarios"
        lines.append(
            f"| {r.guard.name} | {r.guard.metric} | {r.guard.bad} | {r.guard.limit_pp:g} "
            f"| {change} | {'FAIL' if r.strict_fail else 'pass'} "
            f"| {'FAIL' if r.evidence_fail else 'pass'} |"
        )
    lines.append("")
    return lines
