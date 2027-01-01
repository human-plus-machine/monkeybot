from __future__ import annotations

import os
from typing import Any

DEFAULT_IDENTIFIER = "aws.browser.v1"


def resolve_region() -> str:
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"


class AgentCoreAdmin:
    def __init__(self, region: str, identifier: str | None = None) -> None:
        self.region = region
        self.identifier = identifier or os.environ.get("AGENTCORE_BROWSER_ID", DEFAULT_IDENTIFIER)
        self._session_cm: Any = None
        self._client: Any = None

    def ensure_session(self) -> tuple[str, dict[str, str]]:
        if self._client is None:
            from bedrock_agentcore.tools.browser_client import browser_session

            self._session_cm = browser_session(self.region, identifier=self.identifier)
            self._client = self._session_cm.__enter__()
        return self._client.generate_ws_headers()

    def stop_session(self) -> None:
        if self._session_cm is None:
            return
        cm, self._session_cm, self._client = self._session_cm, None, None
        cm.__exit__(None, None, None)


def agentcore_backend_requested() -> bool:
    if (os.environ.get("BROWSER_BACKEND") or "").strip().lower() != "agentcore":
        return False
    ws = (os.environ.get("BU_CDP_WS") or "").strip()
    http = (os.environ.get("BU_CDP_URL") or "").strip()
    return not (ws or http)
