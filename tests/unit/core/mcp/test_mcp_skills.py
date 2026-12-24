"""Unit tests for Skills over MCP (``io.modelcontextprotocol/skills``) and ``deferTools``."""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from monkeybot.core.context import build_context
from monkeybot.core.llm.provider import ToolCall
from monkeybot.core.mcp.mcp_client import MCPClient, MCPDiagnosticError
from monkeybot.core.mcp.session_visibility import MCPSessionVisibility
from monkeybot.core.mcp.skills_ext import MCP_SKILLS_EXTENSION_ID, verify_skill_digest
from monkeybot.core.prompts.prompt import compose_system_prompt
from monkeybot.core.tools.core_tool_executor import CoreToolExecutor


def _sha256(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _make_fake_skills_session(
    *,
    skill_markdown: str = "---\nname: space-todos\ndescription: Manage space to-dos\n---\n# To-Dos\nUse space_todos_list.\n",
    digest_override: str | None = None,
) -> SimpleNamespace:
    digest = digest_override if digest_override is not None else _sha256(skill_markdown)
    caps = SimpleNamespace(
        tools=SimpleNamespace(),
        resources=SimpleNamespace(),
        prompts=None,
        extensions={MCP_SKILLS_EXTENSION_ID: {"directoryRead": False}},
    )
    tool = SimpleNamespace(
        name="space_todos_list",
        description="List open to-dos",
        input_schema={"type": "object", "properties": {"workspace_id": {"type": "string"}}},
    )

    async def _list_skills() -> dict[str, object]:
        return {
            "skills": [
                {
                    "uri": "skill://spaces/space-todos",
                    "name": "space-todos",
                    "description": "Manage space to-dos",
                    "files": [
                        {
                            "path": "SKILL.md",
                            "uri": "skill://spaces/space-todos/SKILL.md",
                            "mimeType": "text/markdown",
                            "size": len(skill_markdown.encode("utf-8")),
                            "digest": digest,
                        }
                    ],
                }
            ]
        }

    async def _read_resource(uri: str) -> SimpleNamespace:
        assert uri == "skill://spaces/space-todos/SKILL.md"
        return SimpleNamespace(
            contents=[
                SimpleNamespace(
                    uri=uri,
                    mime_type="text/markdown",
                    text=skill_markdown,
                )
            ]
        )

    return SimpleNamespace(
        server_capabilities=caps,
        initialize=AsyncMock(return_value=None),
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[tool])),
        list_skills=_list_skills,
        read_resource=AsyncMock(side_effect=_read_resource),
    )


def _stub_hooks(session: SimpleNamespace) -> SimpleNamespace:
    @asynccontextmanager
    async def _stdio_client(_params: object):
        yield (object(), object())

    @asynccontextmanager
    async def _client_session(_r: object, _w: object):
        yield session

    return SimpleNamespace(
        stdio_server_parameters=lambda cmd, args, env: (cmd, args, env),
        stdio_client=_stdio_client,
        client_session=_client_session,
    )


@pytest.mark.asyncio
async def test_mcp_skills_discovery_and_verified_read() -> None:
    session = _make_fake_skills_session()
    client = MCPClient(hooks=_stub_hooks(session))  # type: ignore[arg-type]
    await client.connect("spaces", "fake", [], {})

    skills = client.all_skills()
    assert len(skills) == 1
    assert skills[0].name == "space-todos"
    assert skills[0].server == "spaces"
    assert skills[0].uri == "skill://spaces/space-todos"

    listed = await client.list_skills("spaces")
    assert listed[0]["name"] == "space-todos"

    loaded = await client.read_skill("spaces", "space-todos")
    assert loaded["server"] == "spaces"
    assert loaded["uri"] == "skill://spaces/space-todos/SKILL.md"
    assert "space_todos_list" in loaded["text"]


@pytest.mark.asyncio
async def test_mcp_skill_digest_mismatch_is_rejected() -> None:
    session = _make_fake_skills_session(digest_override="sha256:" + "0" * 64)
    client = MCPClient(hooks=_stub_hooks(session))  # type: ignore[arg-type]
    await client.connect("spaces", "fake", [], {})

    with pytest.raises(MCPDiagnosticError, match="digest mismatch"):
        await client.read_skill("spaces", "space-todos")


