from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from regression.t4.persistence import (
    BaselineFile,
    RunRecord,
    ScenarioAggregate,
    build_suite_aggregate,
    save_run,
)
from regression.t4.report import build_markdown_report, compare_to_baseline, main


def _agg(**kwargs) -> ScenarioAggregate:
    base = {
        "scenario_id": "s",
        "status": "passed",
        "input_tokens": 100,
        "output_tokens": 50,
        "cost_usd": 0.01,
    }
    base.update(kwargs)
    return ScenarioAggregate(**base)


def _record(scenarios: list[ScenarioAggregate], *, provider: str = "") -> RunRecord:
    return RunRecord(
        run_id="r",
        suite="smoke",
        model_provider=provider,
        scenarios=scenarios,
        suite_aggregate=build_suite_aggregate(scenarios),
    )


def _baseline(scenarios: list[ScenarioAggregate]) -> BaselineFile:
    return BaselineFile(
        suite="smoke", scenarios=scenarios, suite_aggregate=build_suite_aggregate(scenarios)
    )


def test_no_baseline_only_checks_current_run() -> None:
    current = _record(
        [_agg(status="passed"), _agg(scenario_id="t", status="failed", requirement_failures=["x"])]
    )
    hard, warn = compare_to_baseline(None, current)
    assert len(hard) == 1
    assert "t" in hard[0]
    assert warn == []


def test_missing_baseline_is_noop_without_require_baseline() -> None:
    current = _record([_agg(status="passed")])
    hard, warn = compare_to_baseline(None, current)
    assert hard == []
    assert warn == []


def test_missing_baseline_hard_fails_when_required() -> None:
    current = _record([_agg(status="passed")])
    hard, _ = compare_to_baseline(None, current, require_baseline=True)
    assert len(hard) == 1
    assert "baseline" in hard[0].lower()


def _share_row(report: str) -> str:
    for line in report.splitlines():
        if line.startswith("| Cache-read share |"):
            return line
    raise AssertionError("scorecard has no cache-read share row")


def test_cache_read_share_counts_cache_tokens_by_provider() -> None:
    anthropic = [_agg(input_tokens=100, cache_read_tokens=900, cache_creation_tokens=100)]
    baseline = _baseline([_agg(input_tokens=100, cache_read_tokens=100)])
    report = build_markdown_report(_record(anthropic, provider="claude"), baseline, [], [])
    assert _share_row(report) == "| Cache-read share | 50.0% | 81.8% | +31.8 pp |"

    gemini = [_agg(input_tokens=1100, cache_read_tokens=900)]
    report = build_markdown_report(_record(gemini, provider="gemini"), None, [], [])
    assert _share_row(report) == "| Cache-read share | — | 81.8% | — |"


def test_cache_read_share_uses_baseline_model_provider() -> None:
    from regression.t4.persistence import baseline_from_run

    gemini_run = _record([_agg(input_tokens=1100, cache_read_tokens=900)], provider="gemini")
    baseline = baseline_from_run(gemini_run)
    assert baseline.model_provider == "gemini"
    anthropic = [_agg(input_tokens=100, cache_read_tokens=900, cache_creation_tokens=100)]
    report = build_markdown_report(_record(anthropic, provider="claude"), baseline, [], [])
    assert _share_row(report) == "| Cache-read share | 81.8% | 81.8% | +0.0 pp |"


def test_cache_read_share_is_blank_when_the_prompt_is_empty() -> None:
    report = build_markdown_report(
        _record([_agg(input_tokens=0, output_tokens=0)], provider="claude"), None, [], []
    )
    assert _share_row(report) == "| Cache-read share | — | — | — |"


def test_scenario_errored_is_hard_fail() -> None:
    current = _record([_agg(status="errored", failure_reason="boom")])
    hard, _ = compare_to_baseline(None, current)
    assert len(hard) == 1
    assert "boom" in hard[0]


def test_regression_from_passed_to_failed_vs_baseline() -> None:
    baseline = _baseline([_agg(status="passed")])
    current = _record([_agg(status="failed", requirement_failures=["nope"])])
    hard, _ = compare_to_baseline(baseline, current)
    assert any("passed on baseline" in h for h in hard)


