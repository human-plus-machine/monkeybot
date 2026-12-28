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
