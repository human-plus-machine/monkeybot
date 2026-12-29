from __future__ import annotations

import json
import time
from collections.abc import Collection
from typing import Any

import aiosqlite

from monkeybot.core.persistence.sqlite import ConnLock, with_conn_lock
from monkeybot.core.swarm.models import (
    BoardMessage,
    MemberAgentKind,
    MemberRole,
    MemberState,
    SwarmChannel,
    SwarmMember,
    SwarmRecord,
    SwarmStatus,
    WorkspaceMode,
)


def _now_ms() -> int:
    return int(time.time() * 1000)


_SWARM_COLS = (
    "swarm_id, coordinator_session_id, title, status, "
    "llm_narrator_enabled, llm_monitor_enabled, created_at_ms, updated_at_ms, allowed_agents_json"
)
_CHANNEL_COLS = "swarm_id, name, topic, creator, archived, created_at_ms"
_MEMBER_COLS = (
    "swarm_id, name, session_id, role, added_by, model_provider, model_name, "
    "workspace_mode, workspace_path, worktree_branch, state, channels_json, "
    "parked_since, parked_mentions_only, last_read_seq, last_post_seq, "
    "last_post_at_ms, quota_error, created_at_ms, updated_at_ms, "
    "agent_kind, agent_id, agent_label, thinking_level"
)
_MESSAGE_COLS = (
    "swarm_id, seq, channel, sender, text, mentions_json, "
    "channel_mentions_json, is_done, is_stall, created_at_ms"
)


