from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from monkeybot.core.config import (
    ConfigError,
    CustomMemoryFolder,
    SubagentConfig,
    apply_monkeybot_runtime_env,
    auto_schema_enabled_from_config,
    get_provider_config,
    get_realtime_config,
    get_subagent_configs,
    get_subagent_registry,
    get_subagent_settings,
    get_verifier_config,
    normalize_model_provider,
    reset_runtime_env_state_for_tests,
    subagent_vertex_google_search_from_config,
    transcript_enabled_from_config,
    validate_monkeybot_yaml_doc,
    validate_provider_env,
    vertex_google_search_enabled_from_config,
)
from monkeybot.core.config.runtime_env import (
    ENV_MAP,
    ENV_SPEC,
    RETIRED_TOOLS_KEYS,
    YAML_ONLY_ENV_KEYS,
    ConfigTier,
    warn_retired_sections,
    warn_retired_tools_keys,
)
from monkeybot.core.config.settings import ollama_options_from_config
from monkeybot.core.tools.workspace_service import AGENT_READ_DEFAULT_LINES


class TestEnvMap:
    def test_model_provider_maps(self) -> None:
        assert ENV_MAP[("model", "provider")] == "MODEL_PROVIDER"
        assert "MODEL_PROVIDER" in YAML_ONLY_ENV_KEYS
        assert "MODEL_NAME" in YAML_ONLY_ENV_KEYS
        assert ("model", "keep_alive") not in ENV_MAP
        assert ("model", "num_ctx") not in ENV_MAP

    def test_sandbox_keys_in_env_map(self) -> None:
        assert ENV_MAP[("sandbox", "enabled")] == "SANDBOX_ENABLED"
        assert ENV_MAP[("sandbox", "server_url")] == "SANDBOX_SERVER_URL"
        assert ENV_MAP[("sandbox", "image")] == "SANDBOX_IMAGE"

    def test_scheduler_enabled_is_yaml_only(self) -> None:
        assert ("scheduler", "enabled") not in ENV_MAP
        assert "MONKEYBOT_SCHEDULER_ENABLED" not in ENV_SPEC

    def test_vertex_google_search_not_in_env_map(self) -> None:
        assert ("web_search", "vertex_google_search") not in ENV_MAP

    def test_memory_enabled_is_yaml_only(self) -> None:
        assert ("memory", "enabled") not in ENV_MAP
        assert "MONKEYBOT_MEMORY_HOOK_ENABLED" not in ENV_SPEC
        assert ("memory", "engine") not in ENV_MAP

    def test_denied_patterns_is_yaml_only(self) -> None:
        assert ("tools", "denied_patterns") not in ENV_MAP
        assert "MONKEYBOT_TOOL_DENIED_PATTERNS" not in ENV_SPEC

    def test_resume_thinking_budget_is_yaml_only(self) -> None:
        assert ("compression", "resume_thinking_budget") not in ENV_MAP
        assert "MONKEYBOT_RESUME_THINKING_BUDGET" not in ENV_SPEC

    def test_todo_list_is_yaml_only(self) -> None:
        assert ("todo_list", "enabled") not in ENV_MAP
        assert ("todo_list", "mirror_to_disk") not in ENV_MAP
        assert "MONKEYBOT_TODO_LIST_ENABLED" not in ENV_SPEC
        assert "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK" not in ENV_SPEC

    def test_fake_provider_events_is_yaml_only(self) -> None:
        assert ("fake_provider", "events_json") not in ENV_MAP
        assert "MONKEYBOT_FAKE_PROVIDER_EVENTS" not in ENV_SPEC

    def test_computer_enabled_is_yaml_only(self) -> None:
        assert ("computer", "enabled") not in ENV_MAP
        assert "MONKEYBOT_COMPUTER_TOOLS" not in ENV_SPEC

    def test_web_search_backend_and_max_results_are_yaml_only(self) -> None:
        assert ("web_search", "backend") not in ENV_MAP
        assert ("web_search", "max_results") not in ENV_MAP
        assert "WEB_SEARCH_BACKEND" not in ENV_SPEC
        assert "WEB_SEARCH_MAX_RESULTS" not in ENV_SPEC


