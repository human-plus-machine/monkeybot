"""Provider and deployment configuration validation for monkeybot.yaml."""

from __future__ import annotations

from typing import Any

from monkeybot.core.config.settings import ConfigError, normalize_model_provider
from monkeybot.providers.pricing import parse_pricing_section

SUPPORTED_MEMORY_BACKENDS = frozenset({"local", "gcs", "drive"})
# YAML memory.backend is the local MemPalace engine. The palace opens a folder
# on disk and does not pass this value into the store, so chroma is the only
# value that matches what the app does. Object-store schemes (s3, gcs, drive)
# are a different setting, MEMORY_BACKEND / paths.memory_storage_uri.
SUPPORTED_PALACE_BACKENDS = frozenset({"chroma"})
SUPPORTED_SECRETS_PROVIDERS = frozenset({"env", "gcp_secret_manager"})
SUPPORTED_MODEL_PROVIDERS = frozenset(
    {
        "google_vertexai",
        "google_genai",
        "openai",
        "anthropic",
        "vertex_anthropic",
        "huggingface",
        "ollama",
        "ollama-cloud",
        "ollama-local",
        "nvidia",
        "openrouter",
        "fireworks",
        "fake",
        "aws_bedrock",
    }
)

# Canonical ids plus YAML aliases (gemini → google_vertexai, ollama_cloud →
# ollama-cloud, …). Env validation uses SUPPORTED_MODEL_PROVIDERS after
# normalize_model_provider; YAML validation checks the raw string.
SUPPORTED_YAML_MODEL_PROVIDERS = SUPPORTED_MODEL_PROVIDERS | frozenset(
    {
        "gemini",
        "vertex",
        "vertex-claude",
        "vertex_claude",
        "ollama_cloud",
        "ollama_local",
    }
)

SUPPORTED_HARNESS_MODES = frozenset({"turn_based", "realtime"})
SUPPORTED_REALTIME_AUDIO_FORMATS = frozenset(
    {
        "pcm_s16le_24khz_mono",
        "pcm_s16le_16khz_mono",
    }
)


def validate_provider_env(config: dict[str, str]) -> None:
    """Validate flattened env-style provider configuration.

    Args:
        config: Flat env var dict (MODEL_PROVIDER, MEMORY_BACKEND, etc.)

    Raises:
        ConfigError: If unsupported provider or missing required configuration.
    """
    memory_backend = config.get("MEMORY_BACKEND", "local")
    if memory_backend not in SUPPORTED_MEMORY_BACKENDS:
        supported = ", ".join(sorted(SUPPORTED_MEMORY_BACKENDS))
        if memory_backend == "s3":
            raise ConfigError(
                f"memory.backend is set to 's3' but AWS S3 is not yet supported.\n\n"
                f"Currently supported backends: {supported}"
            )
        if memory_backend == "azure_blob":
            raise ConfigError(
                f"memory.backend is set to 'azure_blob' but Azure Blob Storage is not yet supported.\n\n"
                f"Currently supported backends: {supported}"
            )
        raise ConfigError(
            f"memory.backend is set to '{memory_backend}' which is not supported.\n"
            f"Currently supported backends: {supported}"
        )

    secrets_provider = config.get("SECRETS_PROVIDER", "env")
    if secrets_provider not in SUPPORTED_SECRETS_PROVIDERS:
        supported = ", ".join(sorted(SUPPORTED_SECRETS_PROVIDERS))
        raise ConfigError(
            f"secrets.provider is set to '{secrets_provider}' which is not supported.\n"
            f"Currently supported providers: {supported}"
        )

    model_provider = normalize_model_provider(config.get("MODEL_PROVIDER", "google_vertexai"))
    if model_provider not in SUPPORTED_MODEL_PROVIDERS:
        supported = ", ".join(sorted(SUPPORTED_MODEL_PROVIDERS))
        if model_provider == "azure_openai":
            raise ConfigError(
                f"model.provider is set to 'azure_openai' but Azure OpenAI is not yet supported.\n\n"
                f"Currently supported providers: {supported}"
            )
        raise ConfigError(
            f"model.provider is set to '{model_provider}' which is not supported.\n"
            f"Currently supported providers: {supported}"
        )

    gcp_project = (
        config.get("GCP_PROJECT_ID")
        or config.get("VERTEX_AI_PROJECT_ID")
        or config.get("ANTHROPIC_VERTEX_PROJECT_ID")
        or config.get("GOOGLE_CLOUD_PROJECT")
        or ""
    )

    if memory_backend == "gcs" and not gcp_project:
        raise ConfigError(
            "memory.backend is set to 'gcs' but gcp.project_id is not configured.\n"
            "Add 'gcp.project_id: your-project-id' to monkeybot.yaml"
        )

    if secrets_provider == "gcp_secret_manager" and not gcp_project:
        raise ConfigError(
            "secrets.provider is set to 'gcp_secret_manager' but gcp.project_id is not configured.\n"
            "Add 'gcp.project_id: your-project-id' to monkeybot.yaml"
        )

    if model_provider == "vertex_anthropic" and not gcp_project:
        raise ConfigError(
            "model.provider is set to 'vertex_anthropic' but gcp.project_id is not configured.\n"
            "Add 'gcp.project_id: your-project-id' to monkeybot.yaml"
        )


