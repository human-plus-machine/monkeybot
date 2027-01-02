from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from monkeybot.core.types.types_tools import ToolDef

IDLE_INNER_TURNS = 10

_SERVER_ARG_TOOLS = frozenset(
    {
        "read_mcp_resource",
        "get_mcp_prompt",
        "list_mcp_resources",
        "list_mcp_prompts",
    }
)


def idle_note(servers: Sequence[str]) -> str:
    ordered = [name for name in servers if name]
    if not ordered:
        return ""
    if len(ordered) == 1:
        name = ordered[0]
        return (
            f"MCP server `{name}` was hidden because it went unused. "
            f"Call `enable_mcp` with name `{name}` to restore it."
        )
    names = ", ".join(f"`{name}`" for name in ordered)
    return (
        f"MCP servers {names} were hidden because they went unused. "
        "Call `enable_mcp` with each name to restore them."
    )


def advertised_servers(tools: Sequence[ToolDef], known_servers: Iterable[str]) -> set[str]:
    prefixes = sorted({name for name in known_servers if name}, key=len, reverse=True)
    found: set[str] = set()
    for tool in tools:
        for prefix in prefixes:
            if tool.name.startswith(f"{prefix}__"):
                found.add(prefix)
                break
    return found


def servers_used_by_calls(
    calls: Sequence[tuple[str, Mapping[str, object]]],
    known_servers: Iterable[str],
) -> set[str]:
    prefixes = sorted({name for name in known_servers if name}, key=len, reverse=True)
    used: set[str] = set()
    for name, args in calls:
        if name == "enable_mcp":
            target = args.get("name")
            if isinstance(target, str) and target:
                used.add(target)
            continue
        if name in _SERVER_ARG_TOOLS:
            target = args.get("server")
            if isinstance(target, str) and target:
                used.add(target)
            continue
        for prefix in prefixes:
            if name.startswith(f"{prefix}__"):
                used.add(prefix)
                break
    return used


@dataclass
class MCPSessionVisibility:
    hidden: set[str] = field(default_factory=set)
    _idle: dict[str, int] = field(default_factory=dict)
    _pending_note: str = ""
    _seeded_deferred: set[str] = field(default_factory=set)

    def apply_initial_deferred(self, servers: Iterable[str]) -> None:
        for name in servers:
            if not name or name in self._seeded_deferred:
                continue
            self._seeded_deferred.add(name)
            self.hidden.add(name)
            self._idle[name] = 0

    def idle_count(self, server: str) -> int:
        return self._idle.get(server, 0)

    def is_hidden(self, server: str) -> bool:
        return server in self.hidden

    def note_inner_turn(self, advertised: set[str], used: set[str]) -> None:
        for server in used:
            if server and server not in self.hidden:
                self._idle[server] = 0
        for server in advertised:
            if not server or server in used or server in self.hidden:
                continue
            self._idle[server] = self._idle.get(server, 0) + 1

    def record_use(self, server: str) -> None:
        if not server:
            return
        self._seeded_deferred.add(server)
        self._idle[server] = 0
        self.hidden.discard(server)

    def servers_due(self) -> list[str]:
        return sorted(
            name
            for name, count in self._idle.items()
            if count >= IDLE_INNER_TURNS and name not in self.hidden
        )

    def take_newly_idle(self) -> list[str]:
        newly = self.servers_due()
        for name in newly:
            self.hidden.add(name)
            self._idle[name] = 0
        return newly

    def queue_note(self, servers: Sequence[str]) -> None:
        note = idle_note(servers)
        if not note:
            return
        if self._pending_note:
            self._pending_note = f"{self._pending_note}\n{note}"
        else:
            self._pending_note = note

    def take_note(self) -> str:
        note = self._pending_note
        self._pending_note = ""
        return note

    def filter_tools(self, tools: Sequence[ToolDef], known_servers: Sequence[str]) -> list[ToolDef]:
        prefixes = sorted(
            {name for name in known_servers if name in self.hidden},
            key=len,
            reverse=True,
        )
        if not prefixes:
            return list(tools)
        return [
            tool
            for tool in tools
            if not any(tool.name.startswith(f"{prefix}__") for prefix in prefixes)
        ]
