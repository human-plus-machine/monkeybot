from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from monkeybot.core.config import (
    ConfigError,
    ConfigTier,
    apply_monkeybot_runtime_env,
    get_config_store,
    reset_runtime_env_state_for_tests,
)
from monkeybot.core.config.runtime_env import ENV_MAP, ENV_SPEC, ENV_TIERS, YAML_ONLY_ENV_KEYS
from monkeybot.core.config.settings import SubagentSettings
from monkeybot.core.config.snapshot import build_runtime_config, env_field_value


@pytest.fixture(autouse=True)
def _reset_runtime_env() -> Iterator[None]:
    keys = (
        *ENV_MAP.values(),
        "MONKEYBOT_CONFIG",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GCP_PROJECT_ID",
        "WORKSPACE_ROOT",
    )
    before = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    reset_runtime_env_state_for_tests()
    yield
    reset_runtime_env_state_for_tests()
    for key, val in before.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val


def _write_yaml(tmp_path: Path, body: str) -> Path:
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir(exist_ok=True)
    path = cfg_dir / "monkeybot.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_env_map_three_way_exhaustiveness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    env_names = set(ENV_MAP.values())
    assert len(ENV_MAP) == len(env_names)
    assert set(ENV_SPEC) == env_names
    assert set(ENV_TIERS) == env_names
    model_env_keys = {env for (section, _), env in ENV_MAP.items() if section == "model"}
    assert model_env_keys == YAML_ONLY_ENV_KEYS
    assert YAML_ONLY_ENV_KEYS
    cfg = build_runtime_config(agent_root=tmp_path)
    for env_name in sorted(env_names):
        tier, _path = ENV_SPEC[env_name]
        assert tier in ConfigTier
        assert ENV_TIERS[env_name] is tier
        env_field_value(cfg, env_name)


def test_pinned_env_beats_yaml_on_build_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path, "model:\n  provider: fake\n  name: from-yaml\nruntime:\n  port: 1111\n"
    )
    monkeypatch.setenv("MODEL_NAME", "from-env")
    monkeypatch.setenv("PORT", "2222")

    applied = apply_monkeybot_runtime_env()
    assert applied == yaml_path.resolve()
    store = get_config_store()
    first = store.current()
    assert first.model.name == "from-yaml"
    assert first.gateway.port == "2222"
    assert first.env_values.get("MODEL_NAME") == "from-yaml"
    assert first.env_values.get("PORT") == "2222"
    assert os.environ.get("MODEL_NAME") == "from-env"
    assert os.environ.get("PORT") == "2222"
    first_revision = first.revision

    yaml_path.write_text(
        "model:\n  provider: fake\n  name: yaml-after-reload\nruntime:\n  port: 3333\n",
        encoding="utf-8",
    )
    reloaded, diff = store.reload()
    assert not diff.noop
    assert reloaded.revision == first_revision + 1
    assert reloaded.model.name == "yaml-after-reload"
    assert reloaded.gateway.port == "2222"
    assert os.environ.get("MODEL_NAME") == "from-env"
    assert os.environ.get("PORT") == "2222"


def test_reload_unchanged_files_is_digest_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "model:\n  name: stable\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env()
    store = get_config_store()
    first = store.current()

    reloaded, diff = store.reload()
    assert diff.noop
    assert reloaded is first
    assert reloaded.revision == first.revision
    assert reloaded.digest == first.digest


def test_editing_monkeybot_yaml_bumps_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  name: before\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env()
    store = get_config_store()
    first = store.current()

    yaml_path.write_text("model:\n  name: after\n", encoding="utf-8")
    reloaded, diff = store.reload()
    assert not diff.noop
    assert reloaded.revision == first.revision + 1
    assert reloaded.digest != first.digest
    assert reloaded.model.name == "after"
    assert "MODEL_NAME" in diff.changed_env_keys
    assert ConfigTier.HOT in diff.tiers


def test_editing_agent_md_content_bumps_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "runtime:\n  log_level: INFO\n")
    agent_md = tmp_path / "monkeybot_config" / "AGENT.md"
    agent_md.write_text("persona v1\n", encoding="utf-8")
    apply_monkeybot_runtime_env()
    store = get_config_store()
    first = store.current()
    assert first.paths.agent_md_digest is not None

    agent_md.write_text("persona v2\n", encoding="utf-8")
    reloaded, diff = store.reload()
    assert not diff.noop
    assert reloaded.revision == first.revision + 1
    assert reloaded.paths.agent_md_digest != first.paths.agent_md_digest
    assert "agent_md" in diff.changed_content
    assert ConfigTier.HOT in diff.tiers


