from __future__ import annotations

import importlib
import logging
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from monkeybot.core.config.store import env_value_or_current, get_config_store
from monkeybot.core.config.yaml_loader import load_monkeybot_yaml_dict
from monkeybot.core.llm.provider import Provider
from monkeybot.core.tools.scope import (
    ALL_TOOLS,
    ToolScope,
    parse_tool_scope,
    validate_writable_paths,
)
from monkeybot.providers.sampling import resolve_model_sampling

if TYPE_CHECKING:
    from monkeybot.core.config.snapshot import RuntimeConfig

logger = logging.getLogger(__name__)
_warned_legacy_transcript_env = False

_LAZY_PROVIDER_EXPORTS: dict[str, tuple[str, str]] = {
    "ClaudeProvider": ("monkeybot.providers.claude", "ClaudeProvider"),
    "FireworksProvider": ("monkeybot.providers.fireworks", "FireworksProvider"),
    "GeminiProvider": ("monkeybot.providers.gemini", "GeminiProvider"),
    "HuggingFaceProvider": ("monkeybot.providers.huggingface", "HuggingFaceProvider"),
    "NvidiaProvider": ("monkeybot.providers.nvidia", "NvidiaProvider"),
    "OllamaProvider": ("monkeybot.providers.ollama", "OllamaProvider"),
    "OpenAIProvider": ("monkeybot.providers.openai", "OpenAIProvider"),
    "OpenRouterProvider": ("monkeybot.providers.openrouter", "OpenRouterProvider"),
    "VertexClaudeProvider": ("monkeybot.providers.vertex_claude", "VertexClaudeProvider"),
}


def _resolve_provider_class(name: str) -> Any:
    existing = globals().get(name)
    if existing is not None:
        return existing
    module_name, attr_name = _LAZY_PROVIDER_EXPORTS[name]
    return getattr(importlib.import_module(module_name), attr_name)


def __getattr__(name: str) -> Any:
    target = _LAZY_PROVIDER_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    return getattr(importlib.import_module(module_name), attr_name)


_MODEL_PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "google_vertexai",
    "vertex": "google_vertexai",
    "google-vertexai": "google_vertexai",
    "vertex-claude": "vertex_anthropic",
    "vertex_claude": "vertex_anthropic",
    "ollama_cloud": "ollama-cloud",
    "ollama_local": "ollama-local",
}

_OLLAMA_MODES: dict[str, Literal["auto", "cloud", "local"]] = {
    "ollama": "auto",
    "ollama-cloud": "cloud",
    "ollama-local": "local",
}

_DEFAULT_MODEL_NAME = "gemini-2.5-flash"


def normalize_model_provider(provider: str) -> str:
    key = provider.strip().lower()
    return _MODEL_PROVIDER_ALIASES.get(key, key)


class ConfigError(Exception):
    pass


@dataclass
class CustomMemoryFolder:
    name: str
    description: str

    def __post_init__(self) -> None:
        import re

        if not re.match(r"^[a-z0-9-]+$", self.name):
            raise ConfigError(
                f"CustomMemoryFolder.name '{self.name}' is invalid. "
                "Use lowercase letters, digits, and hyphens only."
            )
        reserved = {"episodic", "semantic", "procedural", "working", "raw"}
        if self.name in reserved:
            raise ConfigError(
                f"CustomMemoryFolder.name '{self.name}' conflicts with a built-in folder. "
                f"Reserved names: {sorted(reserved)}"
            )


@dataclass
class SubagentConfig:
    name: str
    description: str
    skills: list[str]
    agent_md: str | None = None
    model: str | None = None
    vertex_location: str | None = None
    tool_scope: ToolScope = ALL_TOOLS
    timeout_sec: float | None = None
    idle_timeout_sec: float | None = None


@dataclass(frozen=True)
class SubagentSettings:
    timeout_sec: float = 3600.0
    max_turns: int = 1000
    vertex_google_search: bool = False
    max_background: int = 4
    lease_ms: int = 60_000
    idle_timeout_sec: float | None = None


def resolve_subagent_timeouts(
    settings: SubagentSettings, persona: SubagentConfig | None
) -> tuple[float, float | None]:
    timeout = (
        persona.timeout_sec
        if persona is not None and persona.timeout_sec is not None
        else settings.timeout_sec
    )
    idle_timeout = (
        persona.idle_timeout_sec
        if persona is not None and persona.idle_timeout_sec is not None
        else settings.idle_timeout_sec
    )
    return timeout, idle_timeout


_DEFAULT_SUBAGENT_SETTINGS = SubagentSettings()


_MODE_NAME_RE = re.compile(r"^[a-z0-9_-]+$")


@dataclass(frozen=True)
class SessionModeConfig:
    name: str
    description: str = ""
    agent_md: str | None = None
    prompt_append_file: str | None = None
    tool_scope: ToolScope = ALL_TOOLS
    skills: tuple[str, ...] | None = None
    allow_task: bool = True
    allowed_subagents: tuple[str, ...] | None = None
    verification_gate: bool | None = None


@dataclass(frozen=True)
class ModesConfig:
    default: str | None = None
    definitions: tuple[SessionModeConfig, ...] = ()

    @property
    def is_active(self) -> bool:
        return bool(self.definitions)

    def get(self, name: str | None) -> SessionModeConfig | None:
        if not name:
            return None
        for mode in self.definitions:
            if mode.name == name:
                return mode
        return None

    def names(self) -> tuple[str, ...]:
        return tuple(mode.name for mode in self.definitions)


_DEFAULT_MODES_CONFIG = ModesConfig()


RESERVED_SLASH_COMMANDS: frozenset[str] = frozenset(
    {
        "help",
        "new",
        "clear",
        "resume",
        "model",
        "mode",
        "plans",
        "status",
        "config",
        "usage",
        "timestamps",
        "copy",
        "export",
        "export-trace",
        "bye",
    }
)


@dataclass(frozen=True)
class PlansConfig:
    enabled: bool = False
    directory: str = ".monkeybot/plans"
    inject_active_summary: bool = True
    gate_unchecked_on_complete: bool = False


_DEFAULT_PLANS_CONFIG = PlansConfig()


@dataclass(frozen=True)
class CommandConfig:
    name: str
    description: str = ""
    mode: str | None = None
    requires_active_plan: bool = False
    prompt: str = ""


@dataclass(frozen=True)
class CommandsConfig:
    definitions: tuple[CommandConfig, ...] = ()

    @property
    def is_active(self) -> bool:
        return bool(self.definitions)

    def get(self, name: str | None) -> CommandConfig | None:
        if not name:
            return None
        normalized = name.strip().lower()
        for cmd in self.definitions:
            if cmd.name == normalized:
                return cmd
        return None

    def names(self) -> tuple[str, ...]:
        return tuple(cmd.name for cmd in self.definitions)


_DEFAULT_COMMANDS_CONFIG = CommandsConfig()


VERIFIER_SEVERITY_ORDER: tuple[str, ...] = ("none", "nudge", "replan", "steer", "block")
VERIFIER_SEVERITY_RANK: dict[str, int] = {
    name: index for index, name in enumerate(VERIFIER_SEVERITY_ORDER)
}
_VERIFIER_SEVERITIES = frozenset(VERIFIER_SEVERITY_ORDER)


