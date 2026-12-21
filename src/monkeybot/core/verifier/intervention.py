"""Deterministic, trusted verifier interventions.

Judge/LLM free-form text is telemetry only. Anything injected into the agent
system prompt is generated here from tracker signal names the harness already
trusts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

SIGNAL_INSTRUCTIONS: dict[str, str] = {
    "error_streak": (
        "Repeated tool failures detected. Stop retrying the same failing action "
        "and choose another approach."
    ),
    "write_without_read": (
        "A write happened without a prior read of the same path. Read the file first, then write."
    ),
    "rewrite_churn": (
        "The same file is being rewritten repeatedly. Stop churning and change approach."
    ),
    "constraint_touch": (
        "A standing constraint was touched. Stay inside the user's stated constraints."
    ),
    "repeat_correction": (
        "A previously corrected constraint was touched again. Honor the standing correction."
    ),
    "done_unmet": (
        "The stated completion condition is still unmet. Finish the remaining required work."
    ),
    "research_spin": (
        "You have already run many web searches or page loads for this request. Stop gathering "
        "extra 'just in case' results — synthesize and answer now with what you have verified, "
        "clearly marking any gaps."
    ),
}

_FALLBACK = (
    "The current approach is not making progress. Change strategy before repeating the same action."
)
_REPLAN_TAIL = "Do not call tools this turn. Restate the plan."
_RESEARCH_SPIN_REPLAN_TAIL = (
    "Do not call tools this turn. Synthesize and answer the user now with what you have verified."
)
_DETAIL_PATH_CAP = 5


def ordered_signals(signals: Iterable[str]) -> tuple[str, ...]:
    """De-duplicate while preserving first-seen order."""
    return tuple(dict.fromkeys(s for s in signals if s))


def _detail_clause(signal: str, details: Mapping[str, Sequence[str]] | None) -> str:
    """Trusted path list for one signal. Empty when the tracker recorded none."""
    if signal != "write_without_read" or not details:
        return ""
    paths = [path for path in details.get(signal, ()) if path]
    if not paths:
        return ""
    shown = paths[:_DETAIL_PATH_CAP]
    clause = "Unread path(s): " + ", ".join(shown)
    extra = len(paths) - len(shown)
    if extra > 0:
        clause += f" (+{extra} more)"
    return clause + "."


def correction_text(
    signals: Iterable[str],
    *,
    details: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Trusted one-block nudge. Always starts with ``[Verifier]``."""
    known = [s for s in ordered_signals(signals) if s in SIGNAL_INSTRUCTIONS]
    parts: list[str] = []
    for signal in known:
        parts.append(SIGNAL_INSTRUCTIONS[signal])
        extra = _detail_clause(signal, details)
        if extra:
            parts.append(extra)
    body = " ".join(parts) if parts else _FALLBACK
    return f"[Verifier] {body}"


def replan_text(signals: Iterable[str]) -> str:
    """Trusted replan note plus the one-turn no-tools instruction."""
    normalized = ordered_signals(signals)
    tail = _RESEARCH_SPIN_REPLAN_TAIL if "research_spin" in normalized else _REPLAN_TAIL
    return f"{correction_text(normalized)}\n{tail}"