def test_apply_second_call_is_digest_noop_returns_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "runtime:\n  port: 3333\n")
    monkeypatch.delenv("PORT", raising=False)
    first = apply_monkeybot_runtime_env()
    assert first == yaml_path.resolve()
    with caplog.at_level("INFO"):
        assert apply_monkeybot_runtime_env() == yaml_path.resolve()
    assert os.environ.get("PORT") == "3333"
    assert get_config_store().current().revision == 1
    applied_lines = [
        r.message for r in caplog.records if "Applied runtime config from" in r.message
    ]
    assert applied_lines
    assert "(0 keys)" not in applied_lines[-1]
    assert "(1 keys)" in applied_lines[-1]


def test_apply_sets_same_env_keys_as_today(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_yaml(
        tmp_path,
        "runtime:\n  port: 9191\n"
        "model:\n  name: test-model-x\n  provider: fake\n"
        "tools:\n  denied_patterns:\n    - one\n    - two\n"
        "compression:\n  resume_thinking_budget: 32\n"
        "computer:\n  enabled: true\n"
        "paths:\n  workspace_root: ./agent-ws\n  agent_id: my-stable-agent\n"
        "gcp:\n  project_id: yaml-placeholder\n"
        "anthropic_vertex:\n  project_id: yaml-placeholder\n"
        "harness:\n  mode: realtime\n"
        "realtime:\n"
        "  websocket:\n    enabled: true\n    port: 9090\n"
        "  session:\n    max_duration_sec: 900\n"
        "  metrics:\n    emit_summary_on_close: false\n",
    )
    monkeypatch.setenv("PORT", "2222")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "from-env")
    for key in (
        "MODEL_NAME",
        "MODEL_PROVIDER",
        "MONKEYBOT_TOOL_DENIED_PATTERNS",
        "MONKEYBOT_RESUME_THINKING_BUDGET",
        "MONKEYBOT_COMPUTER_TOOLS",
        "MONKEYBOT_WORKSPACE_ROOT",
        "MONKEYBOT_AGENT_ID",
        "VERTEX_AI_PROJECT_ID",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "MONKEYBOT_HARNESS_MODE",
        "MONKEYBOT_REALTIME_WS_ENABLED",
        "MONKEYBOT_REALTIME_WS_PORT",
        "MONKEYBOT_REALTIME_SESSION_MAX_DURATION_SEC",
        "MONKEYBOT_REALTIME_METRICS_EMIT_SUMMARY_ON_CLOSE",
    ):
        monkeypatch.delenv(key, raising=False)

    apply_monkeybot_runtime_env()

    assert os.environ.get("PORT") == "2222"
    assert os.environ.get("MODEL_NAME") is None
    assert os.environ.get("MODEL_PROVIDER") is None
    assert os.environ.get("MONKEYBOT_TOOL_DENIED_PATTERNS") is None
    assert os.environ.get("MONKEYBOT_RESUME_THINKING_BUDGET") is None
    assert os.environ.get("MONKEYBOT_COMPUTER_TOOLS") is None
    assert os.environ.get("MONKEYBOT_WORKSPACE_ROOT") == str((tmp_path / "agent-ws").resolve())
    assert os.environ.get("MONKEYBOT_AGENT_ID") == "my-stable-agent"
    assert os.environ.get("VERTEX_AI_PROJECT_ID") == "from-env"
    assert os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID") == "from-env"
    assert os.environ.get("MONKEYBOT_HARNESS_MODE") == "realtime"
    assert os.environ.get("MONKEYBOT_REALTIME_WS_ENABLED") == "true"
    assert os.environ.get("MONKEYBOT_REALTIME_WS_PORT") == "9090"
    assert os.environ.get("MONKEYBOT_REALTIME_SESSION_MAX_DURATION_SEC") == "900"
    assert os.environ.get("MONKEYBOT_REALTIME_METRICS_EMIT_SUMMARY_ON_CLOSE") == "false"

    cfg = get_config_store().current()
    assert cfg.gateway.port == "2222"
    assert cfg.model.name == "test-model-x"
    assert cfg.tools.denied_patterns == ("one", "two")
    assert cfg.tools.resume_thinking_budget == "32"
    assert cfg.tools.computer_enabled == "true"
    assert "MONKEYBOT_TOOL_DENIED_PATTERNS" not in cfg.env_values
    assert "MONKEYBOT_RESUME_THINKING_BUDGET" not in cfg.env_values
    assert "MONKEYBOT_COMPUTER_TOOLS" not in cfg.env_values
    assert cfg.env_values.get("PORT") == "2222"
    assert cfg.env_values.get("MODEL_NAME") == "test-model-x"
    assert cfg.realtime.websocket.port == 9090
    assert cfg.realtime.enabled is True


