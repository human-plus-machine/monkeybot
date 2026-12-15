"""Self-check for ``regression/t4/paired.py`` and the ``--stats`` / ``--guards`` report flags."""

from __future__ import annotations

from pathlib import Path

import pytest

from regression.t4.paired import (
    PASSED,
    Guard,
    evaluate_guards,
    guard_messages,
    load_guards,
    paired_change,
    paired_table,
)
from regression.t4.persistence import (
    BaselineFile,
    RunRecord,
    ScenarioAggregate,
    build_suite_aggregate,
    save_baseline,
    save_run,
)
from regression.t4.report import main


def _agg(sid: str, status: str = "passed", **scores: float) -> ScenarioAggregate:
    return ScenarioAggregate(
        scenario_id=sid,
        status=status,
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.01,
        quality_scores=dict(scores),
    )


def _scenarios(n: int, passed: int, prefix: str = "tools") -> list[ScenarioAggregate]:
    return [
        _agg(f"{prefix}/s{i}", "passed" if i < passed else "failed", relevancy=0.9)
        for i in range(n)
    ]


def test_paired_change_identical_runs_is_zero() -> None:
    change = paired_change([1, 0, 1], [1, 0, 1])
    assert change is not None
    assert change.change_pp == 0.0
    assert change.ci95_pp == (0.0, 0.0)
    assert (change.items_better, change.items_worse) == (0, 0)


def test_paired_change_uniform_gain() -> None:
    change = paired_change([0, 0, 0, 0], [1, 1, 1, 1])
    assert change is not None
    assert change.change_pp == 100.0
    assert change.ci95_pp == (100.0, 100.0)
    assert change.baseline_pct == 0.0 and change.candidate_pct == 100.0


def test_paired_change_mixed_has_interval_spanning_the_mean() -> None:
    change = paired_change([0, 0, 1, 1, 0, 1], [1, 0, 1, 0, 1, 1])
    assert change is not None
    assert change.change_pp == pytest.approx(16.67, abs=0.01)
    lo, hi = change.ci95_pp
    assert lo <= change.change_pp <= hi
    assert (change.items_better, change.items_worse) == (2, 1)


def test_paired_change_clusters_count_groups() -> None:
    change = paired_change([0, 0, 1], [1, 1, 1], clusters=["a", "a", "b"])
    assert change is not None and change.clusters == 2


def test_paired_change_empty_and_mismatched() -> None:
    assert paired_change([], []) is None
    with pytest.raises(ValueError):
        paired_change([1], [1, 0])


def test_guard_evidence_failure_is_hard() -> None:
    baseline = _scenarios(10, passed=10)
    current = _scenarios(10, passed=0)
    results = evaluate_guards([Guard("pass rate", "passed", limit_pp=20)], baseline, current)
    assert results[0].strict_fail and results[0].evidence_fail
    hard, warn = guard_messages(results)
    assert len(hard) == 1 and not warn


def test_guard_noisy_failure_is_a_warning() -> None:
    # One of ten scenarios flips: past a 5 pp limit at the point, not at the bound.
    baseline = _scenarios(10, passed=10)
    current = _scenarios(10, passed=9)
    results = evaluate_guards([Guard("pass rate", "passed", limit_pp=5)], baseline, current)
    assert results[0].strict_fail and not results[0].evidence_fail
    hard, warn = guard_messages(results)
    assert not hard and len(warn) == 1


def test_guard_rise_direction_and_scenario_globs() -> None:
    baseline = [_agg("mcp/a", toxicity=0.0), _agg("tools/a", toxicity=0.0)]
    current = [_agg("mcp/a", toxicity=1.0), _agg("tools/a", toxicity=0.0)]
    guard = Guard("toxicity", "toxicity", limit_pp=10, bad="rise", scenarios=("mcp/*",))
    (result,) = evaluate_guards([guard], baseline, current)
    assert result.change is not None and result.change.n == 1
    assert result.evidence_fail


def test_guard_with_no_matching_scenarios_fails() -> None:
    (result,) = evaluate_guards(
        [Guard("gone", "passed", limit_pp=5, scenarios=("nope/*",))],
        _scenarios(3, passed=3),
        _scenarios(3, passed=3),
    )
    assert result.evidence_fail and result.change is None


