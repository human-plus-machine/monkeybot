from __future__ import annotations

import json
from typing import Any

from monkeybot.core.swarm.models import MemberRole, WorkspaceMode
from monkeybot.core.swarm.runtime import SwarmRuntime
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.types.types_tools import ToolDef


def _json_ok(payload: dict[str, Any]) -> ToolExecutionResult:
    return ToolExecutionResult.ok_text(json.dumps(payload, ensure_ascii=False))


class SwarmControlTool:
    def __init__(self, runtime: SwarmRuntime, *, swarm_id: str, member_name: str) -> None:
        self._runtime = runtime
        self._swarm_id = swarm_id
        self._member_name = member_name
        self.tool_def = ToolDef(
            "swarm",
            (
                "Manage the swarm roster, available agents, models, channels, title, and Overview plan. "
                "Actions: status, agents, models, add, model, kill, title, channel, plan."
            ),
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "status",
                            "agents",
                            "models",
                            "add",
                            "model",
                            "kill",
                            "title",
                            "channel",
                            "plan",
                        ],
                    },
                    "name": {"type": "string"},
                    "brief": {"type": "string"},
                    "agent": {"type": "string"},
                    "model": {"type": "string"},
                    "thinking_level": {
                        "type": "string",
                        "enum": ["none", "low", "medium", "high", "xhigh", "max"],
                    },
                    "cwd": {"type": "string"},
                    "workspace": {"type": "string", "enum": ["inherit", "share", "branch"]},
                    "fork": {"type": "string"},
                    "channels": {"type": "array", "items": {"type": "string"}},
                    "n": {"type": "integer"},
                    "tasks": {"type": "array", "items": {"type": "string"}},
                    "title": {"type": "string"},
                    "op": {
                        "type": "string",
                        "enum": ["create", "list", "subscribe", "unsubscribe", "archive"],
                    },
                    "channel": {"type": "string"},
                    "topic": {"type": "string"},
                    "member": {"type": "string"},
                    "plan": {"type": "object"},
                },
                "required": ["action"],
            },
        )

    async def execute(self, args: dict[str, Any]) -> ToolExecutionResult:
        action = str(args.get("action") or "").strip()
        try:
            if action == "status":
                return _json_ok(await self._runtime.status_table(self._swarm_id))
            if action == "agents":
                return _json_ok(await self._runtime.list_agents(self._swarm_id))
            if action == "models":
                return _json_ok({"models": self._runtime.list_models()})
            if action == "title":
                swarm = await self._runtime.set_title(
                    self._swarm_id,
                    caller=self._member_name,
                    title=str(args.get("title") or ""),
                )
                return _json_ok(swarm.to_dict())
            if action == "plan":
                raw_plan = args.get("plan")
                if not isinstance(raw_plan, dict):
                    return ToolExecutionResult.err("plan object is required for action='plan'.")
                saved = await self._runtime.update_plan(
                    self._swarm_id, caller=self._member_name, plan_raw=raw_plan
                )
                return _json_ok({"ok": True, "plan": saved})
            if action == "add":
                name = str(args.get("name") or "").strip()
                brief = str(args.get("brief") or "").strip()
                if not name or not brief:
                    return ToolExecutionResult.err("name and brief are required for action='add'.")
                workspace_raw = str(args.get("workspace") or "inherit").strip()
                workspace: WorkspaceMode = (
                    workspace_raw if workspace_raw in {"inherit", "share", "branch"} else "inherit"  # type: ignore[assignment]
                )
                channels_raw = args.get("channels")
                channels = (
                    [str(c) for c in channels_raw if isinstance(c, str)]
                    if isinstance(channels_raw, list)
                    else None
                )
                tasks_raw = args.get("tasks")
                tasks = (
                    [str(t) for t in tasks_raw if isinstance(t, str)]
                    if isinstance(tasks_raw, list)
                    else None
                )
                n_val = args.get("n")
                n_int = int(n_val) if isinstance(n_val, int) and n_val > 1 else None
                created = await self._runtime.add_members(
                    self._swarm_id,
                    caller=self._member_name,
                    name=name,
                    brief=brief,
                    agent=str(args["agent"]).strip() if args.get("agent") else None,
                    model=str(args["model"]).strip() if args.get("model") else None,
                    thinking_level=(
                        str(args["thinking_level"]).strip() if args.get("thinking_level") else None
                    ),
                    cwd=str(args["cwd"]).strip() if args.get("cwd") else None,
                    workspace=workspace,
                    fork=str(args["fork"]).strip() if args.get("fork") else None,
                    channels=channels,
                    n=n_int,
                    tasks=tasks,
                )
                return _json_ok({"added": [m.to_dict() for m in created]})
            if action == "kill":
                name = str(args.get("name") or "").strip()
                if not name:
                    return ToolExecutionResult.err("name is required for action='kill'.")
                killed = await self._runtime.kill_member(
                    self._swarm_id, caller=self._member_name, name=name
                )
                return _json_ok({"killed": killed})
            if action == "model":
                target = str(args.get("name") or self._member_name).strip()
                model_spec = str(args["model"]).strip() if args.get("model") else None
                thinking_level = (
                    str(args["thinking_level"]).strip() if args.get("thinking_level") else None
                )
                updated = await self._runtime.switch_model(
                    self._swarm_id,
                    caller=self._member_name,
                    target_name=target,
                    model_spec=model_spec,
                    thinking_level=thinking_level,
                )
                return _json_ok({"updated": [m.to_dict() for m in updated]})
            if action == "channel":
                op = str(args.get("op") or "list").strip()
                result = await self._runtime.channel_op(
                    self._swarm_id,
                    caller=self._member_name,
                    op=op,
                    channel=str(args["channel"]).strip() if args.get("channel") else None,
                    topic=str(args.get("topic") or ""),
                    member_name=str(args["member"]).strip() if args.get("member") else None,
                )
                return _json_ok(result)
            return ToolExecutionResult.err(f"Unknown swarm action {action!r}.")
        except Exception as exc:
            return ToolExecutionResult.err(str(exc))


