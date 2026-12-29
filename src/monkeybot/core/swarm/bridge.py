from __future__ import annotations

from typing import Any

import httpx

from monkeybot.core.swarm.models import SwarmPermissionError, SwarmValidationError


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        return response.text.strip() or f"Swarm host bridge returned HTTP {response.status_code}."
    if isinstance(payload, dict):
        for key in ("error", "message", "detail"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return response.text.strip() or f"Swarm host bridge returned HTTP {response.status_code}."


class SwarmBridgeClient:
    def __init__(self, base_url: str, token: str, *, timeout_s: float = 15.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=timeout_s,
        )

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        detail = _extract_error_message(response)
        if response.status_code == 403:
            raise SwarmPermissionError(detail)
        raise SwarmValidationError(detail)

    async def list_agents(
        self,
        *,
        workspace_id: str | None = None,
        exclude_agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {}
        if workspace_id:
            params["workspace_id"] = workspace_id
        if exclude_agent_id:
            params["exclude_agent_id"] = exclude_agent_id
        try:
            response = await self._client.get("/agents", params=params)
        except httpx.HTTPError as exc:
            raise SwarmValidationError(f"Swarm host bridge unreachable: {exc}") from exc
        self._raise_for_status(response)
        data = response.json()
        agents = data.get("agents") if isinstance(data, dict) else None
        if not isinstance(agents, list):
            return []
        return [item for item in agents if isinstance(item, dict)]

    async def resolve_agent(
        self,
        *,
        agent_id: str,
        workspace_id: str | None = None,
        model: str | None = None,
        thinking_level: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"agent_id": agent_id}
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        if model is not None:
            body["model"] = model
        if thinking_level is not None:
            body["thinking_level"] = thinking_level
        if cwd is not None:
            body["cwd"] = cwd
        try:
            response = await self._client.post("/resolve", json=body)
        except httpx.HTTPError as exc:
            raise SwarmValidationError(f"Swarm host bridge unreachable: {exc}") from exc
        self._raise_for_status(response)
        data = response.json()
        if not isinstance(data, dict):
            raise SwarmValidationError("Invalid response from swarm host bridge.")
        return data

    async def wake_member(self, payload: dict[str, Any]) -> None:
        try:
            response = await self._client.post("/wake", json=payload)
        except httpx.HTTPError as exc:
            raise SwarmValidationError(f"Swarm host bridge unreachable: {exc}") from exc
        self._raise_for_status(response)

    async def cancel_member(
        self,
        *,
        swarm_id: str,
        member_name: str,
        kill: bool = False,
    ) -> None:
        try:
            response = await self._client.post(
                "/cancel",
                json={
                    "swarm_id": swarm_id,
                    "member_name": member_name,
                    "kill": kill,
                },
            )
        except httpx.HTTPError as exc:
            raise SwarmValidationError(f"Swarm host bridge unreachable: {exc}") from exc
        self._raise_for_status(response)

    async def close(self) -> None:
        await self._client.aclose()
