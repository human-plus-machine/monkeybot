"""T1-GW-08: Session mode HTTP endpoints, SSE SessionModeChanged, idle gating, and unconfigured no-op."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from monkeybot.gateway.sse.app import gateway_runtime
from regression.t2.gateway.harness import FrameReader, error_code, listening, wait_turn
from testkit.gateway import open_gateway

_SIMPLE_SCRIPT = """\
- - type: text
    text: ok
  - type: done
"""

_ASK_SCRIPT = """\
- - type: tool_call
    call_id: ask1
    name: ask_user
    args:
      question: proceed?
  - type: done
- - type: text
    text: done
  - type: done
"""


def _write_mode_prompts(agent_root: Path) -> None:
    modes_dir = agent_root / "monkeybot_config" / "modes"
    modes_dir.mkdir(parents=True, exist_ok=True)
    (modes_dir / "plan.md").write_text("# Plan mode prompt\n", encoding="utf-8")


@pytest.mark.case("T1-GW-08")
async def test_session_mode_routes_unconfigured_noop() -> None:
    async with open_gateway(script=_SIMPLE_SCRIPT) as gateway:
        await gateway.create_session("s-nomodes")
        resp = await gateway.client.get("/sessions/s-nomodes/mode")
        assert resp.status_code == 200
        assert resp.json() == {"mode": None, "available_modes": []}

        bad_put = await gateway.client.put("/sessions/s-nomodes/mode", json={"mode": "plan"})
        assert bad_put.status_code == 400
        assert error_code(bad_put) == "INVALID_MODE"


@pytest.mark.case("T1-GW-08")
async def test_session_mode_get_put_create_reply_and_busy_gate() -> None:
    config: dict[str, Any] = {
        "modes": {
            "default": "agent",
            "definitions": [
                {"name": "agent", "description": "Full execution"},
                {
                    "name": "plan",
                    "description": "Read-only planning",
                    "agent_md": "./monkeybot_config/modes/plan.md",
                    "tools": "read_only",
                    "allow_task": False,
                    "verification_gate": False,
                },
            ],
        }
    }

    async with open_gateway(script=_SIMPLE_SCRIPT, config=config) as gateway:
        _write_mode_prompts(gateway.agent_root)

        # Bad mode on create rejected cleanly
        bad_create = await gateway.client.post(
            "/sessions", json={"session_id": "s-bad", "mode": "nope"}
        )
        assert bad_create.status_code == 400
        assert error_code(bad_create) == "INVALID_MODE"

        # Default mode resolved from config
        create_default = await gateway.client.post("/sessions", json={"session_id": "s-mode"})
        assert create_default.status_code == 201
        get_resp = await gateway.client.get("/sessions/s-mode/mode")
        assert get_resp.status_code == 200
        body = get_resp.json()
        assert body["mode"] == "agent"
        assert [m["name"] for m in body["available_modes"]] == ["agent", "plan"]
        assert body["available_modes"][1]["tools"] == "read_only"

        # Create with explicit mode
        create_plan = await gateway.client.post(
            "/sessions", json={"session_id": "s-explicit", "mode": "plan"}
        )
        assert create_plan.status_code == 201
        get_plan = await gateway.client.get("/sessions/s-explicit/mode")
        assert get_plan.status_code == 200
        assert get_plan.json()["mode"] == "plan"

        # Switch mode when idle publishes SessionModeChanged
        async with listening(gateway, "s-mode") as reader:
            await reader.until("ActiveRequests")
            put_resp = await gateway.client.put(
                "/sessions/s-mode/mode", json={"mode": "plan", "reason": "user"}
            )
            assert put_resp.status_code == 200
            assert put_resp.json()["mode"] == "plan"
            frames = await reader.until("SessionModeChanged")
            evt = frames[-1]
            assert evt["session_id"] == "s-mode"
            assert evt["previous_mode"] == "agent"
            assert evt["mode"] == "plan"
            assert evt["reason"] == "user"

            # Reply with optional mode switches atomically before running turn
            reply_resp = await gateway.client.post(
                "/sessions/s-mode/reply",
                json={"request_id": "r1", "message": "go", "mode": "agent"},
            )
            assert reply_resp.status_code == 200
            turn_frames = await reader.until("TurnComplete")
            mode_evts = [f for f in turn_frames if f.get("type") == "SessionModeChanged"]
            assert len(mode_evts) == 1
            assert mode_evts[0]["previous_mode"] == "plan"
            assert mode_evts[0]["mode"] == "agent"
            assert mode_evts[0]["reason"] == "reply"

        # Unknown mode returns 400
        unknown_put = await gateway.client.put("/sessions/s-mode/mode", json={"mode": "invalid"})
        assert unknown_put.status_code == 400
        assert error_code(unknown_put) == "INVALID_MODE"

    # Busy turn returns 409 SESSION_BUSY on PUT /mode
    async with open_gateway(script=_ASK_SCRIPT, config=config) as gateway:
        _write_mode_prompts(gateway.agent_root)
        await gateway.create_session("s-busy")
        async with listening(gateway, "s-busy") as reader:
            await reader.until("ActiveRequests")
            r = await gateway.post_reply("s-busy", "r-busy", "ask me")
            assert r.status_code == 200
            asked = await reader.until("AskUserRequest")
            call_id = str(asked[-1]["tool_call_id"])
            busy_put = await gateway.client.put("/sessions/s-busy/mode", json={"mode": "plan"})
            assert busy_put.status_code == 409
            assert error_code(busy_put) == "SESSION_BUSY"
            ans = await gateway.client.post(
                f"/sessions/s-busy/ask-user/{call_id}",
                json={"answer": "yes"},
            )
            assert ans.status_code == 202
            await reader.until("TurnComplete")
            await wait_turn(gateway, "s-busy")

        # Once idle, mode switch succeeds
        ok_put = await gateway.client.put("/sessions/s-busy/mode", json={"mode": "plan"})
        assert ok_put.status_code == 200
        assert ok_put.json()["mode"] == "plan"
