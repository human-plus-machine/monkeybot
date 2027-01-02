from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from monkeybot.core.swarm.models import (
    BoardMessage,
    MemberAgentKind,
    MemberRole,
    SwarmMember,
    SwarmPermissionError,
    SwarmRecord,
    SwarmValidationError,
    WorkspaceMode,
    base_group_name,
    is_done_message,
    is_monitor_name,
    is_narrator_name,
    is_stall_message,
    member_matches_mention,
    parse_mentions,
    validate_channel_name,
    validate_member_name,
)
from monkeybot.core.swarm.overview import (
    build_swarm_overview,
    load_custom_html,
    parse_plan_dict,
    save_plan,
    swarm_files_dir,
)
from monkeybot.core.swarm.store import SQLiteSwarmStore
from monkeybot.core.swarm.worktrees import SwarmWorktreeManager

SWARM_WAKE_PREFIX = "⟦swarm-wake⟧"
DEFAULT_STALL_TICK_S = 180.0
MAX_ALERTS_PER_STALL = 3
TICKS_BETWEEN_REPEAT_ALERTS = 3
QUIET_TICKS_BEFORE_DORMANT = 5

WakeSessionFn = Callable[[SwarmRecord, SwarmMember | None, str], Awaitable[None]]
CancelMemberFn = Callable[[str], Awaitable[None]]
UpdateBusModelFn = Callable[[str, str | None, str | None], None]
ForkSessionFn = Callable[[str, str], Awaitable[None]]
ResolveModelFn = Callable[[str], tuple[str, str]]
ListModelsFn = Callable[[], list[dict[str, Any]]]
PublishEventFn = Callable[[str, dict[str, Any]], Awaitable[None]]
RemoveBusFn = Callable[[str], Awaitable[None]]
ListExternalAgentsFn = Callable[[], Awaitable[list[dict[str, Any]]]]
ResolveExternalAgentFn = Callable[
    [str, str | None, str | None, str | None], Awaitable[dict[str, Any]]
]
WakeExternalMemberFn = Callable[
    [SwarmRecord, SwarmMember, str, list[SwarmMember], int], Awaitable[None]
]
CancelExternalMemberFn = Callable[[str, str, bool], Awaitable[None]]
RecordExternalTranscriptFn = Callable[[str, SwarmMember, dict[str, Any]], Awaitable[None]]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _stall_tick_seconds() -> float:
    raw = os.environ.get("SWARM_STALL_TICK_S", "").strip()
    if not raw:
        return DEFAULT_STALL_TICK_S
    try:
        value = float(raw)
        return max(0.05, value)
    except ValueError:
        return DEFAULT_STALL_TICK_S


def _is_member_mentioned(
    member: SwarmMember,
    mentions: tuple[str, ...],
    channel_mentions: tuple[str, ...],
) -> bool:
    if member.role == "coordinator":
        if any(m in {"coordinator", "all"} for m in mentions):
            return True
        return bool(channel_mentions)
    if any(member_matches_mention(member.name, m) for m in mentions):
        return True
    if member.role in {"narrator", "monitor"} and channel_mentions:
        return True
    return any(ch in member.channels for ch in channel_mentions)


def _message_matches_member_filter(
    member: SwarmMember,
    msg: BoardMessage,
    *,
    mentions_only: bool,
) -> bool:
    if msg.sender == member.name:
        return False
    if _is_member_mentioned(member, msg.mentions, msg.channel_mentions):
        return True
    if not mentions_only:
        if member.role in {"coordinator", "narrator", "monitor"}:
            return True
        return msg.channel == "main" or msg.channel in member.channels
    return False


def _visible_channels_for(member: SwarmMember | None) -> tuple[str, ...] | None:
    if member is None or member.role in {"coordinator", "narrator", "monitor"}:
        return None
    return member.channels


def _format_inline_catchup_wake(matching: list[BoardMessage]) -> str:
    if len(matching) == 1:
        msg = matching[0]
        return (
            f"{SWARM_WAKE_PREFIX}\n"
            f"New board post #{msg.seq} in #{msg.channel} from `{msg.sender}`:\n{msg.text}"
        )
    blocks = [f"Post #{m.seq} in #{m.channel} from `{m.sender}`:\n{m.text}" for m in matching]
    joined = "\n\n---\n\n".join(blocks)
    return (
        f"{SWARM_WAKE_PREFIX}\n"
        f"New board posts received while you were working ({len(matching)} total):\n\n{joined}"
    )


