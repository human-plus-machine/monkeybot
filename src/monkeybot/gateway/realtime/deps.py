from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from typing import Any, Protocol

from monkeybot.core.attachments.store import AttachmentStore
from monkeybot.core.config.runtime_env import REALTIME_MODEL_DIFF_KEY
from monkeybot.core.config.settings import SubagentConfig, normalize_model_provider
from monkeybot.core.config.snapshot import ConfigDiff, current_env, get_config_store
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

_REALTIME_PROVIDER_RELOAD_KEYS = frozenset(
    {
        REALTIME_MODEL_DIFF_KEY,
        "MODEL_PROVIDER",
        "GEMINI_API_KEY",
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_AI_PROJECT_ID",
        "VERTEX_AI_LOCATION",
    }
)


class LivePolicySlicesProtocol(Protocol):
    @property
    def inspectors(self) -> list[ToolInspector]: ...
    @property
    def hook_manager(self) -> HookManager | None: ...
    @property
    def web_search_tool(self) -> Any | None: ...
    @property
    def run_command_allowed_commands(self) -> list[str] | None: ...
    @property
    def run_command_allowed_path_prefixes(self) -> list[str] | None: ...
    @property
    def subagent_registry(self) -> dict[str, SubagentConfig]: ...
    @property
    def computer_tools(self) -> list[Any]: ...
    @property
    def computer_approvals_persist(self) -> Callable[[str, str], bool] | None: ...
    @property
    def grants_persist(self) -> Callable[..., bool] | None: ...
    @property
    def verdict_mailbox(self) -> VerdictMailbox | None: ...


@dataclass(frozen=True, slots=True)
class LivePolicySlices:
    inspectors: list[ToolInspector] = field(default_factory=list)
    hook_manager: HookManager | None = None
    web_search_tool: Any | None = None
    run_command_allowed_commands: list[str] | None = None
    run_command_allowed_path_prefixes: list[str] | None = None
    subagent_registry: dict[str, SubagentConfig] = field(default_factory=dict)
    computer_tools: list[Any] = field(default_factory=list)
    computer_approvals_persist: Callable[[str, str], bool] | None = None
    grants_persist: Callable[..., bool] | None = None
    verdict_mailbox: VerdictMailbox | None = None


@dataclass
class RealtimeDependencies:
    mcp: MCPClientPort | None = None
    memory: MemorySubsystem | None = None
    realtime_provider: RealtimeProvider | None = None
    storage: StorageBackend | None = None
    attachment_store: AttachmentStore | None = None
    loops_registry: LoopsToolRegistry = field(default_factory=LoopsToolRegistry)
    live_slices: LivePolicySlices = field(default_factory=LivePolicySlices)
    _frozen: bool = field(default=False, repr=False)

    def freeze(self) -> None:
        object.__setattr__(self, "_frozen", True)

    _RELOADABLE_SLICES = tuple(f.name for f in fields(LivePolicySlices))

    @property
    def inspectors(self) -> list[ToolInspector]:
        return self.live_slices.inspectors

    @inspectors.setter
    def inspectors(self, value: list[ToolInspector]) -> None:
        self.__setattr__("inspectors", value)

    @property
    def hook_manager(self) -> HookManager | None:
        return self.live_slices.hook_manager

    @hook_manager.setter
    def hook_manager(self, value: HookManager | None) -> None:
        self.__setattr__("hook_manager", value)

    @property
    def web_search_tool(self) -> Any | None:
        return self.live_slices.web_search_tool

    @web_search_tool.setter
    def web_search_tool(self, value: Any | None) -> None:
        self.__setattr__("web_search_tool", value)

    @property
    def run_command_allowed_commands(self) -> list[str] | None:
        return self.live_slices.run_command_allowed_commands

    @run_command_allowed_commands.setter
    def run_command_allowed_commands(self, value: list[str] | None) -> None:
        self.__setattr__("run_command_allowed_commands", value)

    @property
    def run_command_allowed_path_prefixes(self) -> list[str] | None:
        return self.live_slices.run_command_allowed_path_prefixes

    @run_command_allowed_path_prefixes.setter
    def run_command_allowed_path_prefixes(self, value: list[str] | None) -> None:
        self.__setattr__("run_command_allowed_path_prefixes", value)

    @property
    def subagent_registry(self) -> dict[str, SubagentConfig]:
        return self.live_slices.subagent_registry

    @subagent_registry.setter
    def subagent_registry(self, value: dict[str, SubagentConfig]) -> None:
        self.__setattr__("subagent_registry", value)

    @property
    def computer_tools(self) -> list[Any]:
        return self.live_slices.computer_tools

    @computer_tools.setter
    def computer_tools(self, value: list[Any]) -> None:
        self.__setattr__("computer_tools", value)

    @property
    def computer_approvals_persist(self) -> Callable[[str, str], bool] | None:
        return self.live_slices.computer_approvals_persist

    @computer_approvals_persist.setter
    def computer_approvals_persist(self, value: Callable[[str, str], bool] | None) -> None:
        self.__setattr__("computer_approvals_persist", value)

    @property
    def grants_persist(self) -> Callable[..., bool] | None:
        return self.live_slices.grants_persist

    @grants_persist.setter
    def grants_persist(self, value: Callable[..., bool] | None) -> None:
        self.__setattr__("grants_persist", value)

    @property
    def verdict_mailbox(self) -> VerdictMailbox | None:
        return self.live_slices.verdict_mailbox

    @verdict_mailbox.setter
    def verdict_mailbox(self, value: VerdictMailbox | None) -> None:
        self.__setattr__("verdict_mailbox", value)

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

    def sync_live_slices(self, source: Any, *, diff: ConfigDiff | None = None) -> None:
        values: dict[str, Any] = {}
        for name in self._RELOADABLE_SLICES:
            value = getattr(source, name)
            if isinstance(value, list):
                value = list(value)
            elif isinstance(value, dict):
                value = dict(value)
            values[name] = value
        new_slices = LivePolicySlices(**values)
        object.__setattr__(self, "live_slices", new_slices)
        if diff is None or bool(diff.changed_env_keys & _REALTIME_PROVIDER_RELOAD_KEYS):
            self.bind_realtime_provider()

    def __setattr__(self, name: str, value: Any) -> None:
        if name != "_frozen" and getattr(self, "_frozen", False):
            raise RuntimeError(f"RealtimeDependencies is frozen; cannot set {name!r} after startup")
        if name in self._RELOADABLE_SLICES:
            object.__setattr__(self, "live_slices", replace(self.live_slices, **{name: value}))
            return
        object.__setattr__(self, name, value)