def test_token_regression_over_15pct_hard_fails() -> None:
    baseline = _baseline([_agg(input_tokens=1000, output_tokens=500)])
    current = _record([_agg(input_tokens=1300, output_tokens=500)])
    hard, _ = compare_to_baseline(baseline, current)
    assert any("total tokens" in h for h in hard)


def test_token_regression_under_15pct_does_not_fail() -> None:
    baseline = _baseline([_agg(input_tokens=1000, output_tokens=500)])
    current = _record([_agg(input_tokens=1050, output_tokens=500)])
    hard, _ = compare_to_baseline(baseline, current)
    assert hard == []


def test_quality_drop_is_warn_not_hard_fail() -> None:
    baseline = _baseline([_agg(quality_scores={"turn_relevancy": 0.9})])
    current = _record([_agg(quality_scores={"turn_relevancy": 0.8})])
    hard, warn = compare_to_baseline(baseline, current)
    assert hard == []
    assert any("turn_relevancy" in w for w in warn)


def test_tool_error_increase_is_hard_fail() -> None:
    baseline = _baseline([_agg(tool_errors_count=0)])
    current = _record([_agg(tool_errors_count=1)])
    hard, _ = compare_to_baseline(baseline, current)
    assert any("tool errors" in h for h in hard)


def test_cli_fail_on_regression_does_not_require_baseline() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        no_baseline = tmp_path / "does-not-exist.json"

        passing = _record([_agg(status="passed")])
        run_path = save_run(passing, runs_dir=tmp_path)
        rc = main(
            [
                "--suite",
                "smoke",
                "--run",
                str(run_path),
                "--baseline",
                str(no_baseline),
                "--fail-on-regression",
            ]
        )
        assert rc == 0

        failing = _record([_agg(status="failed", requirement_failures=["nope"])])
        run_path = save_run(failing, runs_dir=tmp_path)
        rc = main(
            [
                "--suite",
                "smoke",
                "--run",
                str(run_path),
                "--baseline",
                str(no_baseline),
                "--fail-on-regression",
            ]
        )
        assert rc == 1


def test_cli_require_baseline_hard_fails_when_missing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        no_baseline = tmp_path / "does-not-exist.json"
        passing = _record([_agg(status="passed")])
        run_path = save_run(passing, runs_dir=tmp_path)
        rc = main(
            [
                "--suite",
                "smoke",
                "--run",
                str(run_path),
                "--baseline",
                str(no_baseline),
                "--fail-on-regression",
                "--require-baseline",
            ]
        )
        assert rc == 1


def test_suite_aggregate_p95_and_means() -> None:
    scenarios = [
        _agg(scenario_id="a", latency_ms_total=100, quality_scores={"m": 0.5}),
        _agg(scenario_id="b", latency_ms_total=200, quality_scores={"m": 1.0}),
    ]
    agg = build_suite_aggregate(scenarios)
    assert agg.scenario_count == 2
    assert agg.passed_count == 2
    assert agg.mean_quality_by_metric["m"] == 0.75
    assert agg.p95_latency_ms == pytest.approx(195.0)
    seven = [_agg(scenario_id=f"s{i}", latency_ms_total=(i + 1) * 100) for i in range(7)]
    assert build_suite_aggregate(seven).p95_latency_ms == pytest.approx(670.0)
    assert (
        build_suite_aggregate([_agg(scenario_id="one", latency_ms_total=250)]).p95_latency_ms
        == 250.0
    )
    assert build_suite_aggregate([]).p95_latency_ms == 0.0


