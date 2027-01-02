from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from monkeybot.core.hooks import HookManager
from monkeybot.core.persistence.sqlite_backend import SQLiteStorageBackend
from monkeybot.core.verifier.ledger import GoalLedger
from regression.drivers.bundles.protocol import Bundle, RunCtx
from regression.drivers.bundles.verifier import _close_ledger
from regression.schema.steps import StepSchedule
from testkit.verifier import ScriptedClassifier


def _script_spawns_task(scenario: object) -> bool:
    script = getattr(scenario, "script", None)
    if script is None:
        return False
    for turn in script:
        for event in turn:
            if getattr(event, "type", None) != "tool_call":
                continue
            if getattr(event, "name", None) == "task":
                return True
    return False


def _open_task_goal_ledger(
    manager: HookManager,
    backend: SQLiteStorageBackend,
    env: Mapping[str, str],
) -> GoalLedger | None:
    store = backend.goal_ledger()
    if store is None:
        return None
    classifier = ScriptedClassifier.from_env(env) or ScriptedClassifier([{"intent": "new_goal"}])
    ledger = GoalLedger(store, classifier)
    ledger.register(manager, priority=20, settle=True)
    return ledger


class _SubagentPublisher:
    def __init__(self, events: list[object], schedule: StepSchedule) -> None:
        self._events = events
        self._schedule = schedule

    async def publish_event(self, event: object) -> None:
        self._events.extend(self._schedule.observe(event))
        self._events.append(event)


def _subagent_run_dir(workspace: Path | None) -> Path | None:
    if workspace is None:
        return None
    root = workspace / ".monkeybot" / "subagent-runs"
    if not root.is_dir():
        return None
    dirs = [path for path in root.iterdir() if path.is_dir()]
    if not dirs:
        return None

    def rank(path: Path) -> tuple[int, int, float]:
        output = 1 if (path / "output.json").is_file() else 0
        progress = path / "progress.jsonl"
        lines = 0
        if progress.is_file():
            try:
                text = progress.read_text(encoding="utf-8")
            except OSError:
                text = ""
            lines = sum(1 for line in text.splitlines() if line.strip())
        try:
            modified = path.stat().st_mtime
        except OSError:
            modified = 0.0
        return (output, lines, modified)

    return max(dirs, key=rank)


class _SubagentBundle(Bundle):
    order = 80

    def register(self, manager: HookManager, ctx: RunCtx) -> None:
        if (
            ctx.goal_ledger is None
            and ctx.backend is not None
            and _script_spawns_task(ctx.scenario)
        ):
            ctx.task_ledger = _open_task_goal_ledger(manager, ctx.backend, ctx.env)
            ctx.goal_ledger = ctx.task_ledger

    async def close(self, ctx: RunCtx) -> None:
        if ctx.task_ledger is None:
            return
        await _close_ledger(ctx.task_ledger)
        ctx.task_ledger = None


BUNDLE = _SubagentBundle()