def require_harness_mode(mode: str) -> None:
    """Raise if ``mode`` is not a supported harness mode."""
    normalized = str(mode).strip().lower()
    if normalized not in SUPPORTED_HARNESS_MODES:
        supported = ", ".join(sorted(SUPPORTED_HARNESS_MODES))
        raise ConfigError(
            f"harness.mode is set to '{normalized}' which is not supported.\n"
            f"Supported modes: {supported}"
        )


def require_realtime_audio_format(fmt_key: str, fmt: str) -> None:
    """Raise if a realtime audio format string is set and unsupported."""
    normalized = str(fmt).strip().lower()
    if normalized and normalized not in SUPPORTED_REALTIME_AUDIO_FORMATS:
        supported = ", ".join(sorted(SUPPORTED_REALTIME_AUDIO_FORMATS))
        raise ConfigError(
            f"realtime.audio.{fmt_key} is set to '{normalized}' which is not supported.\n"
            f"Supported formats: {supported}"
        )


def _validate_harness_mode(doc: dict[str, Any]) -> None:
    """Validate ``harness.mode`` if present. Defaults to ``turn_based``."""
    harness = doc.get("harness")
    if not isinstance(harness, dict):
        return
    require_harness_mode(str(harness.get("mode", "turn_based")))


def _validate_realtime_config(doc: dict[str, Any]) -> None:
    """Validate ``realtime.*`` settings when ``harness.mode`` is ``realtime``."""
    harness = doc.get("harness")
    mode = "turn_based"
    if isinstance(harness, dict):
        mode = str(harness.get("mode", "turn_based")).strip().lower()

    realtime_raw = doc.get("realtime")
    if not isinstance(realtime_raw, dict):
        realtime_raw = {}

    def _require_positive(path: str, default: int) -> None:
        parts = path.split(".")
        value: Any = realtime_raw
        for part in parts:
            if not isinstance(value, dict):
                value = None
                break
            value = value.get(part)
        if value is None:
            return
        if not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f"realtime.{path} must be a positive number, got {value!r}")

    # Validate audio format strings even when mode is turn_based so misconfigurations
    # are caught before the mode is flipped.
    audio_raw = realtime_raw.get("audio")
    audio: dict[str, Any] = audio_raw if isinstance(audio_raw, dict) else {}
    for fmt_key in ("input_format", "output_format"):
        require_realtime_audio_format(fmt_key, str(audio.get(fmt_key, "pcm_s16le_24khz_mono")))

    chunk_ms = audio.get("chunk_ms")
    if chunk_ms is not None and (not isinstance(chunk_ms, int) or chunk_ms <= 0):
        raise ConfigError(f"realtime.audio.chunk_ms must be a positive integer, got {chunk_ms!r}")

    _require_positive("audio.max_utterance_sec", 60)
    _require_positive("session.max_duration_sec", 1800)
    _require_positive("session.idle_timeout_sec", 120)
    _require_positive("session.max_response_turn_sec", 300)

    max_concurrent = realtime_raw.get("session", {}).get("max_concurrent_sessions")
    if max_concurrent is not None and (not isinstance(max_concurrent, int) or max_concurrent <= 0):
        raise ConfigError(
            f"realtime.session.max_concurrent_sessions must be a positive integer, "
            f"got {max_concurrent!r}"
        )

    if mode != "realtime":
        return

    # Realtime mode requires the provider to be from the Gemini family for v1.
    model_raw = doc.get("model")
    model: dict[str, Any] = model_raw if isinstance(model_raw, dict) else {}
    provider = str(model.get("provider", "gemini")).strip().lower()
    if provider not in {"gemini", "vertex", "google_vertexai", "google_genai"}:
        raise ConfigError(
            "harness.mode is 'realtime' but model.provider is not a Gemini family provider. "
            "Realtime v1 only supports google_vertexai or google_genai (Gemini Live)."
        )


