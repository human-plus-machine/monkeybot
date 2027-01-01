from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from monkeybot.core.config.realtime_config import RealtimeConfig, realtime_config_from_doc
from monkeybot.core.config.runtime_env import (
    _GCP_PROJECT_ENV_KEYS,
    CODING_DIFF_KEY,
    COMMANDS_DIFF_KEY,
    COMPUTER_ENABLED_DIFF_KEY,
    CONTENT_DIGEST_TIERS,
    ENV_FIELD_PATHS,
    ENV_MAP,
    ENV_TIERS,
    FAKE_PROVIDER_EVENTS_DIFF_KEY,
    MEMORY_ENABLED_DIFF_KEY,
    MODES_DIFF_KEY,
    PLANS_DIFF_KEY,
    REALTIME_MODEL_DIFF_KEY,
    RESUME_THINKING_BUDGET_DIFF_KEY,
    SCHEDULER_ENABLED_DIFF_KEY,
    SUBAGENTS_DIFF_KEY,
    TODO_LIST_ENABLED_DIFF_KEY,
    TODO_LIST_MIRROR_DIFF_KEY,
    TOOLS_DENIED_PATTERNS_DIFF_KEY,
    TRANSCRIPT_ENABLED_DIFF_KEY,
    VERIFIER_DIFF_KEY,
    WEB_SEARCH_BACKEND_DIFF_KEY,
    WEB_SEARCH_MAX_RESULTS_DIFF_KEY,
    WSP_DIFF_KEY,
    YAML_ONLY_ENV_KEYS,
    ConfigTier,
    _flatten_config,
    _load_yaml_file,
    _merge_with_includes,
    _resolve_config_path,
    _scalar_to_env,
    check_yaml_only_model_env,
    warn_ignored_computer_tools_env,
    warn_ignored_fake_provider_events_env,
    warn_ignored_memory_hook_env,
    warn_ignored_resume_thinking_budget_env,
    warn_ignored_scheduler_enabled_env,
    warn_ignored_todo_list_env,
    warn_ignored_tool_denied_patterns_env,
    warn_ignored_web_search_env,
    warn_retired_sections,
    warn_retired_tools_keys,
)
from monkeybot.core.config.settings import (
    CodingConfig,
    CommandsConfig,
    ConfigError,
    GoalsConfig,
    ModesConfig,
    PlansConfig,
    SubagentConfig,
    SubagentSettings,
    VerifierConfig,
    WspConfig,
    _bool_config_flag,
    _coding_section,
    _commands_section,
    _goals_section,
    _modes_section,
    _parse_subagent_entries,
    _persona_registry,
    _plans_section,
    _subagents_section,
    _verifier_section,
    _wsp_section,
)
from monkeybot.core.config.settings import (
    coding_config_from_section as _coding_config_from_section,
)
from monkeybot.core.config.settings import (
    commands_config_from_section as _commands_config_from_section,
)
from monkeybot.core.config.settings import (
    goals_config_from_section as _goals_config_from_section,
)
from monkeybot.core.config.settings import (
    modes_config_from_section as _modes_config_from_section,
)
from monkeybot.core.config.settings import (
    plans_config_from_section as _plans_config_from_section,
)
from monkeybot.core.config.settings import (
    subagent_settings_from_section as _subagent_settings_from_section,
)
from monkeybot.core.config.settings import (
    verifier_config_from_section as _verifier_config_from_section,
)
from monkeybot.core.config.settings import (
    wsp_config_from_section as _wsp_config_from_section,
)
from monkeybot.core.layout import (
    resolve_agent_path,
    resolve_agent_root,
    resolve_memory_storage_uri,
    resolve_sqlite_url,
)
from monkeybot.core.logging_utils import kv

logger = logging.getLogger(__name__)

_PATH_KEYS = frozenset(
    {
        "AGENT_MD",
        "MEMORY_PATH",
        "SKILLS_PATH",
        "MCP_CONFIG",
        "COMMAND_ALLOWLIST_CONFIG",
        "PERMISSION_CONFIG",
        "MONKEYBOT_WORKSPACE_ROOT",
    }
)

_PINNED_EXTRA_KEYS = (
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GCP_PROJECT_ID",
    "WORKSPACE_ROOT",
)

_DEFAULT_CONTENT_PATHS: dict[str, str] = {
    "AGENT_MD": "monkeybot_config/AGENT.md",
    "SKILLS_PATH": "skills",
    "MCP_CONFIG": "monkeybot_config/mcp.json",
    "COMMAND_ALLOWLIST_CONFIG": "monkeybot_config/command_allowlist.yaml",
    "PERMISSION_CONFIG": "monkeybot_config/permissions.yaml",
}

_PINNED_ENV: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class ModelConfig:
    provider: str | None = None
    name: str | None = None
    temperature: str | None = None
    max_tokens: str | None = None
    thinking_budget: str | None = None
    context_window: str | None = None
    max_turns: str | None = None
    provider_max_retries: str | None = None
    stream_idle_timeout_s: str | None = None
    max_request_bytes: str | None = None
    max_concurrency: str | None = None
    cache_retention: str | None = None
    vertex_project_id: str | None = None
    vertex_location: str | None = None
    anthropic_vertex_project_id: str | None = None
    anthropic_vertex_region: str | None = None
    fake_provider_events: str | None = None
    reasoning_effort: str | None = None


