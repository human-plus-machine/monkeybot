from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from monkeybot.core.attachments.store import AttachmentStore
from monkeybot.core.config.settings import SubagentConfig, normalize_model_provider
from monkeybot.core.config.snapshot import current_env, get_config_store
from monkeybot.core.context import LoopsToolRegistry
from monkeybot.core.hooks import HookManager
from monkeybot.core.llm.realtime_provider import RealtimeProvider
from monkeybot.core.mcp.ports_mcp import MCPClientPort
from monkeybot.core.memory.subsystem import MemorySubsystem
from monkeybot.core.persistence.backends import StorageBackend
from monkeybot.core.tools.inspector import ToolInspector
from monkeybot.core.verifier.mailbox import VerdictMailbox
from monkeybot.providers.gemini_live import GeminiLiveProvider

logger = logging.getLogger(__name__)


class LivePolicySlices(Protocol):
    inspectors: list[ToolInspector]
    hook_manager: HookManager | None
    web_search_tool: Any | None
    run_command_allowed_commands: list[str] | None
    run_command_allowed_path_prefixes: list[str] | None
    subagent_registry: dict[str, SubagentConfig]
    computer_tools: list[Any]
    computer_approvals_persist: Callable[[str, str], bool] | None
    grants_persist: Callable[..., bool] | None
    verdict_mailbox: VerdictMailbox | None


@dataclass
class RealtimeDependencies:
    mcp: MCPClientPort | None = None
    inspectors: list[ToolInspector] = field(default_factory=list)
    memory: MemorySubsystem | None = None
    hook_manager: HookManager | None = None
    web_search_tool: Any | None = None
    run_command_allowed_commands: list[str] | None = None
    run_command_allowed_path_prefixes: list[str] | None = None
    subagent_registry: dict[str, SubagentConfig] = field(default_factory=dict)
    realtime_provider: RealtimeProvider | None = None
    storage: StorageBackend | None = None
    attachment_store: AttachmentStore | None = None
    loops_registry: LoopsToolRegistry = field(default_factory=LoopsToolRegistry)
    computer_tools: list[Any] = field(default_factory=list)
    computer_approvals_persist: Callable[[str, str], bool] | None = None
    grants_persist: Callable[..., bool] | None = None
    verdict_mailbox: VerdictMailbox | None = None
    _frozen: bool = field(default=False, repr=False)

    def freeze(self) -> None:
        object.__setattr__(self, "_frozen", True)

    _RELOADABLE_SLICES = tuple(LivePolicySlices.__annotations__)

    def bind_realtime_provider(self) -> None:
        snap = get_config_store().current_or_none()
        override = snap.realtime.model.provider if snap is not None else None
        mode = normalize_model_provider(
            override or current_env("MODEL_PROVIDER", "google_vertexai")
        )
        if mode == "google_genai":
            api_key = os.environ.get("GEMINI_API_KEY", "")
            if not api_key:
                logger.warning("realtime MODEL_PROVIDER=google_genai but GEMINI_API_KEY is not set")
            provider: RealtimeProvider = GeminiLiveProvider(api_key=api_key)
        else:
            provider = GeminiLiveProvider()
        object.__setattr__(self, "realtime_provider", provider)

    def sync_live_slices(self, source: Any) -> None:
        for name in self._RELOADABLE_SLICES:
            value = getattr(source, name)
            if isinstance(value, list):
                value = list(value)
            elif isinstance(value, dict):
                value = dict(value)
            object.__setattr__(self, name, value)
        self.bind_realtime_provider()

    def __setattr__(self, name: str, value: Any) -> None:
        if name != "_frozen" and getattr(self, "_frozen", False):
            raise RuntimeError(f"RealtimeDependencies is frozen; cannot set {name!r} after startup")
        object.__setattr__(self, name, value)