@dataclass(frozen=True)
class VerifierLedgerConfig:
    enabled: bool = False
    model: str | None = None
    max_entries_per_thread: int = 64


@dataclass(frozen=True)
class VerifierTrackerConfig:
    enabled: bool = False
    suspicion_threshold: int = 3
    min_turn_before_verdict: int = 3
    research_call_threshold: int = 12
    empty_search_streak_threshold: int = 3


@dataclass(frozen=True)
class VerifierJudgeConfig:
    enabled: bool = False
    model: str | None = None
    max_verdicts_per_message: int = 3
    min_turns_between_verdicts: int = 2
    max_spend_ratio: float = 0.25
    tail_grace_s: float = 0.0
    queue_cap: int = 32
    max_in_flight: int = 8


@dataclass(frozen=True)
class VerifierEscalationConfig:
    max_severity: str = "nudge"


@dataclass(frozen=True)
class VerifierConfig:
    enabled: bool = False
    ledger: VerifierLedgerConfig = field(default_factory=VerifierLedgerConfig)
    tracker: VerifierTrackerConfig = field(default_factory=VerifierTrackerConfig)
    judge: VerifierJudgeConfig = field(default_factory=VerifierJudgeConfig)
    escalation: VerifierEscalationConfig = field(default_factory=VerifierEscalationConfig)


_DEFAULT_VERIFIER_CONFIG = VerifierConfig()


@dataclass(frozen=True)
class GoalCompletionJudgeConfig:
    enabled: bool = True
    model: str | None = None
    timeout_s: float = 30.0


@dataclass(frozen=True)
class GoalsConfig:
    interval_ms: int = 5 * 60 * 1000
    max_ticks: int = 50
    max_runtime_ms: int | None = None
    completion_judge: GoalCompletionJudgeConfig = field(default_factory=GoalCompletionJudgeConfig)


_DEFAULT_GOALS_CONFIG = GoalsConfig()


DEFAULT_VERIFY_COMMANDS: tuple[str, ...] = (
    r"\bpytest\b",
    r"\bnpm (run )?test\b",
    r"\bpnpm (run )?test\b",
    r"\byarn (run )?test\b",
    r"\bcargo test\b",
    r"\bgo test\b",
    r"\bmake (test|check)\b",
    r"\bruff\b",
    r"\bmypy\b",
    r"\btsc\b",
)
DEFAULT_PROJECT_INSTRUCTIONS_FILES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    ".monkeybot/AGENTS.md",
)


DiagnosticParserName = Literal[
    "ruff_json",
    "tsc",
    "eslint_json",
    "biome_json",
    "go_vet",
    "generic_line",
]
_DIAGNOSTIC_PARSER_MAP: dict[str, DiagnosticParserName] = {
    "ruff_json": "ruff_json",
    "tsc": "tsc",
    "eslint_json": "eslint_json",
    "biome_json": "biome_json",
    "go_vet": "go_vet",
    "generic_line": "generic_line",
}
DIAGNOSTIC_PARSERS: frozenset[str] = frozenset(_DIAGNOSTIC_PARSER_MAP)
DIAGNOSTIC_SEVERITIES: tuple[str, ...] = ("error", "warning", "info")
_DIAGNOSTIC_SEVERITIES_SET: frozenset[str] = frozenset(DIAGNOSTIC_SEVERITIES)
_DIAGNOSTICS_KNOWN_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "builtin_syntax",
        "cli_checkers",
        "custom_checkers",
        "severities",
        "max_diagnostics",
        "timeout_s",
        "total_timeout_s",
    }
)
_DIAGNOSTIC_CHECKER_KNOWN_KEYS: frozenset[str] = frozenset(
    {"name", "extensions", "command", "parser", "timeout_s"}
)


@dataclass(frozen=True)
class DiagnosticsCheckerConfig:
    name: str
    extensions: tuple[str, ...]
    command: tuple[str, ...]
    parser: DiagnosticParserName = "generic_line"
    timeout_s: float = 3.0


@dataclass(frozen=True)
class DiagnosticsConfig:
    enabled: bool = False
    builtin_syntax: bool = True
    cli_checkers: bool = True
    custom_checkers: tuple[DiagnosticsCheckerConfig, ...] = ()
    severities: tuple[str, ...] = ("error", "warning")
    max_diagnostics: int = 20
    timeout_s: float = 3.0
    total_timeout_s: float = 5.0


@dataclass(frozen=True)
class VerificationGateConfig:
    enabled: bool = False
    verify_commands: tuple[str, ...] = DEFAULT_VERIFY_COMMANDS
    max_rejections: int = 1


@dataclass(frozen=True)
class CodingConfig:
    verification_gate: VerificationGateConfig = field(default_factory=VerificationGateConfig)
    project_instructions_files: tuple[str, ...] = DEFAULT_PROJECT_INSTRUCTIONS_FILES
    diagnostics: DiagnosticsConfig = field(default_factory=DiagnosticsConfig)


_DEFAULT_CODING_CONFIG = CodingConfig()


DEFAULT_WSP_DENY_CALLS: tuple[str, ...] = (
    "os.system",
    "os.popen",
    "os.exec*",
    "os.spawn*",
    "os.posix_spawn*",
    "subprocess.*",
    "pty.spawn",
    "shutil.rmtree",
)
WSP_ON_UNREADABLE: tuple[str, ...] = ("deny", "allow")
_WSP_CALL_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*(\.\*|\*)?")


@dataclass(frozen=True)
class WspPythonScreenConfig:
    enabled: bool = False
    on_unreadable: str = "deny"
    max_script_bytes: int = 1024 * 1024
    deny_calls: tuple[str, ...] = DEFAULT_WSP_DENY_CALLS
    deny_imports: tuple[str, ...] = ()


@dataclass(frozen=True)
class WspMemoryGuardConfig:
    enabled: bool = False
    limit_mb: int = 4096
    poll_seconds: float = 2.0


@dataclass(frozen=True)
class WspConfig:
    enabled: bool = False
    python_screen: WspPythonScreenConfig = field(default_factory=WspPythonScreenConfig)
    memory_guard: WspMemoryGuardConfig = field(default_factory=WspMemoryGuardConfig)


_DEFAULT_WSP_CONFIG = WspConfig()


@dataclass(frozen=True)
class ProviderConfig:
    provider: Provider
    model: str


def _resolve_gcp_project_id(config: RuntimeConfig | None = None) -> str:
    return (
        env_value_or_current(config, "GCP_PROJECT_ID").strip()
        or env_value_or_current(config, "VERTEX_AI_PROJECT_ID").strip()
        or env_value_or_current(config, "ANTHROPIC_VERTEX_PROJECT_ID").strip()
        or env_value_or_current(config, "GOOGLE_CLOUD_PROJECT").strip()
    )


def _agent_model_name(cfg: RuntimeConfig | None, model_name: str | None = None) -> str:
    if model_name and model_name.strip():
        return model_name.strip()
    name = env_value_or_current(cfg, "MODEL_NAME")
    return name.strip() if name.strip() else _DEFAULT_MODEL_NAME


