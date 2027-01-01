from typing import Any, Protocol

from monkeybot.core.llm.usage import UsageGranularity
from monkeybot.core.types.content_blocks import ContentBlock


class LoopPort(Protocol):
    async def start_turn(
        self,
        session_id: str,
        request_id: str,
        user_content: list[ContentBlock],
        *,
        provenance: str = "human",
    ) -> None: ...


class UsagePort(Protocol):
    async def session_usage(
        self,
        session_id: str,
        *,
        since: str | None,
    ) -> dict[str, Any]: ...

    async def agent_usage(
        self, *, since: str | None, bucket: UsageGranularity | None = None
    ) -> dict[str, Any]: ...
