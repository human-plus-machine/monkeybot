from __future__ import annotations

import os
from pathlib import Path

import pytest

from monkeybot.core.tools.sandbox_session import SandboxConfig, SandboxSession

_LIVE_URL = os.environ.get("OPENSANDBOX_LIVE_URL", "").strip()


@pytest.mark.skipif(not _LIVE_URL, reason="OPENSANDBOX_LIVE_URL not set")
@pytest.mark.asyncio
async def test_opensandbox_live_foreground_background_and_renew(tmp_path: Path) -> None:
    pytest.importorskip("opensandbox")
    from monkeybot.core.tools.sandbox_executor import SandboxExecutor

    cfg = SandboxConfig(
        enabled=True,
        server_url=_LIVE_URL,
        api_key=os.environ.get("OPENSANDBOX_API_KEY", ""),
        image=os.environ.get("OPENSANDBOX_IMAGE", "ubuntu:24.04"),
        ttl_seconds=300,
    )
    session = SandboxSession(cfg, tmp_path)
    executor = SandboxExecutor(cfg, tmp_path, session=session)
    try:
        fg = await executor.execute("sh", ["-c", "echo ok"], timeout=30)
        assert fg.exit_code == 0
        assert "ok" in fg.stdout
        bg = await executor.start_background("sh", ["-c", "sleep 2; echo done"], timeout=30)
        status = await session.status(str(bg.remote_id))
        assert status is not None
        await session._renew_once()
        await session.interrupt(str(bg.remote_id))
    finally:
        await executor.aclose()