@dataclass(frozen=True, slots=True)
class PathsConfig:
    agent_md: str | None = None
    memory_path: str | None = None
    memory_storage_uri: str | None = None
    skills_path: str | None = None
    db_url: str | None = None
    mcp_config: str | None = None
    command_allowlist_config: str | None = None
    permission_config: str | None = None
    workspace_root: str | None = None
    agent_id: str | None = None
    approvals_config: str | None = None
    grants_config: str | None = None
    agent_md_digest: str | None = None
    skills_digest: str | None = None
    mcp_config_digest: str | None = None
    command_allowlist_digest: str | None = None
    permission_config_digest: str | None = None


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    log_level: str | None = None
    port: str | None = None
    gateway_port: str | None = None
    pending_response_timeout_sec: str | None = None
    sse_replay_max: str | None = None
    sse_nested_replay_max: str | None = None
    graceful_shutdown_timeout_sec: str | None = None
    cors_allow_origins: str | None = None
    emission_style: str | None = None
    harness_mode: str | None = None
    transcript_enabled: bool = False


@dataclass(frozen=True, slots=True)
class ToolsConfig:
    denied_patterns: tuple[str, ...] | None = None
    resume_thinking_budget: str | None = None
    web_search_backend: str | None = None
    web_search_max_results: str | None = None
    todo_list_enabled: str | None = None
    todo_list_mirror_to_disk: str | None = None
    computer_enabled: str | None = None
    sandbox_enabled: str | None = None
    sandbox_server_url: str | None = None
    sandbox_image: str | None = None
    sandbox_ttl_seconds: str | None = None
    sandbox_shared_filesystem: str | None = None
    sandbox_max_background_jobs: str | None = None
    sandbox_max_job_seconds: str | None = None
    sandbox_renew_interval_seconds: str | None = None
    sandbox_await_default_wait_seconds: str | None = None
    sandbox_await_max_wait_seconds: str | None = None
    sandbox_prewarm: str | None = None
    scheduler_enabled: str | None = None


@dataclass(frozen=True, slots=True)
class MemoryConfig:
    enabled: str | None = None
    backend: str | None = None
    embedding_model: str | None = None


@dataclass(frozen=True, slots=True)
class ConfigDiff:
    noop: bool
    changed_env_keys: frozenset[str]
    changed_content: frozenset[str]
    tiers: frozenset[ConfigTier]
    warnings: tuple[str, ...] = ()

    @staticmethod
    def unchanged() -> ConfigDiff:
        return ConfigDiff(
            noop=True,
            changed_env_keys=frozenset(),
            changed_content=frozenset(),
            tiers=frozenset(),
            warnings=(),
        )


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    revision: int
    digest: str
    source_path: Path | None
    loaded_at: float
    model: ModelConfig
    paths: PathsConfig
    gateway: GatewayConfig
    tools: ToolsConfig
    memory: MemoryConfig
    realtime: RealtimeConfig
    subagents: Mapping[str, SubagentConfig]
    subagent_settings: SubagentSettings
    verifier: VerifierConfig
    env_values: Mapping[str, str]
    coding: CodingConfig = field(default_factory=CodingConfig)
    goals: GoalsConfig = field(default_factory=GoalsConfig)
    wsp: WspConfig = field(default_factory=WspConfig)
    modes: ModesConfig = field(default_factory=ModesConfig)
    plans: PlansConfig = field(default_factory=PlansConfig)
    commands: CommandsConfig = field(default_factory=CommandsConfig)
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "env_values", MappingProxyType(dict(self.env_values)))
        object.__setattr__(self, "subagents", MappingProxyType(dict(self.subagents)))


def env_field_value(cfg: RuntimeConfig, env_name: str) -> Any:
    path = ENV_FIELD_PATHS[env_name]
    current: Any = cfg
    for part in path.split("."):
        current = getattr(current, part)
    return current


class ConfigStore:
    __slots__ = (
        "_current",
        "_config_path",
        "_agent_root",
        "_lock",
        "_source_digest",
        "_overlays",
        "_prepared_disk",
    )

    def __init__(self) -> None:
        self._current: RuntimeConfig | None = None
        self._config_path: Path | None = None
        self._agent_root: Path | None = None
        self._lock = threading.Lock()
        self._source_digest: str | None = None
        self._overlays: dict[str, str] = {}
        self._prepared_disk: dict[int, str] = {}

    def current(self) -> RuntimeConfig:
        with self._lock:
            cfg = self._current
        if cfg is None:
            raise RuntimeError("RuntimeConfig has not been loaded")
        return cfg

    def current_or_none(self) -> RuntimeConfig | None:
        with self._lock:
            return self._current

    def prepare_reload(
        self, *, config_path: Path | None = None, agent_root: Path | None = None
    ) -> tuple[RuntimeConfig, ConfigDiff]:
        with self._lock:
            path = self._config_path if config_path is None else config_path
            root = self._agent_root if agent_root is None else agent_root
            current = self._current
            source_digest = self._source_digest
            overlays = dict(self._overlays)
        built = build_runtime_config(config_path=path, agent_root=root, revision=0)
        if current is not None and source_digest is not None and built.digest == source_digest:
            logger.info(
                "config snapshot prepared %s",
                kv(revision=current.revision, digest=current.digest, noop=True),
            )
            return current, ConfigDiff.unchanged()
        prepared = _apply_overlays(built, overlays, base_digest=built.digest)
        diff = (
            diff_runtime_configs(current, prepared)
            if current is not None
            else ConfigDiff(
                noop=False,
                changed_env_keys=frozenset(prepared.env_values),
                changed_content=frozenset(),
                tiers=frozenset(ENV_TIERS[k] for k in prepared.env_values if k in ENV_TIERS),
                warnings=prepared.warnings,
            )
        )
        if current is not None:
            diff = _flag_restart_keys_hidden_by_overlay(diff, built, overlays)
        with self._lock:
            self._prepared_disk[id(prepared)] = built.digest
        return prepared, diff

    def commit(
        self,
        cfg: RuntimeConfig,
        *,
        config_path: Path | None = None,
        agent_root: Path | None = None,
    ) -> RuntimeConfig:
        with self._lock:
            path = self._config_path if config_path is None else config_path
            root = self._agent_root if agent_root is None else agent_root
            current = self._current
            revision = 1 if current is None else current.revision + 1
            disk_digest = self._prepared_disk.pop(id(cfg), cfg.digest)
            published = _apply_overlays(
                replace(cfg, revision=revision),
                self._overlays,
                base_digest=disk_digest,
            )
            self._current = published
            self._config_path = path
            self._agent_root = root
            self._source_digest = disk_digest
        logger.info(
            "config snapshot published %s",
            kv(revision=published.revision, digest=published.digest, noop=False),
        )
        return published

    def reload(
        self, *, config_path: Path | None = None, agent_root: Path | None = None
    ) -> tuple[RuntimeConfig, ConfigDiff]:
        cfg, diff = self.prepare_reload(config_path=config_path, agent_root=agent_root)
        if not diff.noop:
            cfg = self.commit(cfg, config_path=config_path, agent_root=agent_root)
        return cfg, diff

    def _set(
        self,
        cfg: RuntimeConfig,
        *,
        config_path: Path | None,
        agent_root: Path | None,
    ) -> None:
        with self._lock:
            self._current = cfg
            self._config_path = config_path
            self._agent_root = agent_root
            self._source_digest = cfg.digest

    def _overlay_env(self, updates: Mapping[str, str]) -> None:
        with self._lock:
            cfg = self._current
            if cfg is None:
                return
            merged = dict(cfg.env_values)
            changed = False
            for key, value in updates.items():
                self._overlays[key] = value
                if merged.get(key) != value:
                    merged[key] = value
                    changed = True
            if not changed:
                return
            base = self._source_digest or cfg.digest
            self._current = _snapshot_with_env(cfg, merged, base_digest=base)

    def _reset(self) -> None:
        with self._lock:
            self._current = None
            self._config_path = None
            self._agent_root = None
            self._source_digest = None
            self._overlays = {}
            self._prepared_disk = {}