class PostMessageTool:
    def __init__(self, runtime: SwarmRuntime, *, swarm_id: str, member_name: str) -> None:
        self._runtime = runtime
        self._swarm_id = swarm_id
        self._member_name = member_name
        self.tool_def = ToolDef(
            "post_message",
            "Post a message to the shared swarm board. Use @name, @#channel, or @all to wake peers.",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "channel": {"type": "string"},
                },
                "required": ["text"],
            },
        )

    async def execute(self, args: dict[str, Any]) -> ToolExecutionResult:
        try:
            msg = await self._runtime.post_message(
                self._swarm_id,
                sender=self._member_name,
                text=str(args.get("text") or ""),
                channel=str(args["channel"]).strip() if args.get("channel") else None,
            )
            return _json_ok(msg.to_dict())
        except Exception as exc:
            return ToolExecutionResult.err(str(exc))


class ReadBoardTool:
    def __init__(self, runtime: SwarmRuntime, *, swarm_id: str, member_name: str) -> None:
        self._runtime = runtime
        self._swarm_id = swarm_id
        self._member_name = member_name
        self.tool_def = ToolDef(
            "read_board",
            "Read messages from the swarm board since a sequence number, or read live member status.",
            {
                "type": "object",
                "properties": {
                    "since": {"type": "integer"},
                    "limit": {"type": "integer"},
                    "channel": {"type": "string"},
                    "status": {"type": "boolean"},
                },
            },
            read_only=True,
        )

    async def execute(self, args: dict[str, Any]) -> ToolExecutionResult:
        try:
            since = int(args.get("since") or 0)
            limit = int(args.get("limit") or 100)
            channel = str(args["channel"]).strip() if args.get("channel") else None
            status = bool(args.get("status") or False)
            return _json_ok(
                await self._runtime.read_board(
                    self._swarm_id,
                    reader=self._member_name,
                    since=since,
                    limit=limit,
                    channel=channel,
                    status=status,
                )
            )
        except Exception as exc:
            return ToolExecutionResult.err(str(exc))


class SwarmWaitTool:
    def __init__(self, runtime: SwarmRuntime, *, swarm_id: str, member_name: str) -> None:
        self._runtime = runtime
        self._swarm_id = swarm_id
        self._member_name = member_name
        self.tool_def = ToolDef(
            "swarm_wait",
            "Sleep at zero tokens until a matching board message arrives after `since`. When parked, this ends your current turn immediately; emit any user-facing reply text before calling swarm_wait.",
            {
                "type": "object",
                "properties": {
                    "since": {"type": "integer"},
                    "mentions_only": {"type": "boolean"},
                },
                "required": ["since"],
            },
        )

    async def execute(self, args: dict[str, Any]) -> ToolExecutionResult:
        try:
            since = int(args.get("since") or 0)
            mentions_only = (
                True if args.get("mentions_only") is None else bool(args["mentions_only"])
            )
            result = await self._runtime.swarm_wait(
                self._swarm_id,
                member_name=self._member_name,
                since=since,
                mentions_only=mentions_only,
            )
            payload = json.dumps(result, ensure_ascii=False)
            if result.get("parked"):
                return ToolExecutionResult.park_text(payload)
            return ToolExecutionResult.ok_text(payload)
        except Exception as exc:
            return ToolExecutionResult.err(str(exc))


def build_swarm_tools(
    runtime: SwarmRuntime,
    *,
    swarm_id: str,
    member_name: str,
    role: MemberRole,
) -> list[Any]:
    tools: list[Any] = [
        SwarmControlTool(runtime, swarm_id=swarm_id, member_name=member_name),
        ReadBoardTool(runtime, swarm_id=swarm_id, member_name=member_name),
        SwarmWaitTool(runtime, swarm_id=swarm_id, member_name=member_name),
    ]
    if role != "narrator":
        tools.append(PostMessageTool(runtime, swarm_id=swarm_id, member_name=member_name))
    return tools
