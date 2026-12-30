"""Tests for CLI scaffolding (``monkeybot_cli.scaffold``)."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
import yaml

from monkeybot_cli.compat import COMPATIBLE_CORE_RANGE
from monkeybot_cli.scaffold import (
    monkeybot_dep_for_provider,
    run_new,
    run_refresh,
    write_agent_pyproject,
)


def test_run_new_creates_bundle(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False)
    cfg = tmp_path / "monkeybot_config"
    assert (cfg / "monkeybot.yaml").is_file()
    assert (cfg / "monkeybot.example.yaml").is_file()
    assert "image: python:3.12" in (cfg / "monkeybot.example.yaml").read_text(encoding="utf-8")
    assert (cfg / "mcp.json").read_text(encoding="utf-8").strip().startswith("{")
    assert (cfg / "command_allowlist.yaml").is_file()
    assert (cfg / "permissions.yaml").is_file()
    assert (cfg / "AGENT.md").is_file()
    assert (cfg / "otel-collector.example.yaml").is_file()
    assert not (cfg / "env.example").exists()
    assert (tmp_path / ".env.example").is_file()
    assert (tmp_path / "memory" / "mempalace" / "identity.txt").is_file()
    assert (tmp_path / "skills").is_dir()
    assert not (tmp_path / "skills" / "browser").exists()
    assert not (tmp_path / "skills" / "image-generator").exists()
    assert not (tmp_path / "skills" / "loop").exists()
    assert (tmp_path / "skills" / "goal" / "SKILL.md").is_file()
    assert (tmp_path / "skills" / "reframe" / "SKILL.md").is_file()
    assert (tmp_path / "skills" / "sharpen" / "SKILL.md").is_file()
    assert "disable-model-invocation: true" in (
        tmp_path / "skills" / "reframe" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "disable-model-invocation: true" in (
        tmp_path / "skills" / "sharpen" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert (tmp_path / "workspace" / ".gitkeep").is_file()
    assert (tmp_path / "workspace" / "browser" / "playbooks").is_dir()
    assert (tmp_path / "workspace" / "generated-media" / "images").is_dir()
    assert (tmp_path / "workspace" / "generated-media" / "video").is_dir()
    assert not (tmp_path / "workspace" / "skills").exists()
    assert (tmp_path / "Dockerfile").is_file()
    assert (tmp_path / ".dockerignore").is_file()
    assert (cfg / "opensandbox.docker.toml").is_file()
    yaml_text = (cfg / "monkeybot.yaml").read_text(encoding="utf-8")
    assert "localhost:18080" in yaml_text
    assert "Opt-in: requires Docker Desktop" in yaml_text
    assert "  enabled: false\n  # Keep off the gateway port" in yaml_text
    assert "read_max_lines: 5000" in yaml_text
    assert "2000 lines" in yaml_text
    assert "read_default_lines, spill_min_chars, spill_read_max_lines" in yaml_text
    assert "drives soft-spill / read_file char budgets" in yaml_text
    mcp = (cfg / "mcp.json").read_text(encoding="utf-8")
    assert '"browser"' in mcp and '"enabled": true' in mcp
    pyproject = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert f"monkeybot[gemini,sandbox,web-search,memory]{COMPATIBLE_CORE_RANGE}" in pyproject
    assert '"monkeybot-browser-mcp>=0.2.0,<1"' in pyproject
    assert "[tool.uv]\npackage = false" in pyproject
    assert 'override-dependencies = ["pillow>=13"]' in pyproject
    assert "[tool.uv.sources]" not in pyproject


def test_run_new_skips_existing(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False)
    mtime = (tmp_path / "monkeybot_config" / "AGENT.md").stat().st_mtime_ns
    run_new(dest=tmp_path, force=False)
    assert (tmp_path / "monkeybot_config" / "AGENT.md").stat().st_mtime_ns == mtime


def test_run_new_force_overwrites(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False)
    p = tmp_path / "monkeybot_config" / "AGENT.md"
    p.write_text("custom\n", encoding="utf-8")
    run_new(dest=tmp_path, force=True)
    text = p.read_text(encoding="utf-8")
    assert "Making files and code changes" in text
    assert "custom" not in text


def test_write_agent_pyproject_maps_provider_extra(tmp_path: Path) -> None:
    dest = tmp_path / "My Cool Bot"
    dest.mkdir()
    status = write_agent_pyproject(dest, provider="anthropic", force=False)
    assert status == "created"
    text = (dest / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "my-cool-bot"' in text
    assert f'"monkeybot[claude,sandbox,web-search,memory]{COMPATIBLE_CORE_RANGE}"' in text
    assert "[tool.uv.sources]" not in text


def test_write_agent_pyproject_merges_feature_extras(tmp_path: Path) -> None:
    write_agent_pyproject(
        tmp_path,
        provider="openai",
        extras=["postgres", "sandbox", "observability"],
        force=False,
    )
    text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert (
        f'"monkeybot[openai,sandbox,web-search,memory,postgres,observability]{COMPATIBLE_CORE_RANGE}"'
        in text
    )


def test_write_agent_pyproject_fake_includes_sandbox(tmp_path: Path) -> None:
    status = write_agent_pyproject(tmp_path, provider="fake", force=False)
    assert status == "created"
    text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert f'"monkeybot[sandbox,web-search,memory]{COMPATIBLE_CORE_RANGE}"' in text


def test_write_agent_pyproject_fake_with_features(tmp_path: Path) -> None:
    write_agent_pyproject(tmp_path, provider="fake", extras=["postgres"], force=False)
    text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert f'"monkeybot[sandbox,web-search,memory,postgres]{COMPATIBLE_CORE_RANGE}"' in text


def test_write_agent_pyproject_skips_without_force(tmp_path: Path) -> None:
    write_agent_pyproject(tmp_path, provider="openai", force=False)
    (tmp_path / "pyproject.toml").write_text("custom\n", encoding="utf-8")
    assert write_agent_pyproject(tmp_path, provider="openai", force=False) == "skipped"
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == "custom\n"


def test_write_agent_pyproject_force_overwrites(tmp_path: Path) -> None:
    write_agent_pyproject(tmp_path, provider="openai", force=False)
    status = write_agent_pyproject(tmp_path, provider="aws_bedrock", force=True)
    assert status == "overwritten"
    text = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert f'"monkeybot[bedrock,sandbox,web-search,memory]{COMPATIBLE_CORE_RANGE}"' in text


def test_run_refresh_adds_template_commands_and_keeps_extras(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False)
    allow = tmp_path / "monkeybot_config" / "command_allowlist.yaml"
    allow.write_text(
        "allowed_commands:\n"
        "  - cat\n"
        "  - bash\n"
        "  - officecli\n"
        "allowed_path_prefixes:\n"
        "  - ./skills/\n"
        "  - ./custom-data/\n"
        "deny_patterns:\n"
        '  - "^sudo\\\\s+"\n'
        '  - "my-custom-deny"\n',
        encoding="utf-8",
    )
    agent_md = tmp_path / "monkeybot_config" / "AGENT.md"
    agent_md.write_text("custom persona\n", encoding="utf-8")
    mcp = tmp_path / "monkeybot_config" / "mcp.json"
    mcp.write_text('{"mcpServers": {"mine": {}}}\n', encoding="utf-8")
    yaml_path = tmp_path / "monkeybot_config" / "monkeybot.yaml"
    doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    doc.pop("memory", None)
    yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    goal_skill = tmp_path / "skills" / "goal" / "SKILL.md"
    goal_skill.unlink()

    report = run_refresh(dest=tmp_path)
    text = allow.read_text(encoding="utf-8")
    assert "- mempalace\n" in text
    assert "officecli" in text
    assert "./custom-data/" in text
    assert "- ./tests/\n" not in text  # create-only prefixes are not re-added by refresh
    assert "- ./\n" not in text  # the whole workspace is never allowed by default
    assert "../memory/mempalace/" in text
    assert "my-custom-deny" in text
    assert agent_md.read_text(encoding="utf-8") == "custom persona\n"
    assert '"mine"' in mcp.read_text(encoding="utf-8")
    refreshed_yaml = yaml_path.read_text(encoding="utf-8")
    assert "enabled: true" in refreshed_yaml
    assert "custom persona" not in refreshed_yaml
    assert goal_skill.is_file()
    joined = "\n".join(report)
    assert "command_allowlist.yaml: updated" in joined
    assert "monkeybot.yaml: updated" in joined


def test_run_refresh_skips_custom_permissions_and_model(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False, provider="nvidia", model="keep-me")
    perms = tmp_path / "monkeybot_config" / "permissions.yaml"
    perms.write_text(
        "default: deny\nrules:\n  - tool: '*'\n    pattern: '*'\n    effect: deny\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "monkeybot_config" / "monkeybot.yaml"
    before = yaml_path.read_text(encoding="utf-8")

    report = run_refresh(dest=tmp_path)
    assert perms.read_text(encoding="utf-8").startswith("default: deny")
    after = yaml_path.read_text(encoding="utf-8")
    assert "keep-me" in after
    assert after == before or "keep-me" in after
    assert "permissions.yaml: skipped (customized)" in "\n".join(report)


def test_run_refresh_requires_existing_agent(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="not a scaffolded agent"):
        run_refresh(dest=tmp_path)


def test_monkeybot_dep_for_provider_aliases() -> None:
    assert monkeybot_dep_for_provider("openai") == f"monkeybot[openai]{COMPATIBLE_CORE_RANGE}"
    assert monkeybot_dep_for_provider("anthropic") == f"monkeybot[claude]{COMPATIBLE_CORE_RANGE}"
    assert monkeybot_dep_for_provider("aws_bedrock") == f"monkeybot[bedrock]{COMPATIBLE_CORE_RANGE}"
    assert monkeybot_dep_for_provider(None) == f"monkeybot[gemini]{COMPATIBLE_CORE_RANGE}"
    assert monkeybot_dep_for_provider("fake") == f"monkeybot{COMPATIBLE_CORE_RANGE}"


def test_monkeybot_requirement_dedupes_provider_in_extras() -> None:
    from monkeybot_cli.scaffold import monkeybot_requirement

    dep = monkeybot_requirement(provider="openai", extras=["openai", "postgres"])
    assert dep == f"monkeybot[openai,postgres]{COMPATIBLE_CORE_RANGE}"


def test_refresh_allowlist_does_not_emit_yaml_document_end(tmp_path: Path) -> None:
    from monkeybot_cli.scaffold import refresh_command_allowlist

    cfg = tmp_path / "monkeybot_config"
    cfg.mkdir()
    (cfg / "command_allowlist.yaml").write_text(
        "allowed_commands:\n  - officecli\n",
        encoding="utf-8",
    )
    refresh_command_allowlist(cfg)
    text = (cfg / "command_allowlist.yaml").read_text(encoding="utf-8")
    assert "..." not in text
    assert "officecli" in text


def test_new_scaffold_allows_tests_and_src_prefixes(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False)
    text = (tmp_path / "monkeybot_config" / "command_allowlist.yaml").read_text(encoding="utf-8")
    prefixes = yaml.safe_load(text)["allowed_path_prefixes"]
    assert "./tests/" in prefixes and "./src/" in prefixes
    assert "./" not in prefixes


def _permission_effect(path: Path, line: str) -> str:
    from monkeybot.core.tools.permission import evaluate, load_permissions

    ruleset = load_permissions(path)
    rule = evaluate("run_command", line, ruleset.rules)
    return rule.effect if rule is not None else ruleset.default


def _command_denied(path: Path, args: dict[str, object]) -> bool:
    import re

    from monkeybot.core.tools.inspector import (
        load_command_tier_policy,
        norm_run_command_line,
        shell_script_segments,
    )

    policy = load_command_tier_policy(path)
    lines = [norm_run_command_line(args) or "", *shell_script_segments(args)]
    regexes = [re.compile(pattern, re.IGNORECASE) for pattern in policy.deny_patterns]
    return any(rx.search(line) for rx in regexes for line in lines if line)


# --- coding template ---


def test_default_template_is_unchanged_by_the_coding_template(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False, template="default")
    cfg = tmp_path / "monkeybot_config"
    assert "Making files and code changes" in (cfg / "AGENT.md").read_text(encoding="utf-8")
    doc = yaml.safe_load((cfg / "monkeybot.yaml").read_text(encoding="utf-8"))
    assert "coding" not in doc
    assert doc["model"]["context_window"] == 1000000
    allow = yaml.safe_load((cfg / "command_allowlist.yaml").read_text(encoding="utf-8"))
    assert "pytest" not in allow["allowed_commands"]
    assert "./" not in allow["allowed_path_prefixes"]
    perms = yaml.safe_load((cfg / "permissions.yaml").read_text(encoding="utf-8"))
    assert not perms.get("rules")
    assert not (cfg / "modes").exists()
    assert not (cfg / "agents").exists()
    assert not (tmp_path / "workspace" / ".monkeybot").exists()
    assert "modes" not in doc
    assert "plans" not in doc
    assert "commands" not in doc
    assert not (doc.get("subagents") or {}).get("personas")


def test_coding_template_installs_overlay_files(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False, template="coding")
    cfg = tmp_path / "monkeybot_config"
    agent_md = (cfg / "AGENT.md").read_text(encoding="utf-8")
    assert "Explore before editing" in agent_md and "verified by running" in agent_md
    assert "# Routing & delegation" in agent_md and "/plan" in agent_md
    assert "Making files and code changes" not in agent_md

    allow = yaml.safe_load((cfg / "command_allowlist.yaml").read_text(encoding="utf-8"))
    for binary in (
        "pytest",
        "uv",
        "node",
        "npm",
        "pnpm",
        "yarn",
        "npx",
        "make",
        "cargo",
        "go",
        "ruff",
        "mypy",
        "tsc",
        "sed",
        "awk",
        "find",
        "head",
        "tail",
        "wc",
        "diff",
    ):
        assert binary in allow["allowed_commands"], binary
    assert "./" in allow["allowed_path_prefixes"]
    assert any("pip" in p and "install" in p for p in allow["deny_patterns"])  # install deny kept

    # The overrides file itself is a template input, never copied into the agent.
    assert not (cfg / "monkeybot.overrides.yaml").exists()
    assert _permission_effect(cfg / "permissions.yaml", "git commit -m msg") == "allow"
    assert _permission_effect(cfg / "permissions.yaml", "git push") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "git push origin main") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "git commit -m msg && git push") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "bash -c 'git push origin'") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "git reset --hard") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "git reset --hard HEAD") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "git clean -fd") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "npx eslint") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "bash -c 'npx eslint'") == "ask"
    assert _permission_effect(cfg / "permissions.yaml", "rm -rf dist") == "deny"
    assert _permission_effect(cfg / "permissions.yaml", "pytest -q") == "allow"

    expected_mode_markers = {
        "plan.md": (
            ".monkeybot/plans/<slug>.md",
            "/start",
            "Reframe",
            "Sharpen",
            "Technical Framing & Key Decisions",
        ),
        "execute.md": ("- [x]", "reviewer"),
    }
    for name, markers in expected_mode_markers.items():
        text = (cfg / "modes" / name).read_text(encoding="utf-8")
        assert not text.startswith("# Placeholder")
        assert "has not been written yet" not in text
        for marker in markers:
            assert marker in text, (name, marker)

    expected_agent_markers = {
        "explorer.md": ("read-only", "path:line"),
        "researcher.md": ("web_search", "Sources"),
        "worker.md": ("DONE", "Verification"),
        "reviewer.md": ("PASS", "NEEDS_CHANGES"),
        "security.md": ("PASS", "BLOCK"),
    }
    for name, markers in expected_agent_markers.items():
        text = (cfg / "agents" / name).read_text(encoding="utf-8")
        assert not text.startswith("# Placeholder")
        assert "has not been written yet" not in text
        for marker in markers:
            assert marker in text, (name, marker)
    assert (tmp_path / "workspace" / ".monkeybot" / "plans" / ".gitkeep").is_file()

    mode_md = cfg / "modes" / "plan.md"
    mode_md.write_text("kept\n", encoding="utf-8")
    run_new(dest=tmp_path, force=False, template="coding")
    assert mode_md.read_text(encoding="utf-8") == "kept\n"
    run_new(dest=tmp_path, force=True, template="coding")
    assert ".monkeybot/plans/<slug>.md" in mode_md.read_text(encoding="utf-8")


def test_coding_template_merges_overrides_into_active_config(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False, template="coding", provider="anthropic", model="claude-x")
    doc = yaml.safe_load(
        (tmp_path / "monkeybot_config" / "monkeybot.yaml").read_text(encoding="utf-8")
    )
    assert doc["coding"] == {
        "verification_gate": {"enabled": True},
        "diagnostics": {"enabled": True},
    }
    assert doc["verifier"]["enabled"] is True
    assert doc["verifier"]["ledger"]["enabled"] is True
    assert doc["verifier"]["tracker"]["enabled"] is True
    assert doc["verifier"]["judge"]["enabled"] is False
    assert doc["verifier"]["escalation"]["max_severity"] == "nudge"
    assert doc["runtime"]["transcript_enabled"] is True
    assert doc["model"]["context_window"] == 200000
    assert doc["model"]["max_turns"] == 100
    # --provider/--model still win over the template, and unrelated keys survive the merge.
    assert doc["model"]["provider"] == "anthropic" and doc["model"]["name"] == "claude-x"
    assert doc["paths"]["workspace_root"] == "./workspace"
    assert doc["runtime"]["port"] == 8080
    assert doc["plans"]["enabled"] is True
    assert doc["plans"]["directory"] == ".monkeybot/plans"
    assert doc["plans"]["gate_unchecked_on_complete"] is True
    assert doc["modes"]["default"] == "default"
    assert [item["name"] for item in doc["modes"]["definitions"]] == ["default", "plan", "execute"]
    plan_mode = doc["modes"]["definitions"][1]
    assert plan_mode["tools"] == "read_only"
    assert plan_mode["writable_paths"] == [".monkeybot/plans/*.md"]
    assert plan_mode["allowed_subagents"] == ["explorer", "researcher"]
    assert plan_mode["verification_gate"] is False
    assert doc["modes"]["definitions"][2]["verification_gate"] is True
    personas = {item["name"]: item for item in doc["subagents"]["personas"]}
    assert set(personas) == {"explorer", "researcher", "worker", "reviewer", "security"}
    assert personas["explorer"]["tools"] == "read_only"
    assert personas["researcher"]["tools"] == "read_only"
    assert personas["reviewer"]["tools"] == "read_only"
    assert personas["security"]["tools"] == "read_only"
    assert "tools" not in personas["worker"]
    assert [item["name"] for item in doc["commands"]] == ["plan", "start", "review", "audit"]
    assert doc["commands"][1]["mode"] == "execute"
    assert doc["commands"][1]["requires_active_plan"] is True
    assert "{{active_plan_path}}" in doc["commands"][1]["prompt"]


def test_coding_template_config_is_accepted_by_the_core_loader(tmp_path: Path) -> None:
    from monkeybot.core.config.settings import (
        get_coding_config,
        get_commands_config,
        get_modes_config,
        get_plans_config,
        get_subagent_registry,
        get_verifier_config,
    )
    from monkeybot.core.layout import resolve_agent_path

    from monkeybot_cli.commands.validate import run_validate

    run_new(dest=tmp_path, force=False, template="coding", provider="fake", model="fake")
    cfg_path = str(tmp_path / "monkeybot_config" / "monkeybot.yaml")
    coding = get_coding_config(cfg_path)
    assert coding.verification_gate.enabled
    assert coding.diagnostics.enabled
    verifier = get_verifier_config(cfg_path)
    assert verifier.enabled and verifier.tracker.enabled and not verifier.judge.enabled
    modes = get_modes_config(cfg_path)
    assert modes.names() == ("default", "plan", "execute")
    loaded_plan_mode = modes.get("plan")
    assert loaded_plan_mode is not None and loaded_plan_mode.tool_scope.mode == "read_only"
    plans = get_plans_config(cfg_path)
    assert plans.enabled and plans.directory == ".monkeybot/plans"
    commands = get_commands_config(cfg_path)
    assert commands.names() == ("plan", "start", "review", "audit")
    registry = get_subagent_registry(cfg_path)
    assert registry["explorer"].tool_scope.mode == "read_only"
    assert registry["worker"].tool_scope.mode == "all"
    for mode in modes.definitions:
        if mode.agent_md:
            assert resolve_agent_path(mode.agent_md, tmp_path).is_file()
    for persona in registry.values():
        if persona.agent_md:
            assert resolve_agent_path(persona.agent_md, tmp_path).is_file()
    code = run_validate(
        argparse.Namespace(
            json=False,
            config=cfg_path,
            cwd=str(tmp_path),
            check_mcp=False,
        )
    )
    assert code == 0


def test_coding_template_command_allowlist_loads_and_blocks_find_delete(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False, template="coding")
    policy_path = tmp_path / "monkeybot_config" / "command_allowlist.yaml"
    assert _command_denied(policy_path, {"argv": ["find", ".", "-name", "*.pyc", "-delete"]})
    assert not _command_denied(policy_path, {"argv": ["find", "src", "-name", "*.py"]})
    assert _command_denied(policy_path, {"argv": ["npm", "install", "left-pad"]})
    assert _command_denied(policy_path, {"argv": ["bash", "-c", "rm notes.txt"]})
    assert _command_denied(policy_path, {"argv": ["bash", "-c", "rm -rf dist"]})
    assert not _command_denied(
        policy_path, {"argv": ["bash", "-c", "git commit -m 'rm the helper'"]}
    )
    assert not _command_denied(policy_path, {"argv": ["yarn", "test"]})
    assert _command_denied(policy_path, {"argv": ["yarn", "install"]})


def test_coding_template_does_not_retemplate_an_existing_config(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False)
    run_new(
        dest=tmp_path,
        force=False,
        template="coding",
        provider="anthropic",
        model="claude-x",
    )
    cfg = tmp_path / "monkeybot_config"
    doc = yaml.safe_load((cfg / "monkeybot.yaml").read_text(encoding="utf-8"))
    # Existing live config is never re-templated without --force, but an explicit
    # provider/model on a later `new` still updates those fields.
    assert "coding" not in doc
    assert doc["model"]["provider"] == "anthropic"
    assert doc["model"]["name"] == "claude-x"
    run_new(dest=tmp_path, force=True, template="coding")
    doc = yaml.safe_load((cfg / "monkeybot.yaml").read_text(encoding="utf-8"))
    assert doc["coding"]["verification_gate"]["enabled"] is True


def test_unknown_template_is_rejected_before_writing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown template 'bogus'"):
        run_new(dest=tmp_path, force=False, template="bogus")
    assert not (tmp_path / "monkeybot_config").exists()


def test_refresh_keeps_coding_toolchain_entries(tmp_path: Path) -> None:
    run_new(dest=tmp_path, force=False, template="coding")
    run_refresh(dest=tmp_path)
    allow = yaml.safe_load(
        (tmp_path / "monkeybot_config" / "command_allowlist.yaml").read_text(encoding="utf-8")
    )
    assert "pytest" in allow["allowed_commands"] and "yarn" in allow["allowed_commands"]
    assert "./" in allow["allowed_path_prefixes"]
    policy_path = tmp_path / "monkeybot_config" / "command_allowlist.yaml"
    assert _command_denied(policy_path, {"argv": ["bash", "-c", "rm notes.txt"]})
    assert _command_denied(policy_path, {"argv": ["find", ".", "-delete"]})
    assert (
        _permission_effect(tmp_path / "monkeybot_config" / "permissions.yaml", "git push") == "ask"
    )
    doc = yaml.safe_load(
        (tmp_path / "monkeybot_config" / "monkeybot.yaml").read_text(encoding="utf-8")
    )
    assert doc["coding"]["verification_gate"]["enabled"] is True