_PROCESS_STORE = ConfigStore()


def get_config_store() -> ConfigStore:
    return _PROCESS_STORE


def env_value(cfg: RuntimeConfig | None, key: str, default: str = "") -> str:
    if cfg is not None:
        val = cfg.env_values.get(key)
        return val if val is not None else default
    return os.environ.get(key, default)


def env_flag(cfg: RuntimeConfig | None, key: str, *, default: bool) -> bool:
    raw = env_value(cfg, key, "true" if default else "false").strip().lower()
    if default:
        return raw not in {"0", "false", "no", "off"}
    return raw in {"1", "true", "yes", "on"}


def current_env(key: str, default: str = "") -> str:
    return env_value(get_config_store().current_or_none(), key, default)


def env_value_or_current(cfg: RuntimeConfig | None, key: str, default: str = "") -> str:
    if cfg is not None:
        return env_value(cfg, key, default)
    return current_env(key, default)


def current_env_flag(key: str, *, default: bool) -> bool:
    return env_flag(get_config_store().current_or_none(), key, default=default)


def current_env_or_none(key: str) -> str | None:
    cfg = get_config_store().current_or_none()
    if cfg is not None:
        return cfg.env_values.get(key)
    return os.environ.get(key)


def context_window_tokens(cfg: RuntimeConfig | None = None, default: int = 200_000) -> int:
    if cfg is None:
        cfg = get_config_store().current_or_none()
    raw = env_value(cfg, "MODEL_CONTEXT_WINDOW", str(default)).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning("invalid MODEL_CONTEXT_WINDOW %s", raw)
        return default


def overlay_env_values(updates: Mapping[str, str]) -> None:
    get_config_store()._overlay_env(updates)


RELOAD_PIN_ALLOWLIST: frozenset[str] = frozenset(
    {
        "MONKEYBOT_COMPUTER_TOOLS",
    }
)


def pinned_env_names() -> frozenset[str]:
    if _PINNED_ENV is None:
        return frozenset()
    return frozenset(_PINNED_ENV)


def apply_reload_env_patch(patch: Mapping[str, str]) -> dict[str, str]:
    pinned = _capture_pins()
    applied: dict[str, str] = {}
    for key, value in patch.items():
        if key not in RELOAD_PIN_ALLOWLIST or not isinstance(value, str):
            continue
        pinned[key] = value
        os.environ[key] = value
        applied[key] = value
    logger.info("reload env patch applied %s", kv(keys=",".join(sorted(applied))))
    return applied


def capture_reload_pins(keys: Iterable[str]) -> dict[str, tuple[str | None, str | None]]:
    current = _PINNED_ENV or {}
    return {key: (current.get(key), os.environ.get(key)) for key in keys}


def restore_reload_pins(prev: Mapping[str, tuple[str | None, str | None]]) -> None:
    global _PINNED_ENV
    if _PINNED_ENV is None:
        _PINNED_ENV = {}
    for key, (pin_value, environ_value) in prev.items():
        if pin_value is None:
            _PINNED_ENV.pop(key, None)
        else:
            _PINNED_ENV[key] = pin_value
        if environ_value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = environ_value
    logger.info("reload env patch rolled back %s", kv(keys=",".join(sorted(prev))))


def reset_snapshot_state_for_tests() -> None:
    global _PINNED_ENV
    _PINNED_ENV = None
    _PROCESS_STORE._reset()


def load_into_store(
    *, config_path: Path | None = None, agent_root: Path | None = None
) -> RuntimeConfig:
    cfg = build_runtime_config(config_path=config_path, agent_root=agent_root, revision=1)
    _PROCESS_STORE._set(cfg, config_path=config_path, agent_root=agent_root)
    return cfg


