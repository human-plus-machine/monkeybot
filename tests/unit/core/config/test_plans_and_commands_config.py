"""T1-CFG-08: YAML-only plans, commands, and writable_paths configuration validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from monkeybot.core.config import (
    ENV_MAP,
    ConfigError,
    ConfigTier,
    reset_runtime_env_state_for_tests,
)
from monkeybot.core.config.runtime_env import COMMANDS_DIFF_KEY, ENV_SPEC, PLANS_DIFF_KEY
from monkeybot.core.config.settings import (
    CommandsConfig,
    PlansConfig,
    SubagentConfig,
    commands_config_from_section,
    get_commands_config,
    get_plans_config,
    modes_config_from_section,
    plans_config_from_section,
)
from monkeybot.core.config.snapshot import build_runtime_config, diff_runtime_configs
from monkeybot.core.tools.scope import ALL_TOOLS, ToolScope


@pytest.fixture(autouse=True)
def _reset_runtime_config() -> None:
    reset_runtime_env_state_for_tests()
    yield
    reset_runtime_env_state_for_tests()


@pytest.mark.case("T1-CFG-08")
def test_plans_and_commands_config_parsing(tmp_path: Path) -> None:
    plans = plans_config_from_section(
        {
            "enabled": True,
            "directory": ".monkeybot/plans",
            "inject_active_summary": True,
            "gate_unchecked_on_complete": True,
        }
    )
    assert plans == PlansConfig(
        enabled=True,
        directory=".monkeybot/plans",
        inject_active_summary=True,
        gate_unchecked_on_complete=True,
    )

    modes = modes_config_from_section(
        {
            "default": "plan",
            "definitions": [
                {
                    "name": "plan",
                    "tools": "read_only",
                    "writable_paths": [".monkeybot/plans/**/*.md"],
                    "verification_gate": False,
                },
                {"name": "agent", "description": "Execution"},
            ],
        }
    )
    plan_mode = modes.get("plan")
    assert plan_mode is not None
    assert plan_mode.tool_scope.writable_paths == (".monkeybot/plans/**/*.md",)

    cmds = commands_config_from_section(
        [
            {
                "name": "start-work",
                "description": "Execute active plan",
                "mode": "agent",
                "requires_active_plan": True,
                "prompt": "Execute plan {{active_plan_path}} {{args}}",
            },
            {
                "name": "review",
                "description": "Review branch",
                "prompt": "Review carefully.",
            },
        ],
        modes=modes,
    )
    assert cmds.is_active is True
    assert cmds.names() == ("start-work", "review")
    sw = cmds.get("start-work")
    assert sw is not None
    assert sw.mode == "agent"
    assert sw.requires_active_plan is True

    empty_cfg_path = tmp_path / "monkeybot.yaml"
    empty_cfg_path.write_text("model:\n  provider: fake\n  name: fake\n", encoding="utf-8")
    empty_snap = build_runtime_config(config_path=empty_cfg_path, agent_root=tmp_path, revision=1)
    assert get_plans_config(config=empty_snap) == PlansConfig()
    assert get_commands_config(config=empty_snap) == CommandsConfig()


@pytest.mark.case("T1-CFG-08")
def test_plans_commands_and_writable_paths_validation_errors() -> None:
    modes = modes_config_from_section(
        {
            "default": "plan",
            "definitions": [{"name": "plan"}, {"name": "agent"}],
        }
    )

    # Reserved slash collision
    for reserved in ("help", "mode", "plans", "new", "clear", "status"):
        with pytest.raises(ConfigError, match="collides with a built-in slash command"):
            commands_config_from_section(
                [{"name": reserved, "description": "x", "prompt": "hi"}],
                modes=modes,
            )

    # Bad command name
    with pytest.raises(ConfigError):
        commands_config_from_section(
            [{"name": "bad name", "description": "x", "prompt": "hi"}],
            modes=modes,
        )

    # Missing prompt
    with pytest.raises(ConfigError, match="prompt"):
        commands_config_from_section(
            [{"name": "review", "description": "x", "prompt": "   "}],
            modes=modes,
        )

    # Unknown mode reference
    with pytest.raises(ConfigError, match="unknown mode"):
        commands_config_from_section(
            [{"name": "start-work", "description": "x", "mode": "nope", "prompt": "go"}],
            modes=modes,
        )

    # Plan directory traversal / absolute rejected
    for bad_dir in ("../outside", "/abs/plans", "~/plans"):
        with pytest.raises(ConfigError):
            plans_config_from_section({"enabled": True, "directory": bad_dir})

    # Writable path traversal / absolute rejected
    with pytest.raises(ConfigError):
        modes_config_from_section(
            {
                "default": "plan",
                "definitions": [
                    {
                        "name": "plan",
                        "tools": "read_only",
                        "writable_paths": ["../escape.md"],
                    }
                ],
            }
        )

    # Anti-escalation: read_only mode with allow_task cannot delegate to subagent with writable_paths
    with pytest.raises(ConfigError, match="cannot allow non-read-only subagent"):
        modes_config_from_section(
            {
                "default": "plan",
                "definitions": [
                    {
                        "name": "plan",
                        "tools": "read_only",
                        "allow_task": True,
                        "allowed_subagents": ["scoped"],
                    }
                ],
            },
            subagents={
                "scoped": SubagentConfig(
                    name="scoped",
                    description="Writable subagent",
                    skills=[],
                    tool_scope=ToolScope(
                        mode="read_only", writable_paths=(".monkeybot/plans/**/*.md",)
                    ),
                ),
                "worker": SubagentConfig(
                    name="worker",
                    description="Full",
                    skills=[],
                    tool_scope=ALL_TOOLS,
                ),
            },
        )


@pytest.mark.case("T1-CFG-08")
def test_plans_and_commands_diff_tiers_and_zero_env_vars(tmp_path: Path) -> None:
    assert not any(section in {"plans", "commands"} for section, _key in ENV_MAP)
    assert all(
        not (path.startswith("plans") or path.startswith("commands"))
        for _tier, path in ENV_SPEC.values()
    )

    cfg_path = tmp_path / "monkeybot.yaml"
    cfg_path.write_text(
        "model:\n  provider: fake\n  name: fake\n"
        "plans:\n  enabled: false\n"
        "commands:\n  - name: review\n    prompt: v1\n",
        encoding="utf-8",
    )
    snap1 = build_runtime_config(config_path=cfg_path, agent_root=tmp_path, revision=1)

    # Commands change is HOT
    cfg_path.write_text(
        "model:\n  provider: fake\n  name: fake\n"
        "plans:\n  enabled: false\n"
        "commands:\n  - name: review\n    prompt: v2\n",
        encoding="utf-8",
    )
    snap2 = build_runtime_config(config_path=cfg_path, agent_root=tmp_path, revision=2)
    diff_hot = diff_runtime_configs(snap1, snap2)
    assert COMMANDS_DIFF_KEY in diff_hot.changed_env_keys
    assert ConfigTier.HOT in diff_hot.tiers
    assert ConfigTier.REBUILD not in diff_hot.tiers

    # Plans change is REBUILD
    cfg_path.write_text(
        "model:\n  provider: fake\n  name: fake\n"
        "plans:\n  enabled: true\n  directory: .monkeybot/plans\n"
        "commands:\n  - name: review\n    prompt: v2\n",
        encoding="utf-8",
    )
    snap3 = build_runtime_config(config_path=cfg_path, agent_root=tmp_path, revision=3)
    diff_rebuild = diff_runtime_configs(snap2, snap3)
    assert PLANS_DIFF_KEY in diff_rebuild.changed_env_keys
    assert ConfigTier.REBUILD in diff_rebuild.tiers