class SwarmRuntime:
    def __init__(
        self,
        *,
        store: SQLiteSwarmStore,
        worktrees: SwarmWorktreeManager | None = None,
        default_workspace_root: Path | None = None,
        wake_session: WakeSessionFn | None = None,
        cancel_member: CancelMemberFn | None = None,
        update_bus_model: UpdateBusModelFn | None = None,
        fork_session: ForkSessionFn | None = None,
        resolve_model: ResolveModelFn | None = None,
        list_models: ListModelsFn | None = None,
        publish_event: PublishEventFn | None = None,
        remove_bus: RemoveBusFn | None = None,
        list_external_agents: ListExternalAgentsFn | None = None,
        resolve_external_agent: ResolveExternalAgentFn | None = None,
        wake_external_member: WakeExternalMemberFn | None = None,
        cancel_external_member: CancelExternalMemberFn | None = None,
        record_external_transcript: RecordExternalTranscriptFn | None = None,
        stall_tick_s: float | None = None,
    ) -> None:
        self._store = store
        self._worktrees = worktrees or SwarmWorktreeManager()
        self._default_workspace_root = default_workspace_root
        self._wake_session = wake_session
        self._cancel_member = cancel_member
        self._update_bus_model = update_bus_model
        self._fork_session = fork_session
        self._resolve_model = resolve_model
        self._list_models = list_models
        self._publish_event = publish_event
        self._remove_bus = remove_bus
        self._list_external_agents = list_external_agents
        self._resolve_external_agent = resolve_external_agent
        self._wake_external_member = wake_external_member
        self._cancel_external_member = cancel_external_member
        self._record_external_transcript = record_external_transcript
        self._stall_tick_s = stall_tick_s
        self._workspace_roots: dict[str, Path] = {}
        self._stall_tasks: dict[str, asyncio.Task[None]] = {}
        self._stall_state: dict[str, dict[str, Any]] = {}
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._closed = False

    def subscribe(self, swarm_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(swarm_id, set()).add(queue)
        return queue

    def unsubscribe(self, swarm_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        bucket = self._subscribers.get(swarm_id)
        if bucket is None:
            return
        bucket.discard(queue)
        if not bucket:
            self._subscribers.pop(swarm_id, None)

    def register_workspace_root(self, swarm_id: str, workspace_root: Path) -> None:
        self._workspace_roots[swarm_id] = workspace_root.resolve()

    def workspace_root_for(self, swarm_id: str) -> Path:
        root = self._workspace_roots.get(swarm_id)
        if root is not None:
            return root
        if self._default_workspace_root is not None:
            return self._default_workspace_root.resolve()
        return Path.cwd().resolve()

    def swarm_dir_for(self, swarm_id: str) -> Path:
        return swarm_files_dir(self.workspace_root_for(swarm_id), swarm_id)

    async def recover_on_startup(self) -> int:
        return await self._store.mark_live_members_stopped()

    async def shutdown(self) -> None:
        self._closed = True
        tasks = list(self._stall_tasks.values())
        self._stall_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _emit(self, swarm_id: str, event: dict[str, Any]) -> None:
        payload = {"request_id": "", **event}
        bucket = list(self._subscribers.get(swarm_id, ()))
        for queue in bucket:
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(payload)
        if self._publish_event is not None:
            await self._publish_event(swarm_id, payload)

    async def _emit_swarm_updated(self, swarm_id: str) -> None:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            return
        members = await self._store.list_members(swarm_id)
        head = await self._store.head_seq(swarm_id)
        live = [m for m in members if m.state != "killed"]
        active_count = sum(1 for m in live if m.state == "working")
        await self._emit(
            swarm_id,
            {
                "type": "SwarmUpdated",
                "swarm_id": swarm.swarm_id,
                "title": swarm.title,
                "status": swarm.status,
                "member_count": len(live),
                "active_count": active_count,
                "head_seq": head,
            },
        )

    async def _emit_member_state(self, member: SwarmMember) -> None:
        await self._emit(
            member.swarm_id,
            {
                "type": "SwarmMemberStateChanged",
                "swarm_id": member.swarm_id,
                "member": member.name,
                "state": member.state,
                "model_name": member.model_name,
                "workspace_mode": member.workspace_mode,
                "agent_kind": member.agent_kind,
                "agent_id": member.agent_id,
                "agent_label": member.agent_label,
                "thinking_level": member.thinking_level,
            },
        )

    async def _emit_overview_updated(self, swarm_id: str) -> None:
        await self._emit(
            swarm_id,
            {
                "type": "SwarmOverviewUpdated",
                "swarm_id": swarm_id,
                "updated_at_ms": _now_ms(),
            },
        )

    async def ensure_swarm(
        self,
        *,
        coordinator_session_id: str,
        workspace_root: Path,
        title: str = "",
        coordinator_provider: str | None = None,
        coordinator_model: str | None = None,
        allowed_agents: list[str] | None = None,
    ) -> SwarmRecord:
        existing = await self._store.get_swarm_by_coordinator(coordinator_session_id)
        if existing is not None:
            self.register_workspace_root(existing.swarm_id, workspace_root)
            if allowed_agents is not None:
                updated = await self._store.update_swarm(
                    existing.swarm_id,
                    allowed_agents=allowed_agents,
                    update_allowed_agents=True,
                )
                if updated is not None:
                    existing = updated
                    await self._emit_swarm_updated(existing.swarm_id)
            self._ensure_stall_monitor(existing.swarm_id)
            return existing
        swarm_id = f"sw_{uuid.uuid4().hex[:12]}"
        swarm = await self._store.create_swarm(
            swarm_id=swarm_id,
            coordinator_session_id=coordinator_session_id,
            title=title,
            allowed_agents=allowed_agents,
        )
        self.register_workspace_root(swarm_id, workspace_root)
        await self._store.add_member(
            swarm_id=swarm_id,
            name="coordinator",
            session_id=coordinator_session_id,
            role="coordinator",
            added_by="coordinator",
            model_provider=coordinator_provider,
            model_name=coordinator_model,
            workspace_mode="inherit",
            workspace_path=str(workspace_root.resolve()),
            state="working",
            channels=("main",),
        )
        self._ensure_stall_monitor(swarm_id)
        await self._emit_swarm_updated(swarm_id)
        return swarm

    async def get_swarm_for_session(self, session_id: str) -> SwarmRecord | None:
        swarm = await self._store.get_swarm_by_coordinator(session_id)
        if swarm is not None:
            return swarm
        member = await self._store.get_member_by_session(session_id)
        if member is not None:
            return await self._store.get_swarm(member.swarm_id)
        return None

    async def get_member_by_session(self, session_id: str) -> SwarmMember | None:
        return await self._store.get_member_by_session(session_id)

    async def get_swarm_snapshot(self, swarm_id: str) -> dict[str, Any] | None:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            return None
        channels = await self._store.list_channels(swarm_id)
        members = await self._store.list_members(swarm_id)
        head = await self._store.head_seq(swarm_id)
        return {
            **swarm.to_dict(),
            "head_seq": head,
            "channels": [ch.to_dict() for ch in channels],
            "members": [m.to_dict() for m in members],
        }

    async def get_board_messages(
        self,
        swarm_id: str,
        *,
        since: int = 0,
        channel: str | None = "*",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        messages = await self._store.read_messages(
            swarm_id, since=since, channel=channel, limit=limit
        )
        return [m.to_dict() for m in messages]

    async def get_overview(self, swarm_id: str) -> dict[str, Any] | None:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            return None
        members = await self._store.list_members(swarm_id)
        messages = await self._store.read_messages(swarm_id, since=0, channel="*", limit=500)
        return build_swarm_overview(
            swarm=swarm,
            members=members,
            messages=messages,
            workspace_root=self.workspace_root_for(swarm_id),
        )

    def get_custom_html(self, swarm_id: str) -> str | None:
        return load_custom_html(self.swarm_dir_for(swarm_id))

    async def set_title(self, swarm_id: str, *, caller: str, title: str) -> SwarmRecord:
        if caller != "coordinator":
            raise SwarmPermissionError("Only the coordinator may change the swarm title.")
        cleaned = title.strip()[:120]
        updated = await self._store.update_swarm(swarm_id, title=cleaned)
        if updated is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        await self._emit_swarm_updated(swarm_id)
        await self._emit_overview_updated(swarm_id)
        return updated

    async def update_plan(
        self, swarm_id: str, *, caller: str, plan_raw: dict[str, Any]
    ) -> dict[str, Any]:
        if caller != "coordinator":
            raise SwarmPermissionError("Only the coordinator may update the swarm plan.")
        plan = parse_plan_dict(plan_raw)
        save_plan(self.swarm_dir_for(swarm_id), plan)
        await self._emit_overview_updated(swarm_id)
        return plan.to_dict()

    def list_models(self) -> list[dict[str, Any]]:
        if self._list_models is None:
            return []
        return self._list_models()

    async def list_agents(self, swarm_id: str) -> dict[str, Any]:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        models = self.list_models()
        default_model = models[0] if models else {}
        native_entry: dict[str, Any] = {
            "id": "native",
            "kind": "native",
            "name": "Monkeybot",
            "provider": default_model.get("provider"),
            "default_model": default_model.get("model_name"),
        }
        external_entries: list[dict[str, Any]] = []
        if self._list_external_agents is not None:
            external_entries = await self._list_external_agents()
        all_entries = [native_entry, *external_entries]
        if swarm.allowed_agents is not None:
            allowed_set = set(swarm.allowed_agents)
            visible_entries = [
                entry for entry in all_entries if str(entry.get("id") or "") in allowed_set
            ]
        else:
            visible_entries = all_entries
        return {
            "agents": visible_entries,
            "allowed_agents": list(swarm.allowed_agents)
            if swarm.allowed_agents is not None
            else None,
        }

    async def _dispatch_wake(self, swarm: SwarmRecord, member: SwarmMember, wake_text: str) -> bool:
        if member.agent_kind == "native":
            if self._wake_session is None:
                return False
            await self._wake_session(swarm, member, wake_text)
            return True
        if self._wake_external_member is None:
            return False
        members = await self._store.list_members(swarm.swarm_id)
        live_members = [m for m in members if m.state != "killed"]
        head = await self._store.head_seq(swarm.swarm_id)
        await self._wake_external_member(swarm, member, wake_text, live_members, head)
        return True

    async def status_table(self, swarm_id: str) -> dict[str, Any]:
        members = await self._store.list_members(swarm_id)
        head = await self._store.head_seq(swarm_id)
        live_rows: list[dict[str, Any]] = []
        killed_count = 0
        for m in members:
            if m.state == "killed":
                killed_count += 1
                continue
            live_rows.append(
                {
                    "name": m.name,
                    "role": m.role,
                    "state": m.state,
                    "added_by": m.added_by,
                    "agent_kind": m.agent_kind,
                    "agent_id": m.agent_id,
                    "agent_label": m.agent_label,
                    "model": m.model_name,
                    "provider": m.model_provider,
                    "thinking_level": m.thinking_level,
                    "workspace_mode": m.workspace_mode,
                    "worktree_branch": m.worktree_branch,
                    "channels": list(m.channels),
                    "parked_on": (
                        f"{'mentions' if m.parked_mentions_only else 'anything'} after #{m.parked_since}"
                        if m.state == "waiting"
                        else None
                    ),
                    "read": m.last_read_seq,
                    "last_post_seq": m.last_post_seq,
                    "last_post_at_ms": m.last_post_at_ms,
                    "quota_error": m.quota_error,
                }
            )
        return {"head_seq": head, "killed_count": killed_count, "members": live_rows}

    async def _next_numbered_role_name(self, swarm_id: str, base: str) -> str:
        existing = {m.name for m in await self._store.list_members(swarm_id)}
        if base not in existing:
            return base
        index = 2
        while f"{base}-{index}" in existing:
            index += 1
        return f"{base}-{index}"

    async def add_members(
        self,
        swarm_id: str,
        *,
        caller: str,
        name: str,
        brief: str,
        model: str | None = None,
        agent: str | None = None,
        thinking_level: str | None = None,
        cwd: str | None = None,
        workspace: WorkspaceMode = "inherit",
        fork: str | None = None,
        channels: list[str] | None = None,
        n: int | None = None,
        tasks: list[str] | None = None,
        role: MemberRole = "worker",
    ) -> list[SwarmMember]:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        caller_member = await self._store.get_member(swarm_id, caller)
        if caller_member is None or caller_member.state == "killed":
            raise SwarmPermissionError(f"Caller {caller!r} is not an active member.")
        if role in {"narrator", "monitor"} and caller != "coordinator":
            raise SwarmPermissionError(f"Only the coordinator may add a {role}.")
        if workspace not in {"inherit", "share", "branch"}:
            raise SwarmValidationError(f"Unsupported workspace mode {workspace!r}.")
        if is_narrator_name(name) and role == "worker":
            role = "narrator"
        elif is_monitor_name(name) and role == "worker":
            role = "monitor"
        if role in {"narrator", "monitor"} and workspace != "inherit":
            raise SwarmValidationError(f"{role} must use workspace 'inherit'.")

        raw_agent = (agent or "").strip()
        external_agent_id = raw_agent if raw_agent and raw_agent != "native" else None
        cleaned_thinking = (thinking_level or "").strip() or None
        cleaned_cwd = (cwd or "").strip() or None

        if role == "worker" and swarm.allowed_agents is not None:
            requested_key = external_agent_id or "native"
            if requested_key not in swarm.allowed_agents:
                allowed_list = ", ".join(swarm.allowed_agents)
                raise SwarmValidationError(
                    f"Agent {requested_key!r} is not enabled for this swarm. Allowed agents: {allowed_list}."
                )

        agent_kind: MemberAgentKind = "native"
        resolved_agent_id: str | None = None
        resolved_agent_label: str | None = None
        resolved_provider: str | None = caller_member.model_provider
        resolved_model: str | None = caller_member.model_name
        resolved_thinking: str | None = None
        worktree_base_root = self.workspace_root_for(swarm_id)

        if external_agent_id is None:
            if cleaned_thinking is not None:
                raise SwarmValidationError("thinking_level is only supported for coding agents.")
            if model is not None and model.strip():
                if self._resolve_model is None:
                    resolved_model = model.strip()
                else:
                    resolved_provider, resolved_model = self._resolve_model(model.strip())
        else:
            if role in {"narrator", "monitor"}:
                raise SwarmValidationError(f"{role} must use the native Monkeybot runtime.")
            if fork:
                raise SwarmValidationError("fork is only supported for native Monkeybot workers.")
            if self._resolve_external_agent is None:
                raise SwarmValidationError("External agents require Monkeyapp's swarm host bridge.")
            resolved = await self._resolve_external_agent(
                external_agent_id,
                model.strip() if model and model.strip() else None,
                cleaned_thinking,
                cleaned_cwd,
            )
            raw_kind = str(resolved.get("agent_kind") or "configured")
            if raw_kind not in {"coding-agent", "configured"}:
                raise SwarmValidationError(f"Unsupported external agent kind {raw_kind!r}.")
            agent_kind = raw_kind  # type: ignore[assignment]
            resolved_agent_id = str(resolved.get("agent_id") or external_agent_id)
            if (
                role == "worker"
                and swarm.allowed_agents is not None
                and resolved_agent_id not in swarm.allowed_agents
            ):
                allowed_list = ", ".join(swarm.allowed_agents)
                raise SwarmValidationError(
                    f"Agent {resolved_agent_id!r} is not enabled for this swarm. Allowed agents: {allowed_list}."
                )
            resolved_agent_label = (
                str(resolved["agent_label"]) if resolved.get("agent_label") else resolved_agent_id
            )
            resolved_provider = (
                str(resolved["model_provider"]) if resolved.get("model_provider") else None
            )
            resolved_model = str(resolved["model_name"]) if resolved.get("model_name") else None
            resolved_thinking = (
                str(resolved["thinking_level"]) if resolved.get("thinking_level") else None
            )
            if resolved.get("resolved_cwd"):
                worktree_base_root = Path(str(resolved["resolved_cwd"])).resolve()

        channel_list: list[str]
        if channels:
            existing_channels = {ch.name for ch in await self._store.list_channels(swarm_id)}
            validated: list[str] = []
            for raw_ch in channels:
                cname = validate_channel_name(raw_ch, allow_main=True)
                if cname not in existing_channels:
                    raise SwarmValidationError(f"Unknown channel {cname!r}.")
                if cname not in validated:
                    validated.append(cname)
            channel_list = validated
        elif caller != "coordinator":
            inherited = [c for c in caller_member.channels if c != "main"]
            channel_list = inherited if inherited else ["main"]
        else:
            channel_list = ["main"]

        primary_channel = channel_list[0]
        if tasks:
            specs = [
                (
                    validate_member_name(f"{name.strip()}-{idx + 1}"),
                    f"{brief.strip()}\n\nAssigned slice:\n{slice_text.strip()}",
                )
                for idx, slice_text in enumerate(tasks)
            ]
        elif n is not None and n > 1:
            specs = [
                (validate_member_name(f"{name.strip()}-{idx + 1}"), brief.strip())
                for idx in range(n)
            ]
        else:
            specs = [(validate_member_name(name), brief.strip())]

        base_root = worktree_base_root
        head_before = await self._store.head_seq(swarm_id)
        created: list[SwarmMember] = []
        source_session_id: str | None = None
        if fork:
            if fork == "coordinator":
                source_session_id = swarm.coordinator_session_id
            else:
                src = await self._store.get_member(swarm_id, fork)
                if src is None:
                    raise SwarmValidationError(f"Unknown fork source member {fork!r}.")
                source_session_id = src.session_id

        for member_name, member_brief in specs:
            if await self._store.get_member(swarm_id, member_name) is not None:
                raise SwarmValidationError(f"Member {member_name!r} already exists in this swarm.")
            ws_path, branch = await self._worktrees.prepare_workspace(
                base_root=base_root,
                swarm_id=swarm_id,
                member_name=member_name,
                mode=workspace,
            )
            session_id = f"swarm:{swarm_id}:{member_name}"
            if source_session_id is not None and self._fork_session is not None:
                await self._fork_session(source_session_id, session_id)
            member = await self._store.add_member(
                swarm_id=swarm_id,
                name=member_name,
                session_id=session_id,
                role=role,
                added_by=caller,
                agent_kind=agent_kind,
                agent_id=resolved_agent_id,
                agent_label=resolved_agent_label,
                model_provider=resolved_provider,
                model_name=resolved_model,
                thinking_level=resolved_thinking,
                workspace_mode=workspace,
                workspace_path=str(ws_path),
                worktree_branch=branch,
                state="waiting",
                channels=channel_list,
                last_read_seq=head_before,
            )
            brief_msg = await self._store.append_message(
                swarm_id=swarm_id,
                channel=primary_channel,
                sender=caller,
                text=f"@{member_name} {member_brief}",
                mentions=(member_name,),
                channel_mentions=(),
                is_done=False,
                is_stall=False,
            )
            await self._store.mark_read(swarm_id, member_name, brief_msg.seq)
            await self._emit(
                swarm_id,
                {
                    "type": "SwarmMessage",
                    **brief_msg.to_dict(),
                },
            )
            created.append(member)
            await self._emit_member_state(member)
            wake_text = (
                f"{SWARM_WAKE_PREFIX}\n"
                f"You are `{member.name}` ({member.role}) in swarm `{swarm.title or swarm_id}`.\n"
                f"Board brief (#{brief_msg.seq}, #{primary_channel}):\n{member_brief}"
            )
            await self._dispatch_wake(swarm, member, wake_text)

        if swarm.status != "active":
            await self._store.update_swarm(swarm_id, status="active")
        self._ensure_stall_monitor(swarm_id)
        await self._emit_swarm_updated(swarm_id)
        await self._emit_overview_updated(swarm_id)
        return created

    async def kill_member(self, swarm_id: str, *, caller: str, name: str) -> list[str]:
        target_key = name.strip()
        members = await self._store.list_members(swarm_id)
        targets = [
            m
            for m in members
            if m.state != "killed"
            and (m.name == target_key or base_group_name(m.name) == target_key)
        ]
        if not targets:
            raise SwarmValidationError(f"No live member matching {name!r}.")
        base_root = self.workspace_root_for(swarm_id)
        killed_names: list[str] = []
        for target in targets:
            if target.role == "coordinator":
                raise SwarmPermissionError("Cannot kill the coordinator.")
            if caller != "coordinator" and target.added_by != caller:
                raise SwarmPermissionError(f"Member {caller!r} may only kill helpers it added.")
            if target.agent_kind != "native":
                if self._cancel_external_member is not None:
                    await self._cancel_external_member(swarm_id, target.name, True)
            elif self._cancel_member is not None:
                await self._cancel_member(target.session_id)
            if self._remove_bus is not None:
                await self._remove_bus(target.session_id)
            if target.workspace_mode != "inherit" and target.workspace_path:
                await self._worktrees.cleanup_workspace(
                    base_root=base_root,
                    mode=target.workspace_mode,
                    workspace_path=target.workspace_path,
                    branch=target.worktree_branch,
                )
            updated = await self._store.set_member_state(swarm_id, target.name, "killed")
            if updated is not None:
                await self._emit_member_state(updated)
            killed_names.append(target.name)
        await self._emit_swarm_updated(swarm_id)
        await self._emit_overview_updated(swarm_id)
        return killed_names

    async def switch_model(
        self,
        swarm_id: str,
        *,
        caller: str,
        target_name: str,
        model_spec: str | None,
        thinking_level: str | None = None,
    ) -> list[SwarmMember]:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        members = await self._store.list_members(swarm_id)
        if target_name == "all":
            targets = [m for m in members if m.role != "coordinator" and m.state != "killed"]
        else:
            targets = [
                m
                for m in members
                if m.state != "killed"
                and (m.name == target_name or base_group_name(m.name) == target_name)
            ]
        if not targets:
            raise SwarmValidationError(f"No live member matching {target_name!r}.")
        for target in targets:
            if caller != "coordinator" and target.name != caller and target.added_by != caller:
                raise SwarmPermissionError(
                    f"Member {caller!r} may only switch its own model or its helpers."
                )
            if target.state == "working" and target.name != caller:
                raise SwarmValidationError(
                    f"Member {target.name!r} is currently working; wait until it is waiting or stopped."
                )

        cleaned_thinking = (thinking_level or "").strip() or None
        updated_list: list[SwarmMember] = []
        for target in targets:
            had_error = bool(target.quota_error)
            if target.agent_kind == "coding-agent":
                if self._resolve_external_agent is not None and target.agent_id:
                    resolved = await self._resolve_external_agent(
                        target.agent_id,
                        model_spec.strip()
                        if model_spec and model_spec.strip()
                        else target.model_name,
                        cleaned_thinking,
                        None,
                    )
                    new_provider = (
                        str(resolved["model_provider"])
                        if resolved.get("model_provider")
                        else target.model_provider
                    )
                    new_model = (
                        str(resolved["model_name"])
                        if resolved.get("model_name")
                        else (model_spec.strip() if model_spec and model_spec.strip() else None)
                    )
                    next_thinking = (
                        str(resolved["thinking_level"]) if resolved.get("thinking_level") else None
                    )
                else:
                    new_provider = target.model_provider
                    new_model = (
                        model_spec.strip()
                        if model_spec and model_spec.strip()
                        else target.model_name
                    )
                    next_thinking = cleaned_thinking
                updated = await self._store.set_member_model(
                    swarm_id,
                    target.name,
                    model_provider=new_provider,
                    model_name=new_model,
                    thinking_level=next_thinking,
                    update_thinking_level=True,
                    clear_quota_error=True,
                )
            elif target.agent_kind == "configured":
                if cleaned_thinking is not None:
                    raise SwarmValidationError(
                        "thinking_level is only supported for coding agents."
                    )
                if model_spec and model_spec.strip():
                    raw_spec = model_spec.strip()
                    if "/" in raw_spec:
                        new_provider, new_model = raw_spec.split("/", 1)
                    else:
                        new_provider, new_model = target.model_provider, raw_spec
                else:
                    new_provider, new_model = target.model_provider, target.model_name
                updated = await self._store.set_member_model(
                    swarm_id,
                    target.name,
                    model_provider=new_provider,
                    model_name=new_model,
                    clear_quota_error=True,
                )
            else:
                if cleaned_thinking is not None:
                    raise SwarmValidationError(
                        "thinking_level is only supported for coding agents."
                    )
                if model_spec and model_spec.strip():
                    if self._resolve_model is None:
                        new_provider, new_model = None, model_spec.strip()
                    else:
                        new_provider, new_model = self._resolve_model(model_spec.strip())
                else:
                    caller_m = await self._store.get_member(swarm_id, caller)
                    new_provider = caller_m.model_provider if caller_m else None
                    new_model = caller_m.model_name if caller_m else None
                updated = await self._store.set_member_model(
                    swarm_id,
                    target.name,
                    model_provider=new_provider,
                    model_name=new_model,
                    clear_quota_error=True,
                )
                if updated is not None and self._update_bus_model is not None:
                    self._update_bus_model(updated.session_id, new_provider, new_model)
            if updated is None:
                continue
            await self._emit_member_state(updated)
            updated_list.append(updated)
            if had_error:
                await self._dispatch_wake(
                    swarm,
                    updated,
                    f"{SWARM_WAKE_PREFIX}\nYour model was switched to `{updated.model_name}`. Continue your unfinished work.",
                )
        await self._emit_overview_updated(swarm_id)
        return updated_list

    async def channel_op(
        self,
        swarm_id: str,
        *,
        caller: str,
        op: str,
        channel: str | None = None,
        topic: str = "",
        member_name: str | None = None,
    ) -> dict[str, Any]:
        if op == "list":
            rows = await self._store.list_channels(swarm_id)
            members = await self._store.list_members(swarm_id)
            counts = {
                ch.name: sum(1 for m in members if m.state != "killed" and ch.name in m.channels)
                for ch in rows
            }
            return {
                "channels": [{**ch.to_dict(), "subscribers": counts.get(ch.name, 0)} for ch in rows]
            }
        if op == "create":
            if caller != "coordinator":
                raise SwarmPermissionError("Only the coordinator may create channels.")
            if not channel:
                raise SwarmValidationError("channel name is required.")
            cname = validate_channel_name(channel, allow_main=False)
            if await self._store.get_channel(swarm_id, cname) is not None:
                raise SwarmValidationError(f"Channel {cname!r} already exists.")
            created = await self._store.create_channel(
                swarm_id=swarm_id, name=cname, topic=topic.strip(), creator=caller
            )
            await self._emit_swarm_updated(swarm_id)
            return created.to_dict()
        if op == "archive":
            if caller != "coordinator":
                raise SwarmPermissionError("Only the coordinator may archive channels.")
            if not channel:
                raise SwarmValidationError("channel name is required.")
            cname = validate_channel_name(channel, allow_main=False)
            updated = await self._store.set_channel_archived(swarm_id, cname, archived=True)
            if updated is None:
                raise SwarmValidationError(f"Unknown channel {cname!r}.")
            await self._emit_swarm_updated(swarm_id)
            return updated.to_dict()
        if op in {"subscribe", "unsubscribe"}:
            if not channel:
                raise SwarmValidationError("channel name is required.")
            cname = validate_channel_name(channel, allow_main=False)
            ch_row = await self._store.get_channel(swarm_id, cname)
            if ch_row is None:
                raise SwarmValidationError(f"Unknown channel {cname!r}.")
            target_name = (member_name or caller).strip()
            target = await self._store.get_member(swarm_id, target_name)
            if target is None or target.state == "killed":
                raise SwarmValidationError(f"Unknown live member {target_name!r}.")
            if caller != "coordinator" and target.name != caller and target.added_by != caller:
                raise SwarmPermissionError(
                    f"Member {caller!r} may only update channel subscriptions for itself or its helpers."
                )
            next_chans = list(target.channels)
            if op == "subscribe" and cname not in next_chans:
                next_chans.append(cname)
            elif op == "unsubscribe" and cname in next_chans:
                next_chans.remove(cname)
            updated_member = await self._store.set_member_channels(
                swarm_id, target.name, next_chans
            )
            await self._emit_swarm_updated(swarm_id)
            return updated_member.to_dict() if updated_member else {}
        raise SwarmValidationError(f"Unsupported channel op {op!r}.")

    async def post_message(
        self,
        swarm_id: str,
        *,
        sender: str,
        text: str,
        channel: str | None = None,
    ) -> BoardMessage:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        sender_member = await self._store.get_member(swarm_id, sender)
        if sender_member is None or sender_member.state == "killed":
            raise SwarmPermissionError(f"Sender {sender!r} is not an active member.")
        if sender_member.role == "narrator":
            raise SwarmPermissionError("The narrator must never post to the board.")
        cleaned_text = text.strip()
        if not cleaned_text:
            raise SwarmValidationError("Message text cannot be empty.")

        resolved_channel = (
            validate_channel_name(channel, allow_main=True)
            if channel
            else (
                next((c for c in sender_member.channels if c != "main"), "main")
                if sender_member.role == "worker"
                else "main"
            )
        )
        ch_row = await self._store.get_channel(swarm_id, resolved_channel)
        if ch_row is None:
            raise SwarmValidationError(f"Unknown channel {resolved_channel!r}.")
        if ch_row.archived:
            raise SwarmValidationError(f"Channel #{resolved_channel} is archived.")

        mentions, channel_mentions = parse_mentions(cleaned_text)
        msg = await self._store.append_message(
            swarm_id=swarm_id,
            channel=resolved_channel,
            sender=sender,
            text=cleaned_text,
            mentions=mentions,
            channel_mentions=channel_mentions,
            is_done=is_done_message(cleaned_text),
            is_stall=is_stall_message(cleaned_text),
        )
        await self._emit(swarm_id, {"type": "SwarmMessage", **msg.to_dict()})
        if sender == "coordinator" and msg.is_done and not msg.mentions:
            await self._store.update_swarm(swarm_id, status="done")
            self._cancel_stall_monitor(swarm_id)
            await self._emit_swarm_updated(swarm_id)
        await self._emit_overview_updated(swarm_id)

        self._reset_stall_quiet_counter(swarm_id)
        await self._route_wakeups(swarm, msg)
        return msg

    async def _route_wakeups(self, swarm: SwarmRecord, msg: BoardMessage) -> None:
        members = await self._store.list_members(swarm.swarm_id)
        for member in members:
            if member.state == "killed" or member.name == msg.sender:
                continue
            if member.state == "working":
                continue
            matches = _message_matches_member_filter(
                member,
                msg,
                mentions_only=member.parked_mentions_only,
            )
            if not matches:
                continue
            wake_text = (
                f"{SWARM_WAKE_PREFIX}\n"
                f"New board post #{msg.seq} in #{msg.channel} from `{msg.sender}`:\n{msg.text}"
            )
            dispatched = await self._dispatch_wake(swarm, member, wake_text)
            if dispatched:
                await self._store.mark_read(swarm.swarm_id, member.name, msg.seq)

    async def read_board(
        self,
        swarm_id: str,
        *,
        reader: str,
        since: int = 0,
        limit: int = 100,
        channel: str | None = None,
        status: bool = False,
    ) -> dict[str, Any]:
        if status:
            return await self.status_table(swarm_id)
        member = await self._store.get_member(swarm_id, reader)
        visible = _visible_channels_for(member)
        target_channel: str | None = None
        if channel is not None and channel.strip():
            raw = channel.strip()
            target_channel = "*" if raw == "*" else validate_channel_name(raw, allow_main=True)
        messages = await self._store.read_messages(
            swarm_id,
            since=max(0, int(since)),
            channel=target_channel,
            visible_channels=visible,
            limit=max(1, min(int(limit), 200)),
        )
        head = await self._store.head_seq(swarm_id)
        if member is not None:
            cursor = messages[-1].seq if messages else min(head, max(0, int(since)))
            if cursor > member.last_read_seq:
                await self._store.mark_read(swarm_id, reader, cursor)
        return {
            "head_seq": head,
            "messages": [m.to_dict() for m in messages],
        }

    async def swarm_wait(
        self,
        swarm_id: str,
        *,
        member_name: str,
        since: int,
        mentions_only: bool = True,
    ) -> dict[str, Any]:
        member = await self._store.get_member(swarm_id, member_name)
        if member is None or member.state == "killed":
            raise SwarmValidationError(f"Unknown live member {member_name!r}.")
        candidates = await self._store.read_messages(
            swarm_id,
            since=max(0, int(since)),
            channel="*",
            limit=200,
        )
        matching = [
            m
            for m in candidates
            if _message_matches_member_filter(member, m, mentions_only=mentions_only)
        ]
        if matching:
            await self._store.mark_read(swarm_id, member_name, matching[-1].seq)
            return {
                "parked": False,
                "messages": [m.to_dict() for m in matching],
            }
        parked_member = await self._store.park_member(
            swarm_id,
            member_name,
            since=max(0, int(since)),
            mentions_only=mentions_only,
        )
        if parked_member is not None:
            await self._emit_member_state(parked_member)
        await self._emit_swarm_updated(swarm_id)
        return {"parked": True, "since": max(0, int(since)), "messages": []}

    async def on_member_turn_started(self, swarm_id: str, member_name: str) -> None:
        existing = await self._store.get_member(swarm_id, member_name)
        if existing is None or existing.state == "killed" or existing.state == "working":
            return
        updated = await self._store.set_member_state(swarm_id, member_name, "working")
        if updated is not None:
            await self._emit_member_state(updated)
        await self._emit_swarm_updated(swarm_id)

    async def on_member_turn_finished(
        self, swarm_id: str, member_name: str, *, error: str | None = None
    ) -> None:
        member = await self._store.get_member(swarm_id, member_name)
        if member is None or member.state == "killed":
            return
        if error:
            updated = await self._store.set_member_state(
                swarm_id, member_name, "waiting", quota_error=error[:500]
            )
            if updated is not None:
                await self._emit_member_state(updated)
            if member_name != "coordinator":
                swarm_for_alert = await self._store.get_swarm(swarm_id)
                alert_text = (
                    f"@coordinator [error] `{member_name}` failed on model "
                    f"`{member.model_name or 'default'}`: {error[:300]}"
                )
                alert_msg = await self._store.append_message(
                    swarm_id=swarm_id,
                    channel="main",
                    sender="system",
                    text=alert_text,
                    mentions=("coordinator",),
                    channel_mentions=(),
                    is_done=False,
                    is_stall=False,
                )
                await self._emit(swarm_id, {"type": "SwarmMessage", **alert_msg.to_dict()})
                await self._emit_overview_updated(swarm_id)
                if swarm_for_alert is not None:
                    await self._route_wakeups(swarm_for_alert, alert_msg)
            await self._emit_swarm_updated(swarm_id)
            return

        updated = await self._store.set_member_state(
            swarm_id, member_name, "waiting", clear_quota_error=True
        )
        if updated is not None:
            await self._emit_member_state(updated)
        await self._emit_swarm_updated(swarm_id)
        if member.role == "narrator":
            await self._emit_overview_updated(swarm_id)

        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None:
            return
        fresh = await self._store.get_member(swarm_id, member_name)
        if fresh is None or fresh.state != "waiting":
            return
        unseen = await self._store.read_messages(
            swarm_id,
            since=max(fresh.last_read_seq, fresh.parked_since),
            channel="*",
            limit=50,
        )
        matching = [
            m
            for m in unseen
            if _message_matches_member_filter(fresh, m, mentions_only=fresh.parked_mentions_only)
        ]
        if matching:
            latest = matching[-1]
            if fresh.agent_kind != "native":
                wake_text = _format_inline_catchup_wake(matching)
                dispatched = await self._dispatch_wake(swarm, fresh, wake_text)
                if dispatched:
                    await self._store.mark_read(swarm_id, member_name, latest.seq)
            else:
                wake_text = (
                    f"{SWARM_WAKE_PREFIX}\n"
                    f"You received {len(matching)} new board post(s) while working (latest #{latest.seq} in #{latest.channel}). Call `read_board(since={fresh.last_read_seq})`."
                )
                await self._dispatch_wake(swarm, fresh, wake_text)

    async def handle_external_turn_event(
        self,
        swarm_id: str,
        member_name: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        member = await self._store.get_member(swarm_id, member_name)
        if member is None or member.state == "killed":
            raise SwarmValidationError(f"Unknown live member {member_name!r}.")
        event_kind = str(payload.get("event") or "").strip()
        if event_kind == "started":
            await self.on_member_turn_started(swarm_id, member_name)
            return {"ok": True}
        if event_kind == "model_reported":
            model_name = str(payload.get("model_name") or "").strip()
            if model_name:
                updated = await self._store.set_member_model(
                    swarm_id,
                    member_name,
                    model_provider=member.model_provider,
                    model_name=model_name,
                    clear_quota_error=False,
                )
                if updated is not None:
                    await self._emit_member_state(updated)
            return {"ok": True}
        if event_kind in {
            "delta",
            "tool_call",
            "tool_result",
            "assistant_message",
            "user_message",
        }:
            if self._record_external_transcript is not None:
                await self._record_external_transcript(swarm_id, member, payload)
            return {"ok": True}
        if event_kind == "finished":
            model_name = str(payload.get("model_name") or "").strip()
            if model_name:
                await self._store.set_member_model(
                    swarm_id,
                    member_name,
                    model_provider=member.model_provider,
                    model_name=model_name,
                    clear_quota_error=False,
                )
            if self._record_external_transcript is not None:
                await self._record_external_transcript(swarm_id, member, payload)
            error_raw = payload.get("error")
            error_str = (
                str(error_raw).strip() if isinstance(error_raw, str) and error_raw.strip() else None
            )
            await self.on_member_turn_finished(swarm_id, member_name, error=error_str)
            return {"ok": True}
        raise SwarmValidationError(f"Unsupported external turn event {event_kind!r}.")

    async def update_settings(
        self,
        swarm_id: str,
        *,
        llm_narrator_enabled: bool | None = None,
        llm_monitor_enabled: bool | None = None,
        allowed_agents: list[str] | None = None,
        update_allowed_agents: bool = False,
    ) -> SwarmRecord:
        swarm = await self._store.update_swarm(
            swarm_id,
            llm_narrator_enabled=llm_narrator_enabled,
            llm_monitor_enabled=llm_monitor_enabled,
            allowed_agents=allowed_agents,
            update_allowed_agents=update_allowed_agents,
        )
        if swarm is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        members = await self._store.list_members(swarm_id)
        if llm_narrator_enabled is True:
            live_narrator = next(
                (m for m in members if m.state != "killed" and is_narrator_name(m.name)), None
            )
            if live_narrator is None:
                name = await self._next_numbered_role_name(swarm_id, "narrator")
                await self.add_members(
                    swarm_id,
                    caller="coordinator",
                    name=name,
                    role="narrator",
                    brief="You are this swarm's narrator. Never call post_message. Maintain view.json and prefs.md in SWARM_DIR.",
                )
        elif llm_narrator_enabled is False:
            for m in members:
                if m.state != "killed" and is_narrator_name(m.name):
                    await self.kill_member(swarm_id, caller="coordinator", name=m.name)

        if llm_monitor_enabled is True:
            live_monitor = next(
                (m for m in members if m.state != "killed" and is_monitor_name(m.name)), None
            )
            if live_monitor is None:
                name = await self._next_numbered_role_name(swarm_id, "monitor")
                await self.add_members(
                    swarm_id,
                    caller="coordinator",
                    name=name,
                    role="monitor",
                    brief="You are this swarm's stall monitor. Post only to break a stall.",
                )
        elif llm_monitor_enabled is False:
            for m in members:
                if m.state != "killed" and is_monitor_name(m.name):
                    await self.kill_member(swarm_id, caller="coordinator", name=m.name)
            self._ensure_stall_monitor(swarm_id)

        await self._emit_swarm_updated(swarm_id)
        await self._emit_overview_updated(swarm_id)
        return swarm

    async def send_feedback(
        self, swarm_id: str, *, text: str, apply_default: bool = False
    ) -> BoardMessage:
        cleaned = text.strip()
        if not cleaned:
            raise SwarmValidationError("Feedback text cannot be empty.")
        marker = "user feedback (default):" if apply_default else "user feedback:"
        return await self.post_message(
            swarm_id,
            sender="coordinator",
            text=f"@narrator {marker} {cleaned}",
            channel="main",
        )

    async def stop_swarm(self, swarm_id: str) -> SwarmRecord:
        self._cancel_stall_monitor(swarm_id)
        members = await self._store.list_members(swarm_id)
        for m in members:
            if m.role == "coordinator" or m.state == "killed":
                continue
            if m.agent_kind != "native":
                if self._cancel_external_member is not None:
                    await self._cancel_external_member(swarm_id, m.name, False)
            elif self._cancel_member is not None and m.state == "working":
                await self._cancel_member(m.session_id)
            updated = await self._store.set_member_state(swarm_id, m.name, "stopped")
            if updated is not None:
                await self._emit_member_state(updated)
        updated_swarm = await self._store.update_swarm(swarm_id, status="stopped")
        if updated_swarm is None:
            raise SwarmValidationError(f"Unknown swarm {swarm_id!r}.")
        await self._emit_swarm_updated(swarm_id)
        await self._emit_overview_updated(swarm_id)
        return updated_swarm

    def _reset_stall_quiet_counter(self, swarm_id: str) -> None:
        state = self._stall_state.setdefault(
            swarm_id,
            {
                "last_head": -1,
                "quiet_ticks": 0,
                "last_sig": None,
                "sig_alerts": 0,
                "ticks_since_alert": 0,
                "pinged_mentions": set(),
            },
        )
        state["quiet_ticks"] = 0

    def _ensure_stall_monitor(self, swarm_id: str) -> None:
        if self._closed:
            return
        existing = self._stall_tasks.get(swarm_id)
        if existing is not None and not existing.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._stall_tasks[swarm_id] = loop.create_task(self._stall_loop(swarm_id))

    def _cancel_stall_monitor(self, swarm_id: str) -> None:
        task = self._stall_tasks.pop(swarm_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _stall_loop(self, swarm_id: str) -> None:
        interval = self._stall_tick_s if self._stall_tick_s is not None else _stall_tick_seconds()
        try:
            while not self._closed:
                await asyncio.sleep(interval)
                keep_going = await self.run_stall_check_once(swarm_id)
                if not keep_going:
                    break
        except asyncio.CancelledError:
            pass
        finally:
            if self._stall_tasks.get(swarm_id) is asyncio.current_task():
                self._stall_tasks.pop(swarm_id, None)

    async def run_stall_check_once(self, swarm_id: str) -> bool:
        swarm = await self._store.get_swarm(swarm_id)
        if swarm is None or swarm.status != "active":
            return False
        members = await self._store.list_members(swarm_id)
        live = [m for m in members if m.state != "killed"]
        if any(is_monitor_name(m.name) for m in live):
            return True
        if any(m.state == "working" for m in live):
            return True
        workers = [m for m in live if m.role == "worker"]
        if not workers:
            return True

        messages = await self._store.read_messages(swarm_id, since=0, channel="*", limit=500)
        head = messages[-1].seq if messages else 0
        state = self._stall_state.setdefault(
            swarm_id,
            {
                "last_head": -1,
                "quiet_ticks": 0,
                "last_sig": None,
                "sig_alerts": 0,
                "ticks_since_alert": 0,
                "pinged_mentions": set(),
            },
        )
        if head == state["last_head"]:
            state["quiet_ticks"] += 1
        else:
            state["last_head"] = head
            state["quiet_ticks"] = 0
        if state["quiet_ticks"] >= QUIET_TICKS_BEFORE_DORMANT:
            return False

        coord = next((m for m in live if m.role == "coordinator"), None)
        alert_text: str | None = None
        alert_sig: str | None = None

        if coord is not None and messages:
            unread_for_coord = [
                m
                for m in messages
                if m.seq > coord.last_read_seq
                and m.sender != "coordinator"
                and _is_member_mentioned(coord, m.mentions, m.channel_mentions)
            ]
            if unread_for_coord:
                seqs = ", ".join(f"#{m.seq}" for m in unread_for_coord[-3:])
                alert_sig = f"coord-unread:{unread_for_coord[-1].seq}"
                alert_text = f"@coordinator [stall] Unread post(s) {seqs}; all members are waiting."

        if alert_text is None:
            for member in workers:
                unanswered = [
                    m
                    for m in messages
                    if m.sender != member.name
                    and not m.is_stall
                    and m.seq > member.last_post_seq
                    and _is_member_mentioned(member, m.mentions, m.channel_mentions)
                ]
                if unanswered:
                    latest = unanswered[-1]
                    ping_key = f"{member.name}:{latest.seq}"
                    if ping_key not in state["pinged_mentions"]:
                        state["pinged_mentions"].add(ping_key)
                        alert_sig = f"ping:{ping_key}"
                        alert_text = f"@{member.name} [stall] #{latest.seq} is for you."
                    else:
                        alert_sig = f"escalate:{ping_key}"
                        alert_text = (
                            f"@coordinator [stall] `{member.name}` has not answered #{latest.seq} "
                            f"after a re-ping; consider switching its model."
                        )
                    break

        if alert_text is None:
            latest_seq = messages[-1].seq if messages else 0
            alert_sig = f"idle:{latest_seq}"
            summary = ", ".join(f"{m.name}(#{m.last_post_seq})" for m in workers[:6])
            alert_text = f"@coordinator [stall] All workers waiting with no [done]; {summary}."

        if alert_sig == state["last_sig"]:
            state["ticks_since_alert"] += 1
            if state["sig_alerts"] >= MAX_ALERTS_PER_STALL:
                return True
            if state["ticks_since_alert"] < TICKS_BETWEEN_REPEAT_ALERTS:
                return True
        else:
            state["last_sig"] = alert_sig
            state["sig_alerts"] = 0
            state["ticks_since_alert"] = 0

        state["sig_alerts"] += 1
        state["ticks_since_alert"] = 0
        await self._store.append_message(
            swarm_id=swarm_id,
            channel="main",
            sender="monitor",
            text=alert_text,
            mentions=parse_mentions(alert_text)[0],
            channel_mentions=parse_mentions(alert_text)[1],
            is_done=False,
            is_stall=True,
        )
        newest = await self._store.read_messages(swarm_id, since=head, channel="main", limit=1)
        if newest:
            msg = newest[0]
            await self._emit(swarm_id, {"type": "SwarmMessage", **msg.to_dict()})
            await self._emit_overview_updated(swarm_id)
            await self._route_wakeups(swarm, msg)
        return True
