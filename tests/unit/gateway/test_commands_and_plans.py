"""T1-GW-09: Gateway HTTP routes for workspace plans, declarative slash commands, and template rendering."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from monkeybot.core.plans import PlanItem, PlanSummary
from monkeybot.gateway.sse.routes import render_command_prompt
from regression.t2.gateway.harness import error_code, listening, wait_turn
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
      question: pause
  - type: done
- - type: text
    text: done
  - type: done
"""


@pytest.mark.case("T1-GW-09")
def test_render_command_prompt_single_pass_literal() -> None:
    next_step = PlanItem(index=2, checked=False, text="Wire auth middleware", line_no=4)
    summary = PlanSummary(
        path=".monkeybot/plans/real.md",
        title="Real Plan",
        total=2,
        done=1,
        next_item=next_step,
        updated_at_ms=1000,
        items=(PlanItem(index=1, checked=True, text="Setup", line_no=3), next_step),
    )
    rendered = render_command_prompt(
        "Mode={{mode}} Plan={{active_plan_path}} Next={{active_plan_next_step}} Args={{args}}",
        args="{{active_plan_next_step}} {{active_plan_path}} \\1 $HOME",
        active_plan=summary,
        mode="agent",
    )
    assert rendered == (
        "Mode=agent Plan=.monkeybot/plans/real.md Next=Wire auth middleware "
        "Args={{active_plan_next_step}} {{active_plan_path}} \\1 $HOME"
    )