class TestMemoryEnabledConfig:
    def test_yaml_string_false(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from monkeybot.core.memory.config import memory_enabled_from_config

        monkeypatch.setenv("MONKEYBOT_MEMORY_HOOK_ENABLED", "1")
        cfg = tmp_path / "monkeybot.yaml"
        cfg.write_text('memory:\n  enabled: "false"\n', encoding="utf-8")
        assert memory_enabled_from_config(str(cfg)) is False

    def test_yaml_string_true(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from monkeybot.core.memory.config import memory_enabled_from_config

        monkeypatch.setenv("MONKEYBOT_MEMORY_HOOK_ENABLED", "0")
        cfg = tmp_path / "monkeybot.yaml"
        cfg.write_text('memory:\n  enabled: "true"\n', encoding="utf-8")
        assert memory_enabled_from_config(str(cfg)) is True

    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import MEMORY_ENABLED_DIFF_KEY
        from monkeybot.core.config.snapshot import get_config_store

        monkeypatch.setenv("MONKEYBOT_MEMORY_HOOK_ENABLED", "0")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\nmemory:\n  enabled: true\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            assert get_config_store().current().memory.enabled == "true"
            assert "MONKEYBOT_MEMORY_HOOK_ENABLED is ignored" in caplog.text
            yaml_path.write_text(
                "model:\n  provider: fake\nmemory:\n  enabled: false\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.memory.enabled == "false"
            assert MEMORY_ENABLED_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.REBUILD in diff.tiers
            assert "MONKEYBOT_MEMORY_HOOK_ENABLED" not in diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()


class TestDeniedPatternsConfig:
    def test_parses_list_string_and_empty(self, tmp_path: Path) -> None:
        from monkeybot.core.config.snapshot import get_config_store

        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            'model:\n  provider: fake\ntools:\n  denied_patterns: "one, two"\n',
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            assert get_config_store().current().tools.denied_patterns == ("one", "two")
            yaml_path.write_text(
                "model:\n  provider: fake\ntools:\n  denied_patterns:\n    - 'a, b'\n    - c\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.denied_patterns == ("a, b", "c")
            yaml_path.write_text(
                "model:\n  provider: fake\ntools:\n  denied_patterns: []\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.denied_patterns == ()
            assert diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()

    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import TOOLS_DENIED_PATTERNS_DIFF_KEY
        from monkeybot.core.config.snapshot import get_config_store

        monkeypatch.setenv("MONKEYBOT_TOOL_DENIED_PATTERNS", "from-env")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\ntools:\n  denied_patterns:\n    - one\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            assert get_config_store().current().tools.denied_patterns == ("one",)
            assert "MONKEYBOT_TOOL_DENIED_PATTERNS is ignored" in caplog.text
            yaml_path.write_text(
                "model:\n  provider: fake\ntools:\n  denied_patterns:\n    - two\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.denied_patterns == ("two",)
            assert TOOLS_DENIED_PATTERNS_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.REBUILD in diff.tiers
            assert "MONKEYBOT_TOOL_DENIED_PATTERNS" not in diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()


class TestFakeProviderEventsConfig:
    def test_yaml_string_not_copied_to_environ(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.config.snapshot import get_config_store

        monkeypatch.delenv("MONKEYBOT_FAKE_PROVIDER_EVENTS", raising=False)
        payload = '[[{"kind": "text_delta", "text": "ok"}]]'
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            f"model:\n  provider: fake\nfake_provider:\n  events_json: '{payload}'\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.model.fake_provider_events == payload
            assert "MONKEYBOT_FAKE_PROVIDER_EVENTS" not in os.environ
            assert "MONKEYBOT_FAKE_PROVIDER_EVENTS" not in current.env_values
        finally:
            reset_runtime_env_state_for_tests()

    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import FAKE_PROVIDER_EVENTS_DIFF_KEY
        from monkeybot.core.config.snapshot import get_config_store

        monkeypatch.setenv("MONKEYBOT_FAKE_PROVIDER_EVENTS", "from-env")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        one = '[[{"kind": "text_delta", "text": "one"}]]'
        two = '[[{"kind": "text_delta", "text": "two"}]]'
        yaml_path.write_text(
            f"model:\n  provider: fake\nfake_provider:\n  events_json: '{one}'\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            assert get_config_store().current().model.fake_provider_events == one
            assert os.environ.get("MONKEYBOT_FAKE_PROVIDER_EVENTS") == "from-env"
            assert "MONKEYBOT_FAKE_PROVIDER_EVENTS is ignored" in caplog.text
            yaml_path.write_text(
                f"model:\n  provider: fake\nfake_provider:\n  events_json: '{two}'\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.model.fake_provider_events == two
            assert FAKE_PROVIDER_EVENTS_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.REBUILD in diff.tiers
            assert "MONKEYBOT_FAKE_PROVIDER_EVENTS" not in diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()


class TestComputerEnabledConfig:
    def test_yaml_lands_on_snapshot_not_environ(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.config.snapshot import get_config_store

        monkeypatch.delenv("MONKEYBOT_COMPUTER_TOOLS", raising=False)
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\ncomputer:\n  enabled: true\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            cfg = get_config_store().current()
            assert cfg.tools.computer_enabled == "true"
            assert os.environ.get("MONKEYBOT_COMPUTER_TOOLS") is None
            assert "MONKEYBOT_COMPUTER_TOOLS" not in cfg.env_values
        finally:
            reset_runtime_env_state_for_tests()

    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.computer import computer_tools_enabled_from_env
        from monkeybot.core.config.runtime_env import COMPUTER_ENABLED_DIFF_KEY
        from monkeybot.core.config.snapshot import get_config_store

        monkeypatch.setenv("MONKEYBOT_COMPUTER_TOOLS", "false")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\ncomputer:\n  enabled: true\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.tools.computer_enabled == "true"
            assert computer_tools_enabled_from_env(current) is True
            assert "MONKEYBOT_COMPUTER_TOOLS is ignored" in caplog.text
            yaml_path.write_text(
                "model:\n  provider: fake\ncomputer:\n  enabled: false\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.computer_enabled == "false"
            assert computer_tools_enabled_from_env(prepared) is False
            assert COMPUTER_ENABLED_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.REBUILD in diff.tiers
            assert "MONKEYBOT_COMPUTER_TOOLS" not in diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()


class TestTodoListConfig:
    def test_yaml_values_ignore_env_and_reload_hot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import (
            TODO_LIST_ENABLED_DIFF_KEY,
            TODO_LIST_MIRROR_DIFF_KEY,
        )
        from monkeybot.core.config.snapshot import (
            get_config_store,
            overlay_env_values,
            resolve_todo_list_enabled,
            resolve_todo_list_mirror_to_disk,
        )

        monkeypatch.setenv("MONKEYBOT_TODO_LIST_ENABLED", "false")
        monkeypatch.setenv("MONKEYBOT_TODO_LIST_MIRROR_TO_DISK", "false")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\ntodo_list:\n  enabled: true\n  mirror_to_disk: true\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.tools.todo_list_enabled == "true"
            assert current.tools.todo_list_mirror_to_disk == "true"
            assert os.environ.get("MONKEYBOT_TODO_LIST_ENABLED") == "false"
            assert os.environ.get("MONKEYBOT_TODO_LIST_MIRROR_TO_DISK") == "false"
            assert "MONKEYBOT_TODO_LIST_ENABLED" not in current.env_values
            assert "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK" not in current.env_values
            assert resolve_todo_list_enabled(current) is True
            assert resolve_todo_list_mirror_to_disk(current) is True
            assert "MONKEYBOT_TODO_LIST_ENABLED is ignored" in caplog.text
            assert "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK is ignored" in caplog.text
            overlay_env_values(
                {
                    "MONKEYBOT_TODO_LIST_ENABLED": "false",
                    "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK": "false",
                    "PORT": "9",
                }
            )
            overlaid = get_config_store().current()
            assert overlaid.tools.todo_list_enabled == "true"
            assert overlaid.tools.todo_list_mirror_to_disk == "true"
            yaml_path.write_text(
                'model:\n  provider: fake\ntodo_list:\n  enabled: false\n  mirror_to_disk: "off"\n',
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.todo_list_enabled == "false"
            assert prepared.tools.todo_list_mirror_to_disk == "off"
            assert resolve_todo_list_enabled(prepared) is False
            assert resolve_todo_list_mirror_to_disk(prepared) is False
            assert TODO_LIST_ENABLED_DIFF_KEY in diff.changed_env_keys
            assert TODO_LIST_MIRROR_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.HOT in diff.tiers
            assert ConfigTier.REBUILD not in diff.tiers
            assert "MONKEYBOT_TODO_LIST_ENABLED" not in diff.changed_env_keys
            assert "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK" not in diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()


class TestSchedulerEnabledConfig:
    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import SCHEDULER_ENABLED_DIFF_KEY
        from monkeybot.core.config.snapshot import get_config_store, overlay_env_values
        from monkeybot.scheduler.engine import scheduler_enabled_from_env

        monkeypatch.setenv("MONKEYBOT_SCHEDULER_ENABLED", "false")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\nscheduler:\n  enabled: true\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.tools.scheduler_enabled == "true"
            assert os.environ.get("MONKEYBOT_SCHEDULER_ENABLED") == "false"
            assert "MONKEYBOT_SCHEDULER_ENABLED" not in current.env_values
            assert scheduler_enabled_from_env() is True
            assert "MONKEYBOT_SCHEDULER_ENABLED is ignored" in caplog.text
            overlay_env_values({"PORT": "9"})
            assert get_config_store().current().tools.scheduler_enabled == "true"
            yaml_path.write_text(
                "model:\n  provider: fake\nscheduler:\n  enabled: false\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.scheduler_enabled == "false"
            assert SCHEDULER_ENABLED_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.REBUILD in diff.tiers
            assert "MONKEYBOT_SCHEDULER_ENABLED" not in diff.changed_env_keys
        finally:
            reset_runtime_env_state_for_tests()


class TestResumeThinkingBudgetConfig:
    def test_parses_int_string_and_ignores_non_integer(self, tmp_path: Path) -> None:
        from monkeybot.core.config.snapshot import get_config_store

        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\ncompression:\n  resume_thinking_budget: 64\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            assert get_config_store().current().tools.resume_thinking_budget == "64"
            assert "MONKEYBOT_RESUME_THINKING_BUDGET" not in os.environ
            yaml_path.write_text(
                'model:\n  provider: fake\ncompression:\n  resume_thinking_budget: "128"\n',
                encoding="utf-8",
            )
            prepared, _diff = get_config_store().prepare_reload()
            assert prepared.tools.resume_thinking_budget == "128"
            yaml_path.write_text(
                "model:\n  provider: fake\ncompression:\n  resume_thinking_budget: nope\n",
                encoding="utf-8",
            )
            prepared, _diff = get_config_store().prepare_reload()
            assert prepared.tools.resume_thinking_budget is None
            yaml_path.write_text(
                "model:\n  provider: fake\ncompression:\n  resume_thinking_budget: true\n",
                encoding="utf-8",
            )
            prepared, _diff = get_config_store().prepare_reload()
            assert prepared.tools.resume_thinking_budget is None
        finally:
            reset_runtime_env_state_for_tests()

    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import RESUME_THINKING_BUDGET_DIFF_KEY
        from monkeybot.core.config.snapshot import get_config_store, overlay_env_values

        monkeypatch.setenv("MONKEYBOT_RESUME_THINKING_BUDGET", "9")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\ncompression:\n  resume_thinking_budget: 64\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.tools.resume_thinking_budget == "64"
            assert "MONKEYBOT_RESUME_THINKING_BUDGET" not in current.env_values
            assert os.environ.get("MONKEYBOT_RESUME_THINKING_BUDGET") == "9"
            assert "MONKEYBOT_RESUME_THINKING_BUDGET is ignored" in caplog.text
            overlay_env_values({"PORT": "9"})
            assert get_config_store().current().tools.resume_thinking_budget == "64"
            yaml_path.write_text(
                "model:\n  provider: fake\ncompression:\n  resume_thinking_budget: 32\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.resume_thinking_budget == "32"
            assert RESUME_THINKING_BUDGET_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.HOT in diff.tiers
            assert ConfigTier.REBUILD not in diff.tiers
            assert "MONKEYBOT_RESUME_THINKING_BUDGET" not in diff.changed_env_keys
            assert "MONKEYBOT_RESUME_THINKING_BUDGET" not in prepared.env_values
        finally:
            reset_runtime_env_state_for_tests()


class TestWebSearchConfig:
    def test_parses_scalars_and_keeps_non_integer_max_results(self, tmp_path: Path) -> None:
        from monkeybot.core.config.snapshot import (
            get_config_store,
            resolve_web_search_backend,
            resolve_web_search_max_results,
        )

        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\nweb_search:\n  backend: Tavily\n  max_results: 3\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.tools.web_search_backend == "Tavily"
            assert current.tools.web_search_max_results == "3"
            assert resolve_web_search_backend(current) == "tavily"
            assert resolve_web_search_max_results(current) == 3
            assert "WEB_SEARCH_BACKEND" not in os.environ
            assert "WEB_SEARCH_MAX_RESULTS" not in os.environ
            yaml_path.write_text(
                "model:\n  provider: fake\nweb_search:\n  backend: none\n  max_results: nope\n",
                encoding="utf-8",
            )
            prepared, _diff = get_config_store().prepare_reload()
            assert prepared.tools.web_search_backend == "none"
            assert prepared.tools.web_search_max_results == "nope"
            with pytest.raises(ValueError):
                resolve_web_search_max_results(prepared)
            yaml_path.write_text(
                "model:\n  provider: fake\nweb_search:\n  max_results: 5.5\n",
                encoding="utf-8",
            )
            prepared, _diff = get_config_store().prepare_reload()
            assert prepared.tools.web_search_max_results == "5.5"
            yaml_path.write_text(
                "model:\n  provider: fake\nweb_search:\n  max_results:\n    - 2\n",
                encoding="utf-8",
            )
            prepared, _diff = get_config_store().prepare_reload()
            assert prepared.tools.web_search_max_results is None
            assert resolve_web_search_max_results(prepared) == 5
            assert resolve_web_search_backend(prepared) == "duckduckgo"
        finally:
            reset_runtime_env_state_for_tests()

    def test_reload_tracks_yaml_not_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from monkeybot.core.config.runtime_env import (
            WEB_SEARCH_BACKEND_DIFF_KEY,
            WEB_SEARCH_MAX_RESULTS_DIFF_KEY,
        )
        from monkeybot.core.config.snapshot import get_config_store, overlay_env_values
        from monkeybot.web_search import build_backend

        monkeypatch.setenv("WEB_SEARCH_BACKEND", "none")
        monkeypatch.setenv("WEB_SEARCH_MAX_RESULTS", "2")
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir()
        yaml_path = cfg_dir / "monkeybot.yaml"
        yaml_path.write_text(
            "model:\n  provider: fake\nweb_search:\n  backend: duckduckgo\n  max_results: 4\n",
            encoding="utf-8",
        )
        reset_runtime_env_state_for_tests()
        try:
            with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
                apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            current = get_config_store().current()
            assert current.tools.web_search_backend == "duckduckgo"
            assert current.tools.web_search_max_results == "4"
            assert "WEB_SEARCH_BACKEND" not in current.env_values
            assert "WEB_SEARCH_MAX_RESULTS" not in current.env_values
            assert os.environ.get("WEB_SEARCH_BACKEND") == "none"
            assert os.environ.get("WEB_SEARCH_MAX_RESULTS") == "2"
            assert "WEB_SEARCH_BACKEND is ignored" in caplog.text
            assert "WEB_SEARCH_MAX_RESULTS is ignored" in caplog.text
            backend = build_backend()
            assert backend is not None
            assert backend.name == "duckduckgo"
            overlay_env_values({"PORT": "9"})
            overlaid = get_config_store().current()
            assert overlaid.tools.web_search_backend == "duckduckgo"
            assert overlaid.tools.web_search_max_results == "4"
            apply_monkeybot_runtime_env(config_path=yaml_path, agent_root=tmp_path)
            assert caplog.text.count("WEB_SEARCH_BACKEND is ignored") == 1
            assert caplog.text.count("WEB_SEARCH_MAX_RESULTS is ignored") == 1
            yaml_path.write_text(
                "model:\n  provider: fake\nweb_search:\n  backend: none\n  max_results: 1\n",
                encoding="utf-8",
            )
            prepared, diff = get_config_store().prepare_reload()
            assert prepared.tools.web_search_backend == "none"
            assert prepared.tools.web_search_max_results == "1"
            assert WEB_SEARCH_BACKEND_DIFF_KEY in diff.changed_env_keys
            assert WEB_SEARCH_MAX_RESULTS_DIFF_KEY in diff.changed_env_keys
            assert ConfigTier.REBUILD in diff.tiers
            assert "WEB_SEARCH_BACKEND" not in diff.changed_env_keys
            assert "WEB_SEARCH_MAX_RESULTS" not in diff.changed_env_keys
            assert "WEB_SEARCH_BACKEND" not in prepared.env_values
            assert "WEB_SEARCH_MAX_RESULTS" not in prepared.env_values
        finally:
            reset_runtime_env_state_for_tests()


class TestVertexGoogleSearchConfig:
    def test_defaults_false_when_missing(self) -> None:
        assert vertex_google_search_enabled_from_config("/nonexistent/monkeybot.yaml") is False

    def test_reads_true_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("web_search:\n  vertex_google_search: true\n", encoding="utf-8")
        assert vertex_google_search_enabled_from_config(str(config_path)) is True

    def test_reads_false_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("web_search:\n  vertex_google_search: false\n", encoding="utf-8")
        assert vertex_google_search_enabled_from_config(str(config_path)) is False

    def test_rejects_non_boolean(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("web_search:\n  vertex_google_search: 0\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="must be true or false"):
            vertex_google_search_enabled_from_config(str(config_path))


class TestSubagentVertexGoogleSearchConfig:
    def test_defaults_false_when_missing(self) -> None:
        assert subagent_vertex_google_search_from_config("/nonexistent/monkeybot.yaml") is False

    def test_reads_true_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("subagents:\n  vertex_google_search: true\n", encoding="utf-8")
        assert subagent_vertex_google_search_from_config(str(config_path)) is True

    def test_rejects_non_boolean(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("subagents:\n  vertex_google_search: 1\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="must be true or false"):
            subagent_vertex_google_search_from_config(str(config_path))

    def test_subagent_vertex_google_search_not_in_env_map(self) -> None:
        assert ("subagents", "vertex_google_search") not in ENV_MAP
        assert ("subagent", "timeout_sec") not in ENV_MAP
        assert ("subagent", "max_turns") not in ENV_MAP
        assert ("subagent", "agent_md") not in ENV_MAP


class TestVertexAnthropicProvider:
    def test_normalize_model_provider_vertex_alias(self) -> None:
        assert normalize_model_provider("vertex") == "google_vertexai"
        assert normalize_model_provider("vertex-claude") == "vertex_anthropic"

    def test_get_provider_config_huggingface(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HF_TOKEN", "hf_test")
        cfg = get_provider_config(
            provider="huggingface", model_name="meta-llama/Llama-3.1-8B-Instruct"
        )
        assert cfg.provider.name == "huggingface"
        assert cfg.model == "meta-llama/Llama-3.1-8B-Instruct"

    def test_get_provider_config_ollama(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        cfg = get_provider_config(provider="ollama", model_name="llama3.1")
        assert cfg.provider.name == "ollama"
        assert cfg.model == "llama3.1"

    def test_get_provider_config_ollama_cloud(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OLLAMA_API_KEY", "cloud-key")
        monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        cfg = get_provider_config(provider="ollama-cloud", model_name="glm-5.3-flash")
        assert cfg.provider.name == "ollama-cloud"
        assert cfg.model == "glm-5.3-flash"
        assert cfg.provider._resolve_base_url("glm-5.3-flash") == "https://ollama.com/v1"

    def test_get_provider_config_ollama_local(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
        cfg = get_provider_config(provider="ollama-local", model_name="llama3.1")
        assert cfg.provider.name == "ollama-local"
        assert cfg.model == "llama3.1"
        assert cfg.provider._api_key == "ollama"

    def test_get_provider_config_ollama_cloud_requires_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
        with pytest.raises(ValueError, match="OLLAMA_API_KEY is not set"):
            get_provider_config(provider="ollama-cloud", model_name="glm-5.3-flash")

    def test_get_provider_config_vertex_anthropic_happy_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
        monkeypatch.setenv("ANTHROPIC_VERTEX_REGION", "us-central1")
        mock_instance = MagicMock()
        with patch(
            "monkeybot.core.config.settings.VertexClaudeProvider",
            return_value=mock_instance,
        ) as mock_cls:
            cfg = get_provider_config(
                provider="vertex_anthropic",
                model_name="claude-3-5-sonnet@20240620",
            )
            assert cfg.provider is mock_instance
            assert cfg.model == "claude-3-5-sonnet@20240620"
            mock_cls.assert_called_once_with(
                project_id="test-project",
                region="us-central1",
                temperature=0.7,
                max_tokens=60_000,
                reasoning_effort="",
            )

    def test_get_provider_config_vertex_anthropic_missing_project(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for key in (
            "GCP_PROJECT_ID",
            "VERTEX_AI_PROJECT_ID",
            "ANTHROPIC_VERTEX_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
        ):
            monkeypatch.delenv(key, raising=False)
        with pytest.raises(ValueError, match="vertex_anthropic provider requires"):
            get_provider_config(
                provider="vertex_anthropic", model_name="claude-3-5-sonnet@20240620"
            )

    def test_validate_provider_env_vertex_anthropic_accepted(self) -> None:
        validate_provider_env(
            {
                "MODEL_PROVIDER": "vertex_anthropic",
                "GCP_PROJECT_ID": "test-project",
                "MEMORY_BACKEND": "local",
                "SECRETS_PROVIDER": "env",
            }
        )

    def test_validate_provider_env_vertex_anthropic_no_project(self) -> None:
        with pytest.raises(ConfigError, match="gcp.project_id is not configured"):
            validate_provider_env(
                {
                    "MODEL_PROVIDER": "vertex_anthropic",
                    "MEMORY_BACKEND": "local",
                    "SECRETS_PROVIDER": "env",
                }
            )


class TestCustomMemoryFolder:
    def test_valid_name_and_description(self) -> None:
        folder = CustomMemoryFolder("campaigns", "Marketing campaign data")
        assert folder.name == "campaigns"

    def test_invalid_name_raises_config_error(self) -> None:
        with pytest.raises(ConfigError, match="invalid"):
            CustomMemoryFolder("My Folder", "desc")

    def test_reserved_name_raises_config_error(self) -> None:
        with pytest.raises(ConfigError, match="conflicts"):
            CustomMemoryFolder("episodic", "desc")


class TestSubagentConfig:
    def test_required_fields(self) -> None:
        cfg = SubagentConfig(
            name="content-intel",
            description="Research top-performing content.",
            skills=["./skills/content-intelligence/"],
        )
        assert cfg.name == "content-intel"
        assert cfg.skills == ["./skills/content-intelligence/"]


class TestSubagentSettings:
    def _write_config(self, tmp_path: Path, yaml_text: str) -> Path:
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(parents=True)
        path = cfg_dir / "monkeybot.yaml"
        path.write_text(yaml_text, encoding="utf-8")
        return path

    def test_defaults_when_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "model:\n  provider: gemini\n  name: test\n")
        settings = get_subagent_settings()
        assert settings.timeout_sec == 3600.0
        assert settings.max_turns == 1000
        assert settings.vertex_google_search is False

    def test_reads_defaults_and_personas(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n"
            "  timeout_sec: 120\n"
            "  max_turns: 10\n"
            "  personas:\n"
            "    - name: researcher\n"
            "      description: Research.\n"
            "      agent_md: ./agents/researcher.md\n",
        )
        settings = get_subagent_settings()
        assert settings.timeout_sec == 120.0
        assert settings.max_turns == 10
        assert get_subagent_settings().timeout_sec == 120.0
        configs = get_subagent_configs()
        assert len(configs) == 1
        assert configs[0].name == "researcher"
        assert configs[0].agent_md == "./agents/researcher.md"

    def test_persona_timeout_overrides_and_idle_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.config.settings import resolve_subagent_timeouts

        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n"
            "  timeout_sec: 120\n"
            "  idle_timeout_sec: 30\n"
            "  personas:\n"
            "    - name: fast\n"
            "      description: Fast.\n"
            "      timeout_sec: 45\n"
            "      idle_timeout_sec: 10\n"
            "    - name: inherit\n"
            "      description: Inherit.\n",
        )
        settings = get_subagent_settings()
        assert settings.idle_timeout_sec == 30.0
        configs = {c.name: c for c in get_subagent_configs()}
        assert resolve_subagent_timeouts(settings, configs["fast"]) == (45.0, 10.0)
        assert resolve_subagent_timeouts(settings, configs["inherit"]) == (120.0, 30.0)

    def test_invalid_idle_timeout_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "subagents:\n  idle_timeout_sec: 0\n")
        with pytest.raises(ConfigError, match="idle_timeout_sec"):
            get_subagent_settings()

    def test_invalid_otlp_export_batch_size_rejected_by_validation(self) -> None:
        from monkeybot.core.config.validation import validate_monkeybot_yaml_doc

        doc = {"model": {"provider": "gemini", "name": "test"}}
        with pytest.raises(ConfigError, match="OTEL_BSP_MAX_EXPORT_BATCH_SIZE"):
            validate_monkeybot_yaml_doc(doc, env={"OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "0"})
        with pytest.raises(ConfigError, match="OTEL_BSP_MAX_EXPORT_BATCH_SIZE"):
            validate_monkeybot_yaml_doc(doc, env={"OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "nope"})
        validate_monkeybot_yaml_doc(doc, env={"OTEL_BSP_MAX_EXPORT_BATCH_SIZE": "16"})

    def test_top_level_agent_md_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n  agent_md: ./monkeybot_config/agents/default.md\n",
        )
        with pytest.raises(ConfigError, match="subagents.agent_md was removed"):
            get_subagent_settings()

    def test_parses_persona_tool_scope_and_rejects_invalid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.config.validation import validate_monkeybot_yaml_doc
        from monkeybot.core.tools.scope import ALL_TOOLS, READ_ONLY_TOOLS, ToolScope

        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "model:\n  provider: gemini\n  name: test\n"
            "subagents:\n"
            "  personas:\n"
            "    - name: explorer\n"
            "      description: Explore repo.\n"
            "      agent_md: ./agents/explorer.md\n"
            "      tools: [read_file, grep]\n"
            "    - name: reviewer\n"
            "      description: Review.\n"
            "      agent_md: ./agents/reviewer.md\n"
            "      tools: read_only\n"
            "    - name: worker\n"
            "      description: Edit.\n"
            "      agent_md: ./agents/worker.md\n",
        )
        configs = get_subagent_configs()
        by_name = {c.name: c for c in configs}
        assert by_name["explorer"].tool_scope == ToolScope(
            mode="allowlist", allowlist=("read_file", "grep")
        )
        assert by_name["reviewer"].tool_scope == READ_ONLY_TOOLS
        assert by_name["worker"].tool_scope == ALL_TOOLS

        with pytest.raises(ConfigError, match="forbidden tool 'task'"):
            validate_monkeybot_yaml_doc(
                {
                    "model": {"provider": "gemini", "name": "test"},
                    "subagents": {
                        "personas": [
                            {
                                "name": "bad",
                                "description": "Bad",
                                "tools": ["read_file", "task"],
                            }
                        ]
                    },
                }
            )


class TestVerifierConfig:
    def _write_config(self, tmp_path: Path, yaml_text: str) -> Path:
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(parents=True)
        path = cfg_dir / "monkeybot.yaml"
        path.write_text(yaml_text, encoding="utf-8")
        return path

    def test_defaults_when_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "model:\n  provider: gemini\n  name: test\n")
        cfg = get_verifier_config()
        assert cfg.enabled is False
        assert cfg.ledger.enabled is False
        assert cfg.ledger.model is None
        assert cfg.tracker.enabled is False
        assert cfg.judge.enabled is False
        assert cfg.judge.model is None
        assert cfg.judge.queue_cap == 32
        assert cfg.judge.max_in_flight == 8
        assert cfg.escalation.max_severity == "nudge"

    def test_reads_nested_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "verifier:\n"
            "  enabled: true\n"
            "  ledger:\n"
            "    enabled: true\n"
            "    model: gemini-2.5-flash\n"
            "    max_entries_per_thread: 32\n"
            "  tracker:\n"
            "    enabled: true\n"
            "    suspicion_threshold: 4\n"
            "    min_turn_before_verdict: 2\n"
            "  judge:\n"
            "    enabled: true\n"
            "    max_verdicts_per_message: 1\n"
            "    min_turns_between_verdicts: 3\n"
            "    max_spend_ratio: 0.1\n"
            "    tail_grace_s: 1.5\n"
            "    queue_cap: 4\n"
            "    max_in_flight: 2\n"
            "  escalation:\n"
            "    max_severity: replan\n",
        )
        cfg = get_verifier_config()
        assert cfg.enabled is True
        assert cfg.ledger.enabled is True
        assert cfg.ledger.model == "gemini-2.5-flash"
        assert cfg.ledger.max_entries_per_thread == 32
        assert cfg.tracker.suspicion_threshold == 4
        assert cfg.judge.tail_grace_s == 1.5
        assert cfg.judge.queue_cap == 4
        assert cfg.judge.max_in_flight == 2
        assert cfg.escalation.max_severity == "replan"

    def test_parent_enabled_turns_on_omitted_nested_flags(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "verifier:\n  enabled: true\n")
        cfg = get_verifier_config()
        assert cfg.enabled is True
        assert cfg.ledger.enabled is True
        assert cfg.tracker.enabled is True
        assert cfg.judge.enabled is True
        assert cfg.judge.tail_grace_s == 0.0

    def test_parent_enabled_does_not_infer_judge_without_tracker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "verifier:\n  enabled: true\n  tracker:\n    enabled: false\n",
        )
        cfg = get_verifier_config()
        assert cfg.enabled is True
        assert cfg.ledger.enabled is True
        assert cfg.tracker.enabled is False
        assert cfg.judge.enabled is False

    def test_explicit_judge_survives_tracker_opt_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "verifier:\n  enabled: true\n  tracker:\n    enabled: false\n"
            "  judge:\n    enabled: true\n",
        )
        cfg = get_verifier_config()
        assert cfg.tracker.enabled is False
        assert cfg.judge.enabled is True

    def test_parent_enabled_respects_nested_opt_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "verifier:\n  enabled: true\n  judge:\n    enabled: false\n",
        )
        cfg = get_verifier_config()
        assert cfg.enabled is True
        assert cfg.ledger.enabled is True
        assert cfg.tracker.enabled is True
        assert cfg.judge.enabled is False

    def test_omitted_model_is_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "model:\n  provider: ollama-cloud\n  name: glm-5.3-flash\n"
            "verifier:\n  enabled: true\n  ledger:\n    enabled: true\n"
            "  judge:\n    enabled: true\n",
        )
        cfg = get_verifier_config()
        assert cfg.ledger.model is None
        assert cfg.judge.model is None

    def test_rejects_non_boolean_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "verifier:\n  enabled: 1\n")
        with pytest.raises(ConfigError, match="verifier.enabled must be true or false"):
            get_verifier_config()

    def test_rejects_unknown_severity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "verifier:\n  escalation:\n    max_severity: yell\n")
        with pytest.raises(ConfigError, match="max_severity must be one of"):
            get_verifier_config()

    def test_rejects_out_of_range_numbers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "verifier:\n  tracker:\n    suspicion_threshold: -5\n")
        with pytest.raises(ConfigError, match="suspicion_threshold must be >= 1"):
            get_verifier_config()
        (tmp_path / "monkeybot_config" / "monkeybot.yaml").write_text(
            "verifier:\n  judge:\n    max_spend_ratio: -1\n",
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match="max_spend_ratio must be >= 0.0"):
            get_verifier_config()

    def test_not_mapped_to_env(self) -> None:
        assert ("verifier", "enabled") not in ENV_MAP
        assert ("verifier", "ledger.enabled") not in ENV_MAP
        assert ("verifier", "tracker.enabled") not in ENV_MAP
        assert ("verifier", "judge.enabled") not in ENV_MAP
        assert ("verifier", "judge.model") not in ENV_MAP
        assert "MONKEYBOT_VERIFIER_ENABLED" not in ENV_SPEC


class TestGetSubagentConfigs:
    def _write_config(self, tmp_path: Path, yaml_text: str) -> Path:
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(parents=True)
        path = cfg_dir / "monkeybot.yaml"
        path.write_text(yaml_text, encoding="utf-8")
        return path

    def test_returns_empty_when_no_subagents(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(tmp_path, "model:\n  provider: gemini\n  name: test\n")
        assert get_subagent_configs() == []

    def test_parses_single_subagent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "model:\n  provider: gemini\n  name: test\n"
            "subagents:\n"
            "  personas:\n"
            "    - name: content-intel\n"
            "      description: Research content.\n"
            "      skills:\n"
            "        - ./skills/content-intelligence/\n",
        )
        configs = get_subagent_configs()
        assert len(configs) == 1
        assert configs[0].name == "content-intel"
        assert configs[0].skills == ["./skills/content-intelligence/"]

    def test_skips_entry_missing_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n"
            "  personas:\n"
            "    - description: No name.\n"
            "      skills: []\n"
            "    - name: valid\n"
            "      description: Valid.\n"
            "      skills: []\n",
        )
        configs = get_subagent_configs()
        assert len(configs) == 1
        assert configs[0].name == "valid"

    def test_bare_list_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n  - name: legacy\n    description: Old shape.\n",
        )
        with pytest.raises(ConfigError, match="bare list is no longer supported"):
            get_subagent_configs()


class TestGetSubagentRegistry:
    def _write_config(self, tmp_path: Path, yaml_text: str) -> None:
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "monkeybot.yaml").write_text(yaml_text, encoding="utf-8")

    def test_registry_maps_by_name(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n"
            "  personas:\n"
            "    - name: alpha\n"
            "      description: First.\n"
            "      agent_md: ./agents/alpha.md\n"
            "    - name: beta\n"
            "      description: Second.\n"
            "      agent_md: ./agents/beta.md\n",
        )
        reg = get_subagent_registry()
        assert set(reg) == {"alpha", "beta"}
        assert reg["alpha"].agent_md == "./agents/alpha.md"

    def test_duplicate_name_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n"
            "  personas:\n"
            "    - name: dup\n"
            "      description: One.\n"
            "    - name: dup\n"
            "      description: Two.\n",
        )
        with pytest.raises(ConfigError, match="Duplicate subagent name"):
            get_subagent_registry()

    def test_prompt_file_alias(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        self._write_config(
            tmp_path,
            "subagents:\n"
            "  personas:\n"
            "    - name: legacy\n"
            "      description: Legacy alias.\n"
            "      prompt_file: ./agents/legacy.md\n",
        )
        reg = get_subagent_registry()
        assert reg["legacy"].agent_md == "./agents/legacy.md"


class TestSandboxConfig:
    def test_sandbox_from_monkeybot_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_dir = tmp_path / "monkeybot_config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "monkeybot.yaml").write_text(
            "model:\n  provider: gemini\n  name: test\n"
            "sandbox:\n  enabled: true\n  server_url: http://myserver:9090\n  image: python:3.11\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        for key in ("SANDBOX_ENABLED", "SANDBOX_SERVER_URL", "SANDBOX_IMAGE"):
            monkeypatch.delenv(key, raising=False)
        reset_runtime_env_state_for_tests()
        apply_monkeybot_runtime_env()
        assert os.environ.get("SANDBOX_ENABLED", "").lower() == "true"
        assert os.environ.get("SANDBOX_SERVER_URL") == "http://myserver:9090"
        assert os.environ.get("SANDBOX_IMAGE") == "python:3.11"
        reset_runtime_env_state_for_tests()


class TestValidateMonkeybotYamlDoc:
    def test_rejects_unknown_provider(self) -> None:
        with pytest.raises(ConfigError, match="not supported"):
            validate_monkeybot_yaml_doc({"model": {"provider": "azure_openai", "name": "x"}})

    def test_accepts_gemini(self) -> None:
        validate_monkeybot_yaml_doc({"model": {"provider": "gemini", "name": "gemini-3-flash"}})


class TestAutoSchemaConfig:
    def test_defaults_true_when_missing(self) -> None:
        assert auto_schema_enabled_from_config("/nonexistent/monkeybot.yaml") is True

    def test_reads_false_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("paths:\n  auto_schema: false\n", encoding="utf-8")
        assert auto_schema_enabled_from_config(str(config_path)) is False

    def test_reads_true_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("paths:\n  auto_schema: true\n", encoding="utf-8")
        assert auto_schema_enabled_from_config(str(config_path)) is True

    def test_rejects_non_boolean(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("paths:\n  auto_schema: 0\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="must be true or false"):
            auto_schema_enabled_from_config(str(config_path))

    def test_not_mapped_to_env(self) -> None:
        assert ("paths", "auto_schema") not in ENV_MAP


class TestTranscriptEnabledConfig:
    def test_defaults_false_when_missing(self) -> None:
        assert transcript_enabled_from_config("/nonexistent/monkeybot.yaml") is False

    def test_reads_true_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("runtime:\n  transcript_enabled: true\n", encoding="utf-8")
        assert transcript_enabled_from_config(str(config_path)) is True

    def test_reads_false_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("runtime:\n  transcript_enabled: false\n", encoding="utf-8")
        assert transcript_enabled_from_config(str(config_path)) is False

    def test_env_var_does_not_enable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("runtime:\n  transcript_enabled: false\n", encoding="utf-8")
        monkeypatch.setenv("MONKEYBOT_TRANSCRIPT_ENABLED", "true")
        assert transcript_enabled_from_config(str(config_path)) is False

    def test_rejects_non_boolean(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("runtime:\n  transcript_enabled: 1\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="must be true or false"):
            transcript_enabled_from_config(str(config_path))

    def test_not_mapped_to_env(self) -> None:
        assert ("runtime", "transcript_enabled") not in ENV_MAP
        assert "MONKEYBOT_TRANSCRIPT_ENABLED" not in ENV_SPEC
        assert "MONKEYBOT_TRANSCRIPT_INCLUDE_LIVE" not in ENV_SPEC

    def test_reads_included_yaml_updates(self, tmp_path: Path) -> None:
        extra = tmp_path / "extra.yaml"
        config_path = tmp_path / "monkeybot.yaml"
        extra.write_text("runtime:\n  transcript_enabled: true\n", encoding="utf-8")
        config_path.write_text("includes:\n  - extra.yaml\n", encoding="utf-8")
        assert transcript_enabled_from_config(str(config_path)) is True
        extra.write_text("runtime:\n  transcript_enabled: false\n", encoding="utf-8")
        assert transcript_enabled_from_config(str(config_path)) is False

    def test_reads_active_runtime_config_snapshot_without_disk_reload(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from monkeybot.core.config import settings as settings_mod
        from monkeybot.core.config.runtime_env import reset_runtime_env_state_for_tests
        from monkeybot.core.config.snapshot import load_into_store

        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("runtime:\n  transcript_enabled: true\n", encoding="utf-8")
        reset_runtime_env_state_for_tests()
        try:
            load_into_store(config_path=config_path, agent_root=tmp_path)
            calls = {"n": 0}
            real = settings_mod.load_monkeybot_yaml_dict

            def counted(*args: object, **kwargs: object) -> object:
                calls["n"] += 1
                return real(*args, **kwargs)

            monkeypatch.setattr(settings_mod, "load_monkeybot_yaml_dict", counted)
            assert transcript_enabled_from_config() is True
            assert calls["n"] == 0
        finally:
            reset_runtime_env_state_for_tests()


class TestOllamaOptionsConfig:
    def test_defaults_none_when_missing(self) -> None:
        assert ollama_options_from_config("/nonexistent/monkeybot.yaml") == (None, None)

    def test_reads_keep_alive_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  keep_alive: 60m\n", encoding="utf-8")
        assert ollama_options_from_config(str(config_path)) == ("60m", None)

    def test_keep_alive_zero_omits(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text('model:\n  keep_alive: "0"\n', encoding="utf-8")
        assert ollama_options_from_config(str(config_path)) == ("0", None)

    def test_keep_alive_empty_is_not_normalized_to_zero(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text('model:\n  keep_alive: ""\n', encoding="utf-8")
        assert ollama_options_from_config(str(config_path)) == ("", None)

    def test_keep_alive_rejects_bool(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  keep_alive: false\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="duration string"):
            ollama_options_from_config(str(config_path))

    def test_reads_num_ctx_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  num_ctx: 8192\n", encoding="utf-8")
        assert ollama_options_from_config(str(config_path)) == (None, 8192)

    def test_reads_both_from_yaml(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  keep_alive: 24h\n  num_ctx: 8192\n", encoding="utf-8")
        assert ollama_options_from_config(str(config_path)) == ("24h", 8192)

    def test_num_ctx_rejects_non_positive(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  num_ctx: 0\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="positive integer"):
            ollama_options_from_config(str(config_path))

    def test_num_ctx_rejects_non_integer(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  num_ctx: nope\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="positive integer"):
            ollama_options_from_config(str(config_path))

    def test_num_ctx_rejects_float(self, tmp_path: Path) -> None:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text("model:\n  num_ctx: 8192.7\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="positive integer"):
            ollama_options_from_config(str(config_path))

    def test_not_mapped_to_env(self) -> None:
        assert ("model", "keep_alive") not in ENV_MAP
        assert ("model", "num_ctx") not in ENV_MAP


class TestReadDefaultLinesFixed:
    def test_agent_default_is_2000(self) -> None:
        assert AGENT_READ_DEFAULT_LINES == 2000

    def test_retired_from_yaml(self) -> None:
        assert "read_default_lines" in RETIRED_TOOLS_KEYS
        assert ("tools", "read_default_lines") not in ENV_MAP
        assert ("runtime", "transcript_include_live") not in ENV_MAP
        assert ("runtime", "transcript_enabled") not in ENV_MAP
        found = warn_retired_tools_keys({"runtime": {"transcript_include_live": True}})
        assert found == ["transcript_include_live"]

    def test_yaml_key_warns_and_is_ignored(self) -> None:
        found = warn_retired_tools_keys({"tools": {"read_default_lines": 20000}})
        assert found == ["read_default_lines"]

    def test_read_file_tool_advertises_fixed_default(self) -> None:
        from monkeybot.core.context import _core_tool_defs

        tools = {t.name: t for t in _core_tool_defs()}
        read = tools["read_file"]
        assert str(AGENT_READ_DEFAULT_LINES) in read.description
        limit_desc = read.input_schema["properties"]["limit"]["description"]
        assert str(AGENT_READ_DEFAULT_LINES) in limit_desc
        assert "small" in limit_desc.lower() or "repeated" in limit_desc.lower()

    def test_default_limit_clamped_to_read_max(self, tmp_path: Path) -> None:
        from monkeybot.core.tools.workspace_service import WorkspaceFileService, WorkspaceSettings

        (tmp_path / "wide.txt").write_text("\n".join(f"L{i}" for i in range(100)), encoding="utf-8")
        svc = WorkspaceFileService(
            tmp_path,
            WorkspaceSettings(
                WORKSPACE_READ_MAX_LINES=40,
                WORKSPACE_READ_DEFAULT_LINES=AGENT_READ_DEFAULT_LINES,
            ),
        )
        result = svc.read_file("wide.txt")
        assert result["end_line"] - result["start_line"] + 1 == 40


class TestRetiredContextCuration:
    def test_section_retired_from_env_map(self) -> None:
        assert not any(section == "context_curation" for section, _ in ENV_MAP)

    def test_yaml_section_warns_once_and_is_ignored(self, caplog: pytest.LogCaptureFixture) -> None:
        reset_runtime_env_state_for_tests()
        leftover = {
            "context_curation": {
                "enabled": True,
                "memory_window_lines": 12,
            }
        }
        with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
            warn_retired_sections(leftover)
            warn_retired_sections(leftover)
            warn_retired_sections({})
        assert caplog.text.count("context_curation is retired and ignored") == 1


class TestRetiredKnowledge:
    def test_section_absent_from_env_map(self) -> None:
        assert not any(section == "knowledge" for section, _ in ENV_MAP)

    def test_yaml_section_warns_once_and_is_ignored(self, caplog: pytest.LogCaptureFixture) -> None:
        reset_runtime_env_state_for_tests()
        leftover = {"knowledge": {"enabled": True, "embeddings": {"enabled": False}}}
        with caplog.at_level("WARNING", logger="monkeybot.core.config.runtime_env"):
            warn_retired_sections(leftover)
            warn_retired_sections(leftover)
        assert caplog.text.count("knowledge is retired and ignored") == 1
        assert "context_curation" not in caplog.text


class TestRealtimeConfig:
    def _write_config(self, tmp_path: Path, yaml_text: str) -> Path:
        config_path = tmp_path / "monkeybot.yaml"
        config_path.write_text(yaml_text, encoding="utf-8")
        return config_path

    def test_defaults_when_missing(self) -> None:
        cfg = get_realtime_config("/nonexistent/monkeybot.yaml")
        assert cfg.enabled is False
        assert cfg.websocket.enabled is True
        assert cfg.websocket.port is None
        assert cfg.audio.input_format == "pcm_s16le_24khz_mono"
        assert cfg.session.max_duration_sec == 1800

    def test_parses_realtime_mode(self, tmp_path: Path) -> None:
        path = self._write_config(
            tmp_path,
            "harness:\n  mode: realtime\nrealtime:\n  session:\n    max_duration_sec: 900\n",
        )
        cfg = get_realtime_config(str(path))
        assert cfg.enabled is True
        assert cfg.session.max_duration_sec == 900

    def test_parses_nested_values(self, tmp_path: Path) -> None:
        path = self._write_config(
            tmp_path,
            "harness:\n  mode: realtime\n"
            "realtime:\n"
            "  websocket:\n    enabled: false\n    port: 9090\n"
            "  audio:\n    input_format: pcm_s16le_16khz_mono\n"
            "    chunk_ms: 100\n"
            "  session:\n    max_concurrent_sessions: 50\n",
        )
        cfg = get_realtime_config(str(path))
        assert cfg.enabled is True
        assert cfg.websocket.enabled is False
        assert cfg.websocket.port == 9090
        assert cfg.audio.input_format == "pcm_s16le_16khz_mono"
        assert cfg.audio.chunk_ms == 100
        assert cfg.session.max_concurrent_sessions == 50

    def test_parses_realtime_model_override(self, tmp_path: Path) -> None:
        path = self._write_config(
            tmp_path,
            "harness:\n  mode: realtime\n"
            "model:\n  provider: google_genai\n  name: gemini-2.5-flash\n"
            "realtime:\n"
            "  model:\n    name: gemini-3.1-flash-live-preview\n"
            "    provider: google_genai\n",
        )
        cfg = get_realtime_config(str(path))
        assert cfg.model.name == "gemini-3.1-flash-live-preview"
        assert cfg.model.provider == "google_genai"


class TestHarnessModeValidation:
    def test_default_mode_is_turn_based(self) -> None:
        validate_monkeybot_yaml_doc({"model": {"provider": "gemini", "name": "x"}})

    def test_accepts_realtime_with_gemini(self) -> None:
        validate_monkeybot_yaml_doc(
            {"harness": {"mode": "realtime"}, "model": {"provider": "gemini", "name": "x"}}
        )

    def test_rejects_realtime_with_non_gemini(self) -> None:
        with pytest.raises(ConfigError, match="does not support realtime mode"):
            validate_monkeybot_yaml_doc(
                {
                    "harness": {"mode": "realtime"},
                    "model": {"provider": "openai", "name": "x"},
                }
            )

    def test_accepts_realtime_model_provider_override(self) -> None:
        validate_monkeybot_yaml_doc(
            {
                "harness": {"mode": "realtime"},
                "model": {"provider": "anthropic", "name": "x"},
                "realtime": {"model": {"provider": "google_genai", "name": "gemini-live"}},
            }
        )

    def test_rejects_unsupported_realtime_model_provider_override(self) -> None:
        with pytest.raises(ConfigError, match="does not support realtime mode"):
            validate_monkeybot_yaml_doc(
                {
                    "harness": {"mode": "realtime"},
                    "model": {"provider": "gemini", "name": "x"},
                    "realtime": {"model": {"provider": "openai", "name": "gpt-realtime"}},
                }
            )

    def test_rejects_invalid_mode(self) -> None:
        with pytest.raises(ConfigError, match="not supported"):
            validate_monkeybot_yaml_doc({"harness": {"mode": "both"}})

    def test_rejects_invalid_audio_format(self) -> None:
        with pytest.raises(ConfigError, match="not supported"):
            validate_monkeybot_yaml_doc(
                {
                    "harness": {"mode": "turn_based"},
                    "realtime": {"audio": {"input_format": "mp3"}},
                }
            )

    def test_rejects_non_positive_session_value(self) -> None:
        with pytest.raises(ConfigError, match="positive number"):
            validate_monkeybot_yaml_doc({"realtime": {"session": {"max_duration_sec": -1}}})