def test_workspace_root_legacy_env_blocks_yaml_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "paths:\n  workspace_root: ./from-yaml\n")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "legacy-ws"))
    monkeypatch.delenv("MONKEYBOT_WORKSPACE_ROOT", raising=False)
    apply_monkeybot_runtime_env()
    assert "MONKEYBOT_WORKSPACE_ROOT" not in os.environ
    assert get_config_store().current().paths.workspace_root is None
    assert "MONKEYBOT_WORKSPACE_ROOT" not in get_config_store().current().env_values


def test_current_raises_before_apply() -> None:
    with pytest.raises(RuntimeError, match="has not been loaded"):
        get_config_store().current()


def test_current_or_none_before_apply() -> None:
    assert get_config_store().current_or_none() is None


def test_reload_does_not_mutate_pinned_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = _write_yaml(tmp_path, "model:\n  name: first-model\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env(config_path=path, agent_root=tmp_path)
    pinned = get_config_store().current()
    assert pinned.model.name == "first-model"

    path.write_text("model:\n  name: second-model\n", encoding="utf-8")
    updated, diff = get_config_store().reload(config_path=path, agent_root=tmp_path)
    assert not diff.noop
    assert updated.model.name == "second-model"
    assert pinned.model.name == "first-model"
    assert pinned.revision != updated.revision


def test_env_value_prefers_pinned_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.config.snapshot import env_value

    monkeypatch.chdir(tmp_path)
    path = _write_yaml(tmp_path, "model:\n  name: snap-name\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env(config_path=path, agent_root=tmp_path)
    cfg = get_config_store().current()
    monkeypatch.setenv("MODEL_NAME", "env-later")
    assert env_value(cfg, "MODEL_NAME") == "snap-name"
    assert env_value(None, "MODEL_NAME") == "env-later"


def test_env_value_missing_snapshot_key_does_not_read_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import current_env_or_none, env_value

    monkeypatch.chdir(tmp_path)
    path = _write_yaml(tmp_path, "model:\n  name: snap-name\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.delenv("SANDBOX_ENABLED", raising=False)
    apply_monkeybot_runtime_env(config_path=path, agent_root=tmp_path)
    cfg = get_config_store().current()
    monkeypatch.setenv("SANDBOX_ENABLED", "true")
    assert "SANDBOX_ENABLED" not in cfg.env_values
    assert env_value(cfg, "SANDBOX_ENABLED", "false") == "false"
    assert env_value(None, "SANDBOX_ENABLED", "false") == "true"
    assert current_env_or_none("SANDBOX_ENABLED") is None


def test_context_window_tokens_warns_on_invalid_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from monkeybot.core.config.snapshot import context_window_tokens

    monkeypatch.chdir(tmp_path)
    path = _write_yaml(tmp_path, "model:\n  context_window: not-a-number\n")
    monkeypatch.delenv("MODEL_CONTEXT_WINDOW", raising=False)
    apply_monkeybot_runtime_env(config_path=path, agent_root=tmp_path)
    cfg = get_config_store().current()
    with caplog.at_level("WARNING"):
        assert context_window_tokens(cfg) == 200_000
    assert "invalid MODEL_CONTEXT_WINDOW" in caplog.text


def test_current_env_uses_snapshot_then_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import current_env

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODEL_NAME", "from-env")
    assert current_env("MODEL_NAME") == "from-env"
    _write_yaml(tmp_path, "model:\n  name: from-yaml\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env()
    assert current_env("MODEL_NAME") == "from-yaml"
    monkeypatch.setenv("MODEL_NAME", "env-after-apply")
    assert current_env("MODEL_NAME") == "from-yaml"


def test_turn_context_keeps_pinned_config_across_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.context import TurnContext
    from monkeybot.core.types.types_tools import ToolDef

    monkeypatch.chdir(tmp_path)
    path = _write_yaml(tmp_path, "model:\n  name: turn-a\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env(config_path=path, agent_root=tmp_path)
    pinned = get_config_store().current()
    ctx = TurnContext(
        thread_id="t1",
        request_id="r1",
        agent_md="# Agent",
        memory_index=[],
        skills=[],
        tools=[ToolDef("run_command", "Run shell", {})],
        user_id=None,
        parent_run_id=None,
        model=pinned.model.name or "gemini-2.5-flash",
        config=pinned,
    )
    path.write_text("model:\n  name: turn-b\n", encoding="utf-8")
    get_config_store().reload(config_path=path, agent_root=tmp_path)
    assert ctx.config is pinned
    assert ctx.config.model.name == "turn-a"
    assert get_config_store().current().model.name == "turn-b"


def test_subagent_settings_included_in_snapshot_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import get_subagent_settings

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\n"
        "subagents:\n  timeout_sec: 30\n  max_turns: 5\n  vertex_google_search: true\n",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    pinned = get_config_store().current()
    assert pinned.subagent_settings.timeout_sec == 30.0
    assert pinned.subagent_settings.max_turns == 5
    assert pinned.subagent_settings.vertex_google_search is True
    assert get_subagent_settings(config=pinned).max_turns == 5

    yaml_path.write_text(
        "model:\n  provider: fake\n"
        "subagents:\n  timeout_sec: 60\n  max_turns: 9\n  vertex_google_search: false\n",
        encoding="utf-8",
    )
    reloaded, diff = get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    assert not diff.noop
    assert "subagents.*" in diff.changed_env_keys
    assert ConfigTier.REBUILD in diff.tiers
    assert reloaded.subagent_settings.max_turns == 9
    assert get_subagent_settings(config=pinned).max_turns == 5
    assert get_subagent_settings(config=reloaded).max_turns == 9


def test_subagent_persona_tools_included_in_snapshot_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.tools.scope import READ_ONLY_TOOLS, ToolScope

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\n"
        "subagents:\n"
        "  personas:\n"
        "    - name: explorer\n"
        "      description: Explore\n"
        "      tools: [read_file, grep]\n",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    pinned = get_config_store().current()
    assert pinned.subagents["explorer"].tool_scope == ToolScope(
        mode="allowlist", allowlist=("read_file", "grep")
    )

    yaml_path.write_text(
        "model:\n  provider: fake\n"
        "subagents:\n"
        "  personas:\n"
        "    - name: explorer\n"
        "      description: Explore\n"
        "      tools: read_only\n",
        encoding="utf-8",
    )
    reloaded, diff = get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    assert not diff.noop
    assert "subagents.*" in diff.changed_env_keys
    assert ConfigTier.REBUILD in diff.tiers
    assert reloaded.subagents["explorer"].tool_scope == READ_ONLY_TOOLS


def test_verifier_included_in_snapshot_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import get_verifier_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\n"
        "verifier:\n  enabled: true\n"
        "  tracker:\n    suspicion_threshold: 5\n"
        "  escalation:\n    max_severity: none\n",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    pinned = get_config_store().current()
    assert pinned.verifier.enabled is True
    assert pinned.verifier.tracker.suspicion_threshold == 5
    assert pinned.verifier.escalation.max_severity == "none"
    assert get_verifier_config(config=pinned).enabled is True

    yaml_path.write_text(
        "model:\n  provider: fake\n"
        "verifier:\n  enabled: true\n"
        "  tracker:\n    suspicion_threshold: 9\n"
        "  escalation:\n    max_severity: nudge\n",
        encoding="utf-8",
    )
    reloaded, diff = get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    assert not diff.noop
    assert "verifier.*" in diff.changed_env_keys
    assert ConfigTier.REBUILD in diff.tiers
    assert reloaded.verifier.tracker.suspicion_threshold == 9
    assert reloaded.verifier.escalation.max_severity == "nudge"
    assert get_verifier_config(config=pinned).tracker.suspicion_threshold == 5
    assert get_verifier_config(config=reloaded).tracker.suspicion_threshold == 9


def test_coding_defaults_and_included_in_snapshot_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import get_coding_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  provider: fake\n")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    off = get_config_store().current()
    assert off.coding.verification_gate.enabled is False
    assert off.coding.diagnostics.enabled is False
    assert off.coding.project_instructions_files == (
        "AGENTS.md",
        "CLAUDE.md",
        ".monkeybot/AGENTS.md",
    )

    yaml_path.write_text(
        "model:\n  provider: fake\n"
        "coding:\n"
        "  verification_gate:\n    enabled: true\n    max_rejections: 2\n"
        "    verify_commands: ['\\bmake verify\\b']\n"
        "  diagnostics:\n"
        "    enabled: true\n"
        "    severities: [error]\n"
        "    max_diagnostics: 10\n"
        "    timeout_s: 2.5\n"
        "    total_timeout_s: 4.0\n"
        "    custom_checkers:\n"
        "      - name: py-check\n"
        "        extensions: ['.py']\n"
        "        command: ['ruff', 'check', '{file}']\n"
        "        parser: ruff_json\n"
        "  project_instructions_files: [AGENTS.md]\n",
        encoding="utf-8",
    )
    reloaded, diff = get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    assert not diff.noop
    assert "coding.*" in diff.changed_env_keys
    assert ConfigTier.REBUILD in diff.tiers
    assert reloaded.coding.verification_gate.enabled is True
    assert reloaded.coding.verification_gate.max_rejections == 2
    assert reloaded.coding.verification_gate.verify_commands == ("\\bmake verify\\b",)
    assert reloaded.coding.diagnostics.enabled is True
    assert reloaded.coding.diagnostics.severities == ("error",)
    assert reloaded.coding.diagnostics.max_diagnostics == 10
    assert reloaded.coding.diagnostics.timeout_s == 2.5
    assert reloaded.coding.diagnostics.total_timeout_s == 4.0
    assert len(reloaded.coding.diagnostics.custom_checkers) == 1
    assert reloaded.coding.diagnostics.custom_checkers[0].name == "py-check"
    assert reloaded.coding.project_instructions_files == ("AGENTS.md",)
    assert get_coding_config(config=off).verification_gate.enabled is False
    assert get_coding_config(config=reloaded).verification_gate.enabled is True
    assert get_coding_config(config=reloaded).diagnostics.enabled is True


@pytest.mark.parametrize(
    "section",
    [
        "coding: yes\n",
        "coding:\n  verification_gate:\n    max_rejections: -1\n",
        "coding:\n  verification_gate:\n    verify_commands: ['(']\n",
        "coding:\n  project_instructions_files: []\n",
        "coding:\n  diagnostics: yes\n",
        "coding:\n  diagnostics:\n    bogus_key: true\n",
        "coding:\n  diagnostics:\n    timeout_s: 0\n",
        "coding:\n  diagnostics:\n    severities: [fatal]\n",
        "coding:\n  diagnostics:\n    custom_checkers:\n      - name: x\n        extensions: ['.py']\n        command: ['echo']\n        parser: nope\n",
    ],
)
def test_invalid_coding_section_falls_back_to_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    section: str,
) -> None:
    from monkeybot.core.config.settings import get_coding_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  provider: fake\n" + section)
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    assert get_config_store().current().coding.verification_gate.enabled is False
    assert "Ignoring invalid coding section" in caplog.text
    with pytest.raises(ConfigError):
        get_coding_config()


def test_retired_coding_enabled_warns_and_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\n"
        "coding:\n  enabled: false\n"
        "  verification_gate:\n    enabled: true\n",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    assert "coding.enabled is retired" in caplog.text
    assert get_config_store().current().coding.verification_gate.enabled is True


def test_verifier_model_inherits_agent_model_when_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import effective_verifier_model, get_verifier_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\n  name: glm-5.3-flash\n"
        "verifier:\n  enabled: true\n"
        "  ledger:\n    enabled: true\n"
        "  judge:\n    enabled: true\n",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    pinned = get_config_store().current()
    assert pinned.verifier.ledger.model is None
    assert pinned.verifier.judge.model is None
    assert effective_verifier_model(pinned, pinned.verifier.ledger.model) == "glm-5.3-flash"
    assert effective_verifier_model(pinned, pinned.verifier.judge.model) == "glm-5.3-flash"
    assert effective_verifier_model(pinned, "explicit-judge") == "explicit-judge"
    assert get_verifier_config(config=pinned).judge.model is None


def test_verifier_model_inherits_agent_default_when_name_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import effective_verifier_model

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\nverifier:\n  enabled: true\n",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    pinned = get_config_store().current()
    assert not (pinned.model.name or "").strip()
    assert effective_verifier_model(pinned, None) == "gemini-2.5-flash"
    assert effective_verifier_model(None, None) == "gemini-2.5-flash"


def test_invalid_verifier_section_does_not_abort_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from monkeybot.core.config.settings import get_verifier_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\nverifier:\n  enabled: 1\n",
    )
    with caplog.at_level("ERROR"):
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    cfg = get_config_store().current()
    assert cfg.verifier.enabled is False
    assert "Ignoring invalid verifier section" in caplog.text
    assert any("verifier:" in w for w in cfg.warnings)
    with pytest.raises(ConfigError, match="verifier.enabled must be true or false"):
        get_verifier_config()

    yaml_path.write_text("model:\n  provider: fake\nverifier:\n  enabled: true\n", encoding="utf-8")
    reloaded, diff = get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    assert reloaded.warnings == ()
    assert diff.warnings == ()


def test_effective_max_turns_uses_pinned_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.runtime.loop_usage import _effective_max_turns

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  max_turns: 7\n")
    monkeypatch.delenv("MAX_TURNS", raising=False)
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    pinned = get_config_store().current()
    (tmp_path / "monkeybot_config" / "monkeybot.yaml").write_text(
        "model:\n  max_turns: 99\n",
        encoding="utf-8",
    )
    get_config_store().reload()
    assert _effective_max_turns(None, pinned) == 7
    assert _effective_max_turns(None, get_config_store().current()) == 99


def test_env_value_or_current_uses_store_when_unpinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import env_value, env_value_or_current

    monkeypatch.chdir(tmp_path)
    path = _write_yaml(tmp_path, "model:\n  name: snap-name\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env(config_path=path, agent_root=tmp_path)
    monkeypatch.setenv("MODEL_NAME", "env-later")
    assert env_value(None, "MODEL_NAME") == "env-later"
    assert env_value_or_current(None, "MODEL_NAME") == "snap-name"
    cfg = get_config_store().current()
    assert env_value_or_current(cfg, "MODEL_NAME") == "snap-name"


def test_legacy_subagents_list_does_not_abort_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "runtime:\n  port: 4444\nsubagents:\n  - name: legacy\n    description: Old shape.\n",
    )
    monkeypatch.delenv("PORT", raising=False)
    with caplog.at_level("WARNING"):
        applied = apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    assert applied == yaml_path
    assert os.environ.get("PORT") == "4444"
    cfg = get_config_store().current()
    assert cfg.subagents == {}
    assert cfg.subagent_settings == SubagentSettings()
    assert "Ignoring invalid subagents section" in caplog.text
    assert "bare list is no longer supported" in caplog.text


def test_duplicate_subagent_names_abort_snapshot_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(
        tmp_path,
        "model:\n  provider: fake\n"
        "subagents:\n  personas:\n"
        "    - name: helper\n      description: first\n"
        "    - name: helper\n      description: SECOND-WINS\n",
    )
    with pytest.raises(ConfigError, match="Duplicate subagent name"):
        apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    with pytest.raises(ConfigError, match="Duplicate subagent name"):
        build_runtime_config(config_path=yaml_path, agent_root=tmp_path)


def test_second_apply_warns_on_ignored_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    first = _write_yaml(tmp_path, "runtime:\n  port: 5555\n")
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = other_dir / "monkeybot.yaml"
    other.write_text("runtime:\n  port: 6666\n", encoding="utf-8")
    monkeypatch.delenv("PORT", raising=False)
    apply_monkeybot_runtime_env(config_path=first, agent_root=tmp_path)
    with caplog.at_level("WARNING"):
        returned = apply_monkeybot_runtime_env(config_path=other, agent_root=other_dir)
    assert returned == first.resolve()
    assert os.environ.get("PORT") == "5555"
    assert "already loaded from" in caplog.text
    assert str(other.resolve()) in caplog.text


def test_env_overlay_invalid_harness_mode_raises() -> None:
    from monkeybot.core.config.realtime_config import realtime_config_from_doc

    with pytest.raises(ConfigError, match="not supported"):
        realtime_config_from_doc({}, {"MONKEYBOT_HARNESS_MODE": "both"})


def test_env_overlay_invalid_audio_format_raises() -> None:
    from monkeybot.core.config.realtime_config import realtime_config_from_doc

    with pytest.raises(ConfigError, match="not supported"):
        realtime_config_from_doc({}, {"MONKEYBOT_REALTIME_AUDIO_INPUT_FORMAT": "mp3"})


def test_context_window_tokens_none_cfg_reads_store_not_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import (
        context_window_tokens,
        current_env,
        overlay_env_values,
    )

    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "model:\n  context_window: 55555\n")
    apply_monkeybot_runtime_env()
    assert os.environ.get("MODEL_CONTEXT_WINDOW") is None
    overlay_env_values({"MODEL_CONTEXT_WINDOW": "99999"})
    assert os.environ.get("MODEL_CONTEXT_WINDOW") is None
    assert current_env("MODEL_CONTEXT_WINDOW") == "99999"
    assert get_config_store().current().model.context_window == "99999"
    assert context_window_tokens() == 99999


def test_current_env_flag_opt_in_and_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import resolve_todo_list_enabled

    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "computer:\n  enabled: true\ntodo_list:\n  enabled: false\n")
    monkeypatch.setenv("MONKEYBOT_TODO_LIST_ENABLED", "true")
    monkeypatch.delenv("MONKEYBOT_COMPUTER_TOOLS", raising=False)
    apply_monkeybot_runtime_env()
    cfg = get_config_store().current()
    assert cfg.tools.computer_enabled == "true"
    assert os.environ.get("MONKEYBOT_COMPUTER_TOOLS") is None
    assert "MONKEYBOT_COMPUTER_TOOLS" not in cfg.env_values
    assert os.environ.get("MONKEYBOT_TODO_LIST_ENABLED") == "true"
    assert "MONKEYBOT_TODO_LIST_ENABLED" not in cfg.env_values
    assert cfg.tools.todo_list_enabled == "false"
    assert resolve_todo_list_enabled(cfg) is False


def test_layout_export_overlays_resolved_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import current_env
    from monkeybot.core.layout import bootstrap_agent_layout

    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "runtime:\n  port: 1\n")
    layout = bootstrap_agent_layout(cwd=tmp_path)
    cfg = get_config_store().current()
    assert current_env("SKILLS_PATH") == str(layout.skills_path)
    assert current_env("AGENT_MD") == str(layout.agent_md_path)
    assert current_env("DB_URL") == layout.db_url
    assert os.environ.get("SKILLS_PATH") is None
    assert os.environ.get("AGENT_MD") is None
    assert cfg.paths.skills_path == str(layout.skills_path)
    assert cfg.paths.agent_md == str(layout.agent_md_path)
    assert cfg.paths.db_url == layout.db_url
    assert cfg.paths.mcp_config == str(layout.mcp_config_path)
    assert cfg.paths.command_allowlist_config == str(layout.command_allowlist_path)
    assert cfg.paths.permission_config == str(layout.permission_config_path)
    assert cfg.paths.approvals_config == str(layout.approvals_path)
    assert cfg.paths.memory_storage_uri == layout.memory_storage_uri
    assert cfg.revision == 1