@pytest.mark.case("T1-GW-09")
async def test_commands_and_plans_gateway_endpoints() -> None:
    config: dict[str, Any] = {
        "modes": {
            "default": "plan",
            "definitions": [
                {
                    "name": "plan",
                    "description": "Planning mode",
                    "tools": "read_only",
                    "writable_paths": [".monkeybot/plans/**/*.md"],
                    "verification_gate": False,
                },
                {
                    "name": "agent",
                    "description": "Execution mode",
                },
            ],
        },
        "plans": {
            "enabled": True,
            "directory": ".monkeybot/plans",
            "inject_active_summary": True,
        },
        "commands": [
            {
                "name": "start-work",
                "description": "Execute active plan",
                "mode": "agent",
                "requires_active_plan": True,
                "prompt": "Run plan {{active_plan_path}} ({{args}})",
            },
            {
                "name": "review",
                "description": "Review workspace",
                "prompt": "Review {{args}}",
            },
        ],
    }

    async with open_gateway(script=_SIMPLE_SCRIPT, config=config) as gateway:
        cmds_resp = await gateway.client.get("/commands")
        assert cmds_resp.status_code == 200
        assert cmds_resp.json()["commands"] == [
            {
                "name": "start-work",
                "description": "Execute active plan",
                "mode": "agent",
                "requires_active_plan": True,
            },
            {
                "name": "review",
                "description": "Review workspace",
                "mode": None,
                "requires_active_plan": False,
            },
        ]

        await gateway.create_session("s1")
        mode_resp = await gateway.client.get("/sessions/s1/mode")
        assert mode_resp.status_code == 200
        assert mode_resp.json()["available_modes"][0]["writable_paths"] == [
            ".monkeybot/plans/**/*.md"
        ]

        # Unknown command -> 404 COMMAND_NOT_FOUND
        missing_cmd = await gateway.client.post("/sessions/s1/commands/unknown", json={})
        assert missing_cmd.status_code == 404
        assert error_code(missing_cmd) == "COMMAND_NOT_FOUND"

        # requires_active_plan with no plans -> 409 NO_ACTIVE_PLAN
        no_plan = await gateway.client.post("/sessions/s1/commands/start-work", json={})
        assert no_plan.status_code == 409
        assert error_code(no_plan) == "NO_ACTIVE_PLAN"

        # Create workspace plans + outside symlink escape test
        plans_dir = gateway.agent_root / "workspace" / ".monkeybot" / "plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan_a = plans_dir / "alpha.md"
        plan_a.write_text("# Alpha\n- [ ] Step 1\n", encoding="utf-8")
        outside = gateway.agent_root / "secret.md"
        outside.write_text("# Secret\n", encoding="utf-8")
        (plans_dir / "escape.md").symlink_to(outside)

        listed = await gateway.client.get("/sessions/s1/plans")
        assert listed.status_code == 200
        listed_body = listed.json()
        assert listed_body["enabled"] is True
        assert listed_body["active_plan_path"] == ".monkeybot/plans/alpha.md"
        assert [p["path"] for p in listed_body["plans"]] == [".monkeybot/plans/alpha.md"]
        assert listed_body["plans"][0]["total_items"] == 1
        assert listed_body["plans"][0]["completed_items"] == 0

        # Invalid/escaping paths -> 400 INVALID_PLAN_PATH; missing inside plans_dir -> 404 PLAN_NOT_FOUND
        for bad in ("../secret.md", "/abs.md", ".monkeybot/plans/escape.md"):
            bad_put = await gateway.client.put("/sessions/s1/plans/active", json={"path": bad})
            assert bad_put.status_code == 400
            assert error_code(bad_put) == "INVALID_PLAN_PATH"

        missing_put = await gateway.client.put(
            "/sessions/s1/plans/active", json={"path": ".monkeybot/plans/missing.md"}
        )
        assert missing_put.status_code == 404
        assert error_code(missing_put) == "PLAN_NOT_FOUND"

        pin = await gateway.client.put(
            "/sessions/s1/plans/active", json={"path": ".monkeybot/plans/alpha.md"}
        )
        assert pin.status_code == 200
        assert pin.json()["active_plan_path"] == ".monkeybot/plans/alpha.md"

        clear = await gateway.client.put("/sessions/s1/plans/active", json={"path": None})
        assert clear.status_code == 200
        assert (
            clear.json()["active_plan_path"] == ".monkeybot/plans/alpha.md"
        )  # auto-active fallback

        # Invoking start-work switches mode to agent + emits SessionModeChanged + runs turn
        async with listening(gateway, "s1") as reader:
            await reader.until("ActiveRequests")
            invoke = await gateway.client.post(
                "/sessions/s1/commands/start-work",
                json={"args": "focus on tests"},
            )
            assert invoke.status_code == 200
            assert invoke.json()["request_id"]
            frames = await reader.until("TurnComplete")
            mode_evts = [f for f in frames if f.get("type") == "SessionModeChanged"]
            assert len(mode_evts) == 1
            assert mode_evts[0]["previous_mode"] == "plan"
            assert mode_evts[0]["mode"] == "agent"
            assert mode_evts[0]["reason"] == "command:start-work"

    # Busy session returns 409 SESSION_BUSY on POST /commands/{name}
    async with open_gateway(script=_ASK_SCRIPT, config=config) as gateway:
        created = await gateway.client.post(
            "/sessions", json={"session_id": "s-busy", "mode": "agent"}
        )
        assert created.status_code == 201
        async with listening(gateway, "s-busy") as reader:
            await reader.until("ActiveRequests")
            r = await gateway.post_reply("s-busy", "r-busy", "ask me")
            assert r.status_code == 200
            asked = await reader.until("AskUserRequest")
            call_id = str(asked[-1]["tool_call_id"])

            busy_cmd = await gateway.client.post(
                "/sessions/s-busy/commands/review", json={"args": "all"}
            )
            assert busy_cmd.status_code == 409
            assert error_code(busy_cmd) == "SESSION_BUSY"

            ans = await gateway.client.post(
                f"/sessions/s-busy/ask-user/{call_id}", json={"answer": "ok"}
            )
            assert ans.status_code == 202
            await reader.until("TurnComplete")
            await wait_turn(gateway, "s-busy")


