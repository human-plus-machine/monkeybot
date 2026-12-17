"""T1-CFG-07: YAML-only modes configuration parsing, anti-escalation validation, and HOT reload diffing."""

from __future__ import annotations

from pathlib import Path

import pytest

from monkeybot.core.config import (
    ENV_MAP,
    ConfigError,
    ConfigTier,
    ModesConfig,
    get_modes_config,
    reset_runtime_env_state_for_tests,
    validate_monkeybot_yaml_doc,
)
from monkeybot.core.config.runtime_env import ENV_SPEC, MODES_DIFF_KEY
from monkeybot.core.config.settings import SubagentConfig, modes_config_from_section
from monkeybot.core.config.snapshot import build_runtime_config, diff_runtime_configs
from monkeybot.core.tools.scope import ALL_TOOLS, READ_ONLY_TOOLS, ToolScope


@pytest.fixture(autouse=True)
def _reset_runtime_config() -> None:
    reset_runtime_env_state_for_tests()
    yield
    reset_runtime_env_state_for_tests()


@pytest.mark.case("T1-CFG-07")
def test_modes_config_parsing_and_subagent_validation() -> None:
    subagents = {
        "explorer": SubagentConfig(
            name="explorer",
            description="Read-only explorer",
            skills=[],
            tool_scope=READ_ONLY_TOOLS,
        ),
        "worker": SubagentConfig(
            name="worker",
            description="Mutating worker",
            skills=[],
            tool_scope=ALL_TOOLS,
        ),
    }
    cfg = modes_config_from_section(
        {
            "default": "agent",
            "definitions": [
                {
                    "name": "agent",
                    "description": "Full mode",
                    "agent_md": "./monkeybot_config/AGENT.md",
                    "allow_task": True,
                },
                {
                    "name": "plan",
                    "description": "Planning mode",
                    "agent_md": "./monkeybot_config/modes/plan.md",
                    "tools": "read_only",
                    "allow_task": True,
                    "allowed_subagents": ["explorer"],
                    "skills": ["architecture", "architecture", "review"],
                    "verification_gate": False,
                },
                {
                    "name": "review",
                    "tools": ["read_file", "glob"],
                    "allow_task": False,
                },
            ],
        },
        subagents=subagents,
    )
    assert cfg.is_active is True
    assert cfg.default == "agent"
    assert cfg.names() == ("agent", "plan", "review")
    plan = cfg.get("plan")
    assert plan is not None
    assert plan.tool_scope == READ_ONLY_TOOLS
    assert plan.allowed_subagents == ("explorer",)
    assert plan.skills == ("architecture", "review")
    assert plan.verification_gate is False
    review = cfg.get("review")
    assert review is not None
    assert review.tool_scope == ToolScope(mode="allowlist", allowlist=("read_file", "glob"))
    assert review.allow_task is False
    assert ModesConfig().is_active is False


@pytest.mark.case("T1-CFG-07")
@pytest.mark.parametrize(
    ("section", "match"),
    [
        (
            {"definitions": [{"name": "BadName"}]},
            "must match",
        ),
        (
            {"definitions": [{"name": "plan"}, {"name": "plan"}]},
            "Duplicate mode name",
        ),
        (
            {"default": "missing", "definitions": [{"name": "agent"}]},
            "unknown mode",
        ),
        (
            {
                "definitions": [
                    {"name": "plan", "tools": "read_only", "allowed_subagents": ["unknown"]}
                ]
            },
            "unknown subagent persona",
        ),
        (
            {
                "definitions": [
                    {"name": "plan", "tools": "read_only", "allowed_subagents": ["worker"]}
                ]
            },
            "cannot allow non-read-only subagent",
        ),
        (
            {"definitions": [{"name": "plan", "verification_gate": "yes"}]},
            "verification_gate must be true or false",
        ),
    ],
)
def test_modes_config_validation_rejects_invalid_definitions(
    section: dict[str, object], match: str
) -> None:
    subagents = {
        "explorer": SubagentConfig("explorer", "ro", [], tool_scope=READ_ONLY_TOOLS),
        "worker": SubagentConfig("worker", "rw", [], tool_scope=ALL_TOOLS),
    }
    with pytest.raises(ConfigError, match=match):
        modes_config_from_section(section, subagents=subagents)


@pytest.mark.case("T1-CFG-07")
def test_modes_yaml_only_snapshot_and_hot_diff(tmp_path: Path) -> None:
    assert not any(section == "modes" for section, _key in ENV_MAP)
    assert all(not path.startswith("modes") for _tier, path in ENV_SPEC.values())

    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir()
    (cfg_dir / "AGENT.md").write_text("# Main\n", encoding="utf-8")
    cfg_path = cfg_dir / "monkeybot.yaml"

    base_yaml = (
        "model:\n  provider: fake\n  name: fake\n"
        "subagents:\n  personas:\n"
        "    - name: explorer\n      description: ro\n      tools: read_only\n"
        "modes:\n  default: agent\n  definitions:\n"
        "    - name: agent\n      description: full\n"
    )
    cfg_path.write_text(base_yaml, encoding="utf-8")
    snap1 = build_runtime_config(config_path=cfg_path, agent_root=tmp_path, revision=1)
    assert snap1.modes.default == "agent"
    assert snap1.modes.names() == ("agent",)
    assert get_modes_config(config=snap1) == snap1.modes

    updated_yaml = (
        base_yaml
        + "    - name: plan\n      tools: read_only\n      allowed_subagents: [explorer]\n"
    )
    cfg_path.write_text(updated_yaml, encoding="utf-8")
    snap2 = build_runtime_config(config_path=cfg_path, agent_root=tmp_path, revision=2)
    diff = diff_runtime_configs(snap1, snap2)
    assert diff.noop is False
    assert MODES_DIFF_KEY in diff.changed_env_keys
    assert "modes" in diff.changed_content
    assert ConfigTier.HOT in diff.tiers

    # validate_monkeybot_yaml_doc rejects escalation on modes too
    with pytest.raises(ConfigError, match="cannot allow non-read-only subagent"):
        validate_monkeybot_yaml_doc(
            {
                "model": {"provider": "fake", "name": "fake"},
                "subagents": {"personas": [{"name": "worker", "description": "rw"}]},
                "modes": {
                    "definitions": [
                        {
                            "name": "plan",
                            "tools": "read_only",
                            "allowed_subagents": ["worker"],
                        }
                    ]
                },
            }
        )