def test_overlay_env_values_updates_digest_keeps_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import current_env, overlay_env_values

    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "runtime:\n  port: 1\n")
    apply_monkeybot_runtime_env()
    before = get_config_store().current()
    overlay_env_values({"SKILLS_PATH": "/tmp/skills-overlay", "DB_URL": "sqlite:///overlaid"})
    after = get_config_store().current()
    assert after.revision == before.revision == 1
    assert after.digest != before.digest
    assert current_env("SKILLS_PATH") == "/tmp/skills-overlay"
    assert after.paths.skills_path == "/tmp/skills-overlay"
    assert after.paths.db_url == "sqlite:///overlaid"
    assert before.paths.db_url is None


def test_reload_preserves_overlays_and_does_not_flag_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import overlay_env_values

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  name: before\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env()
    overlay_env_values({"DB_URL": "sqlite:///overlaid"})
    store = get_config_store()
    yaml_path.write_text("model:\n  name: after\n", encoding="utf-8")
    reloaded, diff = store.reload()
    assert not diff.noop
    assert reloaded.model.name == "after"
    assert reloaded.env_values["DB_URL"] == "sqlite:///overlaid"
    assert reloaded.paths.db_url == "sqlite:///overlaid"
    assert "DB_URL" not in diff.changed_env_keys
    assert ConfigTier.RESTART not in diff.tiers