@pytest.mark.case("T1-GW-09")
async def test_workspace_plan_survives_gateway_restart_and_resumes_next_step(
    tmp_path: Path,
) -> None:
    shared_ws = tmp_path / "shared_workspace"
    plans_dir = shared_ws / ".monkeybot" / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "resume.md").write_text(
        "# Auth Work\n- [x] Done setup\n- [ ] Wire auth middleware\n",
        encoding="utf-8",
    )
    config: dict[str, Any] = {
        "modes": {
            "default": "plan",
            "definitions": [
                {"name": "plan", "tools": "read_only", "verification_gate": False},
                {"name": "agent", "verification_gate": False},
            ],
        },
        "plans": {"enabled": True, "directory": ".monkeybot/plans"},
        "commands": [
            {
                "name": "resume-step",
                "description": "Resume first unchecked task",
                "mode": "agent",
                "requires_active_plan": True,
                "prompt": "Resume {{active_plan_path}} next={{active_plan_next_step}}",
            }
        ],
    }
    env = {"MONKEYBOT_WORKSPACE_ROOT_OVERRIDE": str(shared_ws)}

    async with open_gateway(script=_SIMPLE_SCRIPT, config=config, env=env) as gw1:
        await gw1.create_session("s-before")
        r1 = await gw1.client.get("/sessions/s-before/plans")
        assert r1.status_code == 200
        assert r1.json()["active_plan_path"] == ".monkeybot/plans/resume.md"

    # Simulate gateway restart against the same workspace and a fresh session
    async with open_gateway(script=_SIMPLE_SCRIPT, config=config, env=env) as gw2:
        await gw2.create_session("s-after")
        r2 = await gw2.client.get("/sessions/s-after/plans")
        assert r2.status_code == 200
        body = r2.json()
        assert body["active_plan_path"] == ".monkeybot/plans/resume.md"
        assert body["plans"][0]["completed_items"] == 1
        assert body["plans"][0]["total_items"] == 2

        async with listening(gw2, "s-after") as reader:
            await reader.until("ActiveRequests")
            inv = await gw2.client.post("/sessions/s-after/commands/resume-step", json={})
            assert inv.status_code == 200
            await reader.until("TurnComplete")
            await wait_turn(gw2, "s-after")

        hist = await gw2.client.get("/api/chat-history/s-after")
        assert hist.status_code == 200
        user_msgs = [m for m in hist.json()["messages"] if m.get("role") == "user"]
        assert (
            user_msgs[-1]["text"] == "Resume .monkeybot/plans/resume.md next=Wire auth middleware"
        )


@pytest.mark.case("T1-GW-09")
async def test_session_plans_use_session_workspace_root_when_set(tmp_path: Path) -> None:
    default_ws = tmp_path / "home_workspace"
    (default_ws / ".monkeybot" / "plans").mkdir(parents=True)
    (default_ws / ".monkeybot" / "plans" / "stale-home.md").write_text(
        "# Stale Home Plan\n- [x] Done\n",
        encoding="utf-8",
    )
    project_ws = tmp_path / "project_workspace"
    (project_ws / ".monkeybot" / "plans").mkdir(parents=True)
    (project_ws / ".monkeybot" / "plans" / "project-feature.md").write_text(
        "# Project Feature\n- [ ] Build it\n",
        encoding="utf-8",
    )
    config: dict[str, Any] = {
        "modes": {
            "default": "plan",
            "definitions": [{"name": "plan", "tools": "read_only", "verification_gate": False}],
        },
        "plans": {"enabled": True, "directory": ".monkeybot/plans"},
    }
    env = {"MONKEYBOT_WORKSPACE_ROOT_OVERRIDE": str(default_ws)}

    async with open_gateway(script=_SIMPLE_SCRIPT, config=config, env=env) as gateway:
        created = await gateway.client.post(
            "/sessions",
            json={"session_id": "s-proj", "mode": "plan", "workspace_root": str(project_ws)},
        )
        assert created.status_code == 201
        listed = await gateway.client.get("/sessions/s-proj/plans")
        assert listed.status_code == 200
        body = listed.json()
        assert [p["path"] for p in body["plans"]] == [".monkeybot/plans/project-feature.md"]

        pinned = await gateway.client.put(
            "/sessions/s-proj/plans/active",
            json={"path": ".monkeybot/plans/project-feature.md"},
        )
        assert pinned.status_code == 200
        assert pinned.json()["active_plan_path"] == ".monkeybot/plans/project-feature.md"