def _parse_allowed_agents(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    loaded = json.loads(str(raw))
    if not isinstance(loaded, list):
        return None
    return tuple(str(item) for item in loaded if isinstance(item, str) and item.strip())


def _normalize_allowed_agents(raw: Collection[str] | None) -> tuple[str, ...] | None:
    if raw is None:
        return None
    deduped = list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
    return tuple(deduped)


def _row_to_swarm(row: Any) -> SwarmRecord:
    return SwarmRecord(
        swarm_id=str(row[0]),
        coordinator_session_id=str(row[1]),
        title=str(row[2]),
        status=str(row[3]),  # type: ignore[arg-type]
        llm_narrator_enabled=bool(row[4]),
        llm_monitor_enabled=bool(row[5]),
        created_at_ms=int(row[6]),
        updated_at_ms=int(row[7]),
        allowed_agents=_parse_allowed_agents(row[8]),
    )


def _row_to_channel(row: Any) -> SwarmChannel:
    return SwarmChannel(
        swarm_id=str(row[0]),
        name=str(row[1]),
        topic=str(row[2]),
        creator=str(row[3]),
        archived=bool(row[4]),
        created_at_ms=int(row[5]),
    )


def _row_to_member(row: Any) -> SwarmMember:
    channels_raw = json.loads(str(row[11] or '["main"]'))
    channels = tuple(str(ch) for ch in channels_raw if isinstance(ch, str))
    if "main" not in channels:
        channels = ("main", *channels)
    return SwarmMember(
        swarm_id=str(row[0]),
        name=str(row[1]),
        session_id=str(row[2]),
        role=str(row[3]),  # type: ignore[arg-type]
        added_by=str(row[4]),
        model_provider=str(row[5]) if row[5] is not None else None,
        model_name=str(row[6]) if row[6] is not None else None,
        workspace_mode=str(row[7]),  # type: ignore[arg-type]
        workspace_path=str(row[8]) if row[8] is not None else None,
        worktree_branch=str(row[9]) if row[9] is not None else None,
        state=str(row[10]),  # type: ignore[arg-type]
        channels=channels,
        parked_since=int(row[12]),
        parked_mentions_only=bool(row[13]),
        last_read_seq=int(row[14]),
        last_post_seq=int(row[15]),
        last_post_at_ms=int(row[16]) if row[16] is not None else None,
        quota_error=str(row[17]) if row[17] is not None else None,
        created_at_ms=int(row[18]),
        updated_at_ms=int(row[19]),
        agent_kind=str(row[20] or "native"),  # type: ignore[arg-type]
        agent_id=str(row[21]) if row[21] is not None else None,
        agent_label=str(row[22]) if row[22] is not None else None,
        thinking_level=str(row[23]) if row[23] is not None else None,
    )


def _row_to_message(row: Any) -> BoardMessage:
    mentions = tuple(str(m) for m in json.loads(str(row[5] or "[]")))
    channel_mentions = tuple(str(m) for m in json.loads(str(row[6] or "[]")))
    return BoardMessage(
        swarm_id=str(row[0]),
        seq=int(row[1]),
        channel=str(row[2]),
        sender=str(row[3]),
        text=str(row[4]),
        mentions=mentions,
        channel_mentions=channel_mentions,
        is_done=bool(row[7]),
        is_stall=bool(row[8]),
        created_at_ms=int(row[9]),
    )


class SQLiteSwarmStore:
    def __init__(self, conn: aiosqlite.Connection, *, lock: ConnLock) -> None:
        self._conn = conn
        self._lock = lock

    @with_conn_lock
    async def create_swarm(
        self,
        *,
        swarm_id: str,
        coordinator_session_id: str,
        title: str = "",
        allowed_agents: Collection[str] | None = None,
        now_ms: int | None = None,
    ) -> SwarmRecord:
        ts = _now_ms() if now_ms is None else now_ms
        normalized_allowed = _normalize_allowed_agents(allowed_agents)
        allowed_json = (
            json.dumps(list(normalized_allowed)) if normalized_allowed is not None else None
        )
        await self._conn.execute(
            """INSERT INTO swarms (
                swarm_id, coordinator_session_id, title, status,
                llm_narrator_enabled, llm_monitor_enabled, created_at_ms, updated_at_ms,
                allowed_agents_json
            ) VALUES (?, ?, ?, 'active', 0, 0, ?, ?, ?)""",
            (swarm_id, coordinator_session_id, title, ts, ts, allowed_json),
        )
        await self._conn.execute(
            """INSERT OR IGNORE INTO swarm_channels (
                swarm_id, name, topic, creator, archived, created_at_ms
            ) VALUES (?, 'main', 'Primary swarm board', 'coordinator', 0, ?)""",
            (swarm_id, ts),
        )
        await self._conn.commit()
        return SwarmRecord(
            swarm_id=swarm_id,
            coordinator_session_id=coordinator_session_id,
            title=title,
            status="active",
            llm_narrator_enabled=False,
            llm_monitor_enabled=False,
            created_at_ms=ts,
            updated_at_ms=ts,
            allowed_agents=normalized_allowed,
        )

    @with_conn_lock
    async def get_swarm(self, swarm_id: str) -> SwarmRecord | None:
        async with self._conn.execute(
            f"SELECT {_SWARM_COLS} FROM swarms WHERE swarm_id = ?", (swarm_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_swarm(row) if row is not None else None

    @with_conn_lock
    async def get_swarm_by_coordinator(self, coordinator_session_id: str) -> SwarmRecord | None:
        async with self._conn.execute(
            f"SELECT {_SWARM_COLS} FROM swarms WHERE coordinator_session_id = ?",
            (coordinator_session_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_swarm(row) if row is not None else None

    @with_conn_lock
    async def list_swarms(self, *, status: SwarmStatus | None = None) -> list[SwarmRecord]:
        if status is not None:
            query = f"SELECT {_SWARM_COLS} FROM swarms WHERE status = ? ORDER BY updated_at_ms DESC"
            params: tuple[Any, ...] = (status,)
        else:
            query = f"SELECT {_SWARM_COLS} FROM swarms ORDER BY updated_at_ms DESC"
            params = ()
        async with self._conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_swarm(row) for row in rows]

    @with_conn_lock
    async def update_swarm(
        self,
        swarm_id: str,
        *,
        title: str | None = None,
        status: SwarmStatus | None = None,
        llm_narrator_enabled: bool | None = None,
        llm_monitor_enabled: bool | None = None,
        allowed_agents: Collection[str] | None = None,
        update_allowed_agents: bool = False,
        now_ms: int | None = None,
    ) -> SwarmRecord | None:
        existing = await self.get_swarm(swarm_id)
        if existing is None:
            return None
        ts = _now_ms() if now_ms is None else now_ms
        new_title = existing.title if title is None else title
        new_status = existing.status if status is None else status
        new_narrator = (
            existing.llm_narrator_enabled if llm_narrator_enabled is None else llm_narrator_enabled
        )
        new_monitor = (
            existing.llm_monitor_enabled if llm_monitor_enabled is None else llm_monitor_enabled
        )
        new_allowed = (
            _normalize_allowed_agents(allowed_agents)
            if update_allowed_agents
            else existing.allowed_agents
        )
        allowed_json = json.dumps(list(new_allowed)) if new_allowed is not None else None
        await self._conn.execute(
            """UPDATE swarms
            SET title = ?, status = ?, llm_narrator_enabled = ?,
                llm_monitor_enabled = ?, allowed_agents_json = ?, updated_at_ms = ?
            WHERE swarm_id = ?""",
            (
                new_title,
                new_status,
                int(new_narrator),
                int(new_monitor),
                allowed_json,
                ts,
                swarm_id,
            ),
        )
        await self._conn.commit()
        return SwarmRecord(
            swarm_id=swarm_id,
            coordinator_session_id=existing.coordinator_session_id,
            title=new_title,
            status=new_status,
            llm_narrator_enabled=new_narrator,
            llm_monitor_enabled=new_monitor,
            created_at_ms=existing.created_at_ms,
            updated_at_ms=ts,
            allowed_agents=new_allowed,
        )

    @with_conn_lock
    async def create_channel(
        self,
        *,
        swarm_id: str,
        name: str,
        topic: str = "",
        creator: str = "coordinator",
        now_ms: int | None = None,
    ) -> SwarmChannel:
        ts = _now_ms() if now_ms is None else now_ms
        await self._conn.execute(
            """INSERT INTO swarm_channels (
                swarm_id, name, topic, creator, archived, created_at_ms
            ) VALUES (?, ?, ?, ?, 0, ?)""",
            (swarm_id, name, topic, creator, ts),
        )
        await self._conn.commit()
        return SwarmChannel(
            swarm_id=swarm_id,
            name=name,
            topic=topic,
            creator=creator,
            archived=False,
            created_at_ms=ts,
        )

    @with_conn_lock
    async def get_channel(self, swarm_id: str, name: str) -> SwarmChannel | None:
        async with self._conn.execute(
            f"SELECT {_CHANNEL_COLS} FROM swarm_channels WHERE swarm_id = ? AND name = ?",
            (swarm_id, name),
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_channel(row) if row is not None else None

    @with_conn_lock
    async def list_channels(self, swarm_id: str) -> list[SwarmChannel]:
        async with self._conn.execute(
            f"SELECT {_CHANNEL_COLS} FROM swarm_channels WHERE swarm_id = ? ORDER BY created_at_ms ASC, name ASC",
            (swarm_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_channel(row) for row in rows]

    @with_conn_lock
    async def set_channel_archived(
        self, swarm_id: str, name: str, *, archived: bool
    ) -> SwarmChannel | None:
        await self._conn.execute(
            "UPDATE swarm_channels SET archived = ? WHERE swarm_id = ? AND name = ?",
            (int(archived), swarm_id, name),
        )
        await self._conn.commit()
        return await self.get_channel(swarm_id, name)

    @with_conn_lock
    async def add_member(
        self,
        *,
        swarm_id: str,
        name: str,
        session_id: str,
        role: MemberRole = "worker",
        added_by: str = "coordinator",
        agent_kind: MemberAgentKind = "native",
        agent_id: str | None = None,
        agent_label: str | None = None,
        model_provider: str | None = None,
        model_name: str | None = None,
        thinking_level: str | None = None,
        workspace_mode: WorkspaceMode = "inherit",
        workspace_path: str | None = None,
        worktree_branch: str | None = None,
        state: MemberState = "waiting",
        channels: Collection[str] = ("main",),
        last_read_seq: int = 0,
        now_ms: int | None = None,
    ) -> SwarmMember:
        ts = _now_ms() if now_ms is None else now_ms
        deduped = list(dict.fromkeys(["main", *(c for c in channels if c)]))
        await self._conn.execute(
            """INSERT INTO swarm_members (
                swarm_id, name, session_id, role, added_by, model_provider, model_name,
                workspace_mode, workspace_path, worktree_branch, state, channels_json,
                parked_since, parked_mentions_only, last_read_seq, last_post_seq,
                last_post_at_ms, quota_error, created_at_ms, updated_at_ms,
                agent_kind, agent_id, agent_label, thinking_level
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, NULL, NULL, ?, ?, ?, ?, ?, ?)""",
            (
                swarm_id,
                name,
                session_id,
                role,
                added_by,
                model_provider,
                model_name,
                workspace_mode,
                workspace_path,
                worktree_branch,
                state,
                json.dumps(deduped),
                last_read_seq,
                last_read_seq,
                ts,
                ts,
                agent_kind,
                agent_id,
                agent_label,
                thinking_level,
            ),
        )
        await self._conn.commit()
        member = await self.get_member(swarm_id, name)
        assert member is not None
        return member

    @with_conn_lock
    async def get_member(self, swarm_id: str, name: str) -> SwarmMember | None:
        async with self._conn.execute(
            f"SELECT {_MEMBER_COLS} FROM swarm_members WHERE swarm_id = ? AND name = ?",
            (swarm_id, name),
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_member(row) if row is not None else None

    @with_conn_lock
    async def get_member_by_session(self, session_id: str) -> SwarmMember | None:
        async with self._conn.execute(
            f"SELECT {_MEMBER_COLS} FROM swarm_members WHERE session_id = ?", (session_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_member(row) if row is not None else None

    @with_conn_lock
    async def list_members(self, swarm_id: str) -> list[SwarmMember]:
        async with self._conn.execute(
            f"SELECT {_MEMBER_COLS} FROM swarm_members WHERE swarm_id = ? ORDER BY created_at_ms ASC, name ASC",
            (swarm_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_member(row) for row in rows]

    @with_conn_lock
    async def set_member_state(
        self,
        swarm_id: str,
        name: str,
        state: MemberState,
        *,
        quota_error: str | None = None,
        clear_quota_error: bool = False,
        now_ms: int | None = None,
    ) -> SwarmMember | None:
        ts = _now_ms() if now_ms is None else now_ms
        if clear_quota_error:
            await self._conn.execute(
                """UPDATE swarm_members
                SET state = ?, quota_error = NULL, updated_at_ms = ?
                WHERE swarm_id = ? AND name = ?""",
                (state, ts, swarm_id, name),
            )
        elif quota_error is not None:
            await self._conn.execute(
                """UPDATE swarm_members
                SET state = ?, quota_error = ?, updated_at_ms = ?
                WHERE swarm_id = ? AND name = ?""",
                (state, quota_error, ts, swarm_id, name),
            )
        else:
            await self._conn.execute(
                """UPDATE swarm_members
                SET state = ?, updated_at_ms = ?
                WHERE swarm_id = ? AND name = ?""",
                (state, ts, swarm_id, name),
            )
        await self._conn.commit()
        return await self.get_member(swarm_id, name)

    @with_conn_lock
    async def set_member_model(
        self,
        swarm_id: str,
        name: str,
        *,
        model_provider: str | None,
        model_name: str | None,
        thinking_level: str | None = None,
        update_thinking_level: bool = False,
        clear_quota_error: bool = True,
        now_ms: int | None = None,
    ) -> SwarmMember | None:
        ts = _now_ms() if now_ms is None else now_ms
        sets = ["model_provider = ?", "model_name = ?", "updated_at_ms = ?"]
        params: list[Any] = [model_provider, model_name, ts]
        if update_thinking_level:
            sets.append("thinking_level = ?")
            params.append(thinking_level)
        if clear_quota_error:
            sets.append("quota_error = NULL")
        params.extend([swarm_id, name])
        await self._conn.execute(
            f"UPDATE swarm_members SET {', '.join(sets)} WHERE swarm_id = ? AND name = ?",
            tuple(params),
        )
        await self._conn.commit()
        return await self.get_member(swarm_id, name)

    @with_conn_lock
    async def set_member_channels(
        self,
        swarm_id: str,
        name: str,
        channels: Collection[str],
        *,
        now_ms: int | None = None,
    ) -> SwarmMember | None:
        ts = _now_ms() if now_ms is None else now_ms
        deduped = list(dict.fromkeys(["main", *(c for c in channels if c)]))
        await self._conn.execute(
            """UPDATE swarm_members
            SET channels_json = ?, updated_at_ms = ?
            WHERE swarm_id = ? AND name = ?""",
            (json.dumps(deduped), ts, swarm_id, name),
        )
        await self._conn.commit()
        return await self.get_member(swarm_id, name)

    @with_conn_lock
    async def mark_read(
        self, swarm_id: str, name: str, seq: int, *, now_ms: int | None = None
    ) -> None:
        ts = _now_ms() if now_ms is None else now_ms
        await self._conn.execute(
            """UPDATE swarm_members
            SET last_read_seq = CASE WHEN last_read_seq < ? THEN ? ELSE last_read_seq END,
                updated_at_ms = ?
            WHERE swarm_id = ? AND name = ?""",
            (seq, seq, ts, swarm_id, name),
        )
        await self._conn.commit()

    @with_conn_lock
    async def park_member(
        self,
        swarm_id: str,
        name: str,
        *,
        since: int,
        mentions_only: bool,
        now_ms: int | None = None,
    ) -> SwarmMember | None:
        ts = _now_ms() if now_ms is None else now_ms
        await self._conn.execute(
            """UPDATE swarm_members
            SET state = 'waiting',
                parked_since = ?,
                parked_mentions_only = ?,
                last_read_seq = CASE WHEN last_read_seq < ? THEN ? ELSE last_read_seq END,
                updated_at_ms = ?
            WHERE swarm_id = ? AND name = ? AND state != 'killed'""",
            (since, int(mentions_only), since, since, ts, swarm_id, name),
        )
        await self._conn.commit()
        return await self.get_member(swarm_id, name)

    @with_conn_lock
    async def append_message(
        self,
        *,
        swarm_id: str,
        channel: str,
        sender: str,
        text: str,
        mentions: Collection[str],
        channel_mentions: Collection[str],
        is_done: bool,
        is_stall: bool,
        now_ms: int | None = None,
    ) -> BoardMessage:
        ts = _now_ms() if now_ms is None else now_ms
        async with self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS head FROM swarm_messages WHERE swarm_id = ?",
            (swarm_id,),
        ) as cursor:
            row = await cursor.fetchone()
        next_seq = (int(row[0]) if row is not None else 0) + 1
        mentions_tuple = tuple(dict.fromkeys(mentions))
        channel_mentions_tuple = tuple(dict.fromkeys(channel_mentions))
        await self._conn.execute(
            """INSERT INTO swarm_messages (
                swarm_id, seq, channel, sender, text,
                mentions_json, channel_mentions_json, is_done, is_stall, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                swarm_id,
                next_seq,
                channel,
                sender,
                text,
                json.dumps(list(mentions_tuple)),
                json.dumps(list(channel_mentions_tuple)),
                int(is_done),
                int(is_stall),
                ts,
            ),
        )
        await self._conn.execute(
            """UPDATE swarm_members
            SET last_post_seq = ?, last_post_at_ms = ?, updated_at_ms = ?
            WHERE swarm_id = ? AND name = ?""",
            (next_seq, ts, ts, swarm_id, sender),
        )
        await self._conn.execute(
            "UPDATE swarms SET updated_at_ms = ? WHERE swarm_id = ?", (ts, swarm_id)
        )
        await self._conn.commit()
        return BoardMessage(
            swarm_id=swarm_id,
            seq=next_seq,
            channel=channel,
            sender=sender,
            text=text,
            mentions=mentions_tuple,
            channel_mentions=channel_mentions_tuple,
            is_done=is_done,
            is_stall=is_stall,
            created_at_ms=ts,
        )

    @with_conn_lock
    async def head_seq(self, swarm_id: str) -> int:
        async with self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS head FROM swarm_messages WHERE swarm_id = ?",
            (swarm_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row[0]) if row is not None else 0

    @with_conn_lock
    async def read_messages(
        self,
        swarm_id: str,
        *,
        since: int = 0,
        channel: str | None = None,
        visible_channels: Collection[str] | None = None,
        limit: int = 200,
    ) -> list[BoardMessage]:
        capped = max(1, min(int(limit), 500))
        clauses = ["swarm_id = ?", "seq > ?"]
        params: list[Any] = [swarm_id, since]
        if channel and channel != "*":
            clauses.append("channel = ?")
            params.append(channel)
        elif channel != "*" and visible_channels is not None:
            vis = list(dict.fromkeys(["main", *visible_channels]))
            placeholders = ",".join("?" for _ in vis)
            clauses.append(f"channel IN ({placeholders})")
            params.extend(vis)
        params.append(capped)
        sql = f"SELECT {_MESSAGE_COLS} FROM swarm_messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
        async with self._conn.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_message(row) for row in rows]

    @with_conn_lock
    async def mark_live_members_stopped(self, *, now_ms: int | None = None) -> int:
        ts = _now_ms() if now_ms is None else now_ms
        cursor = await self._conn.execute(
            """UPDATE swarm_members
            SET state = 'stopped', updated_at_ms = ?
            WHERE state IN ('working', 'waiting')""",
            (ts,),
        )
        await self._conn.commit()
        return int(cursor.rowcount or 0)
