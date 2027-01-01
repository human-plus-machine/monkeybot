from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from monkeybot.core.config.snapshot import RuntimeConfig

DEFAULT_MODEL_TEMPERATURE = 0.7
DEFAULT_MODEL_MAX_TOKENS = 60_000

REASONING_EFFORT_OFF = frozenset({"off", "none", "disabled", "false"})
REASONING_EFFORT_NONE = "none"
_REASONING_EFFORT_DEFAULT = frozenset({"true"})


@dataclass(frozen=True, slots=True)
class ModelSamplingConfig:
    temperature: float
    max_tokens: int
    reasoning_effort: str | None = None


def normalize_reasoning_effort(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in REASONING_EFFORT_OFF:
        return REASONING_EFFORT_NONE
    if text in _REASONING_EFFORT_DEFAULT:
        return None
    return text or None


def resolve_model_sampling(
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    config: RuntimeConfig | None = None,
) -> ModelSamplingConfig:
    from monkeybot.core.config.snapshot import env_value_or_current

    resolved_temperature = (
        float(temperature)
        if temperature is not None
        else float(
            env_value_or_current(config, "MODEL_TEMPERATURE", str(DEFAULT_MODEL_TEMPERATURE))
        )
    )
    resolved_max_tokens = (
        int(max_tokens)
        if max_tokens is not None
        else int(env_value_or_current(config, "MODEL_MAX_TOKENS", str(DEFAULT_MODEL_MAX_TOKENS)))
    )
    if reasoning_effort is None:
        raw_effort = env_value_or_current(config, "MODEL_REASONING_EFFORT", "")
    else:
        raw_effort = reasoning_effort
    return ModelSamplingConfig(
        temperature=resolved_temperature,
        max_tokens=resolved_max_tokens,
        reasoning_effort=normalize_reasoning_effort(raw_effort),
    )
