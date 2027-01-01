from __future__ import annotations

import os

import pytest

from monkeybot.core.config.snapshot import current_env
from testkit.gateway import open_gateway

_SIMPLE_SCRIPT = """\
- - type: text
    text: hello
  - type: done
"""


@pytest.mark.asyncio
async def test_open_gateway_scopes_layout_to_runtime_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = (
        "AGENT_MD",
        "MCP_CONFIG",
        "SKILLS_PATH",
        "MONKEYBOT_WORKSPACE_ROOT",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    async with open_gateway(script=_SIMPLE_SCRIPT) as gateway:
        root = gateway.agent_root.resolve()
        for key in keys:
            assert key not in os.environ
        assert current_env("AGENT_MD") == str(root / "monkeybot_config" / "AGENT.md")
        assert current_env("MCP_CONFIG") == str(root / "monkeybot_config" / "mcp.json")
        assert current_env("SKILLS_PATH") == str(root / "skills")
        assert current_env("MONKEYBOT_WORKSPACE_ROOT") == str(root / "workspace")

    for key in keys:
        assert key not in os.environ