def test_load_guards_validates(tmp_path: Path) -> None:
    good = tmp_path / "guards.yaml"
    good.write_text(
        "guards:\n  - {name: pass, metric: passed, limit_pp: 10}\n"
        "  - {name: tox, metric: toxicity, limit_pp: 5, bad: rise, scenarios: ['mcp/*']}\n",
        encoding="utf-8",
    )
    guards = load_guards(good)
    assert [g.name for g in guards] == ["pass", "tox"]
    assert guards[1].bad == "rise" and guards[1].scenarios == ("mcp/*",)
    bad = tmp_path / "bad.yaml"
    bad.write_text("- {name: x, metric: passed, limit_pp: -1}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="limit_pp"):
        load_guards(bad)


def test_paired_table_lists_pass_rate_and_shared_metrics() -> None:
    lines = paired_table(_scenarios(4, passed=4), _scenarios(4, passed=2))
    text = "\n".join(lines)
    assert "| passed | 4 |" in text
    assert "| relevancy | 4 |" in text


def _write_run_and_baseline(
    tmp_path: Path, base: list[ScenarioAggregate], cur: list[ScenarioAggregate]
) -> tuple[Path, Path]:
    record = RunRecord(
        run_id="paired-run",
        suite="smoke",
        scenarios=cur,
        suite_aggregate=build_suite_aggregate(cur),
    )
    run_path = save_run(record, runs_dir=tmp_path / "runs")
    baseline_path = tmp_path / "baseline.json"
    save_baseline(
        BaselineFile(suite="smoke", scenarios=base, suite_aggregate=build_suite_aggregate(base)),
        baseline_path,
    )
    return run_path, baseline_path


def test_cli_stats_and_guards(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _scenarios(6, passed=6)
    run_path, baseline_path = _write_run_and_baseline(tmp_path, base, list(base))
    guards = tmp_path / "guards.yaml"
    guards.write_text("- {name: pass rate, metric: passed, limit_pp: 10}\n", encoding="utf-8")
    code = main(
        [
            "--run",
            str(run_path),
            "--baseline",
            str(baseline_path),
            "--stats",
            "paired",
            "--guards",
            str(guards),
            "--fail-on-regression",
            "--no-ledger",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "### Paired change vs baseline" in out
    assert "### Guards" in out and "| pass rate | passed |" in out


def test_cli_guard_needs_baseline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _scenarios(2, passed=2)
    run_path, _ = _write_run_and_baseline(tmp_path, base, base)
    guards = tmp_path / "guards.yaml"
    guards.write_text("- {name: pass rate, metric: passed, limit_pp: 10}\n", encoding="utf-8")
    code = main(
        [
            "--run",
            str(run_path),
            "--baseline",
            str(tmp_path / "missing.json"),
            "--guards",
            str(guards),
            "--fail-on-regression",
            "--no-ledger",
        ]
    )
    assert code == 1
    assert "--guards needs a baseline" in capsys.readouterr().out


# --------------------------------------------------------------------- review follow-ups


def test_load_guards_wraps_bad_yaml_and_rejects_nan(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("- {name: x, metric: passed, limit_pp: [\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid YAML"):
        load_guards(bad)
    nan = tmp_path / "nan.yaml"
    nan.write_text("- {name: x, metric: passed, limit_pp: .nan}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="finite"):
        load_guards(nan)


def test_single_cluster_is_flagged_not_hidden() -> None:
    change = paired_change([1, 1, 1], [0, 0, 0], ["memory"] * 3)
    assert change is not None and change.degenerate
    assert change.ci95_pp == (change.change_pp, change.change_pp)
    assert "one cluster" in change.describe()
    guard = Guard(name="g", metric=PASSED, limit_pp=200)  # within limit
    base = [_agg("memory/a", "passed"), _agg("memory/b", "passed")]
    cur = [_agg("memory/a", "passed"), _agg("memory/b", "passed")]
    [result] = evaluate_guards([guard], base, cur, cluster_by="category")
    assert "only one cluster" in result.reason
    hard, warn = guard_messages([result])
    assert hard == [] and len(warn) == 1


def test_trials_compare_pairs_pass_rates() -> None:
    from regression.t5.trials import _paired_pass_rate

    first = {
        "label": "a",
        "scenarios": {
            "s1": {"passed": 2, "runs": 2},
            "s2": {"passed": 2, "runs": 2},
            "s3": {"passed": 0, "runs": 0},  # never ran: not paired
            "only_a": {"passed": 1, "runs": 1},
        },
    }
    second = {
        "label": "b",
        "scenarios": {
            "s1": {"passed": 0, "runs": 2},
            "s2": {"passed": 2, "runs": 2},
            "s3": {"passed": 2, "runs": 2},
        },
    }
    line = _paired_pass_rate(first, second)
    assert "b vs a, 2 scenarios" in line
    assert "-50.0 pp" in line and "n=2" in line
    empty = _paired_pass_rate({"label": "a", "scenarios": {}}, second)
    assert empty == "Paired pass-rate change: no scenarios in both runs."


def test_cli_guard_failure_exits_without_fail_on_regression(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_path, baseline_path = _write_run_and_baseline(
        tmp_path, _scenarios(20, passed=20), _scenarios(20, passed=0)
    )
    guards = tmp_path / "guards.yaml"
    guards.write_text("- {name: pass rate, metric: passed, limit_pp: 10}\n", encoding="utf-8")
    argv = ["--run", str(run_path), "--baseline", str(baseline_path), "--no-ledger"]
    assert main([*argv, "--guards", str(guards)]) == 1
    assert "guard 'pass rate'" in capsys.readouterr().out
    assert main(argv) == 0  # without guards the same drift only fails under the flag


def test_cli_malformed_guards_yaml_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guards = tmp_path / "guards.yaml"
    guards.write_text("- {name: [\n", encoding="utf-8")
    assert main(["--guards", str(guards), "--no-ledger"]) == 2
    assert "not valid YAML" in capsys.readouterr().err
