"""Load ``monkeybot_config/monkeybot.yaml`` into ``os.environ`` for unset keys only.

Precedence: existing process environment (including ``.env`` via dotenv) wins
for ``ENV_MAP`` keys except ``YAML_ONLY_ENV_KEYS`` (``model.*``), which are
YAML-only — leftover process env is ignored (and warned once). If leftover
``MODEL_PROVIDER`` is set and YAML has no ``model.provider``, load fails.
Discovery: ``MONKEYBOT_CONFIG`` if set, else the nearest parent directory with
``monkeybot_config/monkeybot.yaml``. Relative ``paths.*`` values are anchored
at the agent root, never the process working directory.
Optional ``includes``: list of paths relative to the primary config file's directory.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

# (section, key) -> os.environ name
# YAML gcp/anthropic_vertex project ids map here; prefer GOOGLE_CLOUD_PROJECT when set in .env.
_GCP_PROJECT_ENV_KEYS = frozenset({"VERTEX_AI_PROJECT_ID", "ANTHROPIC_VERTEX_PROJECT_ID"})

# Public alias for CLI / validation (stable API).
ENV_MAP: dict[tuple[str, str], str] = {
    ("runtime", "log_level"): "LOG_LEVEL",
    ("runtime", "port"): "PORT",
    ("runtime", "gateway_port"): "GATEWAY_PORT",
    ("paths", "agent_md"): "AGENT_MD",
    ("paths", "memory_path"): "MEMORY_PATH",
    ("paths", "memory_storage_uri"): "MEMORY_STORAGE_URI",
    ("paths", "skills_path"): "SKILLS_PATH",
    ("paths", "db_url"): "DB_URL",
    ("paths", "mcp_config"): "MCP_CONFIG",
    ("paths", "command_allowlist_config"): "COMMAND_ALLOWLIST_CONFIG",
    ("paths", "permission_config"): "PERMISSION_CONFIG",
    ("paths", "grants_config"): "MONKEYBOT_GRANTS_CONFIG",
    ("paths", "workspace_root"): "MONKEYBOT_WORKSPACE_ROOT",
    ("paths", "agent_id"): "MONKEYBOT_AGENT_ID",
    ("model", "provider"): "MODEL_PROVIDER",
    ("model", "name"): "MODEL_NAME",
    ("model", "temperature"): "MODEL_TEMPERATURE",
    ("model", "max_tokens"): "MODEL_MAX_TOKENS",
    ("model", "thinking_budget"): "MODEL_THINKING_BUDGET",
    ("model", "reasoning_effort"): "MODEL_REASONING_EFFORT",
    ("model", "context_window"): "MODEL_CONTEXT_WINDOW",
    ("model", "max_turns"): "MAX_TURNS",
    ("model", "provider_max_retries"): "PROVIDER_MAX_RETRIES",
    ("model", "stream_idle_timeout_s"): "STREAM_IDLE_TIMEOUT_S",
    ("model", "max_request_bytes"): "MODEL_MAX_REQUEST_BYTES",
    ("model", "cache_retention"): "MODEL_CACHE_RETENTION",
    ("gcp", "project_id"): "VERTEX_AI_PROJECT_ID",
    ("gcp", "location"): "VERTEX_AI_LOCATION",
    ("anthropic_vertex", "project_id"): "ANTHROPIC_VERTEX_PROJECT_ID",
    ("anthropic_vertex", "region"): "ANTHROPIC_VERTEX_REGION",
    ("gateway", "pending_response_timeout_sec"): "PENDING_RESPONSE_TIMEOUT_SEC",
    ("gateway", "sse_replay_max"): "SSE_REPLAY_MAX",
    ("gateway", "sse_nested_replay_max"): "SSE_NESTED_REPLAY_MAX",
    ("gateway", "graceful_shutdown_timeout_sec"): "GRACEFUL_SHUTDOWN_TIMEOUT_SEC",
    ("gateway", "cors_allow_origins"): "MONKEYBOT_CORS_ALLOW_ORIGINS",
    # memory.enabled is YAML-only (see MEMORY_ENABLED_DIFF_KEY). No env override.
    # tools.denied_patterns is YAML-only (see TOOLS_DENIED_PATTERNS_DIFF_KEY).
    # fake_provider.events_json is YAML-only (see FAKE_PROVIDER_EVENTS_DIFF_KEY).
    # compression.resume_thinking_budget is YAML-only (see RESUME_THINKING_BUDGET_DIFF_KEY).
    # web_search.backend / max_results are YAML-only (see WEB_SEARCH_*_DIFF_KEY).
    ("memory", "backend"): "MEMPALACE_BACKEND",
    ("memory", "embedding_model"): "MEMPALACE_EMBEDDING_MODEL",
    # todo_list.enabled / mirror_to_disk are YAML-only (see TODO_LIST_*_DIFF_KEY).
    # computer.enabled is YAML-only (see COMPUTER_ENABLED_DIFF_KEY).
    ("paths", "approvals_config"): "MONKEYBOT_APPROVALS_CONFIG",
    ("sandbox", "enabled"): "SANDBOX_ENABLED",
    ("sandbox", "server_url"): "SANDBOX_SERVER_URL",
    ("sandbox", "image"): "SANDBOX_IMAGE",
    ("sandbox", "ttl_seconds"): "SANDBOX_TTL_SECONDS",
    ("sandbox", "shared_filesystem"): "SANDBOX_SHARED_FILESYSTEM",
    ("sandbox", "max_background_jobs"): "SANDBOX_MAX_BACKGROUND_JOBS",
    ("sandbox", "max_job_seconds"): "SANDBOX_MAX_JOB_SECONDS",
    ("sandbox", "renew_interval_seconds"): "SANDBOX_RENEW_INTERVAL_SECONDS",
    ("sandbox", "await_default_wait_seconds"): "SANDBOX_AWAIT_DEFAULT_WAIT_SECONDS",
    ("sandbox", "await_max_wait_seconds"): "SANDBOX_AWAIT_MAX_WAIT_SECONDS",
    ("sandbox", "prewarm"): "SANDBOX_PREWARM",
    # scheduler.enabled is YAML-only (see SCHEDULER_ENABLED_DIFF_KEY). No env override.
    ("emission", "style"): "MONKEYBOT_EMISSION_STYLE",
    ("harness", "mode"): "MONKEYBOT_HARNESS_MODE",
    ("realtime", "websocket.enabled"): "MONKEYBOT_REALTIME_WS_ENABLED",
    ("realtime", "websocket.port"): "MONKEYBOT_REALTIME_WS_PORT",
    ("realtime", "audio.input_format"): "MONKEYBOT_REALTIME_AUDIO_INPUT_FORMAT",
    ("realtime", "audio.output_format"): "MONKEYBOT_REALTIME_AUDIO_OUTPUT_FORMAT",
    ("realtime", "audio.chunk_ms"): "MONKEYBOT_REALTIME_AUDIO_CHUNK_MS",
    ("realtime", "audio.max_utterance_sec"): "MONKEYBOT_REALTIME_AUDIO_MAX_UTTERANCE_SEC",
    ("realtime", "session.max_duration_sec"): "MONKEYBOT_REALTIME_SESSION_MAX_DURATION_SEC",
    ("realtime", "session.idle_timeout_sec"): "MONKEYBOT_REALTIME_SESSION_IDLE_TIMEOUT_SEC",
    (
        "realtime",
        "session.max_response_turn_sec",
    ): "MONKEYBOT_REALTIME_SESSION_MAX_RESPONSE_TURN_SEC",
    (
        "realtime",
        "session.max_concurrent_sessions",
    ): "MONKEYBOT_REALTIME_SESSION_MAX_CONCURRENT_SESSIONS",
    (
        "realtime",
        "metrics.emit_summary_on_close",
    ): "MONKEYBOT_REALTIME_METRICS_EMIT_SUMMARY_ON_CLOSE",
}

# Flattened into snapshot ``env_values`` but never pinned from process env and
# never written back to ``os.environ``. Leftover values are warned and ignored.
# Derived from ENV_MAP so a new model.* key cannot silently regain env override.
YAML_ONLY_ENV_KEYS: frozenset[str] = frozenset(
    env for (section, _), env in ENV_MAP.items() if section == "model"
)
_yaml_only_model_env_warned = False
_memory_hook_env_warned = False
_tool_denied_patterns_env_warned = False
_fake_provider_events_env_warned = False
_resume_thinking_budget_env_warned = False
_scheduler_enabled_env_warned = False
_web_search_backend_env_warned = False
_web_search_max_results_env_warned = False
_todo_list_enabled_env_warned = False
_todo_list_mirror_env_warned = False
_computer_tools_env_warned = False
_retired_sections_warned: set[str] = set()

# Backward-compatible alias for internal/tests.
_ENV_MAP = ENV_MAP


class ConfigTier(StrEnum):
    """Reload action for one ``ENV_MAP`` key. Every mapped key has exactly one tier."""

    HOT = "hot"
    REBUILD = "rebuild"
    RECONNECT_MCP = "reconnect_mcp"
    RESTART = "restart"


# env var -> (reload tier, dotted RuntimeConfig path). Must cover ``ENV_MAP`` 1:1
# (enforced in tests). One map so a new setting cannot get a path without a tier.
ENV_SPEC: dict[str, tuple[ConfigTier, str]] = {
    # HOT — next turn reads the new snapshot.
    "MODEL_NAME": (ConfigTier.HOT, "model.name"),
    "MAX_TURNS": (ConfigTier.HOT, "model.max_turns"),
    "PROVIDER_MAX_RETRIES": (ConfigTier.HOT, "model.provider_max_retries"),
    "STREAM_IDLE_TIMEOUT_S": (ConfigTier.HOT, "model.stream_idle_timeout_s"),
    "MODEL_MAX_REQUEST_BYTES": (ConfigTier.HOT, "model.max_request_bytes"),
    "MODEL_CONTEXT_WINDOW": (ConfigTier.HOT, "model.context_window"),
    "MODEL_CACHE_RETENTION": (ConfigTier.HOT, "model.cache_retention"),
    "MONKEYBOT_EMISSION_STYLE": (ConfigTier.HOT, "gateway.emission_style"),
    "LOG_LEVEL": (ConfigTier.HOT, "gateway.log_level"),
    "AGENT_MD": (ConfigTier.HOT, "paths.agent_md"),
    "SKILLS_PATH": (ConfigTier.HOT, "paths.skills_path"),
    # REBUILD — swap a GatewayRuntime slice (provider, inspectors, web search, memory hook).
    "MODEL_PROVIDER": (ConfigTier.REBUILD, "model.provider"),
    "MODEL_TEMPERATURE": (ConfigTier.REBUILD, "model.temperature"),
    "MODEL_MAX_TOKENS": (ConfigTier.REBUILD, "model.max_tokens"),
    "MODEL_THINKING_BUDGET": (ConfigTier.REBUILD, "model.thinking_budget"),
    "MODEL_REASONING_EFFORT": (ConfigTier.REBUILD, "model.reasoning_effort"),
    "COMMAND_ALLOWLIST_CONFIG": (ConfigTier.REBUILD, "paths.command_allowlist_config"),
    "PERMISSION_CONFIG": (ConfigTier.REBUILD, "paths.permission_config"),
    "VERTEX_AI_PROJECT_ID": (ConfigTier.REBUILD, "model.vertex_project_id"),
    "VERTEX_AI_LOCATION": (ConfigTier.REBUILD, "model.vertex_location"),
    "ANTHROPIC_VERTEX_PROJECT_ID": (ConfigTier.REBUILD, "model.anthropic_vertex_project_id"),
    "ANTHROPIC_VERTEX_REGION": (ConfigTier.REBUILD, "model.anthropic_vertex_region"),
    "PENDING_RESPONSE_TIMEOUT_SEC": (ConfigTier.REBUILD, "gateway.pending_response_timeout_sec"),
    "MONKEYBOT_APPROVALS_CONFIG": (ConfigTier.REBUILD, "paths.approvals_config"),
    "MONKEYBOT_GRANTS_CONFIG": (ConfigTier.REBUILD, "paths.grants_config"),
    "SANDBOX_ENABLED": (ConfigTier.REBUILD, "tools.sandbox_enabled"),
    "SANDBOX_SERVER_URL": (ConfigTier.REBUILD, "tools.sandbox_server_url"),
    "SANDBOX_IMAGE": (ConfigTier.REBUILD, "tools.sandbox_image"),
    "SANDBOX_TTL_SECONDS": (ConfigTier.REBUILD, "tools.sandbox_ttl_seconds"),
    "SANDBOX_SHARED_FILESYSTEM": (ConfigTier.REBUILD, "tools.sandbox_shared_filesystem"),
    "SANDBOX_MAX_BACKGROUND_JOBS": (ConfigTier.REBUILD, "tools.sandbox_max_background_jobs"),
    "SANDBOX_MAX_JOB_SECONDS": (ConfigTier.REBUILD, "tools.sandbox_max_job_seconds"),
    "SANDBOX_RENEW_INTERVAL_SECONDS": (ConfigTier.REBUILD, "tools.sandbox_renew_interval_seconds"),
    "SANDBOX_AWAIT_DEFAULT_WAIT_SECONDS": (
        ConfigTier.REBUILD,
        "tools.sandbox_await_default_wait_seconds",
    ),
    "SANDBOX_AWAIT_MAX_WAIT_SECONDS": (ConfigTier.REBUILD, "tools.sandbox_await_max_wait_seconds"),
    "SANDBOX_PREWARM": (ConfigTier.REBUILD, "tools.sandbox_prewarm"),
    # RECONNECT_MCP — diff-based MCP reconnect; path *or* file content.
    "MCP_CONFIG": (ConfigTier.RECONNECT_MCP, "paths.mcp_config"),
    # RESTART — do not attempt in-process (identity, bind, storage, realtime).
    "DB_URL": (ConfigTier.RESTART, "paths.db_url"),
    "MONKEYBOT_WORKSPACE_ROOT": (ConfigTier.RESTART, "paths.workspace_root"),
    "MONKEYBOT_AGENT_ID": (ConfigTier.RESTART, "paths.agent_id"),
    "MEMORY_STORAGE_URI": (ConfigTier.RESTART, "paths.memory_storage_uri"),
    "MEMORY_PATH": (ConfigTier.RESTART, "paths.memory_path"),
    "PORT": (ConfigTier.RESTART, "gateway.port"),
    "GATEWAY_PORT": (ConfigTier.RESTART, "gateway.gateway_port"),
    "SSE_REPLAY_MAX": (ConfigTier.RESTART, "gateway.sse_replay_max"),
    "SSE_NESTED_REPLAY_MAX": (ConfigTier.RESTART, "gateway.sse_nested_replay_max"),
    "GRACEFUL_SHUTDOWN_TIMEOUT_SEC": (ConfigTier.RESTART, "gateway.graceful_shutdown_timeout_sec"),
    "MONKEYBOT_CORS_ALLOW_ORIGINS": (ConfigTier.RESTART, "gateway.cors_allow_origins"),
    "MEMPALACE_BACKEND": (ConfigTier.RESTART, "memory.backend"),
    "MEMPALACE_EMBEDDING_MODEL": (ConfigTier.RESTART, "memory.embedding_model"),
    "MONKEYBOT_HARNESS_MODE": (ConfigTier.RESTART, "gateway.harness_mode"),
    "MONKEYBOT_REALTIME_WS_ENABLED": (ConfigTier.RESTART, "realtime.websocket.enabled"),
    "MONKEYBOT_REALTIME_WS_PORT": (ConfigTier.RESTART, "realtime.websocket.port"),
    "MONKEYBOT_REALTIME_AUDIO_INPUT_FORMAT": (ConfigTier.RESTART, "realtime.audio.input_format"),
    "MONKEYBOT_REALTIME_AUDIO_OUTPUT_FORMAT": (ConfigTier.RESTART, "realtime.audio.output_format"),
    "MONKEYBOT_REALTIME_AUDIO_CHUNK_MS": (ConfigTier.RESTART, "realtime.audio.chunk_ms"),
    "MONKEYBOT_REALTIME_AUDIO_MAX_UTTERANCE_SEC": (
        ConfigTier.RESTART,
        "realtime.audio.max_utterance_sec",
    ),
    "MONKEYBOT_REALTIME_SESSION_MAX_DURATION_SEC": (
        ConfigTier.RESTART,
        "realtime.session.max_duration_sec",
    ),
    "MONKEYBOT_REALTIME_SESSION_IDLE_TIMEOUT_SEC": (
        ConfigTier.RESTART,
        "realtime.session.idle_timeout_sec",
    ),
    "MONKEYBOT_REALTIME_SESSION_MAX_RESPONSE_TURN_SEC": (
        ConfigTier.RESTART,
        "realtime.session.max_response_turn_sec",
    ),
    "MONKEYBOT_REALTIME_SESSION_MAX_CONCURRENT_SESSIONS": (
        ConfigTier.RESTART,
        "realtime.session.max_concurrent_sessions",
    ),
    "MONKEYBOT_REALTIME_METRICS_EMIT_SUMMARY_ON_CLOSE": (
        ConfigTier.RESTART,
        "realtime.metrics.emit_summary_on_close",
    ),
}

ENV_TIERS: dict[str, ConfigTier] = {name: spec[0] for name, spec in ENV_SPEC.items()}
ENV_FIELD_PATHS: dict[str, str] = {name: spec[1] for name, spec in ENV_SPEC.items()}

# Content-addressed files tracked by digest, mapped to the ENV_MAP key whose tier applies.
CONTENT_DIGEST_TIERS: dict[str, str] = {
    "agent_md": "AGENT_MD",
    "skills": "SKILLS_PATH",
    "mcp_config": "MCP_CONFIG",
    "command_allowlist": "COMMAND_ALLOWLIST_CONFIG",
    "permission_config": "PERMISSION_CONFIG",
}

# Synthetic diff key for ``subagents.personas`` (not in ENV_MAP). Always REBUILD.
SUBAGENTS_DIFF_KEY = "subagents.*"
# Synthetic diff key for ``verifier:`` (not in ENV_MAP). Always REBUILD.
VERIFIER_DIFF_KEY = "verifier.*"
# Synthetic diff key for ``coding:`` (not in ENV_MAP). Always REBUILD.
CODING_DIFF_KEY = "coding.*"
# Synthetic diff key for YAML ``memory.enabled`` (not in ENV_MAP). Always REBUILD.
MEMORY_ENABLED_DIFF_KEY = "memory.enabled"
# Synthetic diff key for YAML ``tools.denied_patterns`` (not in ENV_MAP). Always REBUILD.
TOOLS_DENIED_PATTERNS_DIFF_KEY = "tools.denied_patterns"
# Synthetic diff key for YAML ``fake_provider.events_json`` (not in ENV_MAP). Always REBUILD.
FAKE_PROVIDER_EVENTS_DIFF_KEY = "fake_provider.events_json"
# Synthetic diff key for YAML ``scheduler.enabled`` (not in ENV_MAP). Always REBUILD.
SCHEDULER_ENABLED_DIFF_KEY = "scheduler.enabled"
# Synthetic diff key for YAML ``compression.resume_thinking_budget`` (not in ENV_MAP). Always HOT.
RESUME_THINKING_BUDGET_DIFF_KEY = "compression.resume_thinking_budget"
# Synthetic diff keys for YAML ``web_search.backend`` / ``max_results`` (not in ENV_MAP). Always REBUILD.
WEB_SEARCH_BACKEND_DIFF_KEY = "web_search.backend"
WEB_SEARCH_MAX_RESULTS_DIFF_KEY = "web_search.max_results"
# Synthetic diff key for YAML ``todo_list.enabled`` (not in ENV_MAP). Always HOT.
TODO_LIST_ENABLED_DIFF_KEY = "todo_list.enabled"
# Synthetic diff key for YAML ``todo_list.mirror_to_disk`` (not in ENV_MAP). Always HOT.
TODO_LIST_MIRROR_DIFF_KEY = "todo_list.mirror_to_disk"
# Synthetic diff key for YAML ``computer.enabled`` (not in ENV_MAP). Always REBUILD.
COMPUTER_ENABLED_DIFF_KEY = "computer.enabled"
# Synthetic diff key for ``wsp:`` (not in ENV_MAP). Always HOT: read per call from ctx.config.
WSP_DIFF_KEY = "wsp.*"
# Synthetic diff key for ``modes:`` (not in ENV_MAP). Always HOT: read per turn from ctx.config.
MODES_DIFF_KEY = "modes.*"
# Synthetic diff key for ``plans:`` (not in ENV_MAP). Always REBUILD: PlanContextHook registers on HookManager.
PLANS_DIFF_KEY = "plans.*"
# Synthetic diff key for ``commands:`` (not in ENV_MAP). Always HOT: read per request from RuntimeConfig.
COMMANDS_DIFF_KEY = "commands.*"

# YAML keys that used to map to env but are retired. Still accepted in the file
# (no unknown-key rejection), but warn so configs are not silently ignored.
RETIRED_TOOLS_KEYS: frozenset[str] = frozenset(
    {
        "spill_min_chars",
        "spill_read_max_lines",
        "read_default_lines",
    }
)

_SPILL_SIZING_RETIRED_MSG = (
    "tools.{key} is retired and ignored — spill/read sizing is derived from "
    "model.context_window (see docs/spill-dynamic-design.md)"
)

# Per-key overrides for keys whose replacement isn't the shared spill-sizing message.
_RETIRED_TOOLS_WARNINGS_OVERRIDES: dict[str, str] = {
    "read_default_lines": (
        "tools.read_default_lines is retired and ignored — read_file defaults to 2000 lines; "
        "pass limit to request more"
    ),
}


def warn_retired_tools_keys(doc: Mapping[str, Any]) -> list[str]:
    """Log one warning per retired YAML key; return the keys found."""
    found: list[str] = []
    tools = doc.get("tools")
    if isinstance(tools, dict):
        for key in sorted(RETIRED_TOOLS_KEYS):
            if key in tools:
                found.append(key)
                message = _RETIRED_TOOLS_WARNINGS_OVERRIDES.get(
                    key
                ) or _SPILL_SIZING_RETIRED_MSG.format(key=key)
                logger.warning(message)
    runtime = doc.get("runtime")
    if isinstance(runtime, dict) and "transcript_include_live" in runtime:
        found.append("transcript_include_live")
        logger.warning(
            "runtime.transcript_include_live is retired and ignored — "
            "transcript capture is runtime.transcript_enabled only"
        )
    coding = doc.get("coding")
    if isinstance(coding, dict) and "enabled" in coding:
        found.append("coding.enabled")
        logger.warning(
            "coding.enabled is retired and ignored — coding mode is always on; "
            "coding.verification_gate.enabled is the remaining opt-in"
        )
    model = doc.get("model")
    if isinstance(model, dict) and "summarization_model" in model:
        found.append("summarization_model")
        logger.warning(
            "model.summarization_model is retired and ignored — "
            "history summarization uses model.name"
        )
    return found


RETIRED_SECTIONS: dict[str, str] = {
    "context_curation": (
        "context_curation is retired and ignored — MemPalace wake-up replaced "
        "INDEX.md + the LLM curator; leftover window/cap settings are unused"
    ),
    "knowledge": (
        "knowledge is retired and ignored — the workspace index and `search` tool "
        "were removed; agents explore with `grep` / `glob`. Leftover index files "
        "(index.sqlite, .monkeybot/knowledge/) can be deleted"
    ),
}


def warn_retired_sections(doc: Mapping[str, Any]) -> None:
    """Warn once per process for each leftover retired top-level YAML section."""
    for section, message in RETIRED_SECTIONS.items():
        if section in doc and section not in _retired_sections_warned:
            _retired_sections_warned.add(section)
            logger.warning(message)


def check_yaml_only_model_env(merged: Mapping[str, Any] | None = None) -> list[str]:
    """Ignore leftover YAML-only model env; fail load if provider is env-only.

    Warns once when process env still has retired model overlay keys. Leftover
    ``MODEL_PROVIDER`` with no YAML ``model.provider`` raises ``ConfigError``.
    """
    global _yaml_only_model_env_warned
    found = [name for name in sorted(YAML_ONLY_ENV_KEYS) if name in os.environ]
    if not found:
        return []
    model = merged.get("model") if isinstance(merged, Mapping) else None
    yaml_provider = model.get("provider") if isinstance(model, dict) else None
    if "MODEL_PROVIDER" in found and not (isinstance(yaml_provider, str) and yaml_provider.strip()):
        from monkeybot.core.config.settings import ConfigError

        raise ConfigError(
            "YAML-only MODEL_PROVIDER is set but monkeybot.yaml has no model.provider. "
            "Leftover MODEL_* env is ignored; set model.provider in monkeybot.yaml "
            f"(also set: {', '.join(found)})."
        )
    if not _yaml_only_model_env_warned:
        _yaml_only_model_env_warned = True
        logger.warning(
            "ignoring YAML-only model env: %s — set model.* in monkeybot.yaml instead",
            ",".join(found),
        )
    return found


def warn_ignored_memory_hook_env() -> None:
    """Warn once when a leftover memory-hook env var is set.

    ``memory.enabled`` is YAML-only. The old ``MONKEYBOT_MEMORY_HOOK_ENABLED``
    override is not read.
    """
    global _memory_hook_env_warned
    if _memory_hook_env_warned or "MONKEYBOT_MEMORY_HOOK_ENABLED" not in os.environ:
        return
    _memory_hook_env_warned = True
    logger.warning(
        "MONKEYBOT_MEMORY_HOOK_ENABLED is ignored — set memory.enabled in monkeybot.yaml"
    )


def warn_ignored_tool_denied_patterns_env() -> None:
    """Warn once when a leftover tool-deny env var is set.

    ``tools.denied_patterns`` is YAML-only. ``MONKEYBOT_TOOL_DENIED_PATTERNS``
    is not read.
    """
    global _tool_denied_patterns_env_warned
    if _tool_denied_patterns_env_warned or "MONKEYBOT_TOOL_DENIED_PATTERNS" not in os.environ:
        return
    _tool_denied_patterns_env_warned = True
    logger.warning(
        "MONKEYBOT_TOOL_DENIED_PATTERNS is ignored — set tools.denied_patterns in monkeybot.yaml"
    )


def warn_ignored_resume_thinking_budget_env() -> None:
    """Warn once when a leftover resume-thinking-budget env var is set.

    ``compression.resume_thinking_budget`` is YAML-only.
    ``MONKEYBOT_RESUME_THINKING_BUDGET`` is not read.
    """
    global _resume_thinking_budget_env_warned
    if _resume_thinking_budget_env_warned or "MONKEYBOT_RESUME_THINKING_BUDGET" not in os.environ:
        return
    _resume_thinking_budget_env_warned = True
    logger.warning(
        "MONKEYBOT_RESUME_THINKING_BUDGET is ignored — "
        "set compression.resume_thinking_budget in monkeybot.yaml"
    )


def warn_ignored_scheduler_enabled_env() -> None:
    """Warn once when a leftover scheduler-enabled env var is set.

    ``scheduler.enabled`` is YAML-only. ``MONKEYBOT_SCHEDULER_ENABLED``
    is not read.
    """
    global _scheduler_enabled_env_warned
    if _scheduler_enabled_env_warned or "MONKEYBOT_SCHEDULER_ENABLED" not in os.environ:
        return
    _scheduler_enabled_env_warned = True
    logger.warning(
        "MONKEYBOT_SCHEDULER_ENABLED is ignored — set scheduler.enabled in monkeybot.yaml"
    )


def warn_ignored_computer_tools_env() -> None:
    """Warn once when a leftover computer-tools env var is set.

    ``computer.enabled`` is YAML-only. ``MONKEYBOT_COMPUTER_TOOLS`` is not read.
    """
    global _computer_tools_env_warned
    if _computer_tools_env_warned or "MONKEYBOT_COMPUTER_TOOLS" not in os.environ:
        return
    _computer_tools_env_warned = True
    logger.warning("MONKEYBOT_COMPUTER_TOOLS is ignored — set computer.enabled in monkeybot.yaml")


def warn_ignored_fake_provider_events_env() -> None:
    """Warn once when a leftover fake-provider events env var is set.

    ``fake_provider.events_json`` is YAML-only. ``MONKEYBOT_FAKE_PROVIDER_EVENTS``
    is not read.
    """
    global _fake_provider_events_env_warned
    if _fake_provider_events_env_warned or "MONKEYBOT_FAKE_PROVIDER_EVENTS" not in os.environ:
        return
    _fake_provider_events_env_warned = True
    logger.warning(
        "MONKEYBOT_FAKE_PROVIDER_EVENTS is ignored — "
        "set fake_provider.events_json in monkeybot.yaml"
    )


def warn_ignored_web_search_env() -> None:
    """Warn once per leftover web-search env var.

    ``web_search.backend`` and ``web_search.max_results`` are YAML-only.
    ``WEB_SEARCH_BACKEND`` and ``WEB_SEARCH_MAX_RESULTS`` are not read.
    """
    global _web_search_backend_env_warned, _web_search_max_results_env_warned
    if not _web_search_backend_env_warned and "WEB_SEARCH_BACKEND" in os.environ:
        _web_search_backend_env_warned = True
        logger.warning("WEB_SEARCH_BACKEND is ignored — set web_search.backend in monkeybot.yaml")
    if not _web_search_max_results_env_warned and "WEB_SEARCH_MAX_RESULTS" in os.environ:
        _web_search_max_results_env_warned = True
        logger.warning(
            "WEB_SEARCH_MAX_RESULTS is ignored — set web_search.max_results in monkeybot.yaml"
        )


def warn_ignored_todo_list_env() -> None:
    """Warn once per leftover todo-list env var.

    ``todo_list.enabled`` and ``todo_list.mirror_to_disk`` are YAML-only.
    ``MONKEYBOT_TODO_LIST_ENABLED`` and ``MONKEYBOT_TODO_LIST_MIRROR_TO_DISK``
    are not read.
    """
    global _todo_list_enabled_env_warned, _todo_list_mirror_env_warned
    if not _todo_list_enabled_env_warned and "MONKEYBOT_TODO_LIST_ENABLED" in os.environ:
        _todo_list_enabled_env_warned = True
        logger.warning(
            "MONKEYBOT_TODO_LIST_ENABLED is ignored — set todo_list.enabled in monkeybot.yaml"
        )
    if not _todo_list_mirror_env_warned and "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK" in os.environ:
        _todo_list_mirror_env_warned = True
        logger.warning(
            "MONKEYBOT_TODO_LIST_MIRROR_TO_DISK is ignored — "
            "set todo_list.mirror_to_disk in monkeybot.yaml"
        )


def reset_runtime_env_state_for_tests() -> None:
    """Clear the process ConfigStore and pin capture (tests only)."""
    global _yaml_only_model_env_warned, _memory_hook_env_warned, _tool_denied_patterns_env_warned
    global _resume_thinking_budget_env_warned, _scheduler_enabled_env_warned
    global _fake_provider_events_env_warned
    global _web_search_backend_env_warned, _web_search_max_results_env_warned
    global _todo_list_enabled_env_warned, _todo_list_mirror_env_warned
    global _computer_tools_env_warned
    from monkeybot.core.config.settings import reset_transcript_enabled_cache_for_tests
    from monkeybot.core.config.snapshot import reset_snapshot_state_for_tests

    _yaml_only_model_env_warned = False
    _memory_hook_env_warned = False
    _tool_denied_patterns_env_warned = False
    _resume_thinking_budget_env_warned = False
    _scheduler_enabled_env_warned = False
    _fake_provider_events_env_warned = False
    _web_search_backend_env_warned = False
    _web_search_max_results_env_warned = False
    _todo_list_enabled_env_warned = False
    _todo_list_mirror_env_warned = False
    _computer_tools_env_warned = False
    _retired_sections_warned.clear()
    reset_snapshot_state_for_tests()
    reset_transcript_enabled_cache_for_tests()


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = dict(base)
    for k, v in overlay.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _scalar_to_env(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def _get_nested(mapping: Mapping[str, Any], dotted_key: str) -> Any:
    current: Any = mapping
    for part in dotted_key.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
        if current is None:
            return None
    return current


def _flatten_config(data: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for (section, key), env_name in ENV_MAP.items():
        sec = data.get(section)
        if not isinstance(sec, dict):
            continue
        raw = _get_nested(sec, key)
        if raw is None:
            continue
        s = _scalar_to_env(raw)
        if s is not None:
            out[env_name] = s
    return out


def _resolve_config_path(*, agent_root: Path | None = None) -> Path | None:
    explicit = os.environ.get("MONKEYBOT_CONFIG", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_absolute() and agent_root is not None:
            p = agent_root / p
        if p.is_file():
            return p.resolve()
        logger.warning("MONKEYBOT_CONFIG is set but not a file: %s", p)
        return None
    if agent_root is None:
        from monkeybot.core.layout import resolve_agent_root

        agent_root = resolve_agent_root()
    default = agent_root / "monkeybot_config" / "monkeybot.yaml"
    return default.resolve() if default.is_file() else None


def _load_yaml_file(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected mapping at root of {path}, got {type(loaded).__name__}")
    return loaded


def _merge_with_includes(primary_path: Path, root: dict[str, Any]) -> dict[str, Any]:
    raw_includes = root.get("includes")
    base = {k: v for k, v in root.items() if k != "includes"}
    if not raw_includes:
        return base
    if not isinstance(raw_includes, list):
        logger.warning("includes: must be a list of paths; ignoring")
        return base
    merged: dict[str, Any] = dict(base)
    parent = primary_path.parent
    for item in raw_includes:
        if not isinstance(item, str) or not item.strip():
            continue
        inc_path = (parent / item.strip()).resolve()
        if not inc_path.is_file():
            logger.warning("include not found, skipping: %s", inc_path)
            continue
        try:
            inc_doc = _load_yaml_file(inc_path)
        except Exception as exc:
            logger.warning("failed to load include %s: %s", inc_path, exc)
            continue
        inc_body = {k: v for k, v in inc_doc.items() if k != "includes"}
        merged = _deep_merge(merged, inc_body)
    return merged


def apply_monkeybot_runtime_env(
    *, config_path: Path | None = None, agent_root: Path | None = None
) -> Path | None:
    """Apply YAML-backed defaults to ``os.environ`` (unset ``ENV_MAP`` keys only).

    Always (re)loads the process ``RuntimeConfig`` snapshot. Unchanged files are
    a digest no-op (same revision). Already-set env keys are never overwritten —
    ``os.environ`` stays the subprocess transport, not the in-process store.
    YAML-only ``model.*`` keys stay in the snapshot and are not copied to process env.
    """
    from monkeybot.core.config.snapshot import (
        get_config_store,
        load_into_store,
        pinned_env_names,
    )

    store = get_config_store()
    try:
        cfg = store.current_or_none()
        if cfg is None:
            cfg = load_into_store(config_path=config_path, agent_root=agent_root)
        else:
            _warn_if_config_path_ignored(cfg.source_path, config_path)
            cfg, _diff = store.reload()
    except Exception as exc:
        path = config_path or _resolve_config_path(agent_root=agent_root)
        logger.error("Failed to load %s: %s", path, exc)
        raise

    google_cloud_project = (os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    pins = pinned_env_names()
    yaml_keys = [
        env_key
        for env_key in cfg.env_values
        if env_key not in pins and env_key not in YAML_ONLY_ENV_KEYS
    ]
    for env_key in yaml_keys:
        env_val = cfg.env_values[env_key]
        # Existing process env wins; WORKSPACE_ROOT blocks YAML workspace_root.
        if env_key in os.environ or (
            env_key == "MONKEYBOT_WORKSPACE_ROOT" and os.environ.get("WORKSPACE_ROOT")
        ):
            continue
        os.environ[env_key] = env_val
        if env_key in _GCP_PROJECT_ENV_KEYS and google_cloud_project:
            logger.debug("Set from GOOGLE_CLOUD_PROJECT: %s=%s", env_key, google_cloud_project)
        else:
            logger.debug("Set from monkeybot.yaml: %s=%s", env_key, env_val)

    if cfg.source_path is None:
        logger.debug(
            "No monkeybot.yaml found (MONKEYBOT_CONFIG / monkeybot_config/monkeybot.yaml); skipping"
        )
        return None

    logger.info("Applied runtime config from %s (%d keys)", cfg.source_path, len(yaml_keys))
    return cfg.source_path


def _warn_if_config_path_ignored(loaded: Path | None, config_path: Path | None) -> None:
    """Warn when a later apply asks for a different YAML than the loaded snapshot."""
    if config_path is None:
        return
    requested = config_path.expanduser().resolve()
    resolved = loaded.resolve() if loaded is not None else None
    if resolved == requested:
        return
    logger.warning(
        "RuntimeConfig already loaded from %s; ignoring %s",
        resolved if resolved is not None else "<none>",
        requested,
    )
