from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from monkeybot.core.hooks import HookEvent, HookManager, HookPayload


@dataclass
class EvalRecord:
    tool_calls: list[str] = field(default_factory=list)
    memory_injected_lines: list[str] = field(default_factory=list)
    turn_count: int = 0
    completed: bool = False
    trace_id: str | None = None
    errors: list[str] = field(default_factory=list)
    tool_results: list[tuple[str, str]] = field(default_factory=list)
    interventions: list[str] = field(default_factory=list)
    provider_calls: int = 0
    workspace: Path | None = None


class EvalHook:
    def __init__(self, record: EvalRecord | None = None) -> None:
        self.record = record if record is not None else EvalRecord()

    def register(self, manager: HookManager) -> None:
        manager.register(HookEvent.PRE_TURN, self._on_pre_turn, priority=10)
        manager.register(HookEvent.POST_TOOL, self._on_post_tool, priority=10)
        manager.register(HookEvent.POST_TURN, self._on_post_turn, priority=10)

    async def _on_pre_turn(self, p: HookPayload) -> None:
        if p.inject_memory_lines:
            self.record.memory_injected_lines.extend(p.inject_memory_lines)

    async def _on_post_tool(self, p: HookPayload) -> None:
        if isinstance(p.tool_name, str) and p.tool_name:
            self.record.tool_calls.append(p.tool_name)

    async def _on_post_turn(self, p: HookPayload) -> None:
        del p
        self.record.turn_count += 1
