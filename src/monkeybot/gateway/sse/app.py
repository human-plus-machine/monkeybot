"""Production FastAPI application wiring for the SSE gateway (Story 8).

Bootstraps storage backend, MCP, command tiers, and a real :func:`monkeybot.core.runtime.loop.run` driver;
exposes module-level ``app`` for ``uvicorn monkeybot.gateway.sse.app:app``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from monkeybot.computer import build_computer_tools, should_enable_computer_tools
from monkeybot.computer.permissions import build_computer_permission_inspector, build_persist_hook
from monkeybot.core.attachments.config import attachments_enabled_from_env
from monkeybot.core.attachments.store import AttachmentStore, FilesystemAttachmentStore
from monkeybot.core.coding.diagnostics import DiagnosticsService
from monkeybot.core.coding.git_context_hook import GitContextHook
from monkeybot.core.coding.read_ledger_hook import ReadLedgerCompactionHook
from monkeybot.core.coding.verification_gate import VerificationGate
from monkeybot.core.config.runtime_env import (
    CODING_DIFF_KEY,
    COMPUTER_ENABLED_DIFF_KEY,
    FAKE_PROVIDER_EVENTS_DIFF_KEY,
    MEMORY_ENABLED_DIFF_KEY,
    PLANS_DIFF_KEY,
    SUBAGENTS_DIFF_KEY,
    TOOLS_DENIED_PATTERNS_DIFF_KEY,
    VERIFIER_DIFF_KEY,
    WEB_SEARCH_BACKEND_DIFF_KEY,
    WEB_SEARCH_MAX_RESULTS_DIFF_KEY,
    ConfigTier,
)
from monkeybot.core.config.settings import (
    ConfigError,
    ModesConfig,
    SubagentConfig,
    auto_schema_enabled_from_config,
    get_provider_config,
    get_subagent_registry,
    normalize_model_provider,
    transcript_enabled_from_config,
    vertex_google_search_enabled_from_config,
)
from monkeybot.core.config.snapshot import (
    ConfigDiff,
    RuntimeConfig,
    context_window_tokens,
    current_env,
    current_env_or_none,
    env_value,
    get_config_store,
    resolve_fake_provider_events,
    resolve_todo_list_enabled,
    resolve_tool_denied_patterns,
)
from monkeybot.core.context import (
    LoopsToolRegistry,
    TurnContext,
    build_context,
    resolve_mode_overrides,
)
from monkeybot.core.context.common import text_from_blocks
from monkeybot.core.context.slash_skills import apply_invoked_skill
from monkeybot.core.hooks import HookEvent, HookManager
from monkeybot.core.hooks.evidence_guard import EvidencePathGuard
from monkeybot.core.layout import AgentLayout, resolve_agent_path, resolve_agent_root
from monkeybot.core.llm.provider import (
    Done,
    Message,
    Provider,
    ProviderEvent,
    TextDelta,
    ToolCall,
    UsageEvent,
)
from monkeybot.core.llm.usage import Usage as UsageRecord
from monkeybot.core.llm.usage import UsageGranularity
from monkeybot.core.logging_utils import kv
from monkeybot.core.mcp.mcp_client import MCPClient, mcp_file_env_refs, run_cleanup
from monkeybot.core.mcp.ports_mcp import MCPCatalogApplyResult
from monkeybot.core.memory.config import memory_enabled_flag, memory_enabled_from_config
from monkeybot.core.memory.ingest import persist_message
from monkeybot.core.memory.subsystem import MemoryConfigurationError, MemorySubsystem
from monkeybot.core.persistence.backends import (
    StorageBackend,
    UsageStore,
    create_storage_backend,
)
from monkeybot.core.persistence.row_ids import new_row_id
from monkeybot.core.persistence.transcript import (
    TranscriptWriter,
    runtime_manifest_fields,
)
from monkeybot.core.plans import PlanContextHook
from monkeybot.core.runtime.error_text import client_error_text
from monkeybot.core.runtime.events import (
    AgentEvent,
    HarnessIntervention,
    TurnComplete,
    UsageTotals,
    event_to_json,
)
from monkeybot.core.runtime.events import Error as AgentError
from monkeybot.core.runtime.history_rewrite import resolve_active_thread_id
from monkeybot.core.runtime.loop import SUMMARY_TRIGGER_RATIO
from monkeybot.core.runtime.loop import run as run_loop
from monkeybot.core.runtime.loop_hooks import _fire_hook
from monkeybot.core.runtime.loop_messages import (
    _stable_text_and_live_parts,
    _user_text_from_content,
)
from monkeybot.core.testing.mocks_provider import ScriptedFakeProvider, scripted_provider_from_env
from monkeybot.core.tools.background_jobs import jobs_killed_at_turn_end_error
from monkeybot.core.tools.change_recorder import UndoNoteHook
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor
from monkeybot.core.tools.grant_store import build_grants_persist_hook
from monkeybot.core.tools.inspector import CommandTierInspector, RulesInspector, ToolInspector
from monkeybot.core.tools.loop_inspector import LoopStartInspector
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.permission import seed_turn_grants, try_load_permission_inspector
from monkeybot.core.tools.python_screen import PythonScreenInspector
from monkeybot.core.tools.read_ledger import FileReadLedger
from monkeybot.core.tools.scope import ALL_TOOLS
from monkeybot.core.tools.writable_paths_inspector import WritablePathsInspector
from monkeybot.core.types.content_blocks import ContentBlock, Text
from monkeybot.core.verifier.actuator import NudgeActuator
from monkeybot.core.verifier.binding import (
    current_verifier_binding,
    resolve_session_verifier_model,
)
from monkeybot.core.verifier.classify import ProviderClassifier
from monkeybot.core.verifier.inspector import VerifierInspector
from monkeybot.core.verifier.judge import JudgeWorker, ProviderJudge
from monkeybot.core.verifier.ledger import GoalLedger
from monkeybot.core.verifier.mailbox import VerdictMailbox
from monkeybot.core.verifier.tracker import ProgressTracker
from monkeybot.gateway.bootstrap import ensure_gateway_runtime_env, log_gateway_startup
from monkeybot.gateway.sse.loop_port import LoopPort, UsagePort
from monkeybot.gateway.sse.models import AgentUsageResponse, SessionUsageResponse
from monkeybot.gateway.sse.reload import (
    begin_in_flight_turn,
    end_in_flight_turn,
    get_reload_lock,
    wait_for_idle_turns,
)
from monkeybot.gateway.sse.routes import create_app as build_sse_app
from monkeybot.gateway.sse.session_bus import SessionBus, SessionRegistry
from monkeybot.todo_list import TodoListReminder, TodoListStore, TodoListTool
from monkeybot.web_search import WebSearchTool
from monkeybot.web_search import build_backend as _build_web_search_backend

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SessionBusEventPublisher:
    """Adapt :class:`SessionBus` to :class:`EventPublisherPort` for nested subagent SSE."""

    bus: SessionBus

    async def publish_event(self, event: AgentEvent) -> None:
        # Nested lane keeps chatty Subagent* traffic from evicting primary-turn replay.
        await self.bus.publish_data(event_to_json(event), lane="nested")


@dataclass
class RuntimeApplyResult:
    """Keys ``GatewayRuntime.apply`` actually rebuilt, plus MCP catalog outcome."""

    applied: list[str] = field(default_factory=list)
    mcp: MCPCatalogApplyResult = field(default_factory=MCPCatalogApplyResult)
    error: str | None = None


# Restart-only GatewayRuntime fields. Everything else is a live slice that
# ``apply()`` stages and installs. Derived so adding a field cannot be silently
# dropped from ``_install_live_slices``.
_RESTART_ONLY_ATTRS = frozenset(
    {
        "mcp",
        "memory",
        "loops_registry",
        "swarm_runtime",
        "swarm_bridge",
        "_prefix_warm_task",
        "_prefix_warm_key",
        "_provider_warm_task",
    }
)
_LIVE_SLICE_ATTRS: tuple[str, ...] = ()


def _app_memory_state(
    fastapi_app: FastAPI | None,
) -> tuple[Any, Any, Any] | None:
    if fastapi_app is None:
        return None
    state = fastapi_app.state
    return (
        getattr(state, "memory", None),
        getattr(state, "memory_status", None),
        getattr(state, "memory_detail", None),
    )


def _restore_app_memory(fastapi_app: FastAPI | None, prev: tuple[Any, Any, Any] | None) -> None:
    if fastapi_app is None or prev is None:
        return
    fastapi_app.state.memory = prev[0]
    fastapi_app.state.memory_status = prev[1]
    fastapi_app.state.memory_detail = prev[2]


def _resolved_cfg_path(
    cfg: RuntimeConfig | None,
    key: str,
    fallback: Path,
    agent_root: Path,
) -> Path:
    """Resolve a snapshot path against ``agent_root``; keep ``fallback`` when unset."""
    raw = env_value(cfg, key, "").strip()
    return resolve_agent_path(raw, agent_root) if raw else fallback


# Env keys that rebuild the chat provider. A new host or key needs a warm socket.
_PROVIDER_REBUILD_KEYS = frozenset(
    {
        "MODEL_PROVIDER",
        "MODEL_TEMPERATURE",
        "MODEL_MAX_TOKENS",
        "MODEL_THINKING_BUDGET",
        "MODEL_REASONING_EFFORT",
        "VERTEX_AI_PROJECT_ID",
        "VERTEX_AI_LOCATION",
        "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_VERTEX_REGION",
        FAKE_PROVIDER_EVENTS_DIFF_KEY,
    }
)


@dataclass
class GatewayRuntime:
    """Process-level deps populated on startup; ``apply()`` rebuilds hot slices.

    The live instance is the module singleton ``gateway_runtime``.
    """

    mcp: MCPClient | None = None
    inspectors: list[ToolInspector] = field(default_factory=list)
    provider: Provider | None = None
    hook_manager: HookManager | None = None
    memory: MemorySubsystem | None = None
    web_search_tool: WebSearchTool | None = None
    diagnostics_service: DiagnosticsService | None = None
    run_command_allowed_commands: list[str] | None = None
    run_command_allowed_path_prefixes: list[str] | None = None
    subagent_registry: dict[str, SubagentConfig] = field(default_factory=dict)
    loops_registry: LoopsToolRegistry = field(default_factory=LoopsToolRegistry)
    computer_tools: list[Any] = field(default_factory=list)
    computer_approvals_persist: Callable[[str, str], bool] | None = None
    grants_persist: Callable[..., bool] | None = None
    grants_path: Path | None = None
    goal_ledger: GoalLedger | None = None
    progress_tracker: ProgressTracker | None = None
    verdict_mailbox: VerdictMailbox | None = None
    nudge_actuator: NudgeActuator | None = None
    judge_worker: JudgeWorker | None = None
    completion_verifier: Any | None = None
    swarm_runtime: Any | None = None
    swarm_bridge: Any | None = None
    evidence_guard: EvidencePathGuard = field(default_factory=EvidencePathGuard)
    todo_reminder: TodoListReminder = field(default_factory=TodoListReminder)
    _prefix_warm_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _prefix_warm_key: tuple[int, str, str, str | None] | None = field(default=None, repr=False)
    _provider_warm_task: asyncio.Task[None] | None = field(default=None, repr=False)

    def build_inspectors(
        self, layout: AgentLayout, cfg: RuntimeConfig | None = None, *, fail_closed: bool = False
    ) -> None:
        """Rebuild command-tier, rules, permission, and computer-tool inspectors.

        Startup (``fail_closed=False``) falls open to allow-all when the
        command-tier file is *missing* — there is no prior policy to protect yet.
        A malformed (not missing) allowlist still raises, including at boot:
        silently widening to allow-all would hide a broken policy. Reload
        (``fail_closed=True``, from ``_rebuild_live_slices``) also raises when a
        policy was already active and the file is now missing, so the caller
        keeps the last known-good inspector and does not commit a config that
        silently widens an active allowlist to allow-all.
        """
        tiers_path = _resolved_cfg_path(
            cfg, "COMMAND_ALLOWLIST_CONFIG", layout.command_allowlist_path, layout.agent_root
        )
        self.grants_path = _resolved_cfg_path(
            cfg, "MONKEYBOT_GRANTS_CONFIG", layout.grants_path, layout.agent_root
        )
        self.grants_persist = build_grants_persist_hook(self.grants_path)
        had_policy = self.run_command_allowed_commands is not None
        # No-op unless the turn's pinned config has ``wsp.python_screen.enabled``.
        # First, so a call it denies never asks the user to approve its binary.
        inspectors: list[ToolInspector] = [PythonScreenInspector(), WritablePathsInspector()]
        try:
            tier_insp = CommandTierInspector(tiers_path, grants_path=self.grants_path)
        except FileNotFoundError as exc:
            if fail_closed and had_policy:
                raise ConfigError(
                    f"command tier config missing ({tiers_path}); refusing to widen an "
                    "active allowlist to allow-all on reload"
                ) from exc
            logger.info("command tiers missing (%s); allowing all tool calls", tiers_path)
            self.run_command_allowed_commands = None
            self.run_command_allowed_path_prefixes = None
        else:
            inspectors.append(tier_insp)
            self.run_command_allowed_commands = list(tier_insp.allowed_commands)
            self.run_command_allowed_path_prefixes = list(tier_insp.allowed_path_prefixes)

        from monkeybot.core.tools.sandbox_executor import SandboxConfig

        inspectors.append(
            PathGrantInspector(
                workspace_root=layout.workspace_root,
                grants_path=self.grants_path,
                sandbox_active=lambda: SandboxConfig.from_env(cfg).enabled,
            )
        )

        denied = _tool_denied_patterns(cfg)
        if denied:
            inspectors.append(RulesInspector(denied))

        perm_path = _resolved_cfg_path(
            cfg, "PERMISSION_CONFIG", layout.permission_config_path, layout.agent_root
        )
        approvals_path = _resolved_cfg_path(
            cfg, "MONKEYBOT_APPROVALS_CONFIG", layout.approvals_path, layout.agent_root
        )
        if should_enable_computer_tools(cfg):
            self.computer_tools = build_computer_tools()
            self.computer_approvals_persist = build_persist_hook(approvals_path)
            inspectors.append(build_computer_permission_inspector(perm_path, approvals_path))
        else:
            self.computer_tools = []
            self.computer_approvals_persist = None
            perm_insp = try_load_permission_inspector(perm_path)
            if perm_insp is not None:
                inspectors.append(perm_insp)

        inspectors.append(LoopStartInspector())
        self.inspectors = inspectors
        self._attach_verifier_inspector()

    def build_provider(self, cfg: RuntimeConfig | None = None) -> None:
        self.provider = _resolve_provider(cfg)

    def build_web_search(self, cfg: RuntimeConfig | None = None) -> None:
        try:
            backend_ws = _build_web_search_backend(cfg)
            if backend_ws is not None:
                self.web_search_tool = WebSearchTool(backend_ws, cfg=cfg)
                logger.info("web search enabled: backend=%s", backend_ws.name)
            else:
                self.web_search_tool = None
        except Exception as exc:
            logger.warning("web search backend init failed — disabling: %s", exc)
            self.web_search_tool = None

    def build_subagents(self, cfg: RuntimeConfig | None = None) -> None:
        self.subagent_registry = get_subagent_registry(config=cfg)
        if self.subagent_registry:
            logger.info(
                "subagent personas loaded: %s",
                ", ".join(sorted(self.subagent_registry)),
            )

    def close_verifier(self) -> None:
        """Stop ledger/judge workers owned by this runtime. Does not clear slice pointers."""
        old = self.goal_ledger
        if old is not None:
            old.close()
        old_judge = self.judge_worker
        if old_judge is not None:
            old_judge.close()

    def build_verifier(
        self,
        cfg: RuntimeConfig | None,
        *,
        storage: StorageBackend | None,
    ) -> None:
        """Construct ledger/tracker/judge from ``verifier:`` flags. Does not close live workers.

        Staging copies must call this without ``close_verifier`` so rollback cannot
        leave the live runtime pointing at closed objects that ``copy.copy`` still shares.
        Startup and other in-place rebuilds of the live runtime must
        ``close_verifier`` first so a lifespan re-entry cannot leak the previous
        generation. Live reload closes the outgoing generation with
        ``_close_replaced_after_commit`` after the staging swap.
        """
        self.goal_ledger = None
        self.progress_tracker = None
        self.verdict_mailbox = None
        self.judge_worker = None
        self.nudge_actuator = None
        self.completion_verifier = self._build_completion_verifier(cfg)
        if cfg is None or not cfg.verifier.enabled:
            self._attach_verifier_inspector()
            return
        self._build_goal_ledger(cfg, storage)
        self._build_progress_tracker(cfg)
        self._attach_verifier_inspector()

    def _build_goal_ledger(self, cfg: RuntimeConfig, storage: StorageBackend | None) -> None:
        if not cfg.verifier.ledger.enabled:
            return
        if storage is None:
            logger.warning("goal ledger skipped: no storage backend")
            return
        store = storage.goal_ledger()
        if store is None:
            logger.warning("goal ledger skipped: backend has no durable ledger")
            return
        classifier = ProviderClassifier(
            lambda: current_verifier_binding().provider or self.provider,
            model=lambda: self._live_ledger_model(cfg),
        )
        self.goal_ledger = GoalLedger(
            store,
            classifier,
            max_entries_per_thread=cfg.verifier.ledger.max_entries_per_thread,
        )
        logger.info(
            "goal ledger enabled %s",
            kv(model=self._live_ledger_model(cfg) or "(inherit)"),
        )

    def _build_progress_tracker(self, cfg: RuntimeConfig) -> None:
        if not cfg.verifier.tracker.enabled:
            if cfg.verifier.judge.enabled:
                logger.info("verifier judge skipped: tracker is disabled")
            return
        self.verdict_mailbox = VerdictMailbox()
        judge = None
        if cfg.verifier.judge.enabled:
            judge = JudgeWorker(
                self.verdict_mailbox,
                ProviderJudge(
                    lambda: self.provider,
                    model=lambda session="": self._live_judge_model(cfg, session),
                ),
                ledger_fn=lambda: self.goal_ledger,
                config=cfg.verifier.judge,
                max_severity=cfg.verifier.escalation.max_severity,
            )
            self.judge_worker = judge
            logger.info(
                "verifier judge enabled %s",
                kv(
                    port="ProviderJudge",
                    model=self._live_judge_model(cfg) or "(inherit)",
                ),
            )
        self.progress_tracker = ProgressTracker(
            self.verdict_mailbox,
            ledger_fn=lambda: self.goal_ledger,
            config=cfg.verifier.tracker,
            judge=judge,
        )
        self.nudge_actuator = NudgeActuator(self.verdict_mailbox)
        logger.info("progress tracker enabled")

    def _build_completion_verifier(self, cfg: RuntimeConfig | None) -> Any:
        from monkeybot.core.goals.completion import AuditOnlyVerifier, ProviderCompletionJudge
        from monkeybot.core.verifier.binding import (
            current_verifier_binding,
            resolve_session_verifier_model,
        )

        goals = cfg.goals if cfg is not None else None
        judge = goals.completion_judge if goals is not None else None
        if judge is None or not judge.enabled:
            return AuditOnlyVerifier()
        timeout_s = judge.timeout_s
        model_override = judge.model

        def _model(session: str = "") -> str:
            return resolve_session_verifier_model(
                cfg,
                model_override,
                session_model=session or None,
            )

        logger.info(
            "completion judge enabled %s",
            kv(model=model_override or "(inherit)", timeout_s=timeout_s),
        )
        return ProviderCompletionJudge(
            lambda: current_verifier_binding().provider or self.provider,
            model=_model,
            timeout_s=timeout_s,
        )

    def _release_replaced_verifier(self, live: GatewayRuntime) -> None:
        """Close newly staged verifier resources that are not shared with ``live``."""
        if self.goal_ledger is not None and self.goal_ledger is not live.goal_ledger:
            self.goal_ledger.close()
            self.goal_ledger = None
        if self.judge_worker is not None and self.judge_worker is not live.judge_worker:
            self.judge_worker.close()
            self.judge_worker = None

    def _close_replaced_after_commit(
        self, previous_ledger: GoalLedger | None, previous_judge: JudgeWorker | None
    ) -> None:
        """After staging is installed, close the previous live ledger/judge if replaced."""
        if previous_ledger is not None and previous_ledger is not self.goal_ledger:
            previous_ledger.close()
        if previous_judge is not None and previous_judge is not self.judge_worker:
            previous_judge.close()

    @staticmethod
    def _live_ledger_model(fallback: RuntimeConfig) -> str:
        current = get_config_store().current_or_none() or fallback
        return resolve_session_verifier_model(current, current.verifier.ledger.model)

    @staticmethod
    def _live_judge_model(fallback: RuntimeConfig, session_model: str | None = None) -> str:
        current = get_config_store().current_or_none() or fallback
        return resolve_session_verifier_model(
            current, current.verifier.judge.model, session_model=session_model
        )

    def _attach_verifier_inspector(self) -> None:
        """Keep ``VerifierInspector`` in the chain iff a mailbox exists."""
        kept = [insp for insp in self.inspectors if not isinstance(insp, VerifierInspector)]
        if self.verdict_mailbox is not None:
            kept.append(VerifierInspector(self.verdict_mailbox))
        self.inspectors = kept

    def rebuild_hooks(self, cfg: RuntimeConfig | None, fastapi_app: FastAPI | None) -> None:
        """Re-bind memory, evidence, and verifier hooks without reopening storage."""
        enabled = memory_enabled_flag(None if cfg is None else cfg.memory.enabled)
        mgr = HookManager()
        if enabled and self.memory is not None:
            self.memory.register_hooks(mgr)
        self.evidence_guard.register(mgr)
        self.todo_reminder.register(mgr)
        if self.goal_ledger is not None:
            self.goal_ledger.register(mgr)
        if self.progress_tracker is not None:
            self.progress_tracker.register(mgr)
        if self.nudge_actuator is not None:
            self.nudge_actuator.register(mgr)
        GitContextHook().register(mgr)
        UndoNoteHook().register(mgr)
        ReadLedgerCompactionHook().register(mgr)
        if cfg is not None and cfg.coding.verification_gate.enabled:
            VerificationGate(cfg.coding.verification_gate).register(mgr)
        if cfg is not None and cfg.coding.diagnostics.enabled:
            from monkeybot.core.tools.sandbox_executor import SandboxConfig

            self.diagnostics_service = DiagnosticsService(
                cfg.coding.diagnostics,
                sandbox_enabled=SandboxConfig.from_env(cfg).enabled,
            )
        else:
            self.diagnostics_service = None
        if cfg is not None and cfg.plans.enabled:
            PlanContextHook(cfg.plans).register(mgr)
        self.hook_manager = mgr
        if fastapi_app is None:
            return
        if enabled and self.memory is not None:
            fastapi_app.state.memory = self.memory
            fastapi_app.state.memory_status = "enabled"
            fastapi_app.state.memory_detail = None
        elif not enabled:
            fastapi_app.state.memory = None
            fastapi_app.state.memory_status = "disabled"
            fastapi_app.state.memory_detail = "memory.enabled=false"

    def _mcp_config_path(self, cfg: RuntimeConfig, layout: AgentLayout) -> Path:
        return _resolved_cfg_path(cfg, "MCP_CONFIG", layout.mcp_config_path, layout.agent_root)

    def needs_mcp_apply(self, cfg: RuntimeConfig, diff: ConfigDiff) -> bool:
        """True when catalog file or interpolated ``${VAR}`` overlay values changed."""
        if self.mcp is None:
            return False
        if ConfigTier.RECONNECT_MCP in diff.tiers:
            return True
        layout = AgentLayout.from_environment()
        return bool(diff.changed_env_keys & mcp_file_env_refs(self._mcp_config_path(cfg, layout)))

    def _rebuild_live_slices(
        self,
        cfg: RuntimeConfig,
        diff: ConfigDiff,
        layout: AgentLayout,
        fastapi_app: FastAPI | None,
    ) -> tuple[list[str], str | None]:
        applied: list[str] = []
        error: str | None = None
        provider_keys = _PROVIDER_REBUILD_KEYS
        inspector_keys = {
            "COMMAND_ALLOWLIST_CONFIG",
            "PERMISSION_CONFIG",
            TOOLS_DENIED_PATTERNS_DIFF_KEY,
            COMPUTER_ENABLED_DIFF_KEY,
            "MONKEYBOT_APPROVALS_CONFIG",
        }
        web_search_keys = {WEB_SEARCH_BACKEND_DIFF_KEY, WEB_SEARCH_MAX_RESULTS_DIFF_KEY}
        if diff.changed_env_keys & provider_keys:
            self.build_provider(cfg)
            applied.extend(sorted(diff.changed_env_keys & provider_keys))
            logger.info(
                "config slice rebuilt %s",
                kv(slice="provider", revision=cfg.revision),
            )
        if diff.changed_env_keys & inspector_keys:
            try:
                self.build_inspectors(layout, cfg, fail_closed=True)
            except Exception as exc:
                error = f"inspector config load failed: {exc}"
                logger.exception(
                    "inspector config load failed %s",
                    kv(revision=cfg.revision, error=error),
                )
                return applied, error
            applied.extend(sorted(diff.changed_env_keys & inspector_keys))
            logger.info(
                "config slice rebuilt %s",
                kv(slice="inspectors", revision=cfg.revision),
            )
        if diff.changed_env_keys & web_search_keys:
            self.build_web_search(cfg)
            applied.extend(sorted(diff.changed_env_keys & web_search_keys))
            logger.info(
                "config slice rebuilt %s",
                kv(slice="web_search", revision=cfg.revision),
            )
        if SUBAGENTS_DIFF_KEY in diff.changed_env_keys or "subagents" in diff.changed_content:
            try:
                self.build_subagents(cfg)
                applied.append(SUBAGENTS_DIFF_KEY)
                logger.info(
                    "config slice rebuilt %s",
                    kv(slice="subagents", revision=cfg.revision),
                )
            except ConfigError as exc:
                error = str(exc)
                logger.error(
                    "invalid subagents config on reload %s",
                    kv(revision=cfg.revision, error=error),
                )
                return applied, error
        if MEMORY_ENABLED_DIFF_KEY in diff.changed_env_keys:
            self.rebuild_hooks(cfg, fastapi_app)
            applied.append(MEMORY_ENABLED_DIFF_KEY)
            logger.info(
                "config slice rebuilt %s",
                kv(slice="memory_hooks", revision=cfg.revision),
            )
        if CODING_DIFF_KEY in diff.changed_env_keys or PLANS_DIFF_KEY in diff.changed_env_keys:
            self.rebuild_hooks(cfg, fastapi_app)
            if CODING_DIFF_KEY in diff.changed_env_keys:
                applied.append(CODING_DIFF_KEY)
            if PLANS_DIFF_KEY in diff.changed_env_keys:
                applied.append(PLANS_DIFF_KEY)
            logger.info(
                "config slice rebuilt %s",
                kv(slice="coding", revision=cfg.revision),
            )
        if VERIFIER_DIFF_KEY in diff.changed_env_keys:
            storage = (
                getattr(fastapi_app.state, "storage", None) if fastapi_app is not None else None
            )
            self.build_verifier(cfg, storage=storage)
            self.rebuild_hooks(cfg, fastapi_app)
            applied.append(VERIFIER_DIFF_KEY)
            logger.info(
                "config slice rebuilt %s",
                kv(slice="verifier", revision=cfg.revision),
            )
        return applied, error

    def _install_live_slices(self, staging: GatewayRuntime) -> None:
        for name in _LIVE_SLICE_ATTRS:
            setattr(self, name, getattr(staging, name))

    async def apply(
        self,
        cfg: RuntimeConfig,
        diff: ConfigDiff,
        *,
        fastapi_app: FastAPI | None = None,
        registry: SessionRegistry | None = None,
    ) -> RuntimeApplyResult:
        """Rebuild slices named in ``diff.tiers``. Does not touch SessionRegistry state.

        Slice mutations land on a staging copy and are installed only after
        rebuild and MCP apply both succeed, so a later subagent/MCP error cannot
        leave live deps on the new config while ``RuntimeConfig`` stays old.
        """
        del registry
        layout = AgentLayout.from_environment()
        staging = copy.copy(self)
        applied: list[str] = []
        mcp_result = MCPCatalogApplyResult()
        memory_prev = _app_memory_state(fastapi_app)
        prev_ledger = self.goal_ledger
        prev_judge = self.judge_worker
        prev_mailbox = self.verdict_mailbox
        if ConfigTier.REBUILD in diff.tiers:
            applied, error = staging._rebuild_live_slices(cfg, diff, layout, fastapi_app)
            if error:
                return self._abort_staged(staging, fastapi_app, memory_prev, mcp_result, error)
        if self.needs_mcp_apply(cfg, diff) and self.mcp is not None:
            mcp_path = self._mcp_config_path(cfg, layout)
            prev_overlay = self.mcp.env_overlay
            overlay_committed = False
            try:
                await wait_for_idle_turns()
                self.mcp.set_env_overlay(cfg.env_values)
                mcp_result = await self.mcp.apply_catalog_diff(mcp_path)
                overlay_committed = True
                if "MCP_CONFIG" in diff.changed_env_keys:
                    applied.append("MCP_CONFIG")
                logger.info(
                    "config slice rebuilt %s",
                    kv(slice="mcp", revision=cfg.revision),
                )
            except TimeoutError:
                error = "MCP reload timed out waiting for in-flight turns"
                logger.warning(
                    "MCP reload idle wait timed out %s",
                    kv(path=str(mcp_path), revision=cfg.revision),
                )
                return self._abort_staged(staging, fastapi_app, memory_prev, mcp_result, error)
            except Exception as exc:
                error = f"MCP catalog diff failed: {exc}"
                logger.exception(
                    "MCP catalog diff failed %s",
                    kv(
                        path=str(mcp_path),
                        revision=cfg.revision,
                        error=str(exc),
                    ),
                )
                return self._abort_staged(staging, fastapi_app, memory_prev, mcp_result, error)
            finally:
                if not overlay_committed:
                    self.mcp.set_env_overlay(prev_overlay)
        if self._verifier_slice_replaced(staging):
            try:
                await wait_for_idle_turns()
                ledger_jobs = 0
                judge_jobs = 0
                hydrated_views = 0
                hydrated_nudges = 0
                if prev_ledger is not None and prev_ledger is not staging.goal_ledger:
                    ledger_jobs = await prev_ledger.wait_all_idle()
                    if staging.goal_ledger is not None:
                        hydrated_views = staging.goal_ledger.restore_views(
                            prev_ledger.snapshot_views()
                        )
                if prev_judge is not None and prev_judge is not staging.judge_worker:
                    judge_jobs = await prev_judge.wait_idle()
                if (
                    prev_mailbox is not None
                    and staging.verdict_mailbox is not None
                    and prev_mailbox is not staging.verdict_mailbox
                ):
                    hydrated_nudges = staging.verdict_mailbox.restore(prev_mailbox.snapshot())
                logger.info(
                    "verifier reload drained %s",
                    kv(
                        revision=cfg.revision,
                        ledger_jobs=ledger_jobs,
                        judge_jobs=judge_jobs,
                        hydrated_views=hydrated_views,
                        hydrated_nudges=hydrated_nudges,
                    ),
                )
            except TimeoutError:
                error = "verifier reload timed out waiting for in-flight work"
                logger.warning(
                    "verifier reload idle wait timed out %s",
                    kv(revision=cfg.revision),
                )
                return self._abort_staged(staging, fastapi_app, memory_prev, mcp_result, error)
        self._install_live_slices(staging)
        self._close_replaced_after_commit(prev_ledger, prev_judge)
        if _PROVIDER_REBUILD_KEYS.intersection(applied):
            from monkeybot.providers._openai_compat import (  # noqa: PLC0415
                warm_provider_connection,
            )

            await warm_provider_connection(self.provider)
        if _PROVIDER_REBUILD_KEYS.intersection(applied) or "MODEL_NAME" in applied:
            self.schedule_prefix_warm()
        return RuntimeApplyResult(applied=applied, mcp=mcp_result)

    def cancel_provider_warm(self) -> None:
        task = self._provider_warm_task
        self._provider_warm_task = None
        if task is not None and not task.done():
            task.cancel()

    def schedule_provider_warm(self) -> None:
        self.cancel_provider_warm()
        provider = self.provider

        async def _run() -> None:
            from monkeybot.providers._openai_compat import warm_provider_connection

            try:
                await warm_provider_connection(provider)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("background provider warm failed: %s", exc)
            finally:
                if self._provider_warm_task is task:
                    self._provider_warm_task = None

        task = asyncio.create_task(_run(), name="provider-connection-warm")
        self._provider_warm_task = task

    def cancel_prefix_warm(self) -> None:
        """Cancel any in-flight local Ollama prefix pre-warm so real turns do not contend."""
        task = self._prefix_warm_task
        self._prefix_warm_task = None
        self._prefix_warm_key = None
        if task is not None and not task.done():
            task.cancel()

    def schedule_prefix_warm(
        self,
        *,
        provider: Provider | None = None,
        model_name: str | None = None,
        agent_md_path: Path | None = None,
        active_mode: str | None = None,
    ) -> bool:
        """Schedule a non-blocking background KV-prefix pre-warm for local Ollama.

        Returns True when a task is scheduled or already in flight for the same
        key, False when the active provider is not local Ollama or deps are not
        ready yet.
        """
        eff_provider = provider or self.provider
        if eff_provider is None:
            return False
        is_local = getattr(eff_provider, "is_local", None)
        if not callable(is_local) or not is_local():
            return False
        warm_prefix_fn = getattr(eff_provider, "warm_prefix", None)
        if not callable(warm_prefix_fn):
            return False
        mcp = self.mcp
        if mcp is None:
            return False

        cfg = get_config_store().current_or_none()
        model = (model_name or env_value(cfg, "MODEL_NAME", "") or "").strip()
        if not model:
            return False

        eff_agent_path = agent_md_path
        if eff_agent_path is None:
            raw_agent_md = current_env_or_none("AGENT_MD")
            if not raw_agent_md:
                return False
            eff_agent_path = Path(raw_agent_md)
        if not eff_agent_path.is_file():
            return False

        modes_cfg = cfg.modes if cfg is not None else ModesConfig()
        mode_name = active_mode if active_mode is not None else modes_cfg.default
        mode_cfg = modes_cfg.get(mode_name)
        resolved_mode_name = mode_cfg.name if mode_cfg is not None else None
        key = (id(eff_provider), model, str(eff_agent_path), resolved_mode_name)

        if (
            self._prefix_warm_task is not None
            and not self._prefix_warm_task.done()
            and self._prefix_warm_key == key
        ):
            return True

        self.cancel_prefix_warm()

        if mode_cfg is not None:
            agent_root = resolve_agent_root(
                config_path=cfg.source_path if cfg is not None else None
            )
            resolved_mode = resolve_mode_overrides(
                mode_cfg,
                default_agent_md_path=eff_agent_path,
                agent_root=agent_root,
                subagent_registry=dict(self.subagent_registry),
            )
            ctx_agent_path = resolved_mode.agent_md_path
            ctx_prompt_append_path = resolved_mode.prompt_append_path
            tool_scope = resolved_mode.tool_scope
            include_task_tool = resolved_mode.include_task_tool
            subagent_registry = resolved_mode.subagent_registry
            skill_names = resolved_mode.skill_names
            preserved_tools = resolved_mode.preserved_scope_tools
        else:
            ctx_agent_path = eff_agent_path
            ctx_prompt_append_path = None
            tool_scope = ALL_TOOLS
            include_task_tool = True
            subagent_registry = dict(self.subagent_registry)
            skill_names = None
            preserved_tools = frozenset()

        workspace_root, skills_resolved, _ = _resolved_workspace_paths(cfg)
        extra_tools: list[Any] = [self.web_search_tool] if self.web_search_tool is not None else []
        extra_tools.extend(self.computer_tools)
        if resolve_todo_list_enabled(cfg):
            extra_tools.append(
                TodoListTool(TodoListStore("__warm__", workspace_root=workspace_root))
            )

        memory = self.memory
        loops_advertised = self.loops_registry.advertised

        async def _run() -> None:
            try:
                ctx = await build_context(
                    "__warm__",
                    "warm-prefix",
                    agent_md_path=ctx_agent_path,
                    prompt_append_path=ctx_prompt_append_path,
                    memory=memory,
                    skills_path=skills_resolved,
                    mcp_client=mcp,
                    model=model,
                    include_task_tool=include_task_tool,
                    context_window_tokens=context_window_tokens(cfg),
                    workspace_root=workspace_root,
                    extra_tools=extra_tools,
                    subagent_registry=subagent_registry,
                    scheduled_loops_available=True,
                    loops_advertised=loops_advertised,
                    config=cfg,
                    skill_names=skill_names,
                    background_tasks_available=True,
                    background_jobs_survive_turn=True,
                    tool_scope=tool_scope,
                    active_mode=resolved_mode_name,
                    preserved_scope_tools=preserved_tools,
                )
                stable, _, _ = _stable_text_and_live_parts(ctx, [])
                await warm_prefix_fn(system=stable, tools=ctx.tools, model=model)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("background prefix warm failed: %s", exc)
            finally:
                if self._prefix_warm_task is task:
                    self._prefix_warm_task = None
                    self._prefix_warm_key = None

        task = asyncio.create_task(_run(), name="ollama-prefix-warm")
        self._prefix_warm_task = task
        self._prefix_warm_key = key
        return True

    def _abort_staged(
        self,
        staging: GatewayRuntime,
        fastapi_app: FastAPI | None,
        memory_prev: tuple[Any, Any, Any] | None,
        mcp_result: MCPCatalogApplyResult,
        error: str,
    ) -> RuntimeApplyResult:
        staging._release_replaced_verifier(self)
        _restore_app_memory(fastapi_app, memory_prev)
        return RuntimeApplyResult(applied=[], mcp=mcp_result, error=error)

    def _verifier_slice_replaced(self, staging: GatewayRuntime) -> bool:
        return (
            staging.goal_ledger is not self.goal_ledger
            or staging.judge_worker is not self.judge_worker
            or staging.verdict_mailbox is not self.verdict_mailbox
            or staging.progress_tracker is not self.progress_tracker
        )


gateway_runtime = GatewayRuntime()
_LIVE_SLICE_ATTRS = tuple(
    f.name for f in fields(GatewayRuntime) if f.name not in _RESTART_ONLY_ATTRS
)


def _env_context_window_tokens() -> int:
    return context_window_tokens()


def _resolved_workspace_paths(
    cfg: RuntimeConfig | None = None,
) -> tuple[Path, Path, Path | None]:
    """Resolve writable workspace, read-only skills, and artifacts mount.

    ``SKILLS_PATH`` is HOT: prefer the turn-pinned snapshot (or the process
    snapshot when called outside a turn) over process env so YAML path changes
    apply on the next turn without overwriting spawn pins.
    """
    layout = AgentLayout.from_environment()
    skills = layout.skills_path
    snap = cfg if cfg is not None else get_config_store().current_or_none()
    raw = env_value(snap, "SKILLS_PATH", "").strip()
    if raw:
        skills = resolve_agent_path(raw, layout.agent_root)
    return layout.workspace_root, skills, layout.artifacts_path


def _memory_storage_uri() -> str:
    """Effective memory storage URI (``MEMORY_STORAGE_URI`` or legacy ``MEMORY_PATH``)."""
    return AgentLayout.from_environment().memory_storage_uri


def _canonical_usage_provider(provider: object) -> str:
    """Map a monkeybot Provider instance to the canonical provider id stored on turn_usage."""
    raw = str(getattr(provider, "name", "") or "").strip().lower()
    if not raw:
        return ""
    if raw == "claude":
        return "anthropic"
    if raw == "bedrock":
        return "aws_bedrock"
    if raw in ("gemini", "gemini-live"):
        return "google_genai" if getattr(provider, "_api_key", None) else "google_vertexai"
    if raw == "ollama":
        base_url = str(getattr(provider, "_base_url", "") or "").lower()
        return "ollama-cloud" if "ollama.com" in base_url else "ollama-local"
    return raw


class _UsageStoreAdapter(UsagePort):
    """Usage endpoints backed by the UsageStore from the storage backend."""

    def __init__(self, store: UsageStore) -> None:
        self._store = store

    @staticmethod
    def _parse_since(since: str | None) -> int | None:
        if since is not None and since.isdigit():
            return int(since)
        return None

    async def session_usage(
        self,
        session_id: str,
        *,
        since: str | None,
    ) -> dict[str, Any]:
        since_ms = self._parse_since(since)
        s = await self._store.summary(thread_id=session_id, since_ms=since_ms)
        context_window_tokens = _env_context_window_tokens()
        summarization_threshold_tokens = max(1, int(context_window_tokens * SUMMARY_TRIGGER_RATIO))
        return {
            "session_id": session_id,
            "turns": s.turns,
            "input_tokens": s.input_tokens,
            "output_tokens": s.output_tokens,
            "cached_tokens": s.cached_tokens,
            "cache_read_tokens": s.cache_read_tokens,
            "cache_creation_tokens": s.cache_creation_tokens,
            "cost_usd": s.cost_usd,
            "period_start": s.period_start_ms if s.period_start_ms is not None else 0,
            "period_end": s.period_end_ms if s.period_end_ms is not None else 0,
            "last_prompt_tokens": s.last_prompt_tokens,
            "estimated_prompt_tokens": s.last_estimated_prompt_tokens,
            "summarization_threshold_tokens": summarization_threshold_tokens,
            "context_window_tokens": context_window_tokens,
        }

    async def agent_usage(
        self, *, since: str | None, bucket: UsageGranularity | None = None
    ) -> dict[str, Any]:
        granularity: UsageGranularity = bucket or "day"
        since_ms = self._parse_since(since)
        try:
            s = await self._store.summary(thread_id=None, since_ms=since_ms)
            b = await self._store.breakdown(since_ms=since_ms, bucket=granularity)
        except Exception:
            logger.exception("agent usage query failed %s", kv(since=since, bucket=bucket))
            raise
        return {
            "turns": s.turns,
            "input_tokens": s.input_tokens,
            "output_tokens": s.output_tokens,
            "cached_tokens": s.cached_tokens,
            "cache_read_tokens": s.cache_read_tokens,
            "cache_creation_tokens": s.cache_creation_tokens,
            "cost_usd": s.cost_usd,
            "period_start": s.period_start_ms if s.period_start_ms is not None else 0,
            "period_end": s.period_end_ms if s.period_end_ms is not None else 0,
            "by_model": [asdict(row) for row in b.by_model],
            "by_day": [asdict(row) for row in b.by_day],
            "by_bucket_model": [asdict(row) for row in b.by_bucket_model],
        }


class _StaticUsagePortZeros(UsagePort):
    """Pre-startup placeholder so route wiring can construct the FastAPI app."""

    async def session_usage(
        self,
        session_id: str,
        *,
        since: str | None,
    ) -> dict[str, Any]:
        del since
        cw = _env_context_window_tokens()
        return SessionUsageResponse(
            session_id=session_id,
            last_prompt_tokens=0,
            estimated_prompt_tokens=0,
            summarization_threshold_tokens=max(1, int(cw * SUMMARY_TRIGGER_RATIO)),
            context_window_tokens=cw,
        ).model_dump()

    async def agent_usage(
        self, *, since: str | None, bucket: UsageGranularity | None = None
    ) -> dict[str, Any]:
        del since, bucket
        return AgentUsageResponse().model_dump()


def _content_blocks_to_text(blocks: list[ContentBlock]) -> str:
    """Transcript-only rendering of the incoming user turn (non-text blocks summarized)."""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, Text):
            parts.append(block.text)
        else:
            parts.append(f"[{type(block).__name__}]")
    return "\n".join(parts)


async def _record_user_prompt_after_setup_failure(
    *,
    history: Any,
    user_content: list[ContentBlock],
    thread_id: str,
    request_id: str,
    memory: Any | None,
    transcript_writer: TranscriptWriter | None,
    hook_manager: HookManager | None,
    session_id: str,
    model: str,
) -> None:
    """Keep a prompt that never reached ``run_loop``.

    History is committed first, with the same memory ingest as a normal turn.
    The transcript write and ``USER_MESSAGE`` hook then run best-effort. The
    hook context is empty because ``build_context`` did not succeed; subscribers
    use the payload's thread, text, and row id.
    """
    row_id = new_row_id()
    try:
        await persist_message(
            history,
            Message(role="user", content=list(user_content), row_id=row_id),
            thread_id=thread_id,
            turn_id=request_id,
            memory=memory,
            ingest=True,
        )
    except Exception:
        logger.exception("persisting user message after setup failure failed")
        return

    if transcript_writer is not None:
        try:
            await transcript_writer.write_user_message(
                request_id=request_id,
                content=_content_blocks_to_text(user_content),
            )
        except Exception:
            logger.exception("writing user message to transcript after setup failure failed")

    try:
        await _fire_hook(
            hook_manager,
            event=HookEvent.USER_MESSAGE,
            ctx=TurnContext(
                thread_id=thread_id,
                request_id=request_id,
                agent_md="",
                memory_index=[],
                skills=[],
                tools=[],
                user_id=None,
                parent_run_id=None,
                model=model,
                memory=memory,
                session=session_id,
            ),
            timeout_s=0,
            user_message=_user_text_from_content(user_content),
            user_row_id=row_id,
        )
    except Exception:
        logger.exception("user-message hook after setup failure failed")


def _default_agent_path(bus: SessionBus) -> Path:
    if bus.agent_md:
        return Path(bus.agent_md)
    env = current_env_or_none("AGENT_MD")
    if not env:
        raise RuntimeError("AGENT_MD must be set when session has no agent_md path")
    return Path(env)


def _scripted_fake_provider(cfg: RuntimeConfig | None = None) -> Provider:
    """Deterministic provider for ``MODEL_PROVIDER=fake`` (tests and local dev)."""
    scripted = scripted_provider_from_env()
    if scripted is not None:
        return scripted
    raw = resolve_fake_provider_events(
        cfg if cfg is not None else get_config_store().current_or_none()
    )
    if not raw:
        return ScriptedFakeProvider(
            [
                TextDelta(text="hello"),
                UsageEvent(input_tokens=1, output_tokens=2, cached_tokens=0),
                Done(),
            ]
        )

    decoded = json.loads(raw)
    turns: list[list[ProviderEvent]] = []
    for turn in decoded:
        events: list[ProviderEvent] = []
        if not isinstance(turn, list):
            continue
        for item in turn:
            if not isinstance(item, dict):
                continue
            k = item.get("kind")
            if k == "text_delta":
                events.append(TextDelta(text=str(item.get("text", ""))))
            elif k == "usage":
                events.append(
                    UsageEvent(
                        input_tokens=int(item.get("input_tokens", 0)),
                        output_tokens=int(item.get("output_tokens", 0)),
                        cached_tokens=int(item.get("cached_tokens", 0)),
                    )
                )
            elif k == "tool_call":
                events.append(
                    ToolCall(
                        call_id=str(item["call_id"]),
                        name=str(item["name"]),
                        args=dict(item.get("args", {})),
                    )
                )
            elif k == "done":
                events.append(Done())
        if events:
            turns.append(events)
    if not turns:
        turns = [[TextDelta(text="hello"), Done()]]
    flat: list[ProviderEvent] = [ev for turn in turns for ev in turn]
    return ScriptedFakeProvider(flat)


def _resolve_provider(cfg: RuntimeConfig | None = None) -> Provider:
    snap = cfg if cfg is not None else get_config_store().current_or_none()
    mode = normalize_model_provider(
        env_value(snap, "MODEL_PROVIDER", "google_vertexai") or "google_vertexai"
    )
    if mode == "fake":
        return _scripted_fake_provider(snap)
    return get_provider_config(provider=mode, config=snap).provider


def _ensure_subagent_supervisor(
    bus: SessionBus,
    session_id: str,
    storage: StorageBackend | None,
    loop_port: LoopPort,
) -> Any:
    """One supervisor per session bus. Later turns reuse it."""
    existing = getattr(bus, "subagent_supervisor", None)
    if existing is not None:
        return existing
    from monkeybot.core.config.settings import get_subagent_settings
    from monkeybot.core.subagents.supervisor import SubagentSupervisor
    from monkeybot.core.tools.core_tool_executor import _run_inline_subagent_with_progress
    from monkeybot.core.types.content_blocks import Text
    from monkeybot.gateway.sse.routes import _drain_follow_up

    settings = get_subagent_settings()

    async def _on_wake(batch: list[tuple[str, str]]) -> bool:
        if bus.current_request_id is not None:
            return False
        summary = ", ".join(f"{run_id} ({status})" for run_id, status in batch)
        text = f"[harness] Background task {summary} finished. Call await_task before reporting."
        try:
            bus.admission.enqueue_follow_up(
                f"wake-{uuid.uuid4().hex[:10]}",
                [Text(text=text)],
                provenance="harness",
                harness_run_ids=tuple(run_id for run_id, _status in batch),
            )
        except Exception:
            logger.warning(
                "subagent wake enqueue failed %s", kv(session_id=session_id), exc_info=True
            )
            return False
        await _drain_follow_up(
            bus=bus,
            loop_ref=loop_port,
            storage=storage,
            session_id=session_id,
        )
        return True

    supervisor = SubagentSupervisor(
        session_id=session_id,
        run_store=storage.runs() if storage is not None else None,
        max_background=settings.max_background,
        lease_ms=settings.lease_ms,
        run_inline=_run_inline_subagent_with_progress,
        on_wake=_on_wake,
        wake_budget=_session_wake_budget(bus),
    )
    bus.subagent_supervisor = supervisor
    return supervisor


def _session_wake_budget(bus: Any) -> Any:
    """One wake cap per session, shared by subagents and background commands."""
    from monkeybot.core.runtime.wake_budget import WakeBudget

    budget = getattr(bus, "wake_budget", None)
    if budget is None:
        budget = WakeBudget()
        bus.wake_budget = budget
    return budget


def _background_jobs_survive_turn(bus: Any, cfg: Any) -> bool:
    """Whether background commands outlive the turn. Fixed for the session.

    Host commands and OpenSandbox commands both keep running after the turn.
    The sandbox container is session-scoped too. The choice is stored on the
    bus so a later config read cannot change the tool text mid-chat.
    """
    del cfg
    decided = getattr(bus, "background_jobs_survive_turn", None)
    if isinstance(decided, bool):
        return decided
    bus.background_jobs_survive_turn = True
    return True


def _ensure_session_jobs(
    bus: Any,
    session_id: str,
    storage: StorageBackend | None,
    loop_port: LoopPort,
    *,
    max_jobs: int,
) -> Any:
    """One local-command table per session bus. Later turns reuse it."""
    existing = getattr(bus, "session_jobs", None)
    if existing is not None:
        return existing
    from monkeybot.core.tools.session_jobs import SessionJobs
    from monkeybot.gateway.sse.routes import _drain_follow_up

    async def _on_wake(batch: list[tuple[str, str]]) -> bool:
        if bus.current_request_id is not None:
            return False
        summary = ", ".join(f"{job_id} ({status})" for job_id, status in batch)
        text = (
            f"[harness] Background command {summary} finished. Call await_command before reporting."
        )
        try:
            bus.admission.enqueue_follow_up(
                f"wake-job-{uuid.uuid4().hex[:10]}",
                [Text(text=text)],
                provenance="harness",
                harness_job_ids=tuple(job_id for job_id, _status in batch),
            )
        except Exception:
            logger.warning(
                "background command wake enqueue failed %s",
                kv(session_id=session_id),
                exc_info=True,
            )
            return False
        await _drain_follow_up(
            bus=bus,
            loop_ref=loop_port,
            storage=storage,
            session_id=session_id,
        )
        return True

    jobs = SessionJobs(
        max_jobs=max_jobs,
        on_wake=_on_wake,
        wake_budget=_session_wake_budget(bus),
    )
    bus.session_jobs = jobs
    return jobs


async def _ensure_sandbox_session(
    bus: Any,
    cfg: Any,
    workspace_root: Path,
    skills_path: Path,
    artifacts_path: Path | None,
) -> Any | None:
    """One OpenSandbox container per session bus. Later turns reuse it.

    A spec change (image, server, mounts, proxy) kills the old container and
    starts a new one. Disabled sandbox leaves any previous container in place
    until the session closes; turns simply stop routing commands to it.
    """
    from monkeybot.core.tools.sandbox_executor import SandboxConfig
    from monkeybot.core.tools.sandbox_session import SandboxSession, SandboxSpec

    config = SandboxConfig.from_env(cfg)
    if not config.enabled:
        return None
    spec = SandboxSpec.from_config(config, workspace_root, skills_path, artifacts_path)
    existing = getattr(bus, "sandbox_session", None)
    if existing is not None and not existing.closed and existing.spec == spec:
        return existing
    if existing is not None:
        try:
            await existing.aclose()
        except Exception:
            logger.warning("replacing sandbox session failed", exc_info=True)
    session = SandboxSession(
        config,
        workspace_root,
        skills_path=skills_path,
        artifacts_path=artifacts_path,
    )
    jobs = getattr(bus, "session_jobs", None)
    if jobs is not None:
        session.bind_jobs(lambda: bool(jobs.running()))
    bus.sandbox_session = session
    return session


def _schedule_sandbox_prewarm(bus: Any, cfg: Any, session: Any | None) -> bool:
    """Start the container during the model call once this chat has used it."""
    del bus
    if session is None or not session.used or session.alive or session.closed:
        return False
    from monkeybot.core.tools.sandbox_executor import SandboxConfig

    if not SandboxConfig.from_env(cfg).prewarm:
        return False
    task = asyncio.create_task(session.prewarm(), name="sandbox-prewarm")
    session.note_prewarm_task(task)
    return True


def _resolve_swarm_bus_provider(
    provider_name: str | None,
    model_name: str | None,
    cfg: RuntimeConfig | None,
) -> Provider | None:
    if not provider_name:
        return None
    normalized = provider_name.strip().lower()
    if not normalized:
        return None
    runtime_provider = gateway_runtime.provider
    if runtime_provider is not None:
        aliases = {
            str(getattr(runtime_provider, "name", "") or "").strip().lower(),
            _canonical_usage_provider(runtime_provider).strip().lower(),
        }
        aliases.discard("")
        if normalized in aliases:
            return None
        with contextlib.suppress(Exception):
            if normalize_model_provider(normalized) in aliases:
                return None
    return get_provider_config(provider=provider_name, model_name=model_name, config=cfg).provider


class GatewayLoopPort:
    """Schedules :func:`~monkeybot.core.runtime.loop.run` and forwards events to the session bus."""

    def __init__(self, registry: SessionRegistry) -> None:
        self._registry = registry
        # Bound when this port is used by a non-module app (e.g. create_realtime_app).
        self._fastapi_app: FastAPI | None = None

    def bind_app(self, fastapi_app: FastAPI) -> None:
        """Point storage/memory lookups at the serving FastAPI app."""
        self._fastapi_app = fastapi_app

    def _serving_app(self) -> FastAPI:
        return self._fastapi_app if self._fastapi_app is not None else app

    async def start_turn(
        self,
        session_id: str,
        request_id: str,
        user_content: list[ContentBlock],
        *,
        provenance: str = "human",
    ) -> None:
        bus = self._registry.get(session_id)
        if bus is None:
            return
        gateway_runtime.cancel_prefix_warm()

        serving = self._serving_app()
        backend: StorageBackend = serving.state.storage
        history = backend.history()
        usage_store = backend.usage()

        cancel_event = asyncio.Event()
        bus.turn_cancel_event = cancel_event
        if bus.cancel_requested_for == request_id:
            cancel_event.set()

        executor: CoreToolExecutor | None = None
        in_flight = False
        swarm_rt = getattr(serving.state, "swarm_runtime", None) or gateway_runtime.swarm_runtime
        active_swarm: Any = None
        active_swarm_member: Any = None
        swarm_turn_error: str | None = None
        transcript_writer: TranscriptWriter | None = None
        try:
            async with get_reload_lock():
                mcp = gateway_runtime.mcp
                inspectors = list(gateway_runtime.inspectors)
                cfg = get_config_store().current_or_none()
                if isinstance(bus.provider, str):
                    provider = (
                        _resolve_swarm_bus_provider(bus.provider, bus.model_name, cfg)
                        or gateway_runtime.provider
                    )
                else:
                    provider = bus.provider or gateway_runtime.provider
                model_name = bus.model_name or (
                    env_value(cfg, "MODEL_NAME", "gemini-2.5-flash") or "gemini-2.5-flash"
                )
                begin_in_flight_turn()
                in_flight = True
                web_search_tool = gateway_runtime.web_search_tool
                computer_tools = list(gateway_runtime.computer_tools)
                subagent_registry = dict(gateway_runtime.subagent_registry)
                hook_manager = gateway_runtime.hook_manager
                loops_registry = gateway_runtime.loops_registry
                run_command_allowed_commands = gateway_runtime.run_command_allowed_commands
                run_command_allowed_path_prefixes = (
                    gateway_runtime.run_command_allowed_path_prefixes
                )
                approvals_persist = gateway_runtime.computer_approvals_persist
                grants_persist = gateway_runtime.grants_persist
                grants_path = gateway_runtime.grants_path

            if mcp is None or provider is None:
                logger.error("gateway deps not initialized")
                swarm_turn_error = "gateway_not_ready"
                await bus.publish_data(
                    event_to_json(AgentError(request_id=request_id, error="gateway_not_ready"))
                )
                await bus.publish_data(
                    event_to_json(TurnComplete(request_id=request_id, usage=UsageTotals()))
                )
                return

            agent_path = _default_agent_path(bus)
            modes_cfg = cfg.modes if cfg is not None else ModesConfig()
            mode_cfg = modes_cfg.get(bus.active_mode)
            if mode_cfg is None and bus.active_mode is not None:
                logger.warning(
                    "active_mode %r not found in config; falling back to default mode",
                    bus.active_mode,
                )
                mode_cfg = modes_cfg.get(modes_cfg.default)
                bus.active_mode = mode_cfg.name if mode_cfg is not None else None
            elif mode_cfg is None and modes_cfg.default is not None:
                mode_cfg = modes_cfg.get(modes_cfg.default)
                if mode_cfg is not None:
                    bus.active_mode = mode_cfg.name

            if mode_cfg is not None:
                agent_root = resolve_agent_root(
                    config_path=cfg.source_path if cfg is not None else None
                )
                resolved_mode = resolve_mode_overrides(
                    mode_cfg,
                    default_agent_md_path=agent_path,
                    agent_root=agent_root,
                    subagent_registry=subagent_registry,
                )
                effective_agent_path = resolved_mode.agent_md_path
                effective_prompt_append_path = resolved_mode.prompt_append_path
                effective_tool_scope = resolved_mode.tool_scope
                effective_include_task = resolved_mode.include_task_tool
                effective_subagents = resolved_mode.subagent_registry
                effective_skill_names = resolved_mode.skill_names
                effective_gate_override = resolved_mode.verification_gate_override
                effective_restrict_subagents = resolved_mode.restrict_subagents
                effective_preserved_tools = resolved_mode.preserved_scope_tools
                active_mode_name: str | None = mode_cfg.name
            else:
                effective_agent_path = agent_path
                effective_prompt_append_path = None
                effective_tool_scope = ALL_TOOLS
                effective_include_task = True
                effective_subagents = subagent_registry
                effective_skill_names = None
                effective_gate_override = None
                effective_restrict_subagents = False
                effective_preserved_tools = frozenset()
                active_mode_name = None

            workspace_root, skills_resolved, artifacts_resolved = _resolved_workspace_paths(cfg)
            if bus.workspace_root is not None:
                workspace_root = bus.workspace_root

            if transcript_enabled_from_config():
                if bus.transcript_writer is None:
                    bus.transcript_writer = TranscriptWriter(
                        session_id, workspace_root=workspace_root
                    )
                transcript_writer = bus.transcript_writer
                await transcript_writer.ensure_manifest(
                    **runtime_manifest_fields(
                        model=model_name,
                        provider=provider.name,
                        workspace_root=str(workspace_root),
                        agent_md=str(effective_agent_path),
                        context_window_tokens=_env_context_window_tokens(),
                        memory_on=gateway_runtime.memory is not None,
                        mcp_catalog=mcp.catalog_names() if mcp is not None else [],
                    ),
                )

            attachment_store: AttachmentStore | None = getattr(
                serving.state, "attachment_store", None
            )
            extra_tools: list[Any] = [web_search_tool] if web_search_tool is not None else []
            extra_tools.extend(computer_tools)
            user_plain_text = text_from_blocks(user_content)
            swarm_prompt_block: str | None = None
            effective_include_ask_user = True
            if swarm_rt is not None:
                from monkeybot.core.context.slash_skills import is_swarm_invoked
                from monkeybot.core.swarm.prompts import (
                    swarm_coordinator_prompt,
                    swarm_monitor_prompt,
                    swarm_narrator_prompt,
                    swarm_worker_prompt,
                )
                from monkeybot.core.swarm.tools import build_swarm_tools

                pending_allowed = bus.pending_swarm_allowed_agents
                bus.pending_swarm_allowed_agents = None
                if bus.swarm_id is not None:
                    active_swarm_member = await swarm_rt.get_member_by_session(session_id)
                    if active_swarm_member is not None:
                        active_swarm = await swarm_rt.get_swarm_for_session(session_id)
                else:
                    active_swarm = await swarm_rt.get_swarm_for_session(session_id)
                    if active_swarm is None and is_swarm_invoked(user_plain_text):
                        active_swarm = await swarm_rt.ensure_swarm(
                            coordinator_session_id=session_id,
                            workspace_root=workspace_root,
                            coordinator_provider=provider.name,
                            coordinator_model=model_name,
                            allowed_agents=(
                                list(pending_allowed) if pending_allowed is not None else None
                            ),
                        )
                    elif active_swarm is not None and pending_allowed is not None:
                        updated_swarm = await swarm_rt.update_settings(
                            active_swarm.swarm_id,
                            allowed_agents=list(pending_allowed),
                            update_allowed_agents=True,
                        )
                        active_swarm = updated_swarm
                    if active_swarm is not None:
                        active_swarm_member = await swarm_rt.get_member_by_session(session_id)
                if active_swarm is not None and active_swarm_member is not None:
                    extra_tools.extend(
                        build_swarm_tools(
                            swarm_rt,
                            swarm_id=active_swarm.swarm_id,
                            member_name=active_swarm_member.name,
                            role=active_swarm_member.role,
                        )
                    )
                    effective_include_task = False
                    snapshot = await swarm_rt.get_swarm_snapshot(active_swarm.swarm_id)
                    ch_names = [c["name"] for c in (snapshot or {}).get("channels", [])]
                    swarm_dir = swarm_rt.swarm_dir_for(active_swarm.swarm_id)
                    if active_swarm_member.role == "coordinator":
                        available_agents: list[dict[str, Any]] | None = None
                        with contextlib.suppress(Exception):
                            agents_payload = await swarm_rt.list_agents(active_swarm.swarm_id)
                            raw_agents = agents_payload.get("agents")
                            if isinstance(raw_agents, list):
                                available_agents = raw_agents
                        swarm_prompt_block = swarm_coordinator_prompt(
                            swarm_id=active_swarm.swarm_id,
                            swarm_dir=swarm_dir,
                            channels=ch_names,
                            members=await swarm_rt._store.list_members(active_swarm.swarm_id),
                            llm_narrator_enabled=active_swarm.llm_narrator_enabled,
                            llm_monitor_enabled=active_swarm.llm_monitor_enabled,
                            allowed_agents=active_swarm.allowed_agents,
                            available_agents=available_agents,
                        )
                    elif active_swarm_member.role == "narrator":
                        effective_include_ask_user = False
                        from monkeybot.core.tools.scope import ToolScope

                        try:
                            rel_swarm_dir = (
                                swarm_dir.resolve().relative_to(workspace_root.resolve()).as_posix()
                            )
                        except ValueError:
                            rel_swarm_dir = f".monkeybot/swarms/{active_swarm.swarm_id}"
                        defaults_dir = swarm_dir.parent / "_defaults"
                        try:
                            rel_defaults_dir = (
                                defaults_dir.resolve()
                                .relative_to(workspace_root.resolve())
                                .as_posix()
                            )
                        except ValueError:
                            rel_defaults_dir = ".monkeybot/swarms/_defaults"
                        effective_tool_scope = ToolScope(
                            mode="read_only",
                            writable_paths=(f"{rel_swarm_dir}/**", f"{rel_defaults_dir}/**"),
                        )
                        effective_preserved_tools = effective_preserved_tools | frozenset(
                            {"read_board", "swarm_wait", "swarm"}
                        )
                        swarm_prompt_block = swarm_narrator_prompt(
                            swarm_dir=rel_swarm_dir,
                            default_dir=rel_defaults_dir,
                        )
                    elif active_swarm_member.role == "monitor":
                        effective_include_ask_user = False
                        from monkeybot.core.tools.scope import ToolScope

                        effective_tool_scope = ToolScope(mode="read_only")
                        effective_preserved_tools = effective_preserved_tools | frozenset(
                            {"read_board", "swarm_wait", "post_message", "swarm"}
                        )
                        swarm_prompt_block = swarm_monitor_prompt()
                    else:
                        effective_include_ask_user = False
                        coord_reg = getattr(serving.state, "registry", None) or _registry
                        coord_bus = coord_reg.get(active_swarm.coordinator_session_id)
                        if coord_bus is not None:
                            bus.path_grants |= coord_bus.path_grants
                            bus.write_path_grants |= coord_bus.write_path_grants
                            bus.command_grants |= coord_bus.command_grants
                        swarm_prompt_block = swarm_worker_prompt(
                            member=active_swarm_member,
                            swarm_title=active_swarm.title,
                            channels=ch_names,
                        )
                    await swarm_rt.on_member_turn_started(
                        active_swarm.swarm_id, active_swarm_member.name
                    )
            todo_store = None
            if resolve_todo_list_enabled(cfg):
                if bus.todo_store is None:
                    bus.todo_store = TodoListStore(session_id, workspace_root=workspace_root)
                    await bus.todo_store.hydrate_from_disk()
                todo_store = bus.todo_store
                extra_tools.append(TodoListTool(todo_store))

            if bus.read_ledger is None:
                bus.read_ledger = FileReadLedger()
            read_ledger: FileReadLedger | None = bus.read_ledger

            storage_backend = getattr(serving.state, "storage", None)
            loops_available = storage_backend is not None
            loops_advertised = loops_available and loops_registry.advertised
            supervisor = _ensure_subagent_supervisor(bus, session_id, storage_backend, self)
            jobs_survive = _background_jobs_survive_turn(bus, cfg)
            session_jobs = None
            if jobs_survive:
                from monkeybot.core.tools.sandbox_executor import SandboxConfig

                session_jobs = _ensure_session_jobs(
                    bus,
                    session_id,
                    storage_backend,
                    self,
                    max_jobs=SandboxConfig.from_env(cfg).max_background_jobs,
                )
            sandbox_session = await _ensure_sandbox_session(
                bus,
                cfg,
                workspace_root,
                skills_resolved,
                artifacts_resolved,
            )
            if provenance == "human":
                supervisor.note_human_turn()
                if session_jobs is not None:
                    session_jobs.note_human_turn()

            thread_id: str | None = None
            try:
                thread_id = await resolve_active_thread_id(backend, session_id)
                if bus.attachment_catalog is not None:
                    rows = await history.load(thread_id)
                    bus.attachment_catalog.rebuild_from_history(rows)
                ctx = await build_context(
                    thread_id,
                    request_id,
                    session_id=session_id,
                    agent_md_path=effective_agent_path,
                    memory=getattr(serving.state, "memory", None),
                    skills_path=skills_resolved,
                    mcp_client=mcp,
                    model=model_name,
                    include_task_tool=effective_include_task,
                    include_ask_user=effective_include_ask_user,
                    cancelled=cancel_event,
                    context_window_tokens=context_window_tokens(cfg),
                    workspace_root=workspace_root,
                    sse_bus=bus,
                    event_publisher=_SessionBusEventPublisher(bus),
                    extra_tools=extra_tools,
                    subagent_registry=effective_subagents,
                    scheduled_loops_available=loops_available,
                    loops_advertised=loops_advertised,
                    todo_store=todo_store,
                    approvals_persist=approvals_persist,
                    grants_persist=grants_persist,
                    config=cfg,
                    goal_ledger=gateway_runtime.goal_ledger,
                    verdict_mailbox=gateway_runtime.verdict_mailbox,
                    read_ledger=read_ledger,
                    skill_names=effective_skill_names,
                    mcp_visibility=bus.mcp_visibility,
                    background_tasks_available=True,
                    background_runs_view=supervisor.snapshot_text,
                    background_jobs_survive_turn=jobs_survive,
                    background_jobs_view=(
                        None if session_jobs is None else session_jobs.snapshot_text
                    ),
                    tool_scope=effective_tool_scope,
                    active_mode=active_mode_name,
                    active_plan_path=bus.active_plan_path,
                    verification_gate_override=effective_gate_override,
                    restrict_subagents=effective_restrict_subagents,
                    preserved_scope_tools=effective_preserved_tools,
                    swarm_prompt_block=swarm_prompt_block,
                    prompt_append_path=effective_prompt_append_path,
                )
                seed_turn_grants(ctx, bus)
            except Exception as exc:
                logger.exception("build_context failed")
                swarm_turn_error = client_error_text(exc, request_id=request_id)
                # run_loop never starts, so it will not persist the prompt. Keep
                # it so a client that missed the error still finds its message.
                if thread_id is not None:
                    await _record_user_prompt_after_setup_failure(
                        history=history,
                        user_content=user_content,
                        thread_id=thread_id,
                        request_id=request_id,
                        memory=getattr(serving.state, "memory", None),
                        transcript_writer=transcript_writer,
                        hook_manager=hook_manager,
                        session_id=session_id,
                        model=model_name,
                    )
                await bus.publish_data(
                    event_to_json(
                        AgentError(
                            request_id=request_id,
                            error=client_error_text(exc, request_id=request_id),
                        )
                    )
                )
                await bus.publish_data(
                    event_to_json(TurnComplete(request_id=request_id, usage=UsageTotals()))
                )
                return

            ctx = apply_invoked_skill(ctx, text_from_blocks(user_content))

            executor = CoreToolExecutor(
                workspace_root=workspace_root,
                memory=getattr(serving.state, "memory", None),
                skills_path=skills_resolved,
                artifacts_path=artifacts_resolved,
                mcp=mcp,
                extra_tools=extra_tools,
                run_command_allowed_commands=run_command_allowed_commands,
                run_command_allowed_path_prefixes=run_command_allowed_path_prefixes,
                attachment_store=attachment_store,
                run_store=storage_backend.runs() if storage_backend is not None else None,
                scheduled_loop_store=(
                    storage_backend.scheduled_loops() if storage_backend is not None else None
                ),
                subagent_registry=effective_subagents,
                loops_registry=loops_registry,
                config=cfg,
                grants_path=grants_path,
                read_ledger=read_ledger,
                subagent_supervisor=supervisor,
                completion_verifier=gateway_runtime.completion_verifier,
                session_jobs=session_jobs,
                sandbox_session=sandbox_session,
                diagnostics=gateway_runtime.diagnostics_service,
            )
            if _schedule_sandbox_prewarm(bus, cfg, sandbox_session):
                # Let prewarm acquire the create lock before the model call.
                await asyncio.sleep(0)
            if transcript_writer is not None:
                await transcript_writer.write_user_message(
                    request_id=request_id,
                    content=_content_blocks_to_text(user_content),
                )
            async for evt in run_loop(
                user_content,
                ctx,
                provider=provider,
                history=history,
                inspectors=inspectors,
                tool_executor=executor,
                cancelled=cancel_event,
                hook_manager=hook_manager,
                attachment_store=attachment_store,
                attachment_catalog=bus.attachment_catalog,
                transcript_writer=transcript_writer,
                vertex_google_search=vertex_google_search_enabled_from_config(),
                input_admission=bus.admission,
                input_provenance=provenance,
            ):
                if isinstance(evt, AgentError):
                    swarm_turn_error = evt.error
                if isinstance(evt, TurnComplete):
                    u = evt.usage
                    await usage_store.record(
                        session_id,
                        model_name,
                        UsageRecord(
                            input_tokens=u.input_tokens,
                            output_tokens=u.output_tokens,
                            cached_tokens=u.cached_tokens,
                            cache_read_tokens=u.cache_read_tokens,
                            cache_creation_tokens=u.cache_creation_tokens,
                            cost_usd=u.cost_usd,
                            duration_ms=u.duration_ms,
                            estimated_prompt_tokens=u.estimated_prompt_tokens,
                        ),
                        run_id=request_id,
                        provider=_canonical_usage_provider(provider),
                    )
                if transcript_writer is not None:
                    await transcript_writer.write_event(evt)
                # Guard hits stay in the transcript. Clients keep the existing wire.
                if not isinstance(evt, HarnessIntervention):
                    await bus.publish_data(event_to_json(evt))
        except Exception as exc:
            logger.exception(
                "start_turn failed %s",
                kv(session_id=session_id, request_id=request_id),
            )
            swarm_turn_error = client_error_text(exc, request_id=request_id)
            if active_swarm is None and swarm_rt is not None:
                with contextlib.suppress(Exception):
                    active_swarm_member = await swarm_rt.get_member_by_session(session_id)
                    if active_swarm_member is not None:
                        active_swarm = await swarm_rt.get_swarm_for_session(session_id)
            with contextlib.suppress(Exception):
                await bus.publish_data(
                    event_to_json(AgentError(request_id=request_id, error=swarm_turn_error))
                )
                await bus.publish_data(
                    event_to_json(TurnComplete(request_id=request_id, usage=UsageTotals()))
                )
        finally:
            if in_flight:
                end_in_flight_turn()
            if executor is not None:
                killed_jobs = await executor.aclose()
                if killed_jobs:
                    killed_event = AgentError(
                        request_id=request_id,
                        error=jobs_killed_at_turn_end_error(killed_jobs),
                    )
                    if transcript_writer is not None:
                        await transcript_writer.write_event(killed_event)
                    await bus.publish_data(event_to_json(killed_event))
            bus.cancel_requested_for = None
            bus.turn_cancel_event = None
            if (
                swarm_rt is not None
                and active_swarm is not None
                and active_swarm_member is not None
            ):
                await swarm_rt.on_member_turn_finished(
                    active_swarm.swarm_id,
                    active_swarm_member.name,
                    error=swarm_turn_error,
                )


def bind_goal_tick_port(fastapi_app: FastAPI) -> tuple[GatewayLoopPort, SessionRegistry]:
    """Run goal ticks on the app whose lifespan opened storage.

    Desktop dev serves ``gateway.realtime.app`` and calls ``_startup`` on that
    app. An unbound port falls back to the SSE module app, whose ``state``
    never receives ``storage``.
    """
    registry = getattr(fastapi_app.state, "registry", None)
    if not isinstance(registry, SessionRegistry):
        registry = _registry
    port = GatewayLoopPort(registry)
    port.bind_app(fastapi_app)
    return port, registry


def _cors_allow_origins() -> list[str]:
    """Browser origins allowed for cross-origin API calls (SSE, JSON).

    Comma-separated ``MONKEYBOT_CORS_ALLOW_ORIGINS`` overrides the dev default
    (``http://localhost:5173``). Use when the chat UI is hosted on another origin
    and talks to the gateway directly (without a same-origin dev proxy).

    Set to ``*`` to allow any origin (credentials disabled by Starlette rules for ``*``).
    """
    raw = current_env("MONKEYBOT_CORS_ALLOW_ORIGINS", "").strip()
    if not raw:
        return ["http://localhost:5173"]
    if raw == "*":
        return ["*"]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts if parts else ["http://localhost:5173"]


def _tool_denied_patterns(cfg: RuntimeConfig | None = None) -> list[str]:
    """Substring deny list for :class:`RulesInspector`. An empty YAML list disables it."""
    if cfg is None:
        cfg = get_config_store().current_or_none()
    return resolve_tool_denied_patterns(cfg)


async def _startup(fastapi_app: FastAPI) -> None:
    """Wire storage backend, MCP, inspectors, and provider."""
    started = time.perf_counter()
    # The root .env and YAML defaults must be available before any optional
    # initializer reads its environment (notably OpenTelemetry in ASGI mode).
    layout = ensure_gateway_runtime_env()
    log_gateway_startup(layout)

    from monkeybot.observability import init_observability

    otel_enabled = init_observability()
    if otel_enabled:
        logger.info("OpenTelemetry tracing initialized")
    else:
        logger.info("OpenTelemetry tracing not enabled")

    db_url = layout.db_url

    storage_started = time.perf_counter()
    backend = create_storage_backend(
        db_url, agent_scope=layout.agent_id, agent_root=layout.agent_root
    )
    await backend.open(run_schema=auto_schema_enabled_from_config())
    fastapi_app.state.storage = backend
    fastapi_app.state.usage = _UsageStoreAdapter(backend.usage())
    logger.info("gateway startup storage %.0fms", (time.perf_counter() - storage_started) * 1000)

    mcp_started = time.perf_counter()
    mcp = MCPClient()
    gateway_runtime.mcp = mcp
    mcp_config = layout.mcp_config_path
    cfg = get_config_store().current_or_none()
    if cfg is not None:
        mcp.set_env_overlay(cfg.env_values)
    strict = os.environ.get("MCP_STRICT_LOAD", "").strip().lower() in ("1", "true", "yes")
    try:
        await mcp.load_from_config(mcp_config, raise_on_error=strict, wait=strict)
    except OSError as exc:
        logger.info("MCP config skipped (%s): %s", mcp_config, exc)
    logger.info("gateway startup mcp %.0fms", (time.perf_counter() - mcp_started) * 1000)

    provider_started = time.perf_counter()
    gateway_runtime.build_inspectors(layout, cfg)
    gateway_runtime.build_provider(cfg)
    gateway_runtime.schedule_provider_warm()
    gateway_runtime.build_web_search(cfg)
    logger.info("gateway startup provider %.0fms", (time.perf_counter() - provider_started) * 1000)

    vertex_gs = vertex_google_search_enabled_from_config()
    if vertex_gs:
        logger.info("vertex google_search grounding enabled")
    if gateway_runtime.web_search_tool is None and not vertex_gs:
        logger.info("web search disabled (web_search.backend=none)")

    memory_started = time.perf_counter()
    try:
        if not memory_enabled_from_config():
            logger.info("memory disabled (memory.enabled=false)")
            gateway_runtime.hook_manager = None
            gateway_runtime.memory = None
            fastapi_app.state.memory = None
            fastapi_app.state.memory_status = "disabled"
            fastapi_app.state.memory_detail = "memory.enabled=false"
        else:
            mem_uri = _memory_storage_uri()
            layout = AgentLayout.from_environment()
            mgr = HookManager()
            memory = MemorySubsystem(
                memory_uri=mem_uri,
                db_url=layout.db_url,
                agent_id=layout.agent_root.name,
                agent_name=layout.agent_root.name,
                storage=backend,
            )
            await memory.prepare()
            memory.register_hooks(mgr)
            memory.start_warm()
            gateway_runtime.hook_manager = mgr
            gateway_runtime.memory = memory
            fastapi_app.state.memory = memory
            fastapi_app.state.memory_status = "enabled"
            fastapi_app.state.memory_detail = None
            logger.info("memory enabled (memory_storage_uri=%s)", mem_uri)
    except MemoryConfigurationError:
        raise
    except Exception as exc:
        logger.warning("memory setup failed; continuing without: %r", exc)
        gateway_runtime.hook_manager = None
        gateway_runtime.memory = None
        fastapi_app.state.memory = None
        fastapi_app.state.memory_status = "unavailable"
        fastapi_app.state.memory_detail = str(exc)
    logger.info("gateway startup memory %.0fms", (time.perf_counter() - memory_started) * 1000)

    if attachments_enabled_from_env():
        try:
            fastapi_app.state.attachment_store = FilesystemAttachmentStore(
                AgentLayout.from_environment().workspace_root
            )
            logger.info("attachments enabled")
        except Exception as exc:
            logger.warning("attachment store init failed: %s", exc)
            fastapi_app.state.attachment_store = None
    else:
        fastapi_app.state.attachment_store = None
        logger.info("attachments disabled via ATTACHMENTS_ENABLED")

    try:
        gateway_runtime.build_subagents(cfg)
    except ConfigError as exc:
        logger.error("invalid subagents config: %s", exc)
        raise

    gateway_runtime.close_verifier()
    gateway_runtime.build_verifier(cfg, storage=fastapi_app.state.storage)
    gateway_runtime.rebuild_hooks(cfg, fastapi_app)

    fastapi_app.state.gateway_runtime = gateway_runtime
    gateway_runtime.schedule_prefix_warm()

    if otel_enabled:
        from monkeybot.observability.instrumentation import instrument_fastapi_app

        instrument_fastapi_app(fastapi_app)

    from monkeybot.core.subagents.supervisor import fail_orphaned_runs

    try:
        swept = await fail_orphaned_runs(backend.runs())
        if swept:
            logger.warning("marked %d orphaned subagent runs failed", swept)
    except Exception:
        logger.warning("orphaned subagent sweep failed", exc_info=True)

    try:
        freed = await _release_orphaned_turn_locks(backend)
        if freed:
            logger.warning("released %d turn locks left by a previous gateway process", freed)
    except Exception:
        logger.warning("orphaned turn lock sweep failed", exc_info=True)

    swarm_store = backend.swarms() if hasattr(backend, "swarms") else None
    if swarm_store is not None:
        from monkeybot.core.runtime.history_rewrite import fork_session as _fork_session_fn
        from monkeybot.core.swarm.runtime import SwarmRuntime
        from monkeybot.core.swarm.worktrees import SwarmWorktreeManager

        reg_for_swarm = getattr(fastapi_app.state, "registry", None) or _registry
        existing_loop = getattr(fastapi_app.state, "loop", None)
        if existing_loop is not None:
            loop_port_for_swarm = existing_loop
        else:
            loop_port_for_swarm = GatewayLoopPort(reg_for_swarm)
        if (
            isinstance(loop_port_for_swarm, GatewayLoopPort)
            and loop_port_for_swarm._fastapi_app is None
        ):
            loop_port_for_swarm.bind_app(fastapi_app)

        async def _wake_swarm_member(swarm: Any, member: Any, message: str) -> None:
            target_sid = member.session_id if member is not None else swarm.coordinator_session_id
            target_bus = reg_for_swarm.get(target_sid)
            if target_bus is None and member is not None:
                ws = Path(member.workspace_path) if member.workspace_path else None
                live_cfg = get_config_store().current_or_none()
                bus_provider = _resolve_swarm_bus_provider(
                    member.model_provider, member.model_name, live_cfg
                )
                worker_mode = (
                    "agent"
                    if (live_cfg is not None and live_cfg.modes.get("agent") is not None)
                    else None
                )
                target_bus = reg_for_swarm.create(
                    target_sid,
                    agent_md=None,
                    created_at_ms=int(time.time() * 1000),
                    provider=bus_provider,
                    model_name=member.model_name,
                    active_mode=worker_mode,
                    workspace_root=ws,
                    swarm_id=swarm.swarm_id,
                    swarm_member=member.name,
                    swarm_role=member.role,
                )
            if target_bus is None:
                return
            req_id = uuid.uuid4().hex
            blocks: list[ContentBlock] = [Text(text=message)]
            from monkeybot.gateway.sse.routes import (
                _drain_follow_up,
                _schedule_turn,
                _try_acquire_turn,
            )

            acquired = await _try_acquire_turn(
                bus=target_bus,
                storage=backend,
                session_id=target_sid,
                request_id=req_id,
                busy_is_error=False,
            )
            if acquired:
                target_bus.current_request_id = req_id
                _schedule_turn(
                    bus=target_bus,
                    loop_ref=loop_port_for_swarm,
                    storage=backend,
                    session_id=target_sid,
                    request_id=req_id,
                    user_content=blocks,
                    provenance="harness",
                )
                if member is not None:
                    await rt.on_member_turn_started(swarm.swarm_id, member.name)
            else:
                target_bus.admission.enqueue_follow_up(req_id, blocks, provenance="harness")
                if target_bus.current_request_id is None:
                    await _drain_follow_up(
                        bus=target_bus,
                        loop_ref=loop_port_for_swarm,
                        storage=backend,
                        session_id=target_sid,
                    )

        async def _cancel_swarm_member(target_sid: str) -> None:
            target_bus = reg_for_swarm.get(target_sid)
            if target_bus is not None and target_bus.current_request_id is not None:
                target_bus.request_cancel(target_bus.current_request_id)

        def _update_swarm_bus_model(
            target_sid: str, provider_name: str | None, model_name: str | None
        ) -> None:
            target_bus = reg_for_swarm.get(target_sid)
            if target_bus is not None:
                target_bus.provider = _resolve_swarm_bus_provider(
                    provider_name, model_name, get_config_store().current_or_none()
                )
                target_bus.model_name = model_name

        async def _remove_swarm_bus(target_sid: str) -> None:
            await reg_for_swarm.remove_async(target_sid)

        async def _fork_swarm_session(source_sid: str, target_sid: str) -> None:
            rows = await backend.history().load(source_sid)
            if not rows:
                return
            anchor = rows[-1].row_id
            if not anchor:
                return
            result = await _fork_session_fn(
                history=backend.history(),
                branches=backend.branches(),
                attachments=getattr(fastapi_app.state, "attachment_store", None),
                session_id=source_sid,
                anchor_row_id=anchor,
                effects=None,
            )
            forked_rows = await backend.history().load(result.session_id)
            await backend.history().reset(target_sid, forked_rows)

        async def _publish_swarm_event(swarm_id: str, event: dict[str, Any]) -> None:
            swarm_row = await swarm_store.get_swarm(swarm_id)
            if swarm_row is None:
                return
            coord_bus = reg_for_swarm.get(swarm_row.coordinator_session_id)
            if coord_bus is not None:
                await coord_bus.publish_data(json.dumps(event, ensure_ascii=False))

        def _resolve_swarm_model(spec: str) -> tuple[str, str]:
            from monkeybot.core.config.settings import get_provider_config

            provider_arg: str | None = None
            model_arg = spec
            if "/" in spec:
                provider_arg, model_arg = spec.split("/", 1)
            pcfg = get_provider_config(
                provider=provider_arg,
                model_name=model_arg,
                config=get_config_store().current_or_none(),
            )
            provider_str = (
                _canonical_usage_provider(pcfg.provider)
                or getattr(pcfg.provider, "name", "")
                or (provider_arg or "")
            )
            return str(provider_str), pcfg.model

        def _list_swarm_models() -> list[dict[str, Any]]:
            live_cfg = get_config_store().current_or_none()
            active_provider = gateway_runtime.provider.name if gateway_runtime.provider else None
            active_model = env_value(live_cfg, "MODEL_NAME", "")
            items: list[dict[str, Any]] = []
            if active_provider and active_model:
                items.append(
                    {"provider": active_provider, "model_name": active_model, "default": True}
                )
            return items

        from monkeybot.core.swarm.bridge import SwarmBridgeClient

        bridge_url = os.environ.get("MONKEYBOT_SWARM_BRIDGE_URL", "").strip()
        bridge_token = os.environ.get("MONKEYBOT_SWARM_BRIDGE_TOKEN", "").strip()
        gateway_base_url = os.environ.get("MONKEYBOT_GATEWAY_BASE_URL", "").strip()
        host_workspace_id = os.environ.get("MONKEYBOT_WORKSPACE_ID", "").strip() or None
        host_agent_id = (
            os.environ.get("MONKEYBOT_HOST_AGENT_ID", "").strip()
            or current_env("MONKEYBOT_AGENT_ID", "").strip()
            or None
        )
        swarm_bridge_client = (
            SwarmBridgeClient(bridge_url, bridge_token) if bridge_url and bridge_token else None
        )

        def _ensure_external_member_bus(swarm_id: str, member: Any) -> SessionBus:
            existing_bus = reg_for_swarm.get(member.session_id)
            if existing_bus is not None:
                return existing_bus
            ws = Path(member.workspace_path) if member.workspace_path else None
            return reg_for_swarm.create(
                member.session_id,
                agent_md=None,
                created_at_ms=int(time.time() * 1000),
                provider=None,
                model_name=member.model_name,
                active_mode=None,
                workspace_root=ws,
                swarm_id=swarm_id,
                swarm_member=member.name,
                swarm_role=member.role,
            )

        async def _list_external_agents() -> list[dict[str, Any]]:
            if swarm_bridge_client is None:
                return []
            return await swarm_bridge_client.list_agents(
                workspace_id=host_workspace_id,
                exclude_agent_id=host_agent_id,
            )

        async def _resolve_external_agent(
            agent_id: str,
            model: str | None,
            thinking_level: str | None,
            cwd: str | None,
        ) -> dict[str, Any]:
            if swarm_bridge_client is None:
                from monkeybot.core.swarm.models import SwarmValidationError

                raise SwarmValidationError("External agents require Monkeyapp's swarm host bridge.")
            return await swarm_bridge_client.resolve_agent(
                agent_id=agent_id,
                workspace_id=host_workspace_id,
                model=model,
                thinking_level=thinking_level,
                cwd=cwd,
            )

        async def _wake_external_member(
            swarm: Any,
            member: Any,
            message: str,
            peers: list[Any],
            head_seq: int,
        ) -> None:
            if swarm_bridge_client is None:
                return
            _ensure_external_member_bus(swarm.swarm_id, member)
            await swarm_bridge_client.wake_member(
                {
                    "swarm_id": swarm.swarm_id,
                    "swarm_title": swarm.title,
                    "member_name": member.name,
                    "session_id": member.session_id,
                    "agent_kind": member.agent_kind,
                    "agent_id": member.agent_id,
                    "agent_label": member.agent_label,
                    "workspace_id": host_workspace_id,
                    "workspace_path": member.workspace_path,
                    "worktree_branch": member.worktree_branch,
                    "workspace_mode": member.workspace_mode,
                    "model_provider": member.model_provider,
                    "model_name": member.model_name,
                    "thinking_level": member.thinking_level,
                    "message": message,
                    "gateway_base_url": gateway_base_url,
                    "channels": list(member.channels),
                    "peers": [
                        {
                            "name": p.name,
                            "role": p.role,
                            "agent_kind": p.agent_kind,
                            "agent_label": p.agent_label,
                            "state": p.state,
                        }
                        for p in peers
                    ],
                    "head_seq": head_seq,
                }
            )

        async def _cancel_external_member(swarm_id: str, member_name: str, kill: bool) -> None:
            if swarm_bridge_client is None:
                return
            with contextlib.suppress(Exception):
                await swarm_bridge_client.cancel_member(
                    swarm_id=swarm_id,
                    member_name=member_name,
                    kill=kill,
                )

        async def _record_external_transcript(
            swarm_id: str, member: Any, payload: dict[str, Any]
        ) -> None:
            from monkeybot.core.runtime.events import (
                AssistantDelta,
                ToolCallResult,
                ToolCallStarted,
            )
            from monkeybot.core.types.content_blocks import ToolRequest, ToolResponse

            target_bus = _ensure_external_member_bus(swarm_id, member)
            kind = str(payload.get("event") or "")
            if kind == "delta":
                delta = str(payload.get("delta") or "")
                if delta:
                    await target_bus.publish_data(
                        event_to_json(AssistantDelta(request_id="", delta=delta))
                    )
            elif kind == "tool_call":
                call_id = str(payload.get("call_id") or uuid.uuid4().hex)
                tool_name = str(payload.get("tool_name") or "tool")
                raw_args = payload.get("args")
                args: dict[str, object] = (
                    {str(k): v for k, v in raw_args.items()} if isinstance(raw_args, dict) else {}
                )
                await target_bus.publish_data(
                    event_to_json(
                        ToolCallStarted(
                            request_id="",
                            tool=tool_name,
                            call_id=call_id,
                            args=args,
                        )
                    )
                )
                await backend.history().append(
                    member.session_id,
                    Message(
                        role="assistant",
                        content=[ToolRequest(id=call_id, name=tool_name, args=args)],
                    ),
                )
            elif kind == "tool_result":
                call_id = str(payload.get("call_id") or "")
                tool_name = str(payload.get("tool_name") or "tool")
                result_text = str(payload.get("result") or "")
                is_error = bool(payload.get("is_error"))
                await target_bus.publish_data(
                    event_to_json(
                        ToolCallResult(
                            request_id="",
                            tool=tool_name,
                            call_id=call_id,
                            result="" if is_error else result_text,
                            error=result_text if is_error else None,
                        )
                    )
                )
                await backend.history().append(
                    member.session_id,
                    Message(
                        role="user",
                        content=[
                            ToolResponse(
                                id=call_id,
                                tool_name=tool_name,
                                result=[Text(text=result_text)],
                                is_error=is_error,
                            )
                        ],
                    ),
                )
            elif kind == "user_message":
                text = str(payload.get("text") or "").strip()
                if text:
                    await backend.history().append(
                        member.session_id,
                        Message(role="user", content=[Text(text=text)]),
                    )
            elif kind == "assistant_message":
                text = str(payload.get("text") or "").strip()
                if text:
                    await backend.history().append(
                        member.session_id,
                        Message(role="assistant", content=[Text(text=text)]),
                    )
            elif kind == "finished":
                await target_bus.publish_data(
                    event_to_json(TurnComplete(request_id="", usage=UsageTotals()))
                )

        rt = SwarmRuntime(
            store=swarm_store,
            worktrees=SwarmWorktreeManager(),
            default_workspace_root=_resolved_workspace_paths(cfg)[0],
            wake_session=_wake_swarm_member,
            cancel_member=_cancel_swarm_member,
            update_bus_model=_update_swarm_bus_model,
            fork_session=_fork_swarm_session,
            resolve_model=_resolve_swarm_model,
            list_models=_list_swarm_models,
            publish_event=_publish_swarm_event,
            remove_bus=_remove_swarm_bus,
            list_external_agents=_list_external_agents if swarm_bridge_client is not None else None,
            resolve_external_agent=(
                _resolve_external_agent if swarm_bridge_client is not None else None
            ),
            wake_external_member=_wake_external_member if swarm_bridge_client is not None else None,
            cancel_external_member=(
                _cancel_external_member if swarm_bridge_client is not None else None
            ),
            record_external_transcript=_record_external_transcript,
        )
        await rt.recover_on_startup()
        gateway_runtime.swarm_runtime = rt
        gateway_runtime.swarm_bridge = swarm_bridge_client
        fastapi_app.state.swarm_runtime = rt

    from monkeybot.gateway.sse.scheduler_wiring import (
        GatewaySessionEnsurer,
        GatewayTickInvoker,
        StorageSessionBusyChecker,
    )
    from monkeybot.scheduler.engine import scheduler_enabled_from_env, start_scheduler_background

    if scheduler_enabled_from_env():
        loop_port, registry = bind_goal_tick_port(fastapi_app)
        turn_locks = backend.session_turns()
        fastapi_app.state.scheduler = start_scheduler_background(
            store=backend.scheduled_loops(),
            invoker=GatewayTickInvoker(loop_port, registry, turn_locks),
            session_busy=StorageSessionBusyChecker(turn_locks),
            ensure_session=GatewaySessionEnsurer(registry),
        )
        logger.info("scheduled-loop engine enabled (in-process; development-friendly)")

    logger.info("gateway startup total %.0fms", (time.perf_counter() - started) * 1000)


async def _release_orphaned_turn_locks(backend: StorageBackend) -> int:
    """Free turn locks a killed gateway left in this agent's SQLite database.

    Only the SQLite store is swept: its database belongs to this process, so
    no claim in it can be live yet. Postgres and Firestore are shared by
    replicas that may be mid-turn, and keep relying on the stale window.
    """
    from monkeybot.core.persistence.session_turn_locks import SQLiteSessionTurnLockStore

    turns = backend.session_turns()
    if not isinstance(turns, SQLiteSessionTurnLockStore):
        return 0
    return await turns.release_all_claims()


async def _shutdown(fastapi_app: FastAPI) -> None:
    """Tear down the gateway, then close SDK HTTP clients even if a step failed."""
    from monkeybot.providers._sdk_client import aclose_sdk_clients

    try:
        await _teardown_runtime(fastapi_app)
    finally:
        await aclose_sdk_clients()


async def _teardown_runtime(fastapi_app: FastAPI) -> None:
    """Tear down MCP sessions and storage backend."""
    fastapi_app.state.gateway_runtime = None
    from monkeybot.observability import shutdown_observability

    try:
        shutdown_observability()
    except Exception as exc:
        logger.warning("observability shutdown failed: %s", exc)

    # Analyze any remaining session transcripts before the process exits.
    gateway_runtime.cancel_provider_warm()
    gateway_runtime.cancel_prefix_warm()
    if gateway_runtime.swarm_runtime is not None:
        try:
            await gateway_runtime.swarm_runtime.shutdown()
        except Exception as exc:
            logger.warning("swarm runtime shutdown failed: %s", exc)
        gateway_runtime.swarm_runtime = None
        with contextlib.suppress(Exception):
            fastapi_app.state.swarm_runtime = None
    if gateway_runtime.swarm_bridge is not None:
        try:
            await gateway_runtime.swarm_bridge.close()
        except Exception as exc:
            logger.warning("swarm bridge close failed: %s", exc)
        gateway_runtime.swarm_bridge = None
    try:
        await _registry.remove_all_async()
    except Exception:
        logger.warning("transcript analysis on shutdown failed", exc_info=True)

    mcp = gateway_runtime.mcp
    if mcp is not None:
        await mcp.disconnect_all()

    try:
        gateway_runtime.close_verifier()
    except Exception as exc:
        logger.warning("verifier close failed: %s", exc)
    gateway_runtime.goal_ledger = None
    gateway_runtime.judge_worker = None
    gateway_runtime.progress_tracker = None
    gateway_runtime.nudge_actuator = None
    gateway_runtime.verdict_mailbox = None

    memory = gateway_runtime.memory or getattr(fastapi_app.state, "memory", None)
    if memory is not None:
        try:
            await memory.close()
        except Exception as exc:
            logger.warning("memory close failed: %s", exc)
        gateway_runtime.memory = None
        try:
            fastapi_app.state.memory = None
        except Exception as exc:
            logger.warning("memory state clear failed: %s", exc)

    scheduler_handle = getattr(fastapi_app.state, "scheduler", None)
    if scheduler_handle is not None:
        from monkeybot.scheduler.engine import shutdown_scheduler

        await shutdown_scheduler(scheduler_handle)
        fastapi_app.state.scheduler = None

    storage: StorageBackend | None = getattr(fastapi_app.state, "storage", None)
    if storage is not None:
        await storage.close()


@contextlib.asynccontextmanager
async def _gateway_lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    try:
        await _startup(fastapi_app)
        yield
    finally:
        # Startup returns while autoConnect is still in flight. If it raises
        # or the process is cancelled before yield, this is the only teardown.
        await run_cleanup(_shutdown(fastapi_app))


_registry = SessionRegistry(workspace_root=_resolved_workspace_paths()[0])
app = build_sse_app(
    registry=_registry,
    loop_port=GatewayLoopPort(_registry),
    usage_port=_StaticUsagePortZeros(),
    lifespan=_gateway_lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_allow_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)


def create_app() -> FastAPI:
    """Return the module-level ASGI app (for symmetry with docs/tests)."""
    return app
