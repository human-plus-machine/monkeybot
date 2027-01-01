from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from monkeybot.core.types.types_tools import ToolDef


def normalize_catalog_mcp_names(names: Sequence[str] | None) -> tuple[str, ...]:
    return tuple(sorted({n.strip() for n in (names or ()) if n and str(n).strip()}))


@dataclass(frozen=True)
class MCPSkillFile:
    path: str
    uri: str
    mime_type: str = "text/markdown"
    size: int | None = None
    digest: str | None = None


@dataclass(frozen=True)
class MCPSkillEntry:
    server: str
    uri: str
    name: str
    description: str
    files: tuple[MCPSkillFile, ...] = ()


@dataclass(frozen=True)
class MCPCatalogApplyResult:
    reconnected: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


class MCPClientPort(Protocol):
    async def connect(
        self,
        name: str,
        command: str,
        args: list[str],
        env: dict[str, str],
    ) -> list[ToolDef]: ...

    async def connect_streamable_http(
        self,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        auth: object | None = None,
    ) -> list[ToolDef]: ...

    async def disconnect(self, name: str) -> None: ...

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        args: Mapping[str, object],
        *,
        meta: Mapping[str, object] | None = None,
    ) -> str: ...

    def all_tools(self) -> list[ToolDef]: ...

    def all_skills(self) -> list[MCPSkillEntry]: ...

    def deferred_server_names(self) -> frozenset[str]: ...

    async def list_skills(self, server_name: str | None = None) -> list[dict[str, Any]]: ...

    async def read_skill(self, server_name: str, name_or_uri: str) -> dict[str, Any]: ...

    def catalog_names(self) -> list[str]: ...

    def known_server_names(self) -> list[str]: ...

    def is_connected(self, name: str) -> bool: ...

    def split_prefixed_tool(self, prefixed_name: str) -> tuple[str, str] | None: ...

    async def connect_from_catalog(self, name: str) -> list[ToolDef]: ...

    def status(self, name: str | None = None) -> list[dict[str, Any]] | dict[str, Any]: ...

    async def list_resources(self, server_name: str | None = None) -> list[dict[str, Any]]: ...

    async def read_resource(self, server_name: str, uri: str) -> dict[str, Any]: ...

    async def list_prompts(self, server_name: str | None = None) -> list[dict[str, Any]]: ...

    async def get_prompt(
        self,
        server_name: str,
        prompt_name: str,
        arguments: Mapping[str, str] | None = None,
    ) -> dict[str, Any]: ...

    async def load_from_config(
        self, path: Path, *, raise_on_error: bool = False, wait: bool = True
    ) -> None: ...

    async def wait_until_ready(self) -> None: ...

    def set_env_overlay(self, env: Mapping[str, str] | None) -> dict[str, str] | None: ...

    async def apply_catalog_diff(
        self,
        mcp_json_path: Path,
        *,
        raise_on_error: bool = False,
    ) -> MCPCatalogApplyResult: ...
