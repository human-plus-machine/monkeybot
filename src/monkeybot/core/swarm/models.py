from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

MemberState = Literal["waiting", "working", "stopped", "killed"]
MemberRole = Literal["coordinator", "worker", "narrator", "monitor"]
MemberAgentKind = Literal["native", "coding-agent", "configured"]
WorkspaceMode = Literal["inherit", "share", "branch"]
SwarmStatus = Literal["active", "done", "stopped"]

NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
RESERVED_MEMBER_NAMES = frozenset({"all", "coordinator"})
SCREENSHOT_LINE_PATTERN = re.compile(r"^\s*Screenshot:\s*([^|\n]+?)\s*\|\s*(.+?)\s*$", re.MULTILINE)
INLINE_CODE_PATTERN = re.compile(r"`[^`]*`")
CHANNEL_MENTION_PATTERN = re.compile(r"(?<![\w/])@#([a-z0-9][a-z0-9_-]{0,23})\b")
MEMBER_MENTION_PATTERN = re.compile(r"(?<![\w/])@([a-z0-9][a-z0-9_-]{0,23})\b")
DONE_MARKER_PATTERN = re.compile(
    r"^\s*(?:@#?[a-z0-9][a-z0-9_-]{0,23}\s+)*\[done\](?:\s|$|:)",
    re.IGNORECASE,
)
STALL_MARKER_PATTERN = re.compile(
    r"^\s*(?:@#?[a-z0-9][a-z0-9_-]{0,23}\s+)*\[stall\](?:\s|$|:)",
    re.IGNORECASE,
)
NUMBERED_SUFFIX_PATTERN = re.compile(r"^(?P<base>.+)-(?P<index>[1-9][0-9]*)$")
ALLOWED_REEL_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
ALLOWED_OVERVIEW_ACTIONS = frozenset({"open_conv", "board_post", "url", "file"})


class SwarmValidationError(ValueError):
    pass


class SwarmPermissionError(PermissionError):
    pass


class WorktreeUnsupportedError(RuntimeError):
    pass


def validate_member_name(name: str, *, allow_coordinator: bool = False) -> str:
    cleaned = name.strip()
    if not NAME_PATTERN.match(cleaned):
        raise SwarmValidationError(
            f"Invalid member name {name!r}; use lowercase a-z, 0-9, -, _ (1-24 chars)."
        )
    if cleaned == "all":
        raise SwarmValidationError("Member name 'all' is reserved.")
    if not allow_coordinator and (cleaned == "coordinator" or cleaned.startswith("coordinator-")):
        raise SwarmValidationError(f"Member name {cleaned!r} is reserved.")
    return cleaned


def validate_channel_name(name: str, *, allow_main: bool = False) -> str:
    cleaned = name.strip().lstrip("#")
    if not NAME_PATTERN.match(cleaned):
        raise SwarmValidationError(
            f"Invalid channel name {name!r}; use lowercase a-z, 0-9, -, _ (1-24 chars)."
        )
    if cleaned == "main" and not allow_main:
        raise SwarmValidationError("Channel 'main' is reserved.")
    return cleaned


def member_matches_mention(member_name: str, mention: str) -> bool:
    if mention == "all":
        return True
    if member_name == mention:
        return True
    if member_name.startswith(f"{mention}-"):
        suffix = member_name[len(mention) + 1 :]
        if suffix.isdigit():
            return True
    return False


def base_group_name(member_name: str) -> str:
    match = NUMBERED_SUFFIX_PATTERN.match(member_name)
    return match.group("base") if match else member_name


def is_narrator_name(name: str) -> bool:
    return name == "narrator" or (
        name.startswith("narrator-") and name[len("narrator-") :].isdigit()
    )


def is_monitor_name(name: str) -> bool:
    return name == "monitor" or (name.startswith("monitor-") and name[len("monitor-") :].isdigit())