def test_reload_reports_db_url_when_file_differs_from_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import overlay_env_values

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "paths:\n  db_url: sqlite:///old.db\n")
    monkeypatch.delenv("DB_URL", raising=False)
    apply_monkeybot_runtime_env()
    store = get_config_store()
    booted = store.current().env_values["DB_URL"]
    overlay_env_values({"DB_URL": booted})
    yaml_path.write_text("paths:\n  db_url: sqlite:///new.db\n", encoding="utf-8")
    reloaded, diff = store.reload()
    assert "DB_URL" in diff.changed_env_keys
    assert ConfigTier.RESTART in diff.tiers
    assert reloaded.env_values["DB_URL"] == booted


def test_commit_mints_revision_under_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  name: first\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env()
    store = get_config_store()
    first = store.current()
    yaml_path.write_text("model:\n  name: second\n", encoding="utf-8")
    prepared_a, diff_a = store.prepare_reload()
    prepared_b, diff_b = store.prepare_reload()
    assert not diff_a.noop and not diff_b.noop
    published_a = store.commit(prepared_a)
    published_b = store.commit(prepared_b)
    assert published_a.revision == first.revision + 1
    assert published_b.revision == first.revision + 2
    assert store.current() is published_b


def test_concurrent_commits_mint_distinct_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  name: first\n")
    monkeypatch.delenv("MODEL_NAME", raising=False)
    apply_monkeybot_runtime_env()
    store = get_config_store()
    first = store.current()
    yaml_path.write_text("model:\n  name: second\n", encoding="utf-8")
    barrier = threading.Barrier(2)
    revisions: list[int] = []

    def worker() -> None:
        cfg, diff = store.prepare_reload()
        assert not diff.noop
        barrier.wait()
        revisions.append(store.commit(cfg).revision)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(revisions) == [first.revision + 1, first.revision + 2]


