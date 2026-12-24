"""MCP Skills Extension (``io.modelcontextprotocol/skills``, SEP-2640) client helpers.

Parses ``skills/list`` and ``skills/get`` manifests, checks server capability
negotiation, and verifies SHA-256 digests when reading skill files via
``resources/read``.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter

from monkeybot.core.mcp.ports_mcp import MCPSkillEntry, MCPSkillFile

logger = logging.getLogger(__name__)

MCP_SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"


class _SkillsListParams(BaseModel):
    model_config = ConfigDict(extra="allow")


class _SkillsGetParams(BaseModel):
    uri: str


class _RawExtensionResult(BaseModel):
    model_config = ConfigDict(extra="allow")


_RAW_DICT_ADAPTER: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])


def server_supports_skills(server_capabilities: Any) -> bool:
    """True when ``server_capabilities`` advertises ``io.modelcontextprotocol/skills``."""
    if server_capabilities is None:
        return False
    extensions = getattr(server_capabilities, "extensions", None)
    if isinstance(extensions, Mapping):
        return MCP_SKILLS_EXTENSION_ID in extensions
    if isinstance(server_capabilities, Mapping):
        raw_ext = server_capabilities.get("extensions")
        return isinstance(raw_ext, Mapping) and MCP_SKILLS_EXTENSION_ID in raw_ext
    return False


def _parse_skill_file(raw: Any) -> MCPSkillFile | None:
    if not isinstance(raw, Mapping):
        return None
    path = raw.get("path")
    uri = raw.get("uri")
    if not isinstance(path, str) or not path.strip():
        return None
    if not isinstance(uri, str) or not uri.strip():
        return None
    mime = raw.get("mimeType") or raw.get("mime_type") or "text/markdown"
    size_raw = raw.get("size")
    size = int(size_raw) if isinstance(size_raw, int) and size_raw >= 0 else None
    digest_raw = raw.get("digest")
    digest = str(digest_raw).strip() if isinstance(digest_raw, str) and digest_raw.strip() else None
    return MCPSkillFile(
        path=path.strip(),
        uri=uri.strip(),
        mime_type=str(mime),
        size=size,
        digest=digest,
    )


def parse_skill_entry(server_name: str, raw: Any) -> MCPSkillEntry | None:
    """Parse one skill entry from a ``skills/list`` or ``skills/get`` response."""
    if not isinstance(raw, Mapping):
        return None
    name = raw.get("name")
    uri = raw.get("uri")
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(uri, str) or not uri.strip():
        return None
    desc_raw = raw.get("description")
    description = str(desc_raw).strip() if isinstance(desc_raw, str) else ""
    files_raw = raw.get("files")
    files: list[MCPSkillFile] = []
    if isinstance(files_raw, list):
        for item in files_raw:
            parsed = _parse_skill_file(item)
            if parsed is not None:
                files.append(parsed)
    return MCPSkillEntry(
        server=server_name,
        uri=uri.strip(),
        name=name.strip(),
        description=description,
        files=tuple(files),
    )


def parse_skills_list_response(server_name: str, payload: Any) -> list[MCPSkillEntry]:
    """Parse ``skills/list`` payload into deterministically sorted :class:`MCPSkillEntry` rows."""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(payload, Mapping):
        return []
    raw_skills = payload.get("skills")
    if not isinstance(raw_skills, list):
        return []
    entries: list[MCPSkillEntry] = []
    for item in raw_skills:
        parsed = parse_skill_entry(server_name, item)
        if parsed is not None:
            entries.append(parsed)
    entries.sort(key=lambda s: (s.name, s.uri))
    return entries


def parse_skills_get_response(server_name: str, payload: Any) -> MCPSkillEntry | None:
    """Parse ``skills/get`` payload into a single :class:`MCPSkillEntry`."""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(payload, Mapping):
        return None
    inner = payload.get("skill") if "skill" in payload else payload
    return parse_skill_entry(server_name, inner)


def verify_skill_digest(
    content: str | bytes,
    expected_digest: str | None,
    *,
    server_name: str,
    uri: str,
) -> None:
    """Validate ``sha256:<hex>`` digest when declared in the skill manifest.

    Raises ``ValueError`` on mismatch so callers can convert it to a diagnostic error.
    """
    if not expected_digest:
        return
    normalized = expected_digest.strip().lower()
    if not normalized.startswith("sha256:"):
        return
    expected_hex = normalized.removeprefix("sha256:")
    raw_bytes = content.encode("utf-8") if isinstance(content, str) else content
    actual_hex = hashlib.sha256(raw_bytes).hexdigest()
    if actual_hex != expected_hex:
        raise ValueError(
            f"MCP skill digest mismatch for {server_name}:{uri} "
            f"(expected sha256:{expected_hex[:12]}…, got sha256:{actual_hex[:12]}…)"
        )


def skill_entry_file(skill: MCPSkillEntry, rel_path: str = "SKILL.md") -> MCPSkillFile | None:
    """Return the manifest entry for ``rel_path`` (default ``SKILL.md``), or the first file."""
    target = rel_path.strip().lower()
    for f in skill.files:
        if f.path.strip().lower() == target:
            return f
    return skill.files[0] if skill.files else None


async def fetch_session_skills(session: Any, server_name: str) -> list[MCPSkillEntry]:
    """Call ``skills/list`` on a connected MCP session using ``io.modelcontextprotocol/skills``."""
    # Test doubles may expose a direct ``list_skills`` coroutine.
    direct = getattr(session, "list_skills", None)
    if callable(direct):
        raw = await direct()
        return parse_skills_list_response(server_name, raw)

    request_fn = getattr(session, "request", None)
    if callable(request_fn):
        from mcp import Method

        method = Method(
            name="skills/list",
            params_type=_SkillsListParams,
            result_type=_RawExtensionResult,
        )
        res = await request_fn(method, _SkillsListParams())
        return parse_skills_list_response(server_name, res)

    send_request = getattr(session, "send_request", None)
    if callable(send_request):
        from mcp import types

        req: Any = types.Request(method="skills/list", params={})
        raw = await send_request(req, _RAW_DICT_ADAPTER)
        return parse_skills_list_response(server_name, raw)

    return []


async def fetch_session_skill(session: Any, server_name: str, uri: str) -> MCPSkillEntry | None:
    """Call ``skills/get`` for one skill URI on a connected MCP session."""
    direct = getattr(session, "get_skill", None)
    if callable(direct):
        raw = await direct(uri)
        return parse_skills_get_response(server_name, raw)

    request_fn = getattr(session, "request", None)
    if callable(request_fn):
        from mcp import Method

        method = Method(
            name="skills/get",
            params_type=_SkillsGetParams,
            result_type=_RawExtensionResult,
        )
        res = await request_fn(method, _SkillsGetParams(uri=uri))
        return parse_skills_get_response(server_name, res)

    send_request = getattr(session, "send_request", None)
    if callable(send_request):
        from mcp import types

        req: Any = types.Request(method="skills/get", params={"uri": uri})
        raw = await send_request(req, _RAW_DICT_ADAPTER)
        return parse_skills_get_response(server_name, raw)

    return None


def serialize_skill_entry(skill: MCPSkillEntry) -> dict[str, Any]:
    """JSON-serializable summary of an MCP skill entry."""
    return {
        "server": skill.server,
        "name": skill.name,
        "description": skill.description,
        "uri": skill.uri,
        "files": [
            {
                "path": f.path,
                "uri": f.uri,
                "mimeType": f.mime_type,
                **({"size": f.size} if f.size is not None else {}),
                **({"digest": f.digest} if f.digest is not None else {}),
            }
            for f in skill.files
        ],
    }