def build_runtime_config(
    *,
    config_path: Path | None = None,
    agent_root: Path | None = None,
    revision: int = 0,
) -> RuntimeConfig:
    pinned = _capture_pins()
    source_path, merged = _load_merged_yaml(config_path=config_path, agent_root=agent_root)
    warn_retired_tools_keys(merged)
    warn_retired_sections(merged)
    check_yaml_only_model_env(merged)
    warn_ignored_memory_hook_env()
    warn_ignored_tool_denied_patterns_env()
    warn_ignored_fake_provider_events_env()
    warn_ignored_resume_thinking_budget_env()
    warn_ignored_scheduler_enabled_env()
    warn_ignored_todo_list_env()
    warn_ignored_web_search_env()
    warn_ignored_computer_tools_env()
    anchor = agent_root or resolve_agent_root(config_path=source_path)
    env_values = _effective_env(_flatten_config(merged), pinned, anchor)
    content = _content_digests(env_values, anchor)
    digest = _compute_digest(merged=merged, pinned=pinned, content=content)
    parse_warnings: list[str] = []
    subagents, subagent_settings = _parse_subagents(merged, warnings=parse_warnings)
    verifier = _parse_verifier(merged, warnings=parse_warnings)
    coding = _parse_coding(merged, warnings=parse_warnings)
    goals = _parse_goals(merged, warnings=parse_warnings)
    wsp = _parse_wsp(merged)
    modes = _parse_modes(merged, subagents=subagents)
    plans = _parse_plans(merged)
    commands = _parse_commands(merged, modes=modes)
    return RuntimeConfig(
        revision=revision,
        digest=digest,
        source_path=source_path,
        loaded_at=time.time(),
        model=_model_from_env(
            env_values, fake_provider_events=_fake_provider_events_from_doc(merged)
        ),
        paths=_paths_from_env(env_values, content),
        gateway=_gateway_from_env(
            env_values,
            transcript_enabled=_transcript_enabled_from_doc(merged),
        ),
        tools=_tools_from_env(
            env_values,
            denied_patterns=_denied_patterns_from_doc(merged),
            resume_thinking_budget=_resume_thinking_budget_from_doc(merged),
            scheduler_enabled=_scheduler_enabled_from_doc(merged),
            todo_list_enabled=_todo_list_scalar(merged, "enabled"),
            todo_list_mirror_to_disk=_todo_list_scalar(merged, "mirror_to_disk"),
            web_search_backend=_web_search_scalar(merged, "backend"),
            web_search_max_results=_web_search_scalar(merged, "max_results"),
            computer_enabled=_computer_enabled_from_doc(merged),
        ),
        memory=_memory_from_env(
            env_values,
            enabled="true" if _memory_enabled(merged) else "false",
        ),
        realtime=realtime_config_from_doc(merged, env_values),
        subagents=subagents,
        subagent_settings=subagent_settings,
        verifier=verifier,
        env_values=env_values,
        coding=coding,
        goals=goals,
        wsp=wsp,
        modes=modes,
        plans=plans,
        commands=commands,
        warnings=tuple(parse_warnings),
    )


def _flag_restart_keys_hidden_by_overlay(
    diff: ConfigDiff, built: RuntimeConfig, overlays: Mapping[str, str]
) -> ConfigDiff:
    hidden = frozenset(
        key
        for key, overlay in overlays.items()
        if ENV_TIERS.get(key) is ConfigTier.RESTART
        and (disk := built.env_values.get(key)) is not None
        and disk != overlay
    )
    if not hidden:
        return diff
    return ConfigDiff(
        noop=False,
        changed_env_keys=diff.changed_env_keys | hidden,
        changed_content=diff.changed_content,
        tiers=diff.tiers | {ConfigTier.RESTART},
        warnings=diff.warnings,
    )