def test_run_scenario_removes_its_fixture_directory() -> None:
    from regression.t4.models import ScenarioRun
    from regression.t4.report import run_scenario
    from regression.t4.scenario_loader import parse_scenario_yaml

    scenario = parse_scenario_yaml(
        "case: T4-CODE-01\nmode: live\nworkspace_fixture: calc_repo\n"
        "assertions:\n  metrics: []\n"
        "messages:\n  - hi\n",
        sid="coding/demo",
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dest = root / "eval-coding-demo"

        async def _live(*_args, **_kwargs):
            assert dest.is_dir()
            return ScenarioRun()

        with (
            patch("regression.t4.scenario_loader.agent_workspace_root", return_value=root),
            patch("regression.t4.report.run_scenario_live", new=AsyncMock(side_effect=_live)),
        ):
            aggregate = asyncio.run(run_scenario(scenario, "http://fake"))
        assert aggregate.status == "passed"
        assert aggregate.failure_reason is None
        assert not dest.exists()

        async def _boom(*_args, **_kwargs):
            assert dest.is_dir()
            raise RuntimeError("provider down")

        with (
            patch("regression.t4.scenario_loader.agent_workspace_root", return_value=root),
            patch("regression.t4.report.run_scenario_live", new=AsyncMock(side_effect=_boom)),
        ):
            failed = asyncio.run(run_scenario(scenario, "http://fake"))
        assert failed.status == "errored"
        assert not dest.exists()


def test_materialize_workspace_copies_fixture_and_substitutes_subdir() -> None:
    from regression.t4.models import Scenario
    from regression.t4.scenario_loader import materialize_workspace, parse_scenario_yaml

    scenario = parse_scenario_yaml(
        "case: T4-CODE-01\nmode: live\nworkspace_fixture: calc_repo\n"
        "messages:\n  - 'look in {workspace_subdir}/calc'\n",
        sid="coding/demo",
    )
    assert scenario.workspace_fixture == "calc_repo"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        resolved, dest = materialize_workspace(scenario, root)
        assert dest == root / "eval-coding-demo"
        assert (dest / "calc" / "ops.py").is_file()
        assert (dest / "AGENTS.md").is_file()
        assert resolved.messages == ["look in eval-coding-demo/calc"]
        assert scenario.messages == ["look in {workspace_subdir}/calc"]

        (dest / "calc" / "ops.py").write_text("# scribbled\n")
        _, again = materialize_workspace(scenario, root)
        assert "scribbled" not in (again / "calc" / "ops.py").read_text()

    plain, none_dir = materialize_workspace(Scenario(id="p", messages=["hi"]))
    assert none_dir is None and plain.messages == ["hi"]


def test_overlays_are_copied_over_the_fixture_and_define_the_pristine_files() -> None:
    from regression.t4.scenario_loader import (
        fixture_file,
        materialize_workspace,
        parse_scenario_yaml,
    )

    scenario = parse_scenario_yaml(
        "case: T4-CODE-04\nmode: live\n"
        "workspace_fixture: shop_repo\n"
        "workspace_overlays: [overlays/bug_discount]\n"
        "messages: ['fix {workspace_subdir}']\n",
        sid="coding/ov",
    )
    with tempfile.TemporaryDirectory() as tmp:
        _, dest = materialize_workspace(scenario, Path(tmp))
        pricing = (dest / "shop" / "pricing.py").read_text()
        assert "return int(amount_cents" in pricing
        assert (dest / "shop" / "taxes.py").is_file()
    assert "return int(amount_cents" in fixture_file(scenario, "shop/pricing.py").read_text()
    assert fixture_file(scenario, "shop/taxes.py").is_file()
    assert fixture_file(scenario, "nope.py") is None


def test_workspace_fixture_must_be_relative() -> None:
    from regression.t4.scenario_loader import parse_scenario_yaml

    for bad in ("/etc", "../outside"):
        try:
            parse_scenario_yaml(
                f"case: T4-CODE-01\nmode: live\nworkspace_fixture: {bad}\nmessages: [hi]\n",
                sid="x",
            )
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def test_coding_suite_scenarios_all_resolve() -> None:
    from regression.schema.steps import InvokeCommandStep
    from regression.t4.scenario_loader import (
        EVAL_ROOT,
        fixture_source,
        load_scenarios_by_id,
        load_suite,
    )

    suite_id, ids = load_suite(EVAL_ROOT / "suites" / "coding.yaml")
    assert suite_id == "coding"
    scenarios = load_scenarios_by_id(ids)
    assert len(scenarios) == 5
    for scenario in scenarios:
        source = fixture_source(scenario)
        assert source is not None and source.is_dir(), scenario.id
        if scenario.messages:
            assert "{workspace_subdir}" in scenario.messages[0], scenario.id
        else:
            cmd_steps = [s for s in scenario.steps if isinstance(s, InvokeCommandStep)]
            assert cmd_steps and "{workspace_subdir}" in cmd_steps[0].args, scenario.id