def test_skills_tree_hash_detects_edits_without_reading_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "SKILL.md").write_text("v1\n", encoding="utf-8")
    _write_yaml(tmp_path, "runtime:\n  log_level: INFO\n")
    apply_monkeybot_runtime_env()
    store = get_config_store()
    first = store.current()
    assert first.paths.skills_digest is not None

    (skills / "SKILL.md").write_text("v2\n", encoding="utf-8")
    reloaded, diff = store.reload()
    assert not diff.noop
    assert "skills" in diff.changed_content
    assert reloaded.paths.skills_digest != first.paths.skills_digest


def test_skills_tree_hash_caps_file_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from monkeybot.core.config import snapshot as snapshot_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(snapshot_mod, "_SKILLS_HASH_MAX_FILES", 3)
    skills = tmp_path / "skills"
    skills.mkdir()
    for i in range(10):
        (skills / f"f{i}.md").write_text(f"{i}\n", encoding="utf-8")
    _write_yaml(tmp_path, "runtime:\n  log_level: INFO\n")
    apply_monkeybot_runtime_env()
    assert get_config_store().current().paths.skills_digest is not None


def test_extra_gcp_pins_are_visible_to_current_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.snapshot import current_env

    monkeypatch.chdir(tmp_path)
    _write_yaml(tmp_path, "runtime:\n  port: 1\n")
    monkeypatch.setenv("GCP_PROJECT_ID", "gcp-pin")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "gcloud-pin")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-east1")
    apply_monkeybot_runtime_env()
    cfg = get_config_store().current()
    assert cfg.env_values["GCP_PROJECT_ID"] == "gcp-pin"
    assert cfg.env_values["GOOGLE_CLOUD_PROJECT"] == "gcloud-pin"
    assert cfg.env_values["GOOGLE_CLOUD_LOCATION"] == "us-east1"
    monkeypatch.setenv("GCP_PROJECT_ID", "later")
    assert current_env("GCP_PROJECT_ID") == "gcp-pin"


