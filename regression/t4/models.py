from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from regression.schema.assertions import canonical_target
from regression.schema.steps import Step

_VERIFIER_BLOCKS = frozenset({"verifier_on", "verifier_off"})


def _call_target(call: ToolCallRecord) -> str:
    fallback = call.path_args[0] if not call.args and call.path_args else None
    return canonical_target(call.tool, call.args, fallback)


class Scenario(BaseModel):
    id: str
    case: str | None = None
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    messages: list[str] = Field(default_factory=list)
    sessions: list[list[str]] | None = None
    session_pause_sec: float = 5.0
    assertions: dict[str, Any] = Field(default_factory=dict)
    workspace_fixture: str | None = None
    workspace_overlays: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    steps: list[Step] = Field(default_factory=list)

    def message_groups(self) -> list[list[str]]:
        if self.sessions:
            return self.sessions
        return [self.messages]

    def has_verifier_blocks(self) -> bool:
        return bool(_VERIFIER_BLOCKS & set(self.assertions))


class UsageSummary(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0


class ToolCallRecord(BaseModel):
    tool: str
    args_summary: str = ""
    path_args: list[str] = Field(default_factory=list)
    error: str | None = None
    call_id: str = ""
    ok: bool | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    result: str = ""


class VerdictRecord(BaseModel):
    status: str = ""
    severity: str = ""
    triggering_signals: list[str] = Field(default_factory=list)


class TurnResult(BaseModel):
    input: str
    output: str
    trace_id: str | None = None
    usage: UsageSummary = Field(default_factory=UsageSummary)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    summarizations_count: int = 0
    verdicts: list[VerdictRecord] = Field(default_factory=list)
    turn_completes: int = 0
    session_id: str = ""
    request_id: str = ""
    session_index: int = 0
    events: list[dict[str, Any]] = Field(default_factory=list, exclude=True)
    frames: list[dict[str, Any]] = Field(default_factory=list, exclude=True)


class EvalRun(BaseModel):
    run_id: str
    scenario_id: str
    turns: list[TurnResult] = Field(default_factory=list)
    scores: dict[str, float] = Field(default_factory=dict)
    workspace_dir: Path | None = None
    agent_workspace: Path | None = None
    session_ids: list[str] = Field(default_factory=list)
    history_snapshots: list[list[dict[str, Any]]] = Field(default_factory=list)
    system_prompts: list[str] = Field(default_factory=list)
    manifests: list[dict[str, Any]] = Field(default_factory=list)

    def tool_calls_count(self) -> int:
        return sum(len(t.tool_calls) for t in self.turns)

    def tool_calls_by_name(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for t in self.turns:
            for c in t.tool_calls:
                counts[c.tool] = counts.get(c.tool, 0) + 1
        return counts

    def tool_errors_count(self) -> int:
        calls = [c for t in self.turns for c in t.tool_calls]
        unresolved = 0
        for i, c in enumerate(calls):
            if not c.error:
                continue
            target = _call_target(c)
            if any(
                not later.error and _call_target(later) == target
                for later in calls[i + 1 :]
                if later.tool == c.tool
            ):
                continue
            unresolved += 1
        return unresolved

    def subagent_calls_count(self) -> int:
        return self.tool_calls_by_name().get("task", 0)

    def summarizations_count(self) -> int:
        return sum(t.summarizations_count for t in self.turns)

    def verdicts_count(self) -> int:
        return sum(len(t.verdicts) for t in self.turns)

    def verdicts(self) -> list[VerdictRecord]:
        return [v for t in self.turns for v in t.verdicts]

    def usage_total(self) -> UsageSummary:
        total = UsageSummary()
        for t in self.turns:
            u = t.usage
            total.input_tokens += u.input_tokens
            total.output_tokens += u.output_tokens
            total.cached_tokens += u.cached_tokens
            total.cache_read_tokens += u.cache_read_tokens
            total.cache_creation_tokens += u.cache_creation_tokens
            total.cost_usd += u.cost_usd
            total.duration_ms += u.duration_ms
        return total


class ScenarioRun(list[TurnResult]):
    def __init__(self, turns: list[TurnResult] | None = None) -> None:
        super().__init__(turns or [])
        self.history_snapshots: list[list[dict[str, Any]]] = []
        self.system_prompts: list[str] = []
        self.manifests: list[dict[str, Any]] = []