def test_verify_skill_digest_accepts_matching_hash() -> None:
    verify_skill_digest("hello", _sha256("hello"), server_name="spaces", uri="skill://spaces/a")


@pytest.mark.asyncio
async def test_defer_tools_exposes_skills_and_unhides_on_skill_read(tmp_path: Path) -> None:
    agent_md = tmp_path / "AGENT.md"
    agent_md.write_text("You are a test agent.\n", encoding="utf-8")
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    mcp_json = tmp_path / "mcp.json"
    mcp_json.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "spaces": {
                        "enabled": True,
                        "autoConnect": True,
                        "deferTools": True,
                        "command": "fake",
                        "args": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    session = _make_fake_skills_session()
    client = MCPClient(hooks=_stub_hooks(session))  # type: ignore[arg-type]
    await client.load_from_config(mcp_json, raise_on_error=True, wait=True)

    assert client.is_connected("spaces")
    assert "spaces" in client.deferred_server_names()

    visibility = MCPSessionVisibility()
    ctx = await build_context(
        thread_id="t1",
        request_id="r1",
        agent_md_path=agent_md,
        memory=None,
        skills_path=skills_dir,
        mcp_client=client,
        user_id=None,
        parent_run_id=None,
        model="test-model",
        workspace_root=workspace,
        mcp_visibility=visibility,
    )

    # Skills appear in TurnContext and ## Skills prompt, while spaces__* tools stay hidden.
    assert any(s.name == "space-todos" and s.mcp_server == "spaces" for s in ctx.skills)
    assert visibility.is_hidden("spaces")
    assert not any(t.name.startswith("spaces__") for t in ctx.tools)
    prompt = compose_system_prompt(ctx)
    assert "- space-todos — Manage space to-dos" in prompt

    # Reading skills/space-todos/SKILL.md routes through MCP, verifies digest, and unhides spaces.
    executor = CoreToolExecutor(
        workspace_root=workspace,
        memory=None,
        skills_path=skills_dir,
        mcp=client,
    )
    res = await executor.execute(
        call=ToolCall(call_id="c1", name="read_file", args={"path": "skills/space-todos/SKILL.md"}),
        ctx=ctx,
    )
    assert res.error is None
    assert res.mcp_registry_mutated is True
    assert not visibility.is_hidden("spaces")
    payload = json.loads(res.blocks[0].text)  # type: ignore[attr-defined]
    assert payload["source"] == "mcp"
    assert payload["server"] == "spaces"
    assert "space_todos_list" in payload["content"]
    assert "now active" in payload["note"]

    # Re-building context on the next turn keeps spaces visible (seeded only once per session).
    ctx2 = await build_context(
        thread_id="t1",
        request_id="r2",
        agent_md_path=agent_md,
        memory=None,
        skills_path=skills_dir,
        mcp_client=client,
        user_id=None,
        parent_run_id=None,
        model="test-model",
        workspace_root=workspace,
        mcp_visibility=visibility,
    )
    assert not visibility.is_hidden("spaces")
    assert any(t.name == "spaces__space_todos_list" for t in ctx2.tools)

    # list_skills surfaces source="mcp" metadata.
    listed_res = await executor.execute(
        call=ToolCall(call_id="c2", name="list_skills", args={}),
        ctx=ctx2,
    )
    listed_payload = json.loads(listed_res.blocks[0].text)  # type: ignore[attr-defined]
    assert listed_payload["skills"][0]["source"] == "mcp"
    assert listed_payload["skills"][0]["server"] == "spaces"

    # enable_mcp also returns skills metadata alongside tools.
    enable_res = await executor.execute(
        call=ToolCall(call_id="c3", name="enable_mcp", args={"name": "spaces"}),
        ctx=ctx2,
    )
    enable_payload = json.loads(enable_res.blocks[0].text)  # type: ignore[attr-defined]
    assert enable_payload["ok"] is True
    assert enable_payload["skills"][0]["name"] == "space-todos"

    await client.disconnect_all()