def test_apply_reload_env_patch_captures_operator_pins_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.config.snapshot import apply_reload_env_patch, pinned_env_names

    monkeypatch.setenv("PORT", "8080")
    monkeypatch.delenv("MONKEYBOT_COMPUTER_TOOLS", raising=False)
    apply_reload_env_patch({"MONKEYBOT_COMPUTER_TOOLS": "true"})
    names = pinned_env_names()
    assert "PORT" in names
    assert "MONKEYBOT_COMPUTER_TOOLS" in names


def test_restore_reload_pins_preserves_operator_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from monkeybot.core.config.snapshot import (
        apply_reload_env_patch,
        capture_reload_pins,
        restore_reload_pins,
    )

    monkeypatch.setenv("MONKEYBOT_COMPUTER_TOOLS", "from-operator")
    prev = capture_reload_pins(["MONKEYBOT_COMPUTER_TOOLS"])
    apply_reload_env_patch({"MONKEYBOT_COMPUTER_TOOLS": "true"})
    restore_reload_pins(prev)
    assert os.environ.get("MONKEYBOT_COMPUTER_TOOLS") == "from-operator"


def test_wsp_defaults_and_included_in_snapshot_and_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from monkeybot.core.config.settings import get_wsp_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  provider: fake\n")
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    off = get_config_store().current()
    assert off.wsp.enabled is False
    assert off.wsp.python_screen.enabled is False
    assert off.wsp.memory_guard.enabled is False

    yaml_path.write_text(
        "model:\n  provider: fake\nwsp:\n  enabled: true\n  memory_guard:\n    limit_mb: 256\n",
        encoding="utf-8",
    )
    reloaded, diff = get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    assert not diff.noop
    assert "wsp.*" in diff.changed_env_keys
    assert ConfigTier.HOT in diff.tiers
    assert ConfigTier.REBUILD not in diff.tiers
    assert reloaded.wsp.python_screen.enabled is True
    assert reloaded.wsp.memory_guard.limit_mb == 256
    assert get_wsp_config(config=off).enabled is False
    assert get_wsp_config(config=reloaded).enabled is True