@pytest.mark.case("T1-GW-09")
async def test_aged_session_with_expired_attachment_and_plan_append_completes_turn(
    tmp_path: Path,
) -> None:
    import json
    import time

    default_ws = tmp_path / "home_ws"
    (default_ws / ".monkeybot" / "plans").mkdir(parents=True)
    (default_ws / ".monkeybot" / "plans" / "stale-home.md").write_text(
        "# Stale Home Plan\n- [x] Done\n",
        encoding="utf-8",
    )
    project_ws = tmp_path / "project_ws"
    project_ws.mkdir(parents=True)
    plan_addendum = tmp_path / "plan-mode.md"
    plan_addendum.write_text("# Plan Mode Protocol\nReframe and sharpen.\n", encoding="utf-8")

    two_turn_script = """\
- - type: text
    text: first turn ok
  - type: done
- - type: text
    text: second turn plan ok
  - type: done
"""
    config: dict[str, Any] = {
        "modes": {
            "default": "agent",
            "definitions": [
                {"name": "agent", "verification_gate": False},
                {
                    "name": "plan",
                    "prompt_append_file": str(plan_addendum),
                    "tools": "read_only",
                    "writable_paths": [".monkeybot/plans/*.md"],
                    "verification_gate": False,
                },
            ],
        },
        "plans": {"enabled": True, "directory": ".monkeybot/plans"},
    }
    env = {
        "MONKEYBOT_WORKSPACE_ROOT_OVERRIDE": str(default_ws),
        "ATTACHMENTS_ENABLED": "true",
        "ATTACHMENT_TTL_HOURS": "1",
    }

    async with open_gateway(script=two_turn_script, config=config, env=env) as gateway:
        created = await gateway.client.post(
            "/sessions",
            json={"session_id": "s-aged", "mode": "agent", "workspace_root": str(project_ws)},
        )
        assert created.status_code == 201

        uploaded = await gateway.client.post(
            "/sessions/s-aged/attachments",
            files={"file": ("notes.txt", b"old screenshot notes", "text/plain")},
        )
        assert uploaded.status_code == 201
        att_id = uploaded.json()["attachment_id"]

        async with listening(gateway, "s-aged") as reader:
            await reader.until("ActiveRequests")
            r1 = await gateway.client.post(
                "/sessions/s-aged/reply",
                json={
                    "request_id": "req-aged-1",
                    "message": "check this file",
                    "attachments": [
                        {
                            "attachment_id": att_id,
                            "mime_type": "text/plain",
                            "filename": "notes.txt",
                        }
                    ],
                },
            )
            assert r1.status_code == 200
            frames1 = await reader.until("TurnComplete")
            assert not any(f.get("type") == "Error" for f in frames1)
            await wait_turn(gateway, "s-aged")

        meta_matches = list(default_ws.rglob(f"{att_id}.json"))
        assert len(meta_matches) == 1
        meta_path = meta_matches[0]
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["created_at_ms"] = int(time.time() * 1000) - (72 * 3600 * 1000)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        switched = await gateway.client.put(
            "/sessions/s-aged/mode",
            json={"mode": "plan", "reason": "user"},
        )
        assert switched.status_code == 200

        plans = await gateway.client.get("/sessions/s-aged/plans")
        assert plans.status_code == 200
        assert plans.json()["plans"] == []

        async with listening(gateway, "s-aged") as reader:
            await reader.until("ActiveRequests")
            r2 = await gateway.post_reply("s-aged", "req-aged-2", "plan the next feature")
            assert r2.status_code == 200
            frames2 = await reader.until("TurnComplete")
            assert not any(f.get("type") == "Error" for f in frames2)
            assert any(
                f.get("type") == "AssistantDelta" and "second turn plan ok" in str(f.get("delta"))
                for f in frames2
            )
            await wait_turn(gateway, "s-aged")
