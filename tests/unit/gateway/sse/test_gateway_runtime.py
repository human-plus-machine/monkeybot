"""Unit tests for GatewayRuntime slice builders (reload-safe inspector wiring)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from monkeybot.core.context import TurnContext
from monkeybot.core.hooks import HookEvent, HookPayload
from monkeybot.core.layout import AgentLayout
from monkeybot.core.tools.inspector import CommandTierInspector, RulesInspector
from monkeybot.core.tools.loop_inspector import LoopStartInspector
from monkeybot.gateway.sse.app import GatewayRuntime


def _layout(tmp_path: Path, *, command_allowlist: Path) -> AgentLayout:
    return AgentLayout(
        agent_root=tmp_path,
        config_path=None,
        config_dir=tmp_path / "monkeybot_config",
        workspace_root=tmp_path,
        skills_path=tmp_path / "skills",
        artifacts_path=None,
        data_root=tmp_path / "data",
        agent_md_path=tmp_path / "AGENT.md",
        mcp_config_path=tmp_path / "mcp.json",
        command_allowlist_path=command_allowlist,
        permission_config_path=tmp_path / "permissions.yaml",
        approvals_path=tmp_path / "approvals.json",
        grants_path=tmp_path / "grants.json",
        db_url="sqlite:///:memory:",
        memory_storage_uri="local://memory",
        agent_id="test",
    )


def _build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    command_allowlist: Path,
    denied: str | None = None,
) -> GatewayRuntime:
    from monkeybot.core.config import (
        apply_monkeybot_runtime_env,
        reset_runtime_env_state_for_tests,
    )
    from monkeybot.core.config.snapshot import RuntimeConfig, get_config_store

    reset_runtime_env_state_for_tests()
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.should_enable_computer_tools", lambda _cfg=None: False
    )
    monkeypatch.delenv("MONKEYBOT_TOOL_DENIED_PATTERNS", raising=False)
    cfg: RuntimeConfig | None = None
    if denied is not None:
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(exist_ok=True)
        patterns = [part.strip() for part in denied.split(",") if part.strip()]
        if patterns:
            lines = "\n".join(f"    - {part!r}" for part in patterns)
            body = f"model:\n  provider: fake\ntools:\n  denied_patterns:\n{lines}\n"
        else:
            body = "model:\n  provider: fake\ntools:\n  denied_patterns: []\n"
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(body, encoding="utf-8")
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
        cfg = get_config_store().current()
    runtime = GatewayRuntime()
    runtime.build_inspectors(_layout(tmp_path, command_allowlist=command_allowlist), cfg)
    return runtime


def test_build_inspectors_missing_tiers_allows_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _build(tmp_path, monkeypatch, command_allowlist=tmp_path / "missing.yaml")
    assert runtime.run_command_allowed_commands is None
    assert runtime.run_command_allowed_path_prefixes is None
    assert not any(isinstance(i, CommandTierInspector) for i in runtime.inspectors)
    assert any(isinstance(i, LoopStartInspector) for i in runtime.inspectors)
    assert runtime.computer_tools == []
    assert runtime.computer_approvals_persist is None


def test_build_inspectors_denied_patterns_adds_rules_inspector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _build(
        tmp_path,
        monkeypatch,
        command_allowlist=tmp_path / "missing.yaml",
        denied="rm -rf,DROP TABLE",
    )
    rules = [i for i in runtime.inspectors if isinstance(i, RulesInspector)]
    assert len(rules) == 1
    assert rules[0].denied_patterns == ["rm -rf", "DROP TABLE"]


def test_build_inspectors_empty_denied_patterns_skips_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _build(
        tmp_path,
        monkeypatch,
        command_allowlist=tmp_path / "missing.yaml",
        denied="",
    )
    assert not any(isinstance(i, RulesInspector) for i in runtime.inspectors)


def test_build_inspectors_tiers_file_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = tmp_path / "command_allowlist.yaml"
    policy.write_text("allowed_commands:\n  - echo\n", encoding="utf-8")
    runtime = _build(tmp_path, monkeypatch, command_allowlist=policy, denied="")
    tiers = [i for i in runtime.inspectors if isinstance(i, CommandTierInspector)]
    assert len(tiers) == 1
    assert runtime.run_command_allowed_commands == ["echo"]


@pytest.mark.parametrize("policy_present", [True, False])
def test_build_inspectors_always_adds_python_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy_present: bool
) -> None:
    from monkeybot.core.tools.python_screen import PythonScreenInspector

    policy = tmp_path / "command_allowlist.yaml"
    if policy_present:
        policy.write_text("allowed_commands:\n  - echo\n", encoding="utf-8")
    runtime = _build(tmp_path, monkeypatch, command_allowlist=policy, denied="")
    kinds = [type(i) for i in runtime.inspectors]
    assert kinds.count(PythonScreenInspector) == 1
    # First: a call it denies must not first prompt for its binary's approval.
    assert kinds[0] is PythonScreenInspector


def _write_verifier_yaml(tmp_path: Path, body: str) -> Path:
    from monkeybot.core.config import apply_monkeybot_runtime_env
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir(exist_ok=True)
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(body, encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    return yaml_path


class _LedgerStorage:
    def __init__(self) -> None:
        from monkeybot.core.persistence.goal_ledger import InMemoryGoalLedgerStore

        self._store = InMemoryGoalLedgerStore()

    def goal_ledger(self) -> object:
        return self._store


def test_build_verifier_passes_resolved_model_to_classifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config import get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests
    from monkeybot.core.verifier.classify import ProviderClassifier

    monkeypatch.chdir(tmp_path)
    _write_verifier_yaml(
        tmp_path,
        "model:\n  provider: fake\n"
        "verifier:\n  enabled: true\n  ledger:\n    enabled: true\n"
        "  tracker:\n    enabled: false\n",
    )
    runtime = GatewayRuntime()
    try:
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())
        assert runtime.goal_ledger is not None
        classifier = runtime.goal_ledger._classifier
        assert isinstance(classifier, ProviderClassifier)
        model = classifier._model
        assert (model() if callable(model) else model) == "gemini-2.5-flash"
    finally:
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


def test_build_verifier_uses_explicit_ledger_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config import get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    monkeypatch.chdir(tmp_path)
    _write_verifier_yaml(
        tmp_path,
        "model:\n  provider: fake\n  name: glm-5.3-flash\n"
        "verifier:\n  enabled: true\n  ledger:\n    enabled: true\n"
        "    model: explicit-ledger\n  tracker:\n    enabled: false\n",
    )
    runtime = GatewayRuntime()
    try:
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())
        assert runtime.goal_ledger is not None
        model = runtime.goal_ledger._classifier._model
        assert (model() if callable(model) else model) == "explicit-ledger"
    finally:
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


def test_build_verifier_skips_judge_when_tracker_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from monkeybot.core.config import get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    monkeypatch.chdir(tmp_path)
    _write_verifier_yaml(
        tmp_path,
        "model:\n  provider: fake\n  name: glm-5.3-flash\n"
        "verifier:\n  enabled: true\n  tracker:\n    enabled: false\n"
        "  judge:\n    enabled: true\n",
    )
    runtime = GatewayRuntime()
    try:
        with caplog.at_level("INFO"):
            runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())
        assert runtime.progress_tracker is None
        assert runtime.judge_worker is None
        assert "verifier judge skipped: tracker is disabled" in caplog.text
    finally:
        reset_runtime_env_state_for_tests()


def test_build_verifier_wires_ledger_tracker_judge_and_inspector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config import get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests
    from monkeybot.core.verifier.inspector import VerifierInspector
    from monkeybot.core.verifier.judge import ProviderJudge

    monkeypatch.chdir(tmp_path)
    _write_verifier_yaml(
        tmp_path,
        "model:\n  provider: fake\n  name: glm-5.3-flash\n"
        "verifier:\n  enabled: true\n"
        "  ledger:\n    enabled: true\n"
        "  tracker:\n    enabled: true\n"
        "  judge:\n    enabled: true\n"
        "  escalation:\n    max_severity: nudge\n",
    )
    runtime = GatewayRuntime()
    try:
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())
        assert runtime.goal_ledger is not None
        assert runtime.progress_tracker is not None
        assert runtime.verdict_mailbox is not None
        assert runtime.judge_worker is not None
        assert isinstance(runtime.judge_worker._port, ProviderJudge)
        assert any(isinstance(i, VerifierInspector) for i in runtime.inspectors)
        assert runtime._live_judge_model(get_config_store().current()) == "glm-5.3-flash"
    finally:
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


def test_build_verifier_parent_enabled_implies_nested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config import get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests
    from monkeybot.core.verifier.judge import ProviderJudge

    monkeypatch.chdir(tmp_path)
    _write_verifier_yaml(
        tmp_path,
        "model:\n  provider: fake\n  name: glm-5.3-flash\nverifier:\n  enabled: true\n",
    )
    runtime = GatewayRuntime()
    try:
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())
        assert runtime.goal_ledger is not None
        assert runtime.progress_tracker is not None
        assert runtime.judge_worker is not None
        assert isinstance(runtime.judge_worker._port, ProviderJudge)
    finally:
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


def _verifier_yaml(extra: str = "") -> str:
    return (
        "model:\n  provider: fake\n  name: glm-5.3-flash\n"
        "verifier:\n  enabled: true\n"
        "  ledger:\n    enabled: true\n"
        "  tracker:\n    enabled: true\n"
        "  judge:\n    enabled: true\n"
        f"{extra}"
        "  escalation:\n    max_severity: nudge\n"
    )


def test_session_binding_overrides_pinned_model_but_yaml_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests
    from monkeybot.core.verifier.binding import bind_verifier_session, reset_verifier_session

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_verifier_yaml(tmp_path, _verifier_yaml("    model: explicit-judge\n"))
    runtime = GatewayRuntime()
    session_provider = SimpleNamespace(name="session")
    try:
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())
        runtime.provider = SimpleNamespace(name="gateway")
        cfg = get_config_store().current()
        token = bind_verifier_session(session_provider, "session-model")
        try:
            assert runtime._live_judge_model(cfg) == "explicit-judge"
            assert runtime._live_judge_model(cfg, "session-model") == "explicit-judge"
            assert runtime.judge_worker is not None
            assert runtime.goal_ledger is not None
            from monkeybot.core.verifier.binding import resolve_live_provider

            assert resolve_live_provider(runtime.judge_worker._port._provider) is runtime.provider
            assert (
                resolve_live_provider(runtime.goal_ledger._classifier._provider) is session_provider
            )
        finally:
            reset_verifier_session(token)
        yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
        cfg = get_config_store().current()
        token = bind_verifier_session(session_provider, "session-model")
        try:
            assert runtime._live_judge_model(cfg) == "session-model"
            assert runtime._live_judge_model(cfg, "session-model") == "session-model"
            assert runtime._live_ledger_model(cfg) == "session-model"
        finally:
            reset_verifier_session(token)
        assert runtime._live_judge_model(cfg) == "glm-5.3-flash"
        assert runtime._live_judge_model(cfg, "") == "glm-5.3-flash"
    finally:
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_staged_verifier_reload_closes_replaced_only_after_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import (
        VERIFIER_DIFF_KEY,
        ConfigTier,
        reset_runtime_env_state_for_tests,
    )
    from monkeybot.core.config.snapshot import ConfigDiff

    monkeypatch.chdir(tmp_path)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    layout = _layout(tmp_path, command_allowlist=tmp_path / "missing.yaml")
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.AgentLayout.from_environment",
        lambda *a, **k: layout,
    )
    runtime = GatewayRuntime()
    app = SimpleNamespace(state=SimpleNamespace(storage=_LedgerStorage(), memory=None))
    try:
        runtime.build_verifier(get_config_store().current(), storage=app.state.storage)
        live_ledger = runtime.goal_ledger
        live_judge = runtime.judge_worker
        assert live_ledger is not None and live_judge is not None
        diff = ConfigDiff(
            noop=False,
            changed_env_keys=frozenset({VERIFIER_DIFF_KEY}),
            changed_content=frozenset(),
            tiers=frozenset({ConfigTier.REBUILD}),
        )
        result = await runtime.apply(
            get_config_store().current(),
            diff,
            fastapi_app=app,  # type: ignore[arg-type]
        )
        assert result.error is None
        assert runtime.goal_ledger is not live_ledger
        assert runtime.judge_worker is not live_judge
        assert live_ledger._closed is True
        assert live_judge._closed is True
        assert runtime.goal_ledger is not None and runtime.goal_ledger._closed is False
        assert runtime.judge_worker is not None and runtime.judge_worker._closed is False
    finally:
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_staged_verifier_reload_drains_replaced_ledger_before_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import (
        VERIFIER_DIFF_KEY,
        ConfigTier,
        reset_runtime_env_state_for_tests,
    )
    from monkeybot.core.config.snapshot import ConfigDiff
    from monkeybot.core.persistence.goal_ledger import (
        Channel,
        Classification,
        InMemoryGoalLedgerStore,
        Intent,
        Provenance,
    )
    from monkeybot.core.verifier.ledger import GoalLedger

    class _SlowClassifier:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def classify(
            self, verbatim: str, open_entries: object, *, thread_id: str = ""
        ) -> Classification:
            del verbatim, open_entries, thread_id
            self.started.set()
            await self.release.wait()
            return Classification(intent=Intent.NEW_GOAL, relates_to=None, constraints=())

    monkeypatch.chdir(tmp_path)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    layout = _layout(tmp_path, command_allowlist=tmp_path / "missing.yaml")
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.AgentLayout.from_environment",
        lambda *a, **k: layout,
    )
    runtime = GatewayRuntime()
    app = SimpleNamespace(state=SimpleNamespace(storage=_LedgerStorage(), memory=None))
    store = InMemoryGoalLedgerStore()
    classifier = _SlowClassifier()
    old_ledger = GoalLedger(store, classifier)
    try:
        runtime.build_verifier(get_config_store().current(), storage=app.state.storage)
        assert runtime.goal_ledger is not None
        runtime.goal_ledger.close()
        runtime.goal_ledger = old_ledger
        old_ledger.admit(
            "t1",
            "important user goal",
            provenance=Provenance.HUMAN,
            channel=Channel.MESSAGE,
        )
        await classifier.started.wait()

        diff = ConfigDiff(
            noop=False,
            changed_env_keys=frozenset({VERIFIER_DIFF_KEY}),
            changed_content=frozenset(),
            tiers=frozenset({ConfigTier.REBUILD}),
        )
        apply_task = asyncio.create_task(
            runtime.apply(
                get_config_store().current(),
                diff,
                fastapi_app=app,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.02)
        assert apply_task.done() is False

        classifier.release.set()
        result = await apply_task

        assert result.error is None
        assert len(await store.list_entries("t1")) == 1
        assert old_ledger._closed is True
        assert runtime.goal_ledger is not None
        view = runtime.goal_ledger.resolved_intent("t1")
        assert view is not None
        assert view.active_goal is not None
        assert view.active_goal.verbatim == "important user goal"
    finally:
        old_ledger.close()
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_staged_verifier_reload_rollback_leaves_live_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import (
        VERIFIER_DIFF_KEY,
        ConfigTier,
        reset_runtime_env_state_for_tests,
    )
    from monkeybot.core.config.snapshot import ConfigDiff
    from monkeybot.gateway.sse.app import GatewayRuntime as RuntimeCls

    monkeypatch.chdir(tmp_path)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    layout = _layout(tmp_path, command_allowlist=tmp_path / "missing.yaml")
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.AgentLayout.from_environment",
        lambda *a, **k: layout,
    )
    runtime = GatewayRuntime()
    app = SimpleNamespace(state=SimpleNamespace(storage=_LedgerStorage(), memory=None))

    def _failing_rebuild(
        self: RuntimeCls,
        cfg: object,
        diff: object,
        layout_arg: object,
        fastapi_app: object,
    ) -> tuple[list[str], str | None]:
        del diff, layout_arg
        storage = getattr(getattr(fastapi_app, "state", None), "storage", None)
        self.build_verifier(cfg, storage=storage)  # type: ignore[arg-type]
        return [VERIFIER_DIFF_KEY], "forced staging failure"

    monkeypatch.setattr(RuntimeCls, "_rebuild_live_slices", _failing_rebuild)
    try:
        runtime.build_verifier(get_config_store().current(), storage=app.state.storage)
        live_ledger = runtime.goal_ledger
        live_judge = runtime.judge_worker
        assert live_ledger is not None and live_judge is not None
        diff = ConfigDiff(
            noop=False,
            changed_env_keys=frozenset({VERIFIER_DIFF_KEY}),
            changed_content=frozenset(),
            tiers=frozenset({ConfigTier.REBUILD}),
        )
        result = await runtime.apply(
            get_config_store().current(),
            diff,
            fastapi_app=app,  # type: ignore[arg-type]
        )
        assert result.error == "forced staging failure"
        assert runtime.goal_ledger is live_ledger
        assert runtime.judge_worker is live_judge
        assert live_ledger._closed is False
        assert live_judge._closed is False
    finally:
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_verifier_reload_times_out_while_turn_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import (
        VERIFIER_DIFF_KEY,
        ConfigTier,
        reset_runtime_env_state_for_tests,
    )
    from monkeybot.core.config.snapshot import ConfigDiff

    async def _idle_timeout(*, timeout_sec: float | None = None) -> None:
        del timeout_sec
        raise TimeoutError

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("monkeybot.gateway.sse.app.wait_for_idle_turns", _idle_timeout)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    layout = _layout(tmp_path, command_allowlist=tmp_path / "missing.yaml")
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.AgentLayout.from_environment",
        lambda *a, **k: layout,
    )
    runtime = GatewayRuntime()
    app = SimpleNamespace(state=SimpleNamespace(storage=_LedgerStorage(), memory=None))
    try:
        runtime.build_verifier(get_config_store().current(), storage=app.state.storage)
        live_ledger = runtime.goal_ledger
        live_judge = runtime.judge_worker
        assert live_ledger is not None and live_judge is not None
        diff = ConfigDiff(
            noop=False,
            changed_env_keys=frozenset({VERIFIER_DIFF_KEY}),
            changed_content=frozenset(),
            tiers=frozenset({ConfigTier.REBUILD}),
        )
        result = await runtime.apply(
            get_config_store().current(),
            diff,
            fastapi_app=app,  # type: ignore[arg-type]
        )
        assert result.error is not None
        assert "timed out" in result.error.lower()
        assert runtime.goal_ledger is live_ledger
        assert runtime.judge_worker is live_judge
        assert live_ledger._closed is False
        assert live_judge._closed is False
    finally:
        if runtime.judge_worker is not None:
            runtime.judge_worker.close()
        if runtime.goal_ledger is not None:
            runtime.goal_ledger.close()
        reset_runtime_env_state_for_tests()


def test_close_verifier_stops_live_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests

    monkeypatch.chdir(tmp_path)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    runtime = GatewayRuntime()
    try:
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())  # type: ignore[arg-type]
        live_ledger = runtime.goal_ledger
        live_judge = runtime.judge_worker
        assert live_ledger is not None and live_judge is not None
        runtime.close_verifier()
        assert live_ledger._closed is True
        assert live_judge._closed is True
        runtime.build_verifier(get_config_store().current(), storage=_LedgerStorage())  # type: ignore[arg-type]
        assert runtime.goal_ledger is not live_ledger
        assert runtime.judge_worker is not live_judge
        assert runtime.goal_ledger is not None and runtime.goal_ledger._closed is False
    finally:
        runtime.close_verifier()
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_memory_hook_reload_does_not_take_verifier_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import ConfigTier, reset_runtime_env_state_for_tests
    from monkeybot.core.config.snapshot import ConfigDiff

    calls = {"n": 0}

    async def _idle(*, timeout_sec: float | None = None) -> None:
        del timeout_sec
        calls["n"] += 1

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("monkeybot.gateway.sse.app.wait_for_idle_turns", _idle)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    layout = _layout(tmp_path, command_allowlist=tmp_path / "missing.yaml")
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.AgentLayout.from_environment",
        lambda *a, **k: layout,
    )
    runtime = GatewayRuntime()
    app = SimpleNamespace(state=SimpleNamespace(storage=_LedgerStorage(), memory=None))
    try:
        runtime.build_verifier(get_config_store().current(), storage=app.state.storage)
        runtime.rebuild_hooks(get_config_store().current(), app)  # type: ignore[arg-type]
        live_ledger = runtime.goal_ledger
        live_judge = runtime.judge_worker
        live_mailbox = runtime.verdict_mailbox
        live_hooks = runtime.hook_manager
        assert live_ledger is not None and live_judge is not None
        diff = ConfigDiff(
            noop=False,
            changed_env_keys=frozenset({"memory.enabled"}),
            changed_content=frozenset(),
            tiers=frozenset({ConfigTier.REBUILD}),
        )
        result = await runtime.apply(
            get_config_store().current(),
            diff,
            fastapi_app=app,  # type: ignore[arg-type]
        )
        assert result.error is None
        assert calls["n"] == 0
        assert runtime.goal_ledger is live_ledger
        assert runtime.judge_worker is live_judge
        assert runtime.verdict_mailbox is live_mailbox
        assert runtime.hook_manager is not live_hooks
        assert live_ledger._closed is False
        assert live_judge._closed is False
    finally:
        runtime.close_verifier()
        reset_runtime_env_state_for_tests()


@pytest.mark.asyncio
async def test_staged_verifier_reload_keeps_sticky_nudge_and_drains_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from monkeybot.core.config import apply_monkeybot_runtime_env, get_config_store
    from monkeybot.core.config.runtime_env import (
        VERIFIER_DIFF_KEY,
        ConfigTier,
        reset_runtime_env_state_for_tests,
    )
    from monkeybot.core.config.settings import VerifierJudgeConfig
    from monkeybot.core.config.snapshot import ConfigDiff
    from monkeybot.core.runtime.events import VerifierVerdict
    from monkeybot.core.verifier.intervention import correction_text
    from monkeybot.core.verifier.judge import JudgeWorker
    from monkeybot.core.verifier.port import EvidenceBundle

    class _SlowPort:
        async def verify(self, intent: object, evidence: EvidenceBundle) -> VerifierVerdict:
            del intent
            await asyncio.sleep(0.05)
            return VerifierVerdict(
                request_id=evidence.request_id,
                verdict_id="drained",
                checkpoint_id=f"{evidence.request_id}:{evidence.inner_turn}",
                status="drifting",
                severity="nudge",
                triggering_signals=("constraint_touch",),
            )

    monkeypatch.chdir(tmp_path)
    reset_runtime_env_state_for_tests()
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    yaml_path = cfg_dir / "monkeybot.yaml"
    yaml_path.write_text(_verifier_yaml(), encoding="utf-8")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    layout = _layout(tmp_path, command_allowlist=tmp_path / "missing.yaml")
    monkeypatch.setattr(
        "monkeybot.gateway.sse.app.AgentLayout.from_environment",
        lambda *a, **k: layout,
    )
    runtime = GatewayRuntime()
    app = SimpleNamespace(state=SimpleNamespace(storage=_LedgerStorage(), memory=None))
    try:
        runtime.build_verifier(get_config_store().current(), storage=app.state.storage)
        mailbox = runtime.verdict_mailbox
        assert mailbox is not None and runtime.judge_worker is not None
        mailbox.open_request("t1", "r1")
        mailbox.set_current_signals("t1", "r1", ["constraint_touch"])
        sticky = VerifierVerdict(
            request_id="r1",
            verdict_id="sticky",
            checkpoint_id="r1:1",
            status="drifting",
            severity="nudge",
            triggering_signals=("constraint_touch",),
        )
        assert mailbox.activate_nudge("t1", "r1", sticky) is True
        runtime.judge_worker.close()
        runtime.judge_worker = JudgeWorker(
            mailbox,
            _SlowPort(),
            ledger_fn=lambda: runtime.goal_ledger,
            config=VerifierJudgeConfig(max_verdicts_per_message=10, min_turns_between_verdicts=0),
        )
        runtime.judge_worker.enqueue(
            EvidenceBundle(
                thread_id="t1",
                request_id="r1",
                inner_turn=2,
                signals=("constraint_touch",),
            )
        )
        diff = ConfigDiff(
            noop=False,
            changed_env_keys=frozenset({VERIFIER_DIFF_KEY}),
            changed_content=frozenset(),
            tiers=frozenset({ConfigTier.REBUILD}),
        )
        result = await runtime.apply(
            get_config_store().current(),
            diff,
            fastapi_app=app,  # type: ignore[arg-type]
        )
        assert result.error is None
        assert runtime.verdict_mailbox is not mailbox
        assert runtime.verdict_mailbox is not None
        assert runtime.verdict_mailbox.peek_nudge("t1", "r1") == correction_text(
            ("constraint_touch",)
        )
        ready = runtime.verdict_mailbox.take_ready("t1", "r1")
        assert [item.verdict_id for item in ready] == ["drained"]
    finally:
        runtime.close_verifier()
        reset_runtime_env_state_for_tests()


def _hook_payload(event: HookEvent, workspace_root: Path, **kw: object) -> HookPayload:
    ctx = TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="agent",
        memory_index=[],
        skills=[],
        tools=[],
        user_id=None,
        parent_run_id=None,
        model="m",
        workspace_root=workspace_root,
    )
    return HookPayload(event=event, thread_id="t1", request_id="r1", ctx=ctx, **kw)


@pytest.mark.asyncio
async def test_rebuild_hooks_registers_evidence_guard_without_memory(tmp_path: Path) -> None:
    runtime = GatewayRuntime()
    runtime.rebuild_hooks(None, None)
    first = runtime.hook_manager
    assert first is not None
    await first.fire(
        _hook_payload(
            HookEvent.AFTER_PROVIDER_RESPONSE,
            tmp_path,
            assistant_text="Answer.\nEvidence: src/missing.ts",
        )
    )

    runtime.rebuild_hooks(None, None)
    second = runtime.hook_manager
    assert second is not None and second is not first
    turn = await second.fire(_hook_payload(HookEvent.PRE_TURN, tmp_path))
    assert turn.inject_text is not None
    assert "Evidence path correction" in turn.inject_text
    assert "src/missing.ts" in turn.inject_text


def test_rebuild_live_slices_web_search_uses_yaml_diff_keys() -> None:
    from monkeybot.core.config.runtime_env import (
        WEB_SEARCH_BACKEND_DIFF_KEY,
        WEB_SEARCH_MAX_RESULTS_DIFF_KEY,
        ConfigTier,
    )
    from monkeybot.core.config.snapshot import ConfigDiff

    runtime = GatewayRuntime()
    seen: list[object] = []

    def _record(cfg: object) -> None:
        seen.append(cfg)

    runtime.build_web_search = _record  # type: ignore[method-assign]
    sentinel = type("Cfg", (), {"revision": 1})()
    diff = ConfigDiff(
        noop=False,
        changed_env_keys=frozenset({WEB_SEARCH_BACKEND_DIFF_KEY, WEB_SEARCH_MAX_RESULTS_DIFF_KEY}),
        changed_content=frozenset(),
        tiers=frozenset({ConfigTier.REBUILD}),
    )
    applied, error = runtime._rebuild_live_slices(sentinel, diff, None, None)  # type: ignore[arg-type]
    assert error is None
    assert seen == [sentinel]
    assert applied == [WEB_SEARCH_BACKEND_DIFF_KEY, WEB_SEARCH_MAX_RESULTS_DIFF_KEY]