def _validate_pricing(doc: dict[str, Any]) -> None:
    try:
        parse_pricing_section(doc.get("pricing"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _validate_memory_backend(doc: dict[str, Any]) -> None:
    """Reject a palace engine name the app cannot open."""
    memory = doc.get("memory")
    if not isinstance(memory, dict) or "backend" not in memory:
        return
    raw = memory.get("backend")
    name = str(raw).strip() if raw is not None else ""
    if name in SUPPORTED_PALACE_BACKENDS:
        return
    supported = ", ".join(sorted(SUPPORTED_PALACE_BACKENDS))
    raise ConfigError(
        f"memory.backend is set to {raw!r} which is not supported.\n"
        f"Currently supported backends: {supported}"
    )


def _validate_subagents(doc: dict[str, Any]) -> dict[str, Any]:
    from monkeybot.core.config.settings import (
        _parse_subagent_entries,
        _persona_registry,
        _subagents_section,
        subagent_settings_from_section,
    )

    section = _subagents_section(doc)
    subagent_settings_from_section(section)
    entries = _parse_subagent_entries(section.get("personas"))
    return _persona_registry(entries)


def _validate_modes(doc: dict[str, Any], subagents: dict[str, Any]) -> Any:
    from monkeybot.core.config.settings import _modes_section, modes_config_from_section

    return modes_config_from_section(_modes_section(doc), subagents=subagents)


def _validate_plans(doc: dict[str, Any]) -> None:
    from monkeybot.core.config.settings import _plans_section, plans_config_from_section

    plans_config_from_section(_plans_section(doc))


def _validate_commands(doc: dict[str, Any], modes: Any) -> None:
    from monkeybot.core.config.settings import _commands_section, commands_config_from_section

    commands_config_from_section(_commands_section(doc), modes=modes)


def _validate_coding(doc: dict[str, Any]) -> None:
    from monkeybot.core.config.settings import _coding_section, coding_config_from_section

    coding_config_from_section(_coding_section(doc))


def validate_monkeybot_yaml_doc(doc: dict[str, Any], *, env: dict[str, str] | None = None) -> None:
    """Validate a parsed monkeybot.yaml document (new schema).

    Args:
        doc: Parsed YAML root mapping.
        env: Optional environment for GCP project resolution.

    Raises:
        ConfigError: If unsupported provider or missing required configuration.
    """
    env = env or {}
    _validate_memory_backend(doc)
    model_raw = doc.get("model")
    model: dict[str, Any] = model_raw if isinstance(model_raw, dict) else {}
    provider_raw = str(model.get("provider", "gemini")).strip().lower()
    if provider_raw and provider_raw not in SUPPORTED_YAML_MODEL_PROVIDERS:
        supported = ", ".join(sorted(SUPPORTED_YAML_MODEL_PROVIDERS))
        raise ConfigError(
            f"model.provider is set to '{provider_raw}' which is not supported.\n"
            f"Currently supported providers: {supported}"
        )

    _validate_harness_mode(doc)
    _validate_realtime_config(doc)
    _validate_pricing(doc)
    subagents = _validate_subagents(doc)
    modes = _validate_modes(doc, subagents)
    _validate_plans(doc)
    _validate_commands(doc, modes)
    _validate_coding(doc)

    flat: dict[str, str] = {}
    if isinstance(model, dict) and model.get("provider"):
        flat["MODEL_PROVIDER"] = str(model["provider"])
    memory_uri = ""
    paths = doc.get("paths") if isinstance(doc.get("paths"), dict) else {}
    if isinstance(paths, dict):
        memory_uri = str(paths.get("memory_storage_uri", ""))
    if memory_uri.startswith("gcs://"):
        flat["MEMORY_BACKEND"] = "gcs"
    gcp = doc.get("gcp") if isinstance(doc.get("gcp"), dict) else {}
    if isinstance(gcp, dict) and gcp.get("project_id"):
        flat["GCP_PROJECT_ID"] = str(gcp["project_id"])
    for key in (
        "GCP_PROJECT_ID",
        "VERTEX_AI_PROJECT_ID",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "GOOGLE_CLOUD_PROJECT",
    ):
        if key in env and env[key]:
            flat[key] = env[key]
    validate_provider_env(flat)

    from monkeybot.core.config.runtime_env import (
        warn_retired_sections,
        warn_retired_tools_keys,
    )

    warn_retired_tools_keys(doc)
    warn_retired_sections(doc)
