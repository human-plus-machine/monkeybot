from __future__ import annotations

import os

import pytest
from browser_mcp import login

_CDP_URL = os.environ.get("SPACES_ELECTRON_CDP_URL", "").strip()


@pytest.mark.skipif(not _CDP_URL, reason="SPACES_ELECTRON_CDP_URL not set")
def test_electron_passkey_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSER_MCP_PASSKEY_ENABLED", "1")
    result = login._sealed_passkey(expected_origin=None)
    assert isinstance(result, dict)
    assert "loggedIn" in result