def diff_runtime_configs(old: RuntimeConfig, new: RuntimeConfig) -> ConfigDiff:
    if old.digest == new.digest:
        return ConfigDiff.unchanged()
    changed_env: set[str] = set()
    for key in set(old.env_values) | set(new.env_values):
        if old.env_values.get(key) != new.env_values.get(key):
            changed_env.add(key)
    changed_content: set[str] = set()
    old_content = _paths_content(old.paths)
    new_content = _paths_content(new.paths)
    for name, digest in new_content.items():
        if old_content.get(name) != digest:
            changed_content.add(name)
            env_key = CONTENT_DIGEST_TIERS.get(name)
            if env_key is not None:
                changed_env.add(env_key)
    if dict(old.subagents) != dict(new.subagents):
        changed_content.add("subagents")
        changed_env.add(SUBAGENTS_DIFF_KEY)
    if old.subagent_settings != new.subagent_settings:
        changed_content.add("subagent_settings")
        changed_env.add(SUBAGENTS_DIFF_KEY)
    if old.verifier != new.verifier:
        changed_content.add("verifier")
        changed_env.add(VERIFIER_DIFF_KEY)
    if old.coding != new.coding:
        changed_content.add("coding")
        changed_env.add(CODING_DIFF_KEY)
    if old.wsp != new.wsp:
        changed_content.add("wsp")
        changed_env.add(WSP_DIFF_KEY)
    if old.modes != new.modes:
        changed_content.add("modes")
        changed_env.add(MODES_DIFF_KEY)
    if old.plans != new.plans:
        changed_content.add("plans")
        changed_env.add(PLANS_DIFF_KEY)
    if old.commands != new.commands:
        changed_content.add("commands")
        changed_env.add(COMMANDS_DIFF_KEY)
    if old.memory.enabled != new.memory.enabled:
        changed_content.add("memory")
        changed_env.add(MEMORY_ENABLED_DIFF_KEY)
    if old.tools.denied_patterns != new.tools.denied_patterns:
        changed_content.add("denied_patterns")
        changed_env.add(TOOLS_DENIED_PATTERNS_DIFF_KEY)
    if old.model.fake_provider_events != new.model.fake_provider_events:
        changed_content.add("fake_provider_events")
        changed_env.add(FAKE_PROVIDER_EVENTS_DIFF_KEY)
    if old.tools.resume_thinking_budget != new.tools.resume_thinking_budget:
        changed_content.add("resume_thinking_budget")
        changed_env.add(RESUME_THINKING_BUDGET_DIFF_KEY)
    if old.tools.scheduler_enabled != new.tools.scheduler_enabled:
        changed_content.add("scheduler_enabled")
        changed_env.add(SCHEDULER_ENABLED_DIFF_KEY)
    if old.tools.todo_list_enabled != new.tools.todo_list_enabled:
        changed_content.add("todo_list_enabled")
        changed_env.add(TODO_LIST_ENABLED_DIFF_KEY)
    if old.tools.todo_list_mirror_to_disk != new.tools.todo_list_mirror_to_disk:
        changed_content.add("todo_list_mirror_to_disk")
        changed_env.add(TODO_LIST_MIRROR_DIFF_KEY)
    if old.tools.web_search_backend != new.tools.web_search_backend:
        changed_content.add("web_search_backend")
        changed_env.add(WEB_SEARCH_BACKEND_DIFF_KEY)
    if old.tools.web_search_max_results != new.tools.web_search_max_results:
        changed_content.add("web_search_max_results")
        changed_env.add(WEB_SEARCH_MAX_RESULTS_DIFF_KEY)
    if old.tools.computer_enabled != new.tools.computer_enabled:
        changed_content.add("computer_enabled")
        changed_env.add(COMPUTER_ENABLED_DIFF_KEY)
    if old.realtime.model != new.realtime.model:
        changed_content.add("realtime_model")
        changed_env.add(REALTIME_MODEL_DIFF_KEY)
    if old.gateway.transcript_enabled != new.gateway.transcript_enabled:
        changed_content.add("transcript_enabled")
        changed_env.add(TRANSCRIPT_ENABLED_DIFF_KEY)
    tiers = {ENV_TIERS[k] for k in changed_env if k in ENV_TIERS}
    if SUBAGENTS_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if VERIFIER_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if CODING_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if MEMORY_ENABLED_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if TOOLS_DENIED_PATTERNS_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if FAKE_PROVIDER_EVENTS_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if RESUME_THINKING_BUDGET_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    if SCHEDULER_ENABLED_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if TODO_LIST_ENABLED_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    if TODO_LIST_MIRROR_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    if WEB_SEARCH_BACKEND_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if WEB_SEARCH_MAX_RESULTS_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if COMPUTER_ENABLED_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if WSP_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    if MODES_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    if PLANS_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if COMMANDS_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    if REALTIME_MODEL_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.REBUILD)
    if TRANSCRIPT_ENABLED_DIFF_KEY in changed_env:
        tiers.add(ConfigTier.HOT)
    return ConfigDiff(
        noop=False,
        changed_env_keys=frozenset(changed_env),
        changed_content=frozenset(changed_content),
        tiers=frozenset(tiers),
        warnings=new.warnings,
    )


def _capture_pins() -> dict[str, str]:
    global _PINNED_ENV
    if _PINNED_ENV is not None:
        return _PINNED_ENV
    pinned: dict[str, str] = {}
    for env_name in ENV_MAP.values():
        if env_name in YAML_ONLY_ENV_KEYS:
            continue
        if env_name in os.environ:
            pinned[env_name] = os.environ[env_name]
    for extra in _PINNED_EXTRA_KEYS:
        if extra in os.environ:
            pinned[extra] = os.environ[extra]
    _PINNED_ENV = pinned
    return pinned


def _load_merged_yaml(
    *, config_path: Path | None, agent_root: Path | None
) -> tuple[Path | None, dict[str, Any]]:
    if config_path is not None:
        root = _load_yaml_file(config_path)
        return config_path, _merge_with_includes(config_path, root)
    path = _resolve_config_path(agent_root=agent_root)
    if path is None:
        return None, {}
    root = _load_yaml_file(path)
    return path, _merge_with_includes(path, root)


def _resolve_yaml_value(env_key: str, env_val: str, anchor: Path) -> str:
    if env_key in _PATH_KEYS:
        return str(resolve_agent_path(env_val, anchor))
    if env_key == "DB_URL":
        return resolve_sqlite_url(env_val, anchor)
    if env_key == "MEMORY_STORAGE_URI":
        return resolve_memory_storage_uri(env_val, anchor)
    return env_val


