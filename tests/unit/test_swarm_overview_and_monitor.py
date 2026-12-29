from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from monkeybot.core.persistence.sqlite import TaskReentrantLock, apply_schema, open_connection
from monkeybot.core.swarm.overview import swarm_files_dir
from monkeybot.core.swarm.runtime import SwarmRuntime
from monkeybot.core.swarm.store import SQLiteSwarmStore


@pytest.mark.asyncio
async def test_overview_deterministic_narrator_and_stall_monitor(tmp_path: Path) -> None:
    conn = await open_connection("sqlite:///:memory:")
    wakes: list[tuple[str, str]] = []

    async def wake(swarm: Any, member: Any, msg: str) -> None:
        del swarm
        wakes.append((member.name, msg))

    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        rt = SwarmRuntime(
            store=store,
            default_workspace_root=tmp_path,
            wake_session=wake,
            stall_tick_s=999.0,
        )
        swarm = await rt.ensure_swarm(
            coordinator_session_id="coord-s2",
            workspace_root=tmp_path,
            title="UI Upgrade",
        )
        await rt.update_plan(
            swarm.swarm_id,
            caller="coordinator",
            plan_raw={
                "goal": {"title": "Upgrade portal UI", "line": "Polish two screens."},
                "tasks": {"alpha": "Build header", "beta": "Check footer"},
                "threads": [
                    {
                        "id": "t-ui",
                        "title": "UI polish",
                        "goal": "Header and footer done.",
                        "tasks": ["alpha", "beta"],
                    }
                ],
            },
        )
        await rt.add_members(swarm.swarm_id, caller="coordinator", name="alpha", brief="Do header")
        await rt.add_members(swarm.swarm_id, caller="coordinator", name="beta", brief="Do footer")
        shot = tmp_path / "shot.png"
        shot.write_bytes(b"png")
        await rt.post_message(
            swarm.swarm_id,
            sender="alpha",
            text=f"@beta [done] Header updated\nScreenshot: {shot} | Header polish",
        )
        await store.set_member_state(swarm.swarm_id, "coordinator", "waiting")
        overview = await rt.get_overview(swarm.swarm_id)
        assert overview is not None
        assert overview["source"] == "deterministic"
        assert overview["goal"]["title"] == "Upgrade portal UI"
        assert len(overview["reel"]["frames"]) == 1

        await rt.run_stall_check_once(swarm.swarm_id)
        board = await rt.get_board_messages(swarm.swarm_id)
        assert any(m["is_stall"] and "@beta" in m["text"] for m in board)

        await rt.run_stall_check_once(swarm.swarm_id)
        board = await rt.get_board_messages(swarm.swarm_id)
        assert any(m["is_stall"] and "consider switching its model" in m["text"] for m in board)

        sdir = swarm_files_dir(tmp_path, swarm.swarm_id)
        (sdir / "view.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "headline": "Narrator summary",
                    "attention": [
                        {
                            "id": "a1",
                            "kind": "review",
                            "severity": "low",
                            "title": "Review header",
                            "actions": [
                                {"type": "board_post", "target": 1, "label": "Jump"},
                                {
                                    "type": "url",
                                    "target": "http://insecure.example",
                                    "label": "Bad",
                                },
                            ],
                        }
                    ],
                    "workstreams": [],
                    "threads": [],
                }
            ),
            encoding="utf-8",
        )
        merged = await rt.get_overview(swarm.swarm_id)
        assert merged is not None and merged["source"] == "narrator"
        assert len(merged["attention"][0]["actions"]) == 1
        assert merged["attention"][0]["actions"][0]["type"] == "board_post"

        await rt.post_message(swarm.swarm_id, sender="coordinator", text="[done] All complete")
        updated = await store.get_swarm(swarm.swarm_id)
        assert updated is not None and updated.status == "done"
        assert await rt.run_stall_check_once(swarm.swarm_id) is False
        await rt.shutdown()
    finally:
        await conn.close()
