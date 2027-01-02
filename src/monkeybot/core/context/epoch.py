from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from monkeybot.core.prompts.headings import SYSTEM_CONTEXT_UPDATE_HEADING, heading_marker


def fingerprint_text(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:16]


@dataclass(frozen=True)
class EpochAdmit:
    kind: Literal["unchanged", "volatile_updated", "new_epoch"]
    epoch_id: int
    """System text for the leading system message. The stable prefix only."""
    leading_system_text: str
    """Every non-empty live section, sent at the end of the messages.

    This is the current text, not a diff against an earlier render, and it is
    sent on the first call of an epoch too. Empty when every live section is
    empty.
    """
    context_tail: str
    changed_sources: tuple[str, ...]
    """Stable sections admitted into the leading baseline, in prompt order."""
    stable_parts: dict[str, str] = field(default_factory=dict)
    """Live sections on this call. They ride the tail, not the system text."""
    leading_volatile_parts: dict[str, str] = field(default_factory=dict)


@dataclass
class _EpochState:
    epoch_id: int
    stable_baseline: str
    stable_fingerprint: str
    """Whole-text fingerprint of the last admitted live render."""
    volatile_fingerprint: str
    """Per-source fingerprints as of the last admitted volatile render (for

    diagnosing which specific source changed on the next reconcile — current date,
    memory, skills, current-request — rather than reporting the opaque catch-all
    ``"volatile"``.
    """
    volatile_part_fingerprints: dict[str, str] = field(default_factory=dict)


class ContextEpochTracker:
    def __init__(self) -> None:
        self._state: _EpochState | None = None
        self._force_new = True

    def begin_new_epoch(self) -> None:
        self._force_new = True

    def reconcile(
        self,
        *,
        stable_baseline: str,
        volatile_text: str,
        stable_fingerprint: str,
        volatile_fingerprint: str,
        volatile_parts: Mapping[str, str] | None = None,
        volatile_part_fingerprints: Mapping[str, str] | None = None,
        stable_parts: Mapping[str, str] | None = None,
    ) -> EpochAdmit:
        admit, next_state, force_new = self._compute(
            stable_baseline=stable_baseline,
            volatile_text=volatile_text,
            stable_fingerprint=stable_fingerprint,
            volatile_fingerprint=volatile_fingerprint,
            volatile_parts=volatile_parts,
            volatile_part_fingerprints=volatile_part_fingerprints,
            stable_parts=stable_parts,
        )
        self._state = next_state
        self._force_new = force_new
        return admit

    def peek(
        self,
        *,
        stable_baseline: str,
        volatile_text: str,
        stable_fingerprint: str,
        volatile_fingerprint: str,
        volatile_parts: Mapping[str, str] | None = None,
        volatile_part_fingerprints: Mapping[str, str] | None = None,
        stable_parts: Mapping[str, str] | None = None,
    ) -> EpochAdmit:
        admit, _next_state, _force_new = self._compute(
            stable_baseline=stable_baseline,
            volatile_text=volatile_text,
            stable_fingerprint=stable_fingerprint,
            volatile_fingerprint=volatile_fingerprint,
            volatile_parts=volatile_parts,
            volatile_part_fingerprints=volatile_part_fingerprints,
            stable_parts=stable_parts,
        )
        return admit

    def _compute(
        self,
        *,
        stable_baseline: str,
        volatile_text: str,
        stable_fingerprint: str,
        volatile_fingerprint: str,
        volatile_parts: Mapping[str, str] | None,
        volatile_part_fingerprints: Mapping[str, str] | None,
        stable_parts: Mapping[str, str] | None = None,
    ) -> tuple[EpochAdmit, _EpochState | None, bool]:
        parts = _part_fingerprints(volatile_parts, volatile_part_fingerprints)
        current_parts = dict(volatile_parts) if volatile_parts is not None else {}
        admitted_stable = dict(stable_parts or {})
        tail = _live_tail(volatile_text, volatile_parts)
        if (
            self._force_new
            or self._state is None
            or stable_fingerprint != self._state.stable_fingerprint
        ):
            next_id = 1 if self._state is None else self._state.epoch_id + 1
            next_state = _EpochState(
                epoch_id=next_id,
                stable_baseline=stable_baseline,
                stable_fingerprint=stable_fingerprint,
                volatile_fingerprint=volatile_fingerprint,
                volatile_part_fingerprints=parts,
            )
            admit = EpochAdmit(
                kind="new_epoch",
                epoch_id=next_id,
                leading_system_text=stable_baseline,
                context_tail=tail,
                changed_sources=("epoch",),
                stable_parts=admitted_stable,
                leading_volatile_parts=current_parts,
            )
            return admit, next_state, False

        state = self._state
        if volatile_fingerprint == state.volatile_fingerprint:
            admit = EpochAdmit(
                kind="unchanged",
                epoch_id=state.epoch_id,
                leading_system_text=state.stable_baseline,
                context_tail=tail,
                changed_sources=(),
                stable_parts=admitted_stable,
                leading_volatile_parts=current_parts,
            )
            return admit, state, self._force_new

        changed = _diff_source_names(state.volatile_part_fingerprints, parts)
        next_state = dataclasses.replace(
            state,
            volatile_fingerprint=volatile_fingerprint,
            volatile_part_fingerprints=parts,
        )
        admit = EpochAdmit(
            kind="volatile_updated",
            epoch_id=next_state.epoch_id,
            leading_system_text=next_state.stable_baseline,
            context_tail=tail,
            changed_sources=changed,
            stable_parts=admitted_stable,
            leading_volatile_parts=current_parts,
        )
        return admit, next_state, self._force_new


def _part_fingerprints(
    volatile_parts: Mapping[str, str] | None,
    volatile_part_fingerprints: Mapping[str, str] | None,
) -> dict[str, str]:
    if volatile_part_fingerprints:
        return dict(volatile_part_fingerprints)
    if volatile_parts is not None:
        return {name: fingerprint_text(text) for name, text in volatile_parts.items()}
    return {}


def _live_tail(volatile_text: str, current_parts: Mapping[str, str] | None) -> str:
    if current_parts is not None:
        bodies = [text.lstrip("\n") for text in current_parts.values() if text.strip()]
    else:
        body = volatile_text.lstrip("\n")
        bodies = [body] if body.strip() else []
    if not bodies:
        return ""
    heading = heading_marker(SYSTEM_CONTEXT_UPDATE_HEADING).strip()
    return heading + "\n\n" + "\n\n".join(bodies)


def _diff_source_names(prior: Mapping[str, str], current: Mapping[str, str]) -> tuple[str, ...]:
    names = sorted(set(prior) | set(current))
    changed = tuple(name for name in names if prior.get(name) != current.get(name))
    return changed or ("volatile",)