def _effective_env(
    flat: Mapping[str, str], pinned: Mapping[str, str], anchor: Path
) -> dict[str, str]:
    google_cloud_project = (pinned.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    out: dict[str, str] = {}
    for env_key, env_val in flat.items():
        if env_key in pinned:
            continue
        if env_key == "MONKEYBOT_WORKSPACE_ROOT" and pinned.get("WORKSPACE_ROOT"):
            continue
        if env_key in _GCP_PROJECT_ENV_KEYS and google_cloud_project:
            out[env_key] = google_cloud_project
            continue
        out[env_key] = _resolve_yaml_value(env_key, env_val, anchor)
    for env_key in ENV_MAP.values():
        if env_key in pinned:
            out[env_key] = pinned[env_key]
    for extra in _PINNED_EXTRA_KEYS:
        if extra in pinned:
            out[extra] = pinned[extra]
    return out


_HASH_CHUNK = 65536
_SKILLS_HASH_MAX_FILES = 2048


def _update_digest_from_file(digest: Any, path: Path) -> None:
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            digest.update(chunk)


def _hash_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    _update_digest_from_file(digest, path)
    return digest.hexdigest()


def _hash_tree(path: Path) -> str | None:
    if path.is_file():
        return _hash_file(path)
    if not path.is_dir():
        return None
    files: list[Path] = []
    truncated = False
    for child in path.rglob("*"):
        try:
            is_file = child.is_file()
        except OSError:
            continue
        if not is_file:
            continue
        files.append(child)
        if len(files) >= _SKILLS_HASH_MAX_FILES:
            truncated = True
            break
    files.sort(key=lambda p: p.as_posix())
    digest = hashlib.sha256()
    for child in files:
        try:
            st = child.stat()
            rel = child.relative_to(path).as_posix().encode()
        except OSError:
            continue
        digest.update(rel)
        digest.update(b"\0")
        digest.update(f"{st.st_mtime_ns}:{st.st_size}".encode())
        digest.update(b"\0")
    if truncated:
        digest.update(b"truncated\0")
        logger.warning(
            "skills tree hash capped at %s files: %s",
            _SKILLS_HASH_MAX_FILES,
            path,
        )
    return digest.hexdigest()


def _resolved_content_path(env_values: Mapping[str, str], env_key: str, anchor: Path) -> Path:
    raw = env_values.get(env_key) or _DEFAULT_CONTENT_PATHS[env_key]
    return resolve_agent_path(raw, anchor)


def _content_digests(env_values: Mapping[str, str], anchor: Path) -> dict[str, str | None]:
    return {
        "agent_md": _hash_file(_resolved_content_path(env_values, "AGENT_MD", anchor)),
        "skills": _hash_tree(_resolved_content_path(env_values, "SKILLS_PATH", anchor)),
        "mcp_config": _hash_file(_resolved_content_path(env_values, "MCP_CONFIG", anchor)),
        "command_allowlist": _hash_file(
            _resolved_content_path(env_values, "COMMAND_ALLOWLIST_CONFIG", anchor)
        ),
        "permission_config": _hash_file(
            _resolved_content_path(env_values, "PERMISSION_CONFIG", anchor)
        ),
    }


def _paths_content(paths: PathsConfig) -> dict[str, str | None]:
    return {
        "agent_md": paths.agent_md_digest,
        "skills": paths.skills_digest,
        "mcp_config": paths.mcp_config_digest,
        "command_allowlist": paths.command_allowlist_digest,
        "permission_config": paths.permission_config_digest,
    }


def _compute_digest(
    *,
    merged: Mapping[str, Any],
    pinned: Mapping[str, str],
    content: Mapping[str, str | None],
) -> str:
    payload = {
        "yaml": merged,
        "pinned": {k: pinned[k] for k in sorted(pinned)},
        "content": content,
    }
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _digest_with_env(base_digest: str, env_values: Mapping[str, str]) -> str:
    payload = {"base": base_digest, "env": {k: env_values[k] for k in sorted(env_values)}}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _snapshot_with_env(
    cfg: RuntimeConfig, merged: dict[str, str], *, base_digest: str
) -> RuntimeConfig:
    return replace(
        cfg,
        env_values=merged,
        digest=_digest_with_env(base_digest, merged),
        model=_model_from_env(merged, fake_provider_events=cfg.model.fake_provider_events),
        paths=_paths_from_env(merged, _paths_content(cfg.paths)),
        gateway=_gateway_from_env(
            merged,
            transcript_enabled=cfg.gateway.transcript_enabled,
        ),
        tools=_tools_from_env(
            merged,
            denied_patterns=cfg.tools.denied_patterns,
            resume_thinking_budget=cfg.tools.resume_thinking_budget,
            scheduler_enabled=cfg.tools.scheduler_enabled,
            todo_list_enabled=cfg.tools.todo_list_enabled,
            todo_list_mirror_to_disk=cfg.tools.todo_list_mirror_to_disk,
            web_search_backend=cfg.tools.web_search_backend,
            web_search_max_results=cfg.tools.web_search_max_results,
            computer_enabled=cfg.tools.computer_enabled,
        ),
        memory=_memory_from_env(merged, enabled=cfg.memory.enabled),
    )


def _apply_overlays(
    cfg: RuntimeConfig, overlays: Mapping[str, str], *, base_digest: str
) -> RuntimeConfig:
    if not overlays:
        return cfg
    merged = dict(cfg.env_values)
    changed = False
    for key, value in overlays.items():
        if merged.get(key) != value:
            merged[key] = value
            changed = True
    if not changed:
        return cfg
    return _snapshot_with_env(cfg, merged, base_digest=base_digest)


def _model_from_env(
    env: Mapping[str, str], *, fake_provider_events: str | None = None
) -> ModelConfig:
    return ModelConfig(
        provider=env.get("MODEL_PROVIDER"),
        name=env.get("MODEL_NAME"),
        temperature=env.get("MODEL_TEMPERATURE"),
        max_tokens=env.get("MODEL_MAX_TOKENS"),
        thinking_budget=env.get("MODEL_THINKING_BUDGET"),
        context_window=env.get("MODEL_CONTEXT_WINDOW"),
        max_turns=env.get("MAX_TURNS"),
        provider_max_retries=env.get("PROVIDER_MAX_RETRIES"),
        stream_idle_timeout_s=env.get("STREAM_IDLE_TIMEOUT_S"),
        max_request_bytes=env.get("MODEL_MAX_REQUEST_BYTES"),
        max_concurrency=env.get("MODEL_MAX_CONCURRENCY"),
        cache_retention=env.get("MODEL_CACHE_RETENTION"),
        vertex_project_id=env.get("VERTEX_AI_PROJECT_ID"),
        vertex_location=env.get("VERTEX_AI_LOCATION"),
        anthropic_vertex_project_id=env.get("ANTHROPIC_VERTEX_PROJECT_ID"),
        anthropic_vertex_region=env.get("ANTHROPIC_VERTEX_REGION"),
        fake_provider_events=fake_provider_events,
        reasoning_effort=env.get("MODEL_REASONING_EFFORT"),
    )


def _paths_from_env(env: Mapping[str, str], content: Mapping[str, str | None]) -> PathsConfig:
    return PathsConfig(
        agent_md=env.get("AGENT_MD"),
        memory_path=env.get("MEMORY_PATH"),
        memory_storage_uri=env.get("MEMORY_STORAGE_URI"),
        skills_path=env.get("SKILLS_PATH"),
        db_url=env.get("DB_URL"),
        mcp_config=env.get("MCP_CONFIG"),
        command_allowlist_config=env.get("COMMAND_ALLOWLIST_CONFIG"),
        permission_config=env.get("PERMISSION_CONFIG"),
        workspace_root=env.get("MONKEYBOT_WORKSPACE_ROOT"),
        agent_id=env.get("MONKEYBOT_AGENT_ID"),
        approvals_config=env.get("MONKEYBOT_APPROVALS_CONFIG"),
        grants_config=env.get("MONKEYBOT_GRANTS_CONFIG"),
        agent_md_digest=content.get("agent_md"),
        skills_digest=content.get("skills"),
        mcp_config_digest=content.get("mcp_config"),
        command_allowlist_digest=content.get("command_allowlist"),
        permission_config_digest=content.get("permission_config"),
    )


def _transcript_enabled_from_doc(doc: Mapping[str, Any]) -> bool:
    return _bool_config_flag(
        dict(doc),
        "runtime",
        "transcript_enabled",
        default=False,
        label="runtime.transcript_enabled",
    )


def _gateway_from_env(env: Mapping[str, str], *, transcript_enabled: bool = False) -> GatewayConfig:
    return GatewayConfig(
        log_level=env.get("LOG_LEVEL"),
        port=env.get("PORT"),
        gateway_port=env.get("GATEWAY_PORT"),
        pending_response_timeout_sec=env.get("PENDING_RESPONSE_TIMEOUT_SEC"),
        sse_replay_max=env.get("SSE_REPLAY_MAX"),
        sse_nested_replay_max=env.get("SSE_NESTED_REPLAY_MAX"),
        graceful_shutdown_timeout_sec=env.get("GRACEFUL_SHUTDOWN_TIMEOUT_SEC"),
        cors_allow_origins=env.get("MONKEYBOT_CORS_ALLOW_ORIGINS"),
        emission_style=env.get("MONKEYBOT_EMISSION_STYLE"),
        harness_mode=env.get("MONKEYBOT_HARNESS_MODE"),
        transcript_enabled=transcript_enabled,
    )


_DEFAULT_DENIED_PATTERNS: tuple[str, ...] = ("rm -rf", "/etc/passwd", "DROP TABLE")


def resolve_fake_provider_events(cfg: RuntimeConfig | None) -> str:
    if cfg is None or not cfg.model.fake_provider_events:
        return ""
    return cfg.model.fake_provider_events


def _fake_provider_events_from_doc(doc: Mapping[str, Any]) -> str | None:
    section = doc.get("fake_provider")
    if not isinstance(section, dict) or "events_json" not in section:
        return None
    raw = section.get("events_json")
    if isinstance(raw, str):
        return raw
    return None


def resolve_tool_denied_patterns(cfg: RuntimeConfig | None) -> list[str]:
    if cfg is None or cfg.tools.denied_patterns is None:
        return list(_DEFAULT_DENIED_PATTERNS)
    return list(cfg.tools.denied_patterns)


def _denied_patterns_from_doc(doc: Mapping[str, Any]) -> tuple[str, ...] | None:
    tools = doc.get("tools")
    if not isinstance(tools, dict) or "denied_patterns" not in tools:
        return None
    raw = tools.get("denied_patterns")
    if raw is None:
        return None
    if isinstance(raw, str):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    if isinstance(raw, list):
        parts = [str(item).strip() for item in raw]
        return tuple(part for part in parts if part)
    return None


def _resume_thinking_budget_from_doc(doc: Mapping[str, Any]) -> str | None:
    compression = doc.get("compression")
    if not isinstance(compression, dict) or "resume_thinking_budget" not in compression:
        return None
    raw = compression.get("resume_thinking_budget")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        int(text)
    except ValueError:
        return None
    return text


def _scheduler_enabled_from_doc(doc: Mapping[str, Any]) -> str | None:
    scheduler = doc.get("scheduler")
    if not isinstance(scheduler, dict) or "enabled" not in scheduler:
        return None
    return _scalar_to_env(scheduler.get("enabled"))


_TODO_LIST_OFF = frozenset({"0", "false", "no", "off"})


def _todo_list_scalar(doc: Mapping[str, Any], key: str) -> str | None:
    section = doc.get("todo_list")
    if not isinstance(section, dict) or key not in section:
        return None
    return _scalar_to_env(section.get(key))


def _todo_list_flag(raw: str | None) -> bool:
    if raw is None:
        return True
    return raw.strip().lower() not in _TODO_LIST_OFF


def resolve_todo_list_enabled(cfg: RuntimeConfig | None) -> bool:
    if cfg is None:
        return True
    return _todo_list_flag(cfg.tools.todo_list_enabled)


def resolve_todo_list_mirror_to_disk(cfg: RuntimeConfig | None) -> bool:
    if cfg is None:
        return True
    return _todo_list_flag(cfg.tools.todo_list_mirror_to_disk)


def _web_search_scalar(doc: Mapping[str, Any], key: str) -> str | None:
    section = doc.get("web_search")
    if not isinstance(section, dict) or key not in section:
        return None
    return _scalar_to_env(section.get(key))


_DEFAULT_WEB_SEARCH_BACKEND = "duckduckgo"
_DEFAULT_WEB_SEARCH_MAX_RESULTS = 5


def resolve_web_search_backend(cfg: RuntimeConfig | None) -> str:
    raw = None if cfg is None else cfg.tools.web_search_backend
    if raw is None:
        return _DEFAULT_WEB_SEARCH_BACKEND
    return raw.lower().strip()


def resolve_web_search_max_results(cfg: RuntimeConfig | None) -> int:
    raw = None if cfg is None else cfg.tools.web_search_max_results
    if raw is None:
        return _DEFAULT_WEB_SEARCH_MAX_RESULTS
    return int(raw)


def _computer_enabled_from_doc(doc: Mapping[str, Any]) -> str | None:
    computer = doc.get("computer")
    if not isinstance(computer, dict) or "enabled" not in computer:
        return None
    return _scalar_to_env(computer.get("enabled"))


def _tools_from_env(
    env: Mapping[str, str],
    *,
    denied_patterns: tuple[str, ...] | None = None,
    resume_thinking_budget: str | None = None,
    scheduler_enabled: str | None = None,
    todo_list_enabled: str | None = None,
    todo_list_mirror_to_disk: str | None = None,
    web_search_backend: str | None = None,
    web_search_max_results: str | None = None,
    computer_enabled: str | None = None,
) -> ToolsConfig:
    return ToolsConfig(
        denied_patterns=denied_patterns,
        resume_thinking_budget=resume_thinking_budget,
        web_search_backend=web_search_backend,
        web_search_max_results=web_search_max_results,
        todo_list_enabled=todo_list_enabled,
        todo_list_mirror_to_disk=todo_list_mirror_to_disk,
        computer_enabled=computer_enabled,
        sandbox_enabled=env.get("SANDBOX_ENABLED"),
        sandbox_server_url=env.get("SANDBOX_SERVER_URL"),
        sandbox_image=env.get("SANDBOX_IMAGE"),
        sandbox_ttl_seconds=env.get("SANDBOX_TTL_SECONDS"),
        sandbox_shared_filesystem=env.get("SANDBOX_SHARED_FILESYSTEM"),
        sandbox_max_background_jobs=env.get("SANDBOX_MAX_BACKGROUND_JOBS"),
        sandbox_max_job_seconds=env.get("SANDBOX_MAX_JOB_SECONDS"),
        sandbox_renew_interval_seconds=env.get("SANDBOX_RENEW_INTERVAL_SECONDS"),
        sandbox_await_default_wait_seconds=env.get("SANDBOX_AWAIT_DEFAULT_WAIT_SECONDS"),
        sandbox_await_max_wait_seconds=env.get("SANDBOX_AWAIT_MAX_WAIT_SECONDS"),
        sandbox_prewarm=env.get("SANDBOX_PREWARM"),
        scheduler_enabled=scheduler_enabled,
    )


def _memory_enabled(doc: Mapping[str, Any]) -> bool:
    from monkeybot.core.memory.config import resolve_memory_enabled

    return resolve_memory_enabled(doc)


def _memory_from_env(env: Mapping[str, str], *, enabled: str | None) -> MemoryConfig:
    return MemoryConfig(
        enabled=enabled,
        backend=env.get("MEMPALACE_BACKEND"),
        embedding_model=env.get("MEMPALACE_EMBEDDING_MODEL"),
    )


def _parse_subagents(
    doc: Mapping[str, Any],
    *,
    warnings: list[str] | None = None,
) -> tuple[dict[str, SubagentConfig], SubagentSettings]:
    try:
        section = _subagents_section(dict(doc))
        settings = _subagent_settings_from_section(section)
    except ConfigError as exc:
        logger.warning("Ignoring invalid subagents section during snapshot load: %s", exc)
        if warnings is not None:
            warnings.append(f"subagents: {exc}")
        return {}, SubagentSettings()
    personas = _persona_registry(_parse_subagent_entries(section.get("personas")))
    return personas, settings


def _parse_verifier(
    doc: Mapping[str, Any],
    *,
    warnings: list[str] | None = None,
) -> VerifierConfig:
    try:
        return _verifier_config_from_section(_verifier_section(dict(doc)))
    except ConfigError as exc:
        logger.error("Ignoring invalid verifier section during snapshot load: %s", exc)
        if warnings is not None:
            warnings.append(f"verifier: {exc}")
        return VerifierConfig()


def _parse_goals(
    doc: Mapping[str, Any],
    *,
    warnings: list[str] | None = None,
) -> GoalsConfig:
    try:
        return _goals_config_from_section(_goals_section(dict(doc)))
    except ConfigError as exc:
        logger.error("Ignoring invalid goals section during snapshot load: %s", exc)
        if warnings is not None:
            warnings.append(f"goals: {exc}")
        return GoalsConfig()


def _parse_wsp(doc: Mapping[str, Any]) -> WspConfig:
    return _wsp_config_from_section(_wsp_section(dict(doc)))


def _parse_coding(
    doc: Mapping[str, Any],
    *,
    warnings: list[str] | None = None,
) -> CodingConfig:
    try:
        return _coding_config_from_section(_coding_section(dict(doc)))
    except ConfigError as exc:
        logger.error("Ignoring invalid coding section during snapshot load: %s", exc)
        if warnings is not None:
            warnings.append(f"coding: {exc}")
        return CodingConfig()


def _parse_modes(doc: Mapping[str, Any], *, subagents: Mapping[str, SubagentConfig]) -> ModesConfig:
    return _modes_config_from_section(_modes_section(dict(doc)), subagents=subagents)


def _parse_plans(doc: Mapping[str, Any]) -> PlansConfig:
    return _plans_config_from_section(_plans_section(dict(doc)))


def _parse_commands(doc: Mapping[str, Any], *, modes: ModesConfig) -> CommandsConfig:
    return _commands_config_from_section(_commands_section(dict(doc)), modes=modes)


__all__ = [
    "ConfigDiff",
    "ConfigStore",
    "ConfigTier",
    "ENV_FIELD_PATHS",
    "GatewayConfig",
    "MemoryConfig",
    "ModelConfig",
    "PathsConfig",
    "RuntimeConfig",
    "ToolsConfig",
    "build_runtime_config",
    "diff_runtime_configs",
    "env_field_value",
    "get_config_store",
    "context_window_tokens",
    "current_env",
    "current_env_flag",
    "current_env_or_none",
    "env_flag",
    "env_value",
    "env_value_or_current",
    "load_into_store",
    "overlay_env_values",
    "pinned_env_names",
    "apply_reload_env_patch",
    "capture_reload_pins",
    "restore_reload_pins",
    "reset_snapshot_state_for_tests",
]