@pytest.mark.parametrize(
    "section",
    [
        "wsp: yes\n",
        "wsp:\n  enabled: 1\n",
        "wsp:\n  memory_guard:\n    limit_mb: 1\n",
        "wsp:\n  python_screen:\n    on_unreadable: sometimes\n",
    ],
)
def test_invalid_wsp_section_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    from monkeybot.core.config.settings import get_wsp_config

    monkeypatch.chdir(tmp_path)
    yaml_path = _write_yaml(tmp_path, "model:\n  provider: fake\n" + section)
    with pytest.raises(ConfigError, match="wsp"):
        build_runtime_config(config_path=yaml_path, agent_root=tmp_path)
    with pytest.raises(ConfigError):
        get_wsp_config(str(yaml_path))

    yaml_path.write_text(
        "model:\n  provider: fake\nwsp:\n  enabled: true\n  memory_guard:\n    limit_mb: 256\n",
        encoding="utf-8",
    )
    apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
    yaml_path.write_text("model:\n  provider: fake\n" + section, encoding="utf-8")
    with pytest.raises(ConfigError):
        get_config_store().reload(config_path=yaml_path, agent_root=tmp_path)
    kept = get_config_store().current().wsp
    assert kept.python_screen.enabled is True
    assert kept.memory_guard.limit_mb == 256


def test_config_store_module_has_no_internal_runtime_imports() -> None:
    import ast
    import sys

    store_path = (
        Path(__file__).resolve().parents[4] / "src" / "monkeybot" / "core" / "config" / "store.py"
    )
    tree = ast.parse(store_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top in sys.stdlib_module_names or top == "__future__", node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in sys.stdlib_module_names, alias.name