def parse_mentions(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    scrubbed = INLINE_CODE_PATTERN.sub(" ", text)
    channel_mentions: list[str] = []
    for match in CHANNEL_MENTION_PATTERN.finditer(scrubbed):
        channel = match.group(1)
        if channel == "main":
            raise SwarmValidationError("Use @all instead of @#main.")
        if channel not in channel_mentions:
            channel_mentions.append(channel)
    member_mentions: list[str] = []
    for match in MEMBER_MENTION_PATTERN.finditer(scrubbed):
        start = match.start()
        if start + 1 < len(scrubbed) and scrubbed[start + 1] == "#":
            continue
        target = match.group(1)
        if target not in member_mentions:
            member_mentions.append(target)
    return tuple(member_mentions), tuple(channel_mentions)


def is_done_message(text: str) -> bool:
    scrubbed = INLINE_CODE_PATTERN.sub(" ", text)
    return bool(DONE_MARKER_PATTERN.match(scrubbed))


def is_stall_message(text: str) -> bool:
    scrubbed = INLINE_CODE_PATTERN.sub(" ", text)
    return bool(STALL_MARKER_PATTERN.match(scrubbed))


def extract_screenshot_lines(text: str) -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    for match in SCREENSHOT_LINE_PATTERN.finditer(text):
        raw_path = match.group(1).strip()
        caption = match.group(2).strip()
        if raw_path and caption:
            results.append((raw_path, caption))
    return results


@dataclass(frozen=True)
class SwarmRecord:
    swarm_id: str
    coordinator_session_id: str
    title: str
    status: SwarmStatus
    llm_narrator_enabled: bool
    llm_monitor_enabled: bool
    created_at_ms: int
    updated_at_ms: int
    allowed_agents: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "swarm_id": self.swarm_id,
            "coordinator_session_id": self.coordinator_session_id,
            "title": self.title,
            "status": self.status,
            "llm_narrator_enabled": self.llm_narrator_enabled,
            "llm_monitor_enabled": self.llm_monitor_enabled,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
            "allowed_agents": list(self.allowed_agents)
            if self.allowed_agents is not None
            else None,
        }


@dataclass(frozen=True)
class SwarmChannel:
    swarm_id: str
    name: str
    topic: str
    creator: str
    archived: bool
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "swarm_id": self.swarm_id,
            "name": self.name,
            "topic": self.topic,
            "creator": self.creator,
            "archived": self.archived,
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True)
class SwarmMember:
    swarm_id: str
    name: str
    session_id: str
    role: MemberRole
    added_by: str
    model_provider: str | None
    model_name: str | None
    workspace_mode: WorkspaceMode
    workspace_path: str | None
    worktree_branch: str | None
    state: MemberState
    channels: tuple[str, ...]
    parked_since: int
    parked_mentions_only: bool
    last_read_seq: int
    last_post_seq: int
    last_post_at_ms: int | None
    quota_error: str | None
    created_at_ms: int
    updated_at_ms: int
    agent_kind: MemberAgentKind = "native"
    agent_id: str | None = None
    agent_label: str | None = None
    thinking_level: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "swarm_id": self.swarm_id,
            "name": self.name,
            "session_id": self.session_id,
            "role": self.role,
            "added_by": self.added_by,
            "agent_kind": self.agent_kind,
            "agent_id": self.agent_id,
            "agent_label": self.agent_label,
            "model_provider": self.model_provider,
            "model_name": self.model_name,
            "thinking_level": self.thinking_level,
            "workspace_mode": self.workspace_mode,
            "workspace_path": self.workspace_path,
            "worktree_branch": self.worktree_branch,
            "state": self.state,
            "channels": list(self.channels),
            "parked_since": self.parked_since,
            "parked_mentions_only": self.parked_mentions_only,
            "last_read_seq": self.last_read_seq,
            "last_post_seq": self.last_post_seq,
            "last_post_at_ms": self.last_post_at_ms,
            "quota_error": self.quota_error,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


@dataclass(frozen=True)
class BoardMessage:
    swarm_id: str
    seq: int
    channel: str
    sender: str
    text: str
    mentions: tuple[str, ...]
    channel_mentions: tuple[str, ...]
    is_done: bool
    is_stall: bool
    created_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "swarm_id": self.swarm_id,
            "seq": self.seq,
            "channel": self.channel,
            "sender": self.sender,
            "text": self.text,
            "mentions": list(self.mentions),
            "channel_mentions": list(self.channel_mentions),
            "is_done": self.is_done,
            "is_stall": self.is_stall,
            "created_at_ms": self.created_at_ms,
        }


@dataclass(frozen=True)
class SwarmPlanThread:
    id: str
    title: str
    goal: str
    tasks: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "goal": self.goal,
            "tasks": list(self.tasks),
        }


@dataclass(frozen=True)
class SwarmPlan:
    goal_title: str
    goal_line: str
    tasks: dict[str, str] = field(default_factory=dict)
    threads: tuple[SwarmPlanThread, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": {"title": self.goal_title, "line": self.goal_line},
            "tasks": dict(self.tasks),
            "threads": [t.to_dict() for t in self.threads],
        }