def get_provider_config(
    provider: str | None = None,
    model_name: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    thinking_budget: int | None = None,
    reasoning_effort: str | None = None,
    config: RuntimeConfig | None = None,
) -> ProviderConfig:
    raw_provider = str(
        provider or env_value_or_current(config, "MODEL_PROVIDER") or "google_vertexai"
    )
    provider_key = normalize_model_provider(raw_provider)
    if provider_key == "fake":
        raise ValueError(
            "MODEL_PROVIDER=fake is for gateway/tests only; inject ScriptedFakeProvider directly "
            "or use the gateway fake provider path."
        )
    resolved_model = _agent_model_name(config, model_name)
    sampling = resolve_model_sampling(
        temperature=temperature,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        config=config,
    )
    effort_arg = "" if sampling.reasoning_effort is None else sampling.reasoning_effort
    thinking_budget = (
        thinking_budget
        if thinking_budget is not None
        else int(env_value_or_current(config, "MODEL_THINKING_BUDGET", "-1"))
    )
    if provider_key == "google_vertexai":
        gemini_cls = _resolve_provider_class("GeminiProvider")
        return ProviderConfig(
            gemini_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                thinking_budget=thinking_budget,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "google_genai":
        api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise ValueError(
                "MODEL_PROVIDER=google_genai requires GEMINI_API_KEY. "
                "Set it in your environment or .env file."
            )
        gemini_cls = _resolve_provider_class("GeminiProvider")
        return ProviderConfig(
            gemini_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                thinking_budget=thinking_budget,
                reasoning_effort=effort_arg,
                api_key=api_key,
            ),
            resolved_model,
        )
    if provider_key == "openai":
        openai_cls = _resolve_provider_class("OpenAIProvider")
        return ProviderConfig(
            openai_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "anthropic":
        claude_cls = _resolve_provider_class("ClaudeProvider")
        return ProviderConfig(
            claude_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "vertex_anthropic":
        project = _resolve_gcp_project_id(config)
        if not project:
            raise ValueError(
                "vertex_anthropic provider requires a GCP project. "
                "Set GCP_PROJECT_ID, VERTEX_AI_PROJECT_ID, ANTHROPIC_VERTEX_PROJECT_ID, "
                "or GOOGLE_CLOUD_PROJECT (or gcp.project_id in monkeybot.yaml)."
            )
        if env_value_or_current(config, "VERTEX_AI_LOCATION"):
            logger.warning(
                "VERTEX_AI_LOCATION is no longer read for vertex_anthropic; "
                "set ANTHROPIC_VERTEX_REGION instead"
            )
        region = (
            env_value_or_current(config, "ANTHROPIC_VERTEX_REGION") or "us-east5"
        ).strip() or "us-east5"
        vertex_claude_cls = _resolve_provider_class("VertexClaudeProvider")
        return ProviderConfig(
            vertex_claude_cls(
                project_id=project,
                region=region,
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "huggingface":
        huggingface_cls = _resolve_provider_class("HuggingFaceProvider")
        return ProviderConfig(
            huggingface_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    ollama_mode = _OLLAMA_MODES.get(provider_key)
    if ollama_mode is not None:
        ollama_cls = _resolve_provider_class("OllamaProvider")
        keep_alive, num_ctx = ollama_options_from_config()
        return ProviderConfig(
            ollama_cls(
                mode=ollama_mode,
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                thinking_budget=thinking_budget,
                reasoning_effort=effort_arg,
                keep_alive=keep_alive,
                num_ctx=num_ctx,
            ),
            resolved_model,
        )
    if provider_key == "nvidia":
        nvidia_cls = _resolve_provider_class("NvidiaProvider")
        return ProviderConfig(
            nvidia_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "openrouter":
        openrouter_cls = _resolve_provider_class("OpenRouterProvider")
        return ProviderConfig(
            openrouter_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "fireworks":
        fireworks_cls = _resolve_provider_class("FireworksProvider")
        return ProviderConfig(
            fireworks_cls(
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    if provider_key == "aws_bedrock":
        from monkeybot.providers.bedrock import BedrockProvider  # noqa: PLC0415

        aws_region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
        return ProviderConfig(
            BedrockProvider(
                aws_region=aws_region,
                temperature=sampling.temperature,
                max_tokens=sampling.max_tokens,
                reasoning_effort=effort_arg,
            ),
            resolved_model,
        )
    raise ValueError(
        f"Unsupported model provider: {provider_key}. "
        "Supported providers: google_vertexai, openai, anthropic, vertex_anthropic, "
        "huggingface, ollama, ollama-cloud, ollama-local, nvidia, openrouter, fireworks, aws_bedrock"
    )


def _parse_optional_timeout(raw: Any, field_name: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{field_name} must be a number, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value) or value < 1.0:
        raise ConfigError(f"{field_name} must be a finite number >= 1, got {raw!r}")
    return value


def _parse_subagent_entries(raw_entries: Any) -> list[SubagentConfig]:
    if not raw_entries or not isinstance(raw_entries, list):
        return []
    configs: list[SubagentConfig] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            logger.warning("Skipping non-dict subagent entry: %s", entry)
            continue
        if "name" not in entry or "description" not in entry:
            logger.warning("Skipping subagent entry missing 'name' or 'description': %s", entry)
            continue
        vloc = entry.get("vertex_location")
        if vloc is None and "location" in entry:
            vloc = entry.get("location")
        raw_skills = entry.get("skills", [])
        skills = list(raw_skills) if isinstance(raw_skills, list) else []
        agent_md = entry.get("agent_md") or entry.get("prompt_file")
        if agent_md is not None and not isinstance(agent_md, str):
            logger.warning("Skipping subagent %s: agent_md must be a string", entry.get("name"))
            continue
        name = entry["name"]
        tool_scope = parse_tool_scope(
            entry.get("tools"),
            field_path=f"subagents.personas[{name!r}].tools",
            forbid_tools=("task",),
            error_cls=ConfigError,
        )
        timeout_sec = _parse_optional_timeout(
            entry.get("timeout_sec"),
            f"subagents.personas[{name!r}].timeout_sec",
        )
        idle_timeout_sec = _parse_optional_timeout(
            entry.get("idle_timeout_sec"),
            f"subagents.personas[{name!r}].idle_timeout_sec",
        )
        configs.append(
            SubagentConfig(
                name=name,
                description=entry["description"],
                skills=skills,
                agent_md=agent_md.strip()
                if isinstance(agent_md, str) and agent_md.strip()
                else None,
                model=entry.get("model"),
                vertex_location=vloc,
                tool_scope=tool_scope,
                timeout_sec=timeout_sec,
                idle_timeout_sec=idle_timeout_sec,
            )
        )
    return configs


def _persona_registry(entries: list[SubagentConfig]) -> dict[str, SubagentConfig]:
    registry: dict[str, SubagentConfig] = {}
    for cfg in entries:
        if cfg.name in registry:
            raise ConfigError(f"Duplicate subagent name in monkeybot.yaml: {cfg.name!r}")
        registry[cfg.name] = cfg
    return registry


def _subagents_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("subagents")
    if section is None:
        return {}
    if isinstance(section, list):
        raise ConfigError(
            "subagents must be a mapping with optional defaults and a 'personas' list; "
            "a bare list is no longer supported"
        )
    if not isinstance(section, dict):
        raise ConfigError(f"subagents must be a mapping, got {type(section).__name__}")
    return section


def subagent_settings_from_section(section: dict[str, Any]) -> SubagentSettings:
    if not section:
        return _DEFAULT_SUBAGENT_SETTINGS

    timeout = _DEFAULT_SUBAGENT_SETTINGS.timeout_sec
    raw_timeout = section.get("timeout_sec")
    if raw_timeout is not None:
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise ConfigError(f"subagents.timeout_sec must be a number, got {raw_timeout!r}")
        timeout = max(1.0, float(raw_timeout))

    max_turns = _DEFAULT_SUBAGENT_SETTINGS.max_turns
    raw_turns = section.get("max_turns")
    if raw_turns is not None:
        if isinstance(raw_turns, bool) or not isinstance(raw_turns, int):
            raise ConfigError(f"subagents.max_turns must be an integer, got {raw_turns!r}")
        max_turns = max(1, raw_turns)

    vertex_raw = section.get("vertex_google_search")
    if vertex_raw is None:
        vertex = False
    elif isinstance(vertex_raw, bool):
        vertex = vertex_raw
    else:
        raise ConfigError(
            f"subagents.vertex_google_search must be true or false, got {vertex_raw!r}"
        )

    if "agent_md" in section:
        raise ConfigError(
            "subagents.agent_md was removed; set agent_md on each entry in "
            "subagents.personas, or omit subagent_type to inherit paths.agent_md"
        )

    max_background = _DEFAULT_SUBAGENT_SETTINGS.max_background
    raw_background = section.get("max_background")
    if raw_background is not None:
        if isinstance(raw_background, bool) or not isinstance(raw_background, int):
            raise ConfigError(
                f"subagents.max_background must be an integer, got {raw_background!r}"
            )
        max_background = max(1, raw_background)

    lease_ms = _DEFAULT_SUBAGENT_SETTINGS.lease_ms
    raw_lease = section.get("lease_ms")
    if raw_lease is not None:
        if isinstance(raw_lease, bool) or not isinstance(raw_lease, int):
            raise ConfigError(f"subagents.lease_ms must be an integer, got {raw_lease!r}")
        lease_ms = max(1000, raw_lease)

    idle_timeout_sec = _parse_optional_timeout(
        section.get("idle_timeout_sec"),
        "subagents.idle_timeout_sec",
    )

    return SubagentSettings(
        timeout_sec=timeout,
        max_turns=max_turns,
        vertex_google_search=vertex,
        max_background=max_background,
        lease_ms=lease_ms,
        idle_timeout_sec=idle_timeout_sec,
    )


def get_subagent_settings(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> SubagentSettings:
    if config is not None:
        return config.subagent_settings
    _, doc = load_monkeybot_yaml_dict(config_path)
    return subagent_settings_from_section(_subagents_section(doc))


def get_subagent_configs(config_path: str | None = None) -> list[SubagentConfig]:
    _, doc = load_monkeybot_yaml_dict(config_path)
    section = _subagents_section(doc)
    return _parse_subagent_entries(section.get("personas"))


def get_subagent_registry(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> dict[str, SubagentConfig]:
    if config is not None:
        return dict(config.subagents)
    return _persona_registry(get_subagent_configs(config_path))


def _modes_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("modes")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"modes must be a mapping, got {type(section).__name__}")
    return section


def _parse_mode_str_list(raw: Any, label: str) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ConfigError(f"{label} must be a list of strings, got {raw!r}")
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{label}[{idx}] must be a non-empty string, got {item!r}")
        cleaned = item.strip()
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def modes_config_from_section(
    section: dict[str, Any],
    *,
    subagents: Mapping[str, SubagentConfig] | None = None,
) -> ModesConfig:
    if not section:
        return _DEFAULT_MODES_CONFIG

    raw_defs = section.get("definitions")
    if raw_defs is None:
        raw_defs = []
    if not isinstance(raw_defs, list):
        raise ConfigError(f"modes.definitions must be a list, got {type(raw_defs).__name__}")

    definitions: list[SessionModeConfig] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_defs):
        if not isinstance(entry, dict):
            raise ConfigError(
                f"modes.definitions[{idx}] must be a mapping, got {type(entry).__name__}"
            )
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(f"modes.definitions[{idx}].name must be a non-empty string")
        name = raw_name.strip()
        if not _MODE_NAME_RE.match(name):
            raise ConfigError(f"modes.definitions[{idx}].name {name!r} must match [a-z0-9_-]+")
        if name in seen_names:
            raise ConfigError(f"Duplicate mode name in monkeybot.yaml: {name!r}")
        seen_names.add(name)

        raw_desc = entry.get("description")
        if raw_desc is None:
            description = ""
        elif isinstance(raw_desc, str):
            description = raw_desc.strip()
        else:
            raise ConfigError(
                f"modes.definitions[{name!r}].description must be a string, got {raw_desc!r}"
            )

        raw_agent_md = entry.get("agent_md")
        if raw_agent_md is None:
            agent_md = None
        elif isinstance(raw_agent_md, str) and raw_agent_md.strip():
            agent_md = raw_agent_md.strip()
        else:
            raise ConfigError(
                f"modes.definitions[{name!r}].agent_md must be a non-empty string, got {raw_agent_md!r}"
            )

        raw_append = entry.get("prompt_append_file")
        if raw_append is None:
            prompt_append_file = None
        elif isinstance(raw_append, str) and raw_append.strip():
            prompt_append_file = raw_append.strip()
        else:
            raise ConfigError(
                f"modes.definitions[{name!r}].prompt_append_file must be a non-empty string, "
                f"got {raw_append!r}"
            )

        tool_scope = parse_tool_scope(
            entry.get("tools"),
            field_path=f"modes.definitions[{name!r}].tools",
            error_cls=ConfigError,
        )
        writable_paths = validate_writable_paths(
            entry.get("writable_paths"),
            field_path=f"modes.definitions[{name!r}].writable_paths",
            error_cls=ConfigError,
        )
        if writable_paths:
            tool_scope = replace(tool_scope, writable_paths=writable_paths)
        skills = _parse_mode_str_list(
            entry.get("skills"),
            f"modes.definitions[{name!r}].skills",
        )

        raw_allow_task = entry.get("allow_task")
        if raw_allow_task is None:
            allow_task = True
        elif isinstance(raw_allow_task, bool):
            allow_task = raw_allow_task
        else:
            raise ConfigError(
                f"modes.definitions[{name!r}].allow_task must be true or false, got {raw_allow_task!r}"
            )

        allowed_subagents = _parse_mode_str_list(
            entry.get("allowed_subagents"),
            f"modes.definitions[{name!r}].allowed_subagents",
        )

        raw_gate = entry.get("verification_gate")
        if raw_gate is None:
            verification_gate: bool | None = None
        elif isinstance(raw_gate, bool):
            verification_gate = raw_gate
        else:
            raise ConfigError(
                f"modes.definitions[{name!r}].verification_gate must be true or false, got {raw_gate!r}"
            )

        if subagents is not None and allowed_subagents is not None:
            for persona_name in allowed_subagents:
                if persona_name not in subagents:
                    raise ConfigError(
                        f"modes.definitions[{name!r}].allowed_subagents references unknown "
                        f"subagent persona {persona_name!r}"
                    )
                if tool_scope.mode == "read_only" and (
                    subagents[persona_name].tool_scope.mode != "read_only"
                    or bool(subagents[persona_name].tool_scope.writable_paths)
                ):
                    raise ConfigError(
                        f"modes.definitions[{name!r}] uses tools: read_only and cannot allow "
                        f"non-read-only subagent persona {persona_name!r}"
                    )

        definitions.append(
            SessionModeConfig(
                name=name,
                description=description,
                agent_md=agent_md,
                prompt_append_file=prompt_append_file,
                tool_scope=tool_scope,
                skills=skills,
                allow_task=allow_task,
                allowed_subagents=allowed_subagents,
                verification_gate=verification_gate,
            )
        )

    raw_default = section.get("default")
    default_mode: str | None
    if raw_default is None:
        default_mode = None
    elif not isinstance(raw_default, str) or not raw_default.strip():
        raise ConfigError(f"modes.default must be a non-empty string, got {raw_default!r}")
    else:
        default_mode = raw_default.strip()
        if default_mode not in seen_names:
            raise ConfigError(f"modes.default references unknown mode {default_mode!r}")

    return ModesConfig(default=default_mode, definitions=tuple(definitions))


def get_modes_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> ModesConfig:
    if config is not None:
        return config.modes
    _, doc = load_monkeybot_yaml_dict(config_path)
    subagents = get_subagent_registry(config_path)
    return modes_config_from_section(_modes_section(doc), subagents=subagents)


def _plans_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("plans")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"plans must be a mapping, got {type(section).__name__}")
    return section


def plans_config_from_section(section: dict[str, Any]) -> PlansConfig:
    defaults = _DEFAULT_PLANS_CONFIG
    if not section:
        return defaults
    raw_dir = section.get("directory")
    if raw_dir is None:
        directory = defaults.directory
    else:
        validated = validate_writable_paths(
            [raw_dir] if isinstance(raw_dir, str) else raw_dir,
            field_path="plans.directory",
            error_cls=ConfigError,
        )
        if len(validated) != 1:
            raise ConfigError(f"plans.directory must be a relative path string, got {raw_dir!r}")
        directory = validated[0].rstrip("/")
        if not directory:
            raise ConfigError(f"plans.directory must not be empty, got {raw_dir!r}")
    return PlansConfig(
        enabled=_verifier_bool(section.get("enabled"), "plans.enabled", defaults.enabled),
        directory=directory,
        inject_active_summary=_verifier_bool(
            section.get("inject_active_summary"),
            "plans.inject_active_summary",
            defaults.inject_active_summary,
        ),
        gate_unchecked_on_complete=_verifier_bool(
            section.get("gate_unchecked_on_complete"),
            "plans.gate_unchecked_on_complete",
            defaults.gate_unchecked_on_complete,
        ),
    )


def get_plans_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> PlansConfig:
    if config is not None:
        return config.plans
    _, doc = load_monkeybot_yaml_dict(config_path)
    return plans_config_from_section(_plans_section(doc))


def _commands_section(doc: dict[str, Any]) -> list[Any]:
    section = doc.get("commands")
    if section is None:
        return []
    if not isinstance(section, list):
        raise ConfigError(f"commands must be a list, got {type(section).__name__}")
    return section


def commands_config_from_section(
    raw_entries: Any,
    *,
    modes: ModesConfig | None = None,
) -> CommandsConfig:
    if not raw_entries:
        return _DEFAULT_COMMANDS_CONFIG
    if not isinstance(raw_entries, list):
        raise ConfigError(f"commands must be a list, got {type(raw_entries).__name__}")

    definitions: list[CommandConfig] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            raise ConfigError(f"commands[{idx}] must be a mapping, got {type(entry).__name__}")
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ConfigError(f"commands[{idx}].name must be a non-empty string")
        name = raw_name.strip().lower()
        if not _MODE_NAME_RE.match(name):
            raise ConfigError(f"commands[{idx}].name {name!r} must match [a-z0-9_-]+")
        if name in RESERVED_SLASH_COMMANDS:
            raise ConfigError(
                f"commands[{idx}].name {name!r} collides with a built-in slash command"
            )
        if name in seen_names:
            raise ConfigError(f"Duplicate command name in monkeybot.yaml: {name!r}")
        seen_names.add(name)

        raw_desc = entry.get("description")
        if raw_desc is None:
            description = ""
        elif isinstance(raw_desc, str):
            description = raw_desc.strip()
        else:
            raise ConfigError(f"commands[{name!r}].description must be a string, got {raw_desc!r}")

        raw_mode = entry.get("mode")
        if raw_mode is None:
            mode_name: str | None = None
        elif isinstance(raw_mode, str) and raw_mode.strip():
            mode_name = raw_mode.strip()
            if modes is not None and modes.get(mode_name) is None:
                raise ConfigError(f"commands[{name!r}].mode references unknown mode {mode_name!r}")
        else:
            raise ConfigError(
                f"commands[{name!r}].mode must be a non-empty string, got {raw_mode!r}"
            )

        raw_req_plan = entry.get("requires_active_plan")
        if raw_req_plan is None:
            requires_active_plan = False
        elif isinstance(raw_req_plan, bool):
            requires_active_plan = raw_req_plan
        else:
            raise ConfigError(
                f"commands[{name!r}].requires_active_plan must be true or false, got {raw_req_plan!r}"
            )

        raw_prompt = entry.get("prompt")
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise ConfigError(f"commands[{name!r}].prompt must be a non-empty template string")
        definitions.append(
            CommandConfig(
                name=name,
                description=description,
                mode=mode_name,
                requires_active_plan=requires_active_plan,
                prompt=raw_prompt,
            )
        )
    return CommandsConfig(definitions=tuple(definitions))


def get_commands_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> CommandsConfig:
    if config is not None:
        return config.commands
    _, doc = load_monkeybot_yaml_dict(config_path)
    modes = get_modes_config(config_path)
    return commands_config_from_section(_commands_section(doc), modes=modes)


def _verifier_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("verifier")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"verifier must be a mapping, got {type(section).__name__}")
    return section


def _verifier_bool(raw: Any, label: str, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise ConfigError(f"{label} must be true or false, got {raw!r}")


def _verifier_int(raw: Any, label: str, default: int, *, min_value: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{label} must be an integer, got {raw!r}")
    if raw < min_value:
        raise ConfigError(f"{label} must be >= {min_value}, got {raw}")
    return raw


def _verifier_float(raw: Any, label: str, default: float, *, min_value: float = 0.0) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{label} must be a number, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ConfigError(f"{label} must be a finite number, got {raw}")
    if value < min_value:
        raise ConfigError(f"{label} must be >= {min_value}, got {raw}")
    return value


def _verifier_str(raw: Any, label: str, default: str) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} must be a non-empty string, got {raw!r}")
    return raw.strip()


def _verifier_optional_str(raw: Any, label: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} must be a non-empty string, got {raw!r}")
    return raw.strip()


def effective_verifier_model(cfg: RuntimeConfig | None, override: str | None) -> str:
    if override and override.strip():
        return override.strip()
    return _agent_model_name(cfg)


def _verifier_nested(section: dict[str, Any], key: str) -> dict[str, Any]:
    raw = section.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"verifier.{key} must be a mapping, got {type(raw).__name__}")
    return raw


def verifier_config_from_section(section: dict[str, Any]) -> VerifierConfig:
    if not section:
        return _DEFAULT_VERIFIER_CONFIG

    defaults = _DEFAULT_VERIFIER_CONFIG
    ledger_raw = _verifier_nested(section, "ledger")
    tracker_raw = _verifier_nested(section, "tracker")
    judge_raw = _verifier_nested(section, "judge")
    escalation_raw = _verifier_nested(section, "escalation")

    severity = _verifier_str(
        escalation_raw.get("max_severity"),
        "verifier.escalation.max_severity",
        defaults.escalation.max_severity,
    )
    if severity not in _VERIFIER_SEVERITIES:
        allowed = ", ".join(VERIFIER_SEVERITY_ORDER)
        raise ConfigError(
            f"verifier.escalation.max_severity must be one of {allowed}, got {severity!r}"
        )

    parent_on = _verifier_bool(section.get("enabled"), "verifier.enabled", defaults.enabled)
    tracker_enabled = _verifier_bool(
        tracker_raw.get("enabled"),
        "verifier.tracker.enabled",
        parent_on,
    )
    judge_enabled = _verifier_bool(
        judge_raw.get("enabled"),
        "verifier.judge.enabled",
        parent_on and tracker_enabled,
    )
    return VerifierConfig(
        enabled=parent_on,
        ledger=VerifierLedgerConfig(
            enabled=_verifier_bool(
                ledger_raw.get("enabled"),
                "verifier.ledger.enabled",
                parent_on,
            ),
            model=_verifier_optional_str(ledger_raw.get("model"), "verifier.ledger.model"),
            max_entries_per_thread=_verifier_int(
                ledger_raw.get("max_entries_per_thread"),
                "verifier.ledger.max_entries_per_thread",
                defaults.ledger.max_entries_per_thread,
                min_value=1,
            ),
        ),
        tracker=VerifierTrackerConfig(
            enabled=tracker_enabled,
            suspicion_threshold=_verifier_int(
                tracker_raw.get("suspicion_threshold"),
                "verifier.tracker.suspicion_threshold",
                defaults.tracker.suspicion_threshold,
                min_value=1,
            ),
            min_turn_before_verdict=_verifier_int(
                tracker_raw.get("min_turn_before_verdict"),
                "verifier.tracker.min_turn_before_verdict",
                defaults.tracker.min_turn_before_verdict,
                min_value=0,
            ),
            research_call_threshold=_verifier_int(
                tracker_raw.get("research_call_threshold"),
                "verifier.tracker.research_call_threshold",
                defaults.tracker.research_call_threshold,
                min_value=0,
            ),
            empty_search_streak_threshold=_verifier_int(
                tracker_raw.get("empty_search_streak_threshold"),
                "verifier.tracker.empty_search_streak_threshold",
                defaults.tracker.empty_search_streak_threshold,
                min_value=0,
            ),
        ),
        judge=VerifierJudgeConfig(
            enabled=judge_enabled,
            model=_verifier_optional_str(judge_raw.get("model"), "verifier.judge.model"),
            max_verdicts_per_message=_verifier_int(
                judge_raw.get("max_verdicts_per_message"),
                "verifier.judge.max_verdicts_per_message",
                defaults.judge.max_verdicts_per_message,
                min_value=0,
            ),
            min_turns_between_verdicts=_verifier_int(
                judge_raw.get("min_turns_between_verdicts"),
                "verifier.judge.min_turns_between_verdicts",
                defaults.judge.min_turns_between_verdicts,
                min_value=0,
            ),
            max_spend_ratio=_verifier_float(
                judge_raw.get("max_spend_ratio"),
                "verifier.judge.max_spend_ratio",
                defaults.judge.max_spend_ratio,
                min_value=0.0,
            ),
            tail_grace_s=_verifier_float(
                judge_raw.get("tail_grace_s"),
                "verifier.judge.tail_grace_s",
                defaults.judge.tail_grace_s,
                min_value=0.0,
            ),
            queue_cap=_verifier_int(
                judge_raw.get("queue_cap"),
                "verifier.judge.queue_cap",
                defaults.judge.queue_cap,
                min_value=1,
            ),
            max_in_flight=_verifier_int(
                judge_raw.get("max_in_flight"),
                "verifier.judge.max_in_flight",
                defaults.judge.max_in_flight,
                min_value=1,
            ),
        ),
        escalation=VerifierEscalationConfig(max_severity=severity),
    )


def _coding_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("coding")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"coding must be a mapping, got {type(section).__name__}")
    return section


def _coding_str_list(raw: Any, label: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None:
        return default
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{label} must be a non-empty list of strings, got {raw!r}")
    out: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{label}[{index}] must be a non-empty string, got {item!r}")
        out.append(item.strip())
    return tuple(out)


def _parse_diagnostics_checker(
    raw: Any, index: int, *, default_timeout_s: float
) -> DiagnosticsCheckerConfig:
    label = f"coding.diagnostics.custom_checkers[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label} must be a mapping, got {type(raw).__name__}")
    unknown = sorted(set(raw.keys()) - _DIAGNOSTIC_CHECKER_KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"{label} has unknown key(s): {', '.join(unknown)}")
    name = _verifier_str(raw.get("name"), f"{label}.name", "")
    if not name:
        raise ConfigError(f"{label}.name is required and must be a non-empty string")
    raw_exts = _coding_str_list(raw.get("extensions"), f"{label}.extensions", ())
    if not raw_exts:
        raise ConfigError(f"{label}.extensions is required and must be a non-empty list")
    exts: list[str] = []
    for ext_i, ext in enumerate(raw_exts):
        norm = ext.lower()
        if not norm.startswith(".") or len(norm) < 2:
            raise ConfigError(
                f"{label}.extensions[{ext_i}] must start with '.' (e.g. '.py'), got {ext!r}"
            )
        if norm not in exts:
            exts.append(norm)
    command = _coding_str_list(raw.get("command"), f"{label}.command", ())
    if not command:
        raise ConfigError(f"{label}.command is required and must be a non-empty list of args")
    parser_raw = raw.get("parser")
    if parser_raw is None:
        parser: DiagnosticParserName = "generic_line"
    else:
        if (
            not isinstance(parser_raw, str)
            or parser_raw.strip().lower() not in _DIAGNOSTIC_PARSER_MAP
        ):
            allowed = ", ".join(sorted(DIAGNOSTIC_PARSERS))
            raise ConfigError(f"{label}.parser must be one of ({allowed}), got {parser_raw!r}")
        parser = _DIAGNOSTIC_PARSER_MAP[parser_raw.strip().lower()]
    timeout_s = _verifier_float(
        raw.get("timeout_s"), f"{label}.timeout_s", default_timeout_s, min_value=0.0
    )
    if timeout_s <= 0.0:
        raise ConfigError(f"{label}.timeout_s must be > 0, got {timeout_s}")
    return DiagnosticsCheckerConfig(
        name=name,
        extensions=tuple(exts),
        command=command,
        parser=parser,
        timeout_s=timeout_s,
    )


def _diagnostics_config_from_section(raw: Any) -> DiagnosticsConfig:
    defaults = DiagnosticsConfig()
    if raw is None:
        return defaults
    if not isinstance(raw, dict):
        raise ConfigError(f"coding.diagnostics must be a mapping, got {type(raw).__name__}")
    unknown = sorted(set(raw.keys()) - _DIAGNOSTICS_KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"coding.diagnostics has unknown key(s): {', '.join(unknown)}")
    timeout_s = _verifier_float(
        raw.get("timeout_s"),
        "coding.diagnostics.timeout_s",
        defaults.timeout_s,
        min_value=0.0,
    )
    if timeout_s <= 0.0:
        raise ConfigError(f"coding.diagnostics.timeout_s must be > 0, got {timeout_s}")
    total_timeout_s = _verifier_float(
        raw.get("total_timeout_s"),
        "coding.diagnostics.total_timeout_s",
        defaults.total_timeout_s,
        min_value=0.0,
    )
    if total_timeout_s <= 0.0:
        raise ConfigError(f"coding.diagnostics.total_timeout_s must be > 0, got {total_timeout_s}")
    raw_sevs = _coding_str_list(
        raw.get("severities"), "coding.diagnostics.severities", defaults.severities
    )
    sevs: list[str] = []
    for idx, sev in enumerate(raw_sevs):
        norm = sev.lower()
        if norm not in _DIAGNOSTIC_SEVERITIES_SET:
            allowed = ", ".join(DIAGNOSTIC_SEVERITIES)
            raise ConfigError(
                f"coding.diagnostics.severities[{idx}] must be one of ({allowed}), got {sev!r}"
            )
        if norm not in sevs:
            sevs.append(norm)
    raw_custom = raw.get("custom_checkers")
    custom_checkers: list[DiagnosticsCheckerConfig] = []
    if raw_custom is not None:
        if not isinstance(raw_custom, list):
            raise ConfigError(
                f"coding.diagnostics.custom_checkers must be a list, got {type(raw_custom).__name__}"
            )
        for idx, entry in enumerate(raw_custom):
            custom_checkers.append(
                _parse_diagnostics_checker(entry, idx, default_timeout_s=timeout_s)
            )
    return DiagnosticsConfig(
        enabled=_verifier_bool(raw.get("enabled"), "coding.diagnostics.enabled", defaults.enabled),
        builtin_syntax=_verifier_bool(
            raw.get("builtin_syntax"),
            "coding.diagnostics.builtin_syntax",
            defaults.builtin_syntax,
        ),
        cli_checkers=_verifier_bool(
            raw.get("cli_checkers"),
            "coding.diagnostics.cli_checkers",
            defaults.cli_checkers,
        ),
        custom_checkers=tuple(custom_checkers),
        severities=tuple(sevs),
        max_diagnostics=_verifier_int(
            raw.get("max_diagnostics"),
            "coding.diagnostics.max_diagnostics",
            defaults.max_diagnostics,
            min_value=1,
        ),
        timeout_s=timeout_s,
        total_timeout_s=total_timeout_s,
    )


def coding_config_from_section(section: dict[str, Any]) -> CodingConfig:
    defaults = _DEFAULT_CODING_CONFIG
    gate_raw = section.get("verification_gate")
    if gate_raw is None:
        gate_raw = {}
    if not isinstance(gate_raw, dict):
        raise ConfigError(
            f"coding.verification_gate must be a mapping, got {type(gate_raw).__name__}"
        )
    verify_commands = _coding_str_list(
        gate_raw.get("verify_commands"),
        "coding.verification_gate.verify_commands",
        defaults.verification_gate.verify_commands,
    )
    for pattern in verify_commands:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(
                f"coding.verification_gate.verify_commands has an invalid regex {pattern!r}: {exc}"
            ) from exc
    return CodingConfig(
        verification_gate=VerificationGateConfig(
            enabled=_verifier_bool(
                gate_raw.get("enabled"),
                "coding.verification_gate.enabled",
                defaults.verification_gate.enabled,
            ),
            verify_commands=verify_commands,
            max_rejections=_verifier_int(
                gate_raw.get("max_rejections"),
                "coding.verification_gate.max_rejections",
                defaults.verification_gate.max_rejections,
                min_value=0,
            ),
        ),
        project_instructions_files=_coding_str_list(
            section.get("project_instructions_files"),
            "coding.project_instructions_files",
            defaults.project_instructions_files,
        ),
        diagnostics=_diagnostics_config_from_section(section.get("diagnostics")),
    )


def get_coding_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> CodingConfig:
    if config is not None:
        return config.coding
    _, doc = load_monkeybot_yaml_dict(config_path)
    return coding_config_from_section(_coding_section(doc))


def _goals_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("goals")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"goals must be a mapping, got {type(section).__name__}")
    return section


def goals_config_from_section(section: dict[str, Any]) -> GoalsConfig:
    from monkeybot.scheduler.interval import parse_interval_ms, parse_optional_duration_ms

    defaults = _DEFAULT_GOALS_CONFIG
    if not section:
        return defaults
    judge_raw = section.get("completion_judge")
    if judge_raw is None:
        judge_raw = {}
    if not isinstance(judge_raw, dict):
        raise ConfigError(
            f"goals.completion_judge must be a mapping, got {type(judge_raw).__name__}"
        )
    interval_raw = section.get("interval")
    if interval_raw is None:
        interval_ms = defaults.interval_ms
    else:
        try:
            interval_ms = parse_interval_ms(interval_raw)
        except ValueError as exc:
            raise ConfigError(f"goals.interval is invalid: {exc}") from exc
    runtime_raw = section.get("max_runtime")
    if runtime_raw is None or runtime_raw == "off":
        max_runtime_ms = None
    else:
        try:
            max_runtime_ms = parse_optional_duration_ms(runtime_raw)
        except ValueError as exc:
            raise ConfigError(f"goals.max_runtime is invalid: {exc}") from exc
    return GoalsConfig(
        interval_ms=interval_ms,
        max_ticks=_verifier_int(
            section.get("max_ticks"),
            "goals.max_ticks",
            defaults.max_ticks,
            min_value=1,
        ),
        max_runtime_ms=max_runtime_ms,
        completion_judge=GoalCompletionJudgeConfig(
            enabled=_verifier_bool(
                judge_raw.get("enabled"),
                "goals.completion_judge.enabled",
                defaults.completion_judge.enabled,
            ),
            model=_verifier_optional_str(
                judge_raw.get("model"),
                "goals.completion_judge.model",
            ),
            timeout_s=_verifier_float(
                judge_raw.get("timeout_s"),
                "goals.completion_judge.timeout_s",
                defaults.completion_judge.timeout_s,
                min_value=1.0,
            ),
        ),
    )


def get_goals_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> GoalsConfig:
    if config is not None:
        return config.goals
    _, doc = load_monkeybot_yaml_dict(config_path)
    return goals_config_from_section(_goals_section(doc))


def _wsp_section(doc: dict[str, Any]) -> dict[str, Any]:
    section = doc.get("wsp")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ConfigError(f"wsp must be a mapping, got {type(section).__name__}")
    return section


def _wsp_nested(section: dict[str, Any], key: str) -> dict[str, Any]:
    raw = section.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"wsp.{key} must be a mapping, got {type(raw).__name__}")
    return raw


def _wsp_name_list(raw: Any, label: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None:
        return default
    if not isinstance(raw, list):
        raise ConfigError(f"{label} must be a list of dotted names, got {raw!r}")
    out: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not _WSP_CALL_PATTERN.fullmatch(item.strip()):
            raise ConfigError(
                f"{label}[{index}] must be a dotted Python name with an optional trailing *, "
                f"got {item!r}"
            )
        out.append(item.strip())
    return tuple(out)


def _wsp_module_list(raw: Any, label: str, default: tuple[str, ...]) -> tuple[str, ...]:
    names = _wsp_name_list(raw, label, default)
    for index, name in enumerate(names):
        if name.endswith("*"):
            raise ConfigError(
                f"{label}[{index}] must be a module name without '*' (a module name already "
                f"covers its submodules), got {name!r}"
            )
    return names


def wsp_config_from_section(section: dict[str, Any]) -> WspConfig:
    defaults = _DEFAULT_WSP_CONFIG
    if not section:
        return defaults
    parent_on = _verifier_bool(section.get("enabled"), "wsp.enabled", defaults.enabled)
    screen_raw = _wsp_nested(section, "python_screen")
    guard_raw = _wsp_nested(section, "memory_guard")
    on_unreadable = _verifier_str(
        screen_raw.get("on_unreadable"),
        "wsp.python_screen.on_unreadable",
        defaults.python_screen.on_unreadable,
    )
    if on_unreadable not in WSP_ON_UNREADABLE:
        raise ConfigError(
            f"wsp.python_screen.on_unreadable must be one of {WSP_ON_UNREADABLE}, "
            f"got {on_unreadable!r}"
        )
    return WspConfig(
        enabled=parent_on,
        python_screen=WspPythonScreenConfig(
            enabled=_verifier_bool(
                screen_raw.get("enabled"), "wsp.python_screen.enabled", parent_on
            ),
            on_unreadable=on_unreadable,
            max_script_bytes=_verifier_int(
                screen_raw.get("max_script_bytes"),
                "wsp.python_screen.max_script_bytes",
                defaults.python_screen.max_script_bytes,
                min_value=1024,
            ),
            deny_calls=_wsp_name_list(
                screen_raw.get("deny_calls"),
                "wsp.python_screen.deny_calls",
                defaults.python_screen.deny_calls,
            ),
            deny_imports=_wsp_module_list(
                screen_raw.get("deny_imports"),
                "wsp.python_screen.deny_imports",
                defaults.python_screen.deny_imports,
            ),
        ),
        memory_guard=WspMemoryGuardConfig(
            enabled=_verifier_bool(guard_raw.get("enabled"), "wsp.memory_guard.enabled", parent_on),
            limit_mb=_verifier_int(
                guard_raw.get("limit_mb"),
                "wsp.memory_guard.limit_mb",
                defaults.memory_guard.limit_mb,
                min_value=64,
            ),
            poll_seconds=_verifier_float(
                guard_raw.get("poll_seconds"),
                "wsp.memory_guard.poll_seconds",
                defaults.memory_guard.poll_seconds,
                min_value=0.5,
            ),
        ),
    )


def get_wsp_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> WspConfig:
    if config is not None:
        return config.wsp
    _, doc = load_monkeybot_yaml_dict(config_path)
    return wsp_config_from_section(_wsp_section(doc))


def get_verifier_config(
    config_path: str | None = None,
    *,
    config: RuntimeConfig | None = None,
) -> VerifierConfig:
    if config is not None:
        return config.verifier
    _, doc = load_monkeybot_yaml_dict(config_path)
    return verifier_config_from_section(_verifier_section(doc))


def _bool_config_flag(
    doc: dict[str, Any],
    section: str,
    key: str,
    *,
    default: bool,
    label: str,
) -> bool:
    section_obj = doc.get(section)
    if not isinstance(section_obj, dict):
        return default
    raw = section_obj.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise ConfigError(f"{label} must be true or false, got {raw!r}")


def transcript_enabled_from_config(config_path: str | None = None) -> bool:
    global _warned_legacy_transcript_env
    leftover = os.environ.get("MONKEYBOT_TRANSCRIPT_ENABLED", "").strip()
    if leftover and not _warned_legacy_transcript_env:
        _warned_legacy_transcript_env = True
        logger.warning(
            "MONKEYBOT_TRANSCRIPT_ENABLED is ignored — set runtime.transcript_enabled in monkeybot.yaml"
        )
    if config_path is None:
        cfg = get_config_store().current_or_none()
        if cfg is not None:
            return cfg.gateway.transcript_enabled
    _, doc = load_monkeybot_yaml_dict(config_path)
    return _bool_config_flag(
        doc,
        "runtime",
        "transcript_enabled",
        default=False,
        label="runtime.transcript_enabled",
    )


def ollama_options_from_config(config_path: str | None = None) -> tuple[str | None, int | None]:
    _, doc = load_monkeybot_yaml_dict(config_path)
    model = doc.get("model")
    if not isinstance(model, dict):
        return None, None

    raw_keep_alive = model.get("keep_alive")
    keep_alive: str | None
    if raw_keep_alive is None:
        keep_alive = None
    elif isinstance(raw_keep_alive, bool):
        raise ConfigError(f"model.keep_alive must be a duration string, got {raw_keep_alive!r}")
    else:
        keep_alive = str(raw_keep_alive).strip()

    raw_num_ctx = model.get("num_ctx")
    num_ctx: int | None
    if raw_num_ctx is None:
        num_ctx = None
    elif isinstance(raw_num_ctx, bool) or not isinstance(raw_num_ctx, int) or raw_num_ctx < 1:
        raise ConfigError(f"model.num_ctx must be a positive integer, got {raw_num_ctx!r}")
    else:
        num_ctx = raw_num_ctx

    return keep_alive, num_ctx


def auto_schema_enabled_from_config(config_path: str | None = None) -> bool:
    _, doc = load_monkeybot_yaml_dict(config_path)
    paths = doc.get("paths")
    if not isinstance(paths, dict):
        return True
    raw = paths.get("auto_schema")
    if raw is None:
        return True
    if isinstance(raw, bool):
        return raw
    raise ConfigError(f"paths.auto_schema must be true or false, got {raw!r}")


def vertex_google_search_enabled_from_config(config_path: str | None = None) -> bool:
    _, doc = load_monkeybot_yaml_dict(config_path)
    return _bool_config_flag(
        doc,
        "web_search",
        "vertex_google_search",
        default=False,
        label="web_search.vertex_google_search",
    )


def subagent_vertex_google_search_from_config(config_path: str | None = None) -> bool:
    return get_subagent_settings(config_path).vertex_google_search
