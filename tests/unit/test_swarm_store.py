from __future__ import annotations

import pytest

from monkeybot.core.persistence.sqlite import TaskReentrantLock, apply_schema, open_connection
from monkeybot.core.persistence.thread_summary import is_hidden_thread_id, reserved_thread_id_error
from monkeybot.core.swarm.models import (
    SwarmValidationError,
    is_done_message,
    is_stall_message,
    member_matches_mention,
    parse_mentions,
    validate_channel_name,
    validate_member_name,
)
from monkeybot.core.swarm.store import SQLiteSwarmStore


def test_name_and_mention_validation() -> None:
    assert validate_member_name("parser") == "parser"
    assert validate_member_name("auth-dev_1") == "auth-dev_1"
    for bad in ("all", "coordinator", "coordinator-2", "BadCaps", ""):
        with pytest.raises(SwarmValidationError):
            validate_member_name(bad)

    assert validate_channel_name("#auth") == "auth"
    with pytest.raises(SwarmValidationError):
        validate_channel_name("main")

    assert member_matches_mention("worker-1", "worker") is True
    assert member_matches_mention("worker-2", "worker") is True
    assert member_matches_mention("worker-1", "worker-2") is False
    assert member_matches_mention("parser", "all") is True

    mentions, channels = parse_mentions("Hey @auth-dev and @#billing check `@ignored`")
    assert mentions == ("auth-dev",)
    assert channels == ("billing",)

    with pytest.raises(SwarmValidationError):
        parse_mentions("ping @#main please")

    assert is_done_message("[done] finished") is True
    assert is_done_message("@coordinator [done] wrote file") is True
    assert (
        is_done_message("@editor-roles execute brief then post `@coordinator [done] ...`") is False
    )
    assert is_done_message("@editor-roles do not post [done] yet") is False
    assert is_stall_message("@editor-roles [stall] #4 is for you.") is True
    assert is_done_message("@editor-roles [stall] #4 is for you.") is False


def test_swarm_thread_prefix_is_hidden() -> None:
    assert is_hidden_thread_id("swarm:sw_123:parser") is True
    assert reserved_thread_id_error("swarm:sw_123:parser") is not None


@pytest.mark.asyncio
async def test_sqlite_swarm_store_roundtrip() -> None:
    conn = await open_connection("sqlite:///:memory:")
    try:
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        swarm = await store.create_swarm(
            swarm_id="sw_test", coordinator_session_id="coord-1", title="Test Swarm"
        )
        assert swarm.title == "Test Swarm"
        channels = await store.list_channels("sw_test")
        assert [c.name for c in channels] == ["main"]

        await store.create_channel(swarm_id="sw_test", name="auth", topic="Auth work")
        await store.add_member(
            swarm_id="sw_test",
            name="coordinator",
            session_id="coord-1",
            role="coordinator",
            state="working",
        )
        await store.add_member(
            swarm_id="sw_test",
            name="auth-dev",
            session_id="swarm:sw_test:auth-dev",
            role="worker",
            channels=("main", "auth"),
        )
        await store.add_member(
            swarm_id="sw_test",
            name="ui-dev",
            session_id="swarm:sw_test:ui-dev",
            role="worker",
            channels=("main",),
        )

        m1 = await store.append_message(
            swarm_id="sw_test",
            channel="main",
            sender="coordinator",
            text="@all start",
            mentions=("all",),
            channel_mentions=(),
            is_done=False,
            is_stall=False,
        )
        m2 = await store.append_message(
            swarm_id="sw_test",
            channel="auth",
            sender="auth-dev",
            text="@coordinator [done] auth fixed",
            mentions=("coordinator",),
            channel_mentions=(),
            is_done=True,
            is_stall=False,
        )
        assert (m1.seq, m2.seq) == (1, 2)

        ui_msgs = await store.read_messages(
            "sw_test", since=0, visible_channels=("main",), limit=50
        )
        assert [m.seq for m in ui_msgs] == [1]

        all_msgs = await store.read_messages("sw_test", since=0, channel="*", limit=50)
        assert [m.seq for m in all_msgs] == [1, 2]

        stopped_count = await store.mark_live_members_stopped()
        assert stopped_count == 3
        member = await store.get_member("sw_test", "auth-dev")
        assert member is not None and member.state == "stopped"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_sqlite_swarm_additive_migration_and_agent_fields() -> None:
    conn = await open_connection("sqlite:///:memory:")
    try:
        await conn.execute(
            """CREATE TABLE swarms (
                swarm_id TEXT PRIMARY KEY,
                coordinator_session_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                llm_narrator_enabled INTEGER NOT NULL DEFAULT 0,
                llm_monitor_enabled INTEGER NOT NULL DEFAULT 0,
                created_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL
            )"""
        )
        await conn.execute(
            """CREATE TABLE swarm_members (
                swarm_id TEXT NOT NULL,
                name TEXT NOT NULL,
                session_id TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL DEFAULT 'worker',
                added_by TEXT NOT NULL DEFAULT 'coordinator',
                model_provider TEXT,
                model_name TEXT,
                workspace_mode TEXT NOT NULL DEFAULT 'inherit',
                workspace_path TEXT,
                worktree_branch TEXT,
                state TEXT NOT NULL DEFAULT 'waiting',
                channels_json TEXT NOT NULL DEFAULT '["main"]',
                parked_since INTEGER NOT NULL DEFAULT 0,
                parked_mentions_only INTEGER NOT NULL DEFAULT 1,
                last_read_seq INTEGER NOT NULL DEFAULT 0,
                last_post_seq INTEGER NOT NULL DEFAULT 0,
                last_post_at_ms INTEGER,
                quota_error TEXT,
                created_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                PRIMARY KEY (swarm_id, name)
            )"""
        )
        await conn.commit()
        await apply_schema(conn)
        store = SQLiteSwarmStore(conn, lock=TaskReentrantLock())
        swarm = await store.create_swarm(
            swarm_id="sw_mig",
            coordinator_session_id="coord-mig",
            title="Migrated",
            allowed_agents=["coding-agent:codex", "reviewer"],
        )
        assert swarm.allowed_agents == ("coding-agent:codex", "reviewer")
        fetched_swarm = await store.get_swarm("sw_mig")
        assert fetched_swarm is not None
        assert fetched_swarm.allowed_agents == ("coding-agent:codex", "reviewer")

        member = await store.add_member(
            swarm_id="sw_mig",
            name="coder",
            session_id="swarm:sw_mig:coder",
            agent_kind="coding-agent",
            agent_id="coding-agent:codex",
            agent_label="Codex",
            model_provider="codex",
            model_name="gpt-5-codex",
            thinking_level="high",
        )
        assert member.agent_kind == "coding-agent"
        assert member.agent_id == "coding-agent:codex"
        assert member.agent_label == "Codex"
        assert member.thinking_level == "high"

        updated = await store.set_member_model(
            "sw_mig",
            "coder",
            model_provider="codex",
            model_name="gpt-5.1-codex",
            thinking_level="medium",
            update_thinking_level=True,
        )
        assert updated is not None
        assert updated.model_name == "gpt-5.1-codex"
        assert updated.thinking_level == "medium"

        updated_swarm = await store.update_swarm(
            "sw_mig",
            allowed_agents=None,
            update_allowed_agents=True,
        )
        assert updated_swarm is not None
        assert updated_swarm.allowed_agents is None
    finally:
        await conn.close()
