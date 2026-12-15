"""Tests for the YAML-only ``wsp:`` section (pieces ported from wsp_harness)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from monkeybot.core.config.runtime_env import ENV_MAP, ENV_SPEC
from monkeybot.core.config.settings import (
    DEFAULT_WSP_DENY_CALLS,
    ConfigError,
    get_wsp_config,
    wsp_config_from_section,
)


def _write_config(tmp_path: Path, yaml_text: str) -> Path:
    cfg_dir = tmp_path / "monkeybot_config"
    cfg_dir.mkdir(parents=True)
    path = cfg_dir / "monkeybot.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    return path


def test_defaults_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path, "model:\n  provider: gemini\n  name: test\n")
    cfg = get_wsp_config()
    assert cfg.enabled is False
    assert cfg.python_screen.enabled is False
    assert cfg.python_screen.on_unreadable == "deny"
    assert cfg.python_screen.deny_calls == DEFAULT_WSP_DENY_CALLS
    assert cfg.python_screen.deny_imports == ()
    assert cfg.memory_guard.enabled is False
    assert cfg.memory_guard.limit_mb == 4096
    assert cfg.memory_guard.poll_seconds == 2.0


def test_reads_nested_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _write_config(
        tmp_path,
        "wsp:\n"
        "  enabled: true\n"
        "  python_screen:\n"
        "    on_unreadable: allow\n"
        "    max_script_bytes: 4096\n"
        "    deny_calls: [os.system, 'subprocess.*']\n"
        "    deny_imports: [ctypes]\n"
        "  memory_guard:\n"
        "    limit_mb: 512\n"
        "    poll_seconds: 0.5\n",
    )
    cfg = get_wsp_config()
    assert cfg.python_screen.enabled is True
    assert cfg.python_screen.on_unreadable == "allow"
    assert cfg.python_screen.max_script_bytes == 4096
    assert cfg.python_screen.deny_calls == ("os.system", "subprocess.*")
    assert cfg.python_screen.deny_imports == ("ctypes",)
    assert cfg.memory_guard.enabled is True
    assert cfg.memory_guard.limit_mb == 512
    assert cfg.memory_guard.poll_seconds == 0.5


def test_parent_enabled_turns_on_omitted_nested_flags() -> None:
    cfg = wsp_config_from_section({"enabled": True})
    assert cfg.python_screen.enabled is True
    assert cfg.memory_guard.enabled is True


def test_nested_opt_out_survives_parent_on() -> None:
    cfg = wsp_config_from_section({"enabled": True, "memory_guard": {"enabled": False}})
    assert cfg.python_screen.enabled is True
    assert cfg.memory_guard.enabled is False


def test_nested_on_without_parent() -> None:
    cfg = wsp_config_from_section({"python_screen": {"enabled": True}})
    assert cfg.enabled is False
    assert cfg.python_screen.enabled is True
    assert cfg.memory_guard.enabled is False


def test_empty_deny_calls_list_is_allowed() -> None:
    cfg = wsp_config_from_section({"python_screen": {"deny_calls": []}})
    assert cfg.python_screen.deny_calls == ()


@pytest.mark.parametrize(
    ("section", "match"),
    [
        ({"enabled": "yes"}, "wsp.enabled must be true or false"),
        ({"python_screen": "on"}, "wsp.python_screen must be a mapping"),
        ({"python_screen": {"on_unreadable": "maybe"}}, "on_unreadable must be one of"),
        ({"python_screen": {"max_script_bytes": 10}}, "max_script_bytes must be >= 1024"),
        ({"python_screen": {"deny_calls": "os.system"}}, "deny_calls must be a list"),
        ({"python_screen": {"deny_calls": ["os system"]}}, r"deny_calls\[0\] must be a dotted"),
        ({"python_screen": {"deny_imports": ["*"]}}, r"deny_imports\[0\] must be a dotted"),
        ({"python_screen": {"deny_imports": ["ctypes.*"]}}, r"deny_imports\[0\] must be a module"),
        ({"memory_guard": {"limit_mb": 10}}, "limit_mb must be >= 64"),
        ({"memory_guard": {"limit_mb": True}}, "limit_mb must be an integer"),
        ({"memory_guard": {"poll_seconds": 0.1}}, "poll_seconds must be >= 0.5"),
        ({"memory_guard": {"poll_seconds": float("nan")}}, "poll_seconds must be a finite"),
        ({"memory_guard": {"poll_seconds": float("inf")}}, "poll_seconds must be a finite"),
    ],
)
def test_rejects_invalid_values(section: dict[str, Any], match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        wsp_config_from_section(section)


def test_not_mapped_to_env() -> None:
    assert not any(section == "wsp" for section, _ in ENV_MAP)
    assert not any(name.startswith("MONKEYBOT_WSP") for name in ENV_SPEC)
