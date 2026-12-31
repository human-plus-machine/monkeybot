"""Per-turn context assembly: base prompt file (AGENT.md), memory index, skills, tools."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

import yaml

from monkeybot.core.attachments.config import attachments_enabled_from_env
from monkeybot.core.attachments.tools import load_file_tool_def
from monkeybot.core.config.settings import SessionModeConfig, SubagentConfig
from monkeybot.core.context.project_context import load_project_instructions, repo_overview
from monkeybot.core.layout import resolve_agent_path
from monkeybot.core.mcp.ports_mcp import MCPClientPort, normalize_catalog_mcp_names
from monkeybot.core.mcp.session_visibility import MCPSessionVisibility
from monkeybot.core.memory.subsystem import MemorySubsystem
from monkeybot.core.runtime.events import AgentEvent
from monkeybot.core.tools.background_jobs import DEFAULT_MAX_JOB_SECONDS
from monkeybot.core.tools.read_ledger import FileReadLedger
from monkeybot.core.tools.scope import ALL_TOOLS, ToolScope, filter_tools
from monkeybot.core.tools.types import ToolExecutionResult
from monkeybot.core.tools.workspace_service import AGENT_READ_DEFAULT_LINES
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.todo_list.store import TodoListStore

if TYPE_CHECKING:
    from monkeybot.core.config.snapshot import RuntimeConfig
    from monkeybot.core.llm.provider import Message
    from monkeybot.core.verifier.ledger import GoalLedger
    from monkeybot.core.verifier.mailbox import VerdictMailbox


@runtime_checkable
class CustomTool(Protocol):
    """Protocol for lightweight in-process tools added by framework users.

    Implement this to add any tool that doesn't warrant a full MCP server.
    The ``tool_def`` is advertised to the model; ``execute`` is called by
    :class:`~monkeybot.core.tools.core_tool_executor.CoreToolExecutor` when the
    model invokes the tool by name.

    Example::

        class MyTool:
            tool_def = ToolDef(
                "my_lookup",
                "Look up something.",
                {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            )

            async def execute(self, args: dict) -> str:
                return f"result for {args['query']}"
    """

    tool_def: ToolDef

    async def execute(self, args: dict[str, object]) -> str | ToolExecutionResult: ...


@runtime_checkable
class PendingResponseBusPort(Protocol):
    """Minimal gateway bus surface for Story 5 pending UI responses (keeps core free of gateway imports)."""

    pending_responses: dict[str, asyncio.Future[Any]]

    def register_pending(self, pending_key: str) -> asyncio.Future[Any]: ...

    def resolve_pending(self, pending_key: str, payload: Any) -> bool: ...

    def is_pending_or_terminal(
        self, pending_key: str
    ) -> Literal["pending", "terminated", "unknown"]: ...

    def abandon_pending_timeout(self, pending_key: str) -> None: ...

    def abandon_pending_cancel_all(self) -> None: ...


@runtime_checkable
class EventPublisherPort(Protocol):
    """Minimal sink for parent-session AgentEvents (keeps core free of gateway imports)."""

    async def publish_event(self, event: AgentEvent) -> None:
        """Serialize and publish onto the parent session SSE bus."""
        ...


@dataclass(frozen=True)
class SkillRef:
    """Discovered skill metadata for prompting and listing.

    Attributes:
        name: Directory name under the skills root (or MCP skill name).
        description: First instructional line from SKILL.md (after optional frontmatter).
        disable_model_invocation: When True, hide the skill from automatic model
            discovery (``## Skills`` and ``list_skills``); only explicit user
            ``/slug`` invocation activates it.
        mcp_server: Owning MCP server name when the skill is served via
            ``io.modelcontextprotocol/skills``; ``None`` for local disk skills.
        mcp_uri: Canonical skill URI (e.g. ``skill://spaces/routines``) for MCP skills.
    """

    name: str
    description: str
    disable_model_invocation: bool = False
    mcp_server: str | None = None
    mcp_uri: str | None = None


@dataclass(frozen=True)
class TurnContext:
    """Immutable bundle of everything needed for one agent turn."""

    thread_id: str
    request_id: str
    agent_md: str
    memory_index: list[str]
    skills: list[SkillRef]
    tools: list[ToolDef]
    user_id: str | None
    parent_run_id: str | None
    model: str
    cancelled: asyncio.Event | None = None
    """When set by the parent run (e.g. gateway Stop), tool code may stop side effects early."""
    context_window_tokens: int = 200_000
    """Max input context for pre-flight checks; summarization triggers near this cap."""
    workspace_root: Path | None = None
    """Workspace root for tools and spill file paths (from ``paths.workspace_root``); optional for tests."""
    memory: MemorySubsystem | None = None
    """Memory subsystem for index refresh and search; optional when memory is disabled."""
    sse_bus: PendingResponseBusPort | None = None
    """Gateway session bus for Story 5 pending UI responses; None for CLI / harness."""
    event_publisher: EventPublisherPort | None = None
    """Optional parent SSE publisher for nested subagent progress; None for CLI / tests."""
    subagent_personas: tuple[tuple[str, str], ...] = ()
    """Named subagent types (name, description) advertised to the parent in the harness."""
    catalog_mcp_servers: tuple[str, ...] = ()
    """Configured MCP server names available via ``enable_mcp`` (not connected until activated)."""
    mcp_visibility: MCPSessionVisibility | None = None
    """Per-session idle hiding. ``None`` leaves every connected server visible."""
    scheduled_loops_available: bool = False
    """True when durable loop storage is wired (DB_URL); advertise ``enable_loops`` catalog hint."""
    todo_store: TodoListStore | None = None
    """Session-scoped todo list (parent agent only); mutable store held by frozen context."""
    approvals_persist: Callable[[str, str], bool] | None = None
    """Optional hook to durably persist an "Always allow" approval beyond the
    in-memory session cache — e.g. the ``computer_*`` tools' ``approvals.json``
    overlay (see ``monkeybot.computer.permissions.build_persist_hook``). Passed
    to ``permission.remember_always_approval`` as its ``persist`` kwarg by
    ``tool_dispatch.py`` / ``realtime_loop.py``. None when no such hook is wired
    (the default for every deployment that doesn't enable computer tools)."""
    grants_persist: Callable[..., bool] | None = None
    """Durable persist hook for command/path grants (``core/tools/grant_store.py``),
    distinct from ``approvals_persist`` (the ``computer_*``-only overlay).
    Selected by ``tool_dispatch.py`` when ``Decision.grant_kind`` is set,
    rather than composed with ``approvals_persist`` — the two stores are
    independent by design (see ``grant_store.py`` module docstring)."""
    turn_command_grants: set[str] = dataclasses.field(default_factory=set)
    """Binaries approved ("Allow once" or "Always allow") for ``run_command``
    during this turn — checked by ``CommandTierInspector`` so a second call to
    the same not-yet-allowlisted binary later in the same turn does not ask
    again, without waiting for a durable write. Mutated in place by
    ``tool_dispatch.py``; the dataclass is frozen, but this field's *contents*
    are meant to change within a turn, same pattern as ``todo_store``."""
    turn_path_grants: set[str] = dataclasses.field(default_factory=set)
    """Folders approved for out-of-workspace reads during this turn — same
    turn-scoped role as ``turn_command_grants``, checked by
    ``PathGrantInspector``. A write grant is also recorded here so reads see it."""
    turn_write_path_grants: set[str] = dataclasses.field(default_factory=set)
    """Folders approved for out-of-workspace writes during this turn.
    Checked by ``PathGrantInspector`` and mounted read-write in the shell jail."""
    config: RuntimeConfig | None = None
    """Pinned ``RuntimeConfig`` for this turn. Mid-turn store reloads must not
    change this object; ``None`` when the caller did not pin a snapshot."""
    goal_ledger: GoalLedger | None = None
    """Optional goal ledger (Phase 1). None when verifier.ledger is off."""
    verdict_mailbox: VerdictMailbox | None = None
    """Optional verdict mailbox (Phase 2). None when verifier.tracker is off."""
    project_instructions: str = ""
    """Coding mode: ``AGENTS.md`` (or equivalent) text for the stable prompt prefix; ``""`` if none."""
    repo_overview: str = ""
    """Coding mode: deterministic toolchain + layout summary for the stable prompt prefix."""
    read_ledger: FileReadLedger | None = None
    """Session read/write ledger; mutable store held by the frozen context.
    Shared with ``CoreToolExecutor``. History compaction reads and clears it.
    ``None`` only for tests and embedded executors that skip the check."""
    invoked_skill: SkillRef | None = None
    """Installed skill the user explicitly invoked with a leading `/slug` this turn."""
    background_runs_view: Callable[[], str] | None = None
    """Optional text for the volatile Background subagents section. None when unused."""
    background_jobs_view: Callable[[], str] | None = None
    """Optional text for the volatile Background commands section. None when unused."""
    transcript_view: Callable[[], Sequence[Message]] | None = None
    """Live chat messages for the completion judge. None outside the turn loop."""
    session: str | None = None
    """Chat session when it differs from ``thread_id`` (a conversation branch's
    history thread); read it through :attr:`session_id`."""
    tool_scope: ToolScope = ALL_TOOLS
    """Active tool scope for this turn (``ALL_TOOLS`` = unrestricted)."""
    active_mode: str | None = None
    """Active primary session mode name (None when modes are not active)."""
    verification_gate_override: bool | None = None
    """Mode-level override for ``VerificationGate`` (False opts out cleanly)."""
    restrict_subagents: bool = False
    """True when the turn restricts ``task`` to a filtered subagent registry."""
    preserved_scope_tools: frozenset[str] = frozenset()
    """Tools kept across ``read_only`` scoping (e.g. read-only-only ``task``)."""
    active_plan_path: str | None = None
    """Session-selected workspace-relative plan path (used by ``PlanContextHook``)."""
    swarm_prompt_block: str | None = None

    @property
    def session_id(self) -> str:
        """Chat session this turn belongs to. Attachments, spill files, goals,
        scheduled loops, and MCP attribution are keyed by it; history by ``thread_id``."""
        return self.session or self.thread_id


_log = logging.getLogger(__name__)

# Built-in tools that mutate the live MCP registry; loop refreshes ctx.tools after these.
MCP_REGISTRY_MUTATING_TOOLS = frozenset(
    {
        "enable_mcp",
        "disable_mcp",
    }
)

# Built-in tools that mutate scheduled-loop tool advertisement; loop refreshes ctx.tools.
LOOPS_REGISTRY_MUTATING_TOOLS = frozenset(
    {
        "enable_loops",
        "disable_loops",
    }
)


@dataclass
class LoopsToolRegistry:
    """Process-local progressive-loop advertisement (mirrors MCP client connection state).

    Gateway deps hold one instance for the process lifetime so ``enable_loops`` sticks
    across user turns until ``disable_loops`` (or process restart).

    Not shared across gateway replicas: multi-instance deploys need a single replica
    or sticky routing so enable/disable stays consistent for a session (same tradeoff
    as in-process MCP connections).
    """

    advertised: bool = False


# Resource/prompt meta-tools — advertised only after an MCP server is connected.
_MCP_SERVER_FILTER_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "server": {
            "type": "string",
            "description": "Optional MCP server name. Omit to query all connected servers.",
        },
    },
    "required": [],
}
MCP_PROGRESSIVE_META_TOOL_DEFS: tuple[ToolDef, ...] = (
    ToolDef(
        "list_mcp_resources",
        "List MCP resources from connected servers. Optional server filter.",
        _MCP_SERVER_FILTER_SCHEMA,
        parallel_safe=True,
        read_only=True,
    ),
    ToolDef(
        "read_mcp_resource",
        "Read one MCP resource by server name and URI from list_mcp_resources.",
        {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "MCP server name from list_mcp_resources.",
                },
                "uri": {
                    "type": "string",
                    "description": "Resource URI from list_mcp_resources.",
                },
            },
            "required": ["server", "uri"],
        },
        parallel_safe=True,
        read_only=True,
    ),
    ToolDef(
        "list_mcp_prompts",
        "List MCP prompt templates from connected servers. Optional server filter.",
        _MCP_SERVER_FILTER_SCHEMA,
        parallel_safe=True,
        read_only=True,
    ),
    ToolDef(
        "get_mcp_prompt",
        "Fetch a named MCP prompt template (optional string arguments) from a connected server.",
        {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "MCP server name from list_mcp_prompts.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Prompt name from list_mcp_prompts.",
                },
                "arguments": {
                    "type": "object",
                    "description": "Optional string arguments for the prompt template.",
                    "additionalProperties": {"type": "string"},
                },
            },
            "required": ["server", "prompt"],
        },
        parallel_safe=True,
        read_only=True,
    ),
)
MCP_PROGRESSIVE_META_TOOLS = frozenset(t.name for t in MCP_PROGRESSIVE_META_TOOL_DEFS)

GOAL_TOOL_DEFS: tuple[ToolDef, ...] = (
    ToolDef(
        "create_goal",
        "Create a durable goal for an explicit `/goal` invocation. Pass the full "
        "objective. Call exactly once; do not retry. The first unit of work must "
        "happen in this turn after creation. Requires durable storage (DB_URL).",
        {
            "type": "object",
            "properties": {
                "objective": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The full user objective. Keep it intact.",
                }
            },
            "required": ["objective"],
        },
    ),
    ToolDef(
        "update_goal",
        "Update one open goal in this conversation. "
        "status=complete only after an audit proves every requirement of the objective. "
        "Pass audit as one item per requirement with requirement, evidence, and verdict "
        "(proved, contradicted, incomplete, too_weak, or missing). Every verdict must be "
        "proved, and the evidence must already be in this turn's tool results. "
        "Call it in its own step, after those tool calls. Ending the turn does not "
        "finish the goal. status=waiting when blocked on a person or external event; "
        "pass reason and optional recheck_after (for example 2h). status=active only "
        "when the user paused the goal and asked to resume. This tool cannot pause a goal.",
        {
            "type": "object",
            "properties": {
                "goal_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The durable goal id returned by create_goal.",
                },
                "status": {
                    "type": "string",
                    "enum": ["active", "waiting", "complete"],
                },
                "reason": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Required when status is waiting. What the goal is blocked on.",
                },
                "recheck_after": {
                    "type": "string",
                    "description": "Optional wait before the goal wakes itself, such as 30m or 2h.",
                },
                "audit": {
                    "type": "array",
                    "description": "Required when status is complete. One entry per requirement.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "requirement": {"type": "string", "minLength": 1},
                            "evidence": {"type": "string", "minLength": 1},
                            "verdict": {
                                "type": "string",
                                "enum": [
                                    "proved",
                                    "contradicted",
                                    "incomplete",
                                    "too_weak",
                                    "missing",
                                ],
                            },
                        },
                        "required": ["requirement", "evidence", "verdict"],
                    },
                },
            },
            "required": ["goal_id", "status"],
        },
    ),
)
GOAL_TOOL_NAMES = frozenset(t.name for t in GOAL_TOOL_DEFS)

# Lifecycle tools — advertised only after ``enable_loops`` (or auto-advertise).
SCHEDULED_LOOP_TOOL_DEFS: tuple[ToolDef, ...] = (
    ToolDef(
        "start_loop",
        "Start a prompt-first scheduled loop after the user confirms. Pass the agreed "
        "plan in prompt (BUSINESS/RULES). The scheduler fires that prompt on each tick. "
        "Requires durable storage (DB_URL). Call ``enable_loops`` first when these tools "
        "are not yet in the active tool list.",
        {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Agreed loop plan / tick instructions.",
                },
                "interval": {
                    "type": "string",
                    "description": "Tick interval, e.g. 20s, 5m, 1h.",
                },
                "loop_id": {"type": "string"},
                "session_id": {
                    "type": "string",
                    "description": "Conversation thread for ticks (default loop-main).",
                },
                "max_ticks": {"type": "integer"},
                "max_runtime": {
                    "type": "string",
                    "description": "Hard wall-clock limit, e.g. 1h.",
                },
                "unbounded": {
                    "type": "boolean",
                    "description": (
                        "Opt out of max_ticks/max_runtime guards. "
                        "Requires explicit user confirmation."
                    ),
                },
                "skip_if_busy": {"type": "boolean"},
            },
            "required": ["prompt", "interval"],
        },
    ),
    ToolDef(
        "loop_status",
        "Get status of one scheduled loop or list all loops.",
        {
            "type": "object",
            "properties": {"loop_id": {"type": "string"}},
            "required": [],
        },
        parallel_safe=True,
        read_only=True,
        doom_loop_exempt=True,
    ),
    ToolDef(
        "pause_loop",
        "Pause a scheduled loop.",
        {
            "type": "object",
            "properties": {"loop_id": {"type": "string"}},
            "required": ["loop_id"],
        },
    ),
    ToolDef(
        "resume_loop",
        "Resume a paused scheduled loop.",
        {
            "type": "object",
            "properties": {"loop_id": {"type": "string"}},
            "required": ["loop_id"],
        },
    ),
    ToolDef(
        "stop_loop",
        "Stop a scheduled loop permanently.",
        {
            "type": "object",
            "properties": {"loop_id": {"type": "string"}},
            "required": ["loop_id"],
        },
    ),
    ToolDef(
        "disable_loops",
        "Drop scheduled-loop tools from the next model step this turn. "
        "Running loops keep their scheduler state; call `stop_loop` first to "
        "end them.",
        {"type": "object", "properties": {}, "required": []},
    ),
)
SCHEDULED_LOOP_TOOL_NAMES = frozenset(t.name for t in SCHEDULED_LOOP_TOOL_DEFS)


def _any_mcp_connected(
    mcp_client: Any,
    visibility: MCPSessionVisibility | None = None,
) -> bool:
    """True when any known MCP server has an active session this chat can see.

    A server hidden for ``visibility`` does not count, so resource and prompt
    meta-tools drop once every connected server is hidden from this session.
    """
    for name in mcp_client.known_server_names():
        if not mcp_client.is_connected(name):
            continue
        if visibility is not None and visibility.is_hidden(name):
            continue
        return True
    return False


def _visible_mcp_tools(
    mcp_client: Any,
    visibility: MCPSessionVisibility | None,
) -> list[ToolDef]:
    """Connected MCP tools, minus servers hidden for this session."""
    tools = list(mcp_client.all_tools())
    if visibility is None:
        return tools
    return visibility.filter_tools(tools, list(mcp_client.known_server_names()))


def refresh_tools_after_mcp_change(
    ctx: TurnContext,
    mcp_client: Any,
) -> TurnContext:
    """Rebuild ``ctx.tools`` after enable/disable MCP (same user turn).

    Drops tools prefixed with any known MCP server name (catalog + ever-connected)
    and progressive MCP meta-tools, then appends the current ``mcp_client.all_tools()``
    snapshot plus resource/prompt meta-tools when any server is connected.

    Mutates ``ctx.tools`` in place (frozen dataclass allows mutating the list) so
    callers that hold the same ``TurnContext`` — including the realtime gateway —
    observe the update without needing a returned replacement object.
    """
    prefixes = set(mcp_client.known_server_names())
    kept = [
        t
        for t in ctx.tools
        if t.name not in MCP_PROGRESSIVE_META_TOOLS
        and not any(t.name.startswith(f"{prefix}__") for prefix in prefixes)
    ]
    rebuilt = kept + _visible_mcp_tools(mcp_client, ctx.mcp_visibility)
    if _any_mcp_connected(mcp_client, ctx.mcp_visibility):
        rebuilt.extend(MCP_PROGRESSIVE_META_TOOL_DEFS)
    ctx.tools[:] = filter_tools(rebuilt, ctx.tool_scope, preserve_names=ctx.preserved_scope_tools)
    return ctx


def hide_due_mcp_servers(ctx: TurnContext, mcp_client: Any) -> list[str]:
    """Hide MCP servers that reached the idle limit and queue the note.

    Returns the names hidden by this call. A server used since it became due
    is not in that list: its idle count is already zero. The tool list is
    unchanged when nothing is due. The caller invokes this only while history
    is being rewritten, so the cache prefix is already being replaced.
    """
    visibility = ctx.mcp_visibility
    if visibility is None or mcp_client is None:
        return []
    newly = visibility.take_newly_idle()
    if not newly:
        return []
    refresh_tools_after_mcp_change(ctx, mcp_client)
    visibility.queue_note(newly)
    return newly


def refresh_tools_after_loops_change(
    ctx: TurnContext,
    *,
    loops_advertised: bool,
) -> TurnContext:
    """Rebuild ``ctx.tools`` after enable/disable loops (same user turn).

    Drops scheduled-loop progressive tools (lifecycle + ``disable_loops``), then
    re-appends them when advertised. ``enable_loops`` stays in the core set.
    Mutates ``ctx.tools`` in place.
    """
    kept = [t for t in ctx.tools if t.name not in SCHEDULED_LOOP_TOOL_NAMES]
    if loops_advertised:
        kept.extend(SCHEDULED_LOOP_TOOL_DEFS)
    ctx.tools[:] = filter_tools(kept, ctx.tool_scope, preserve_names=ctx.preserved_scope_tools)
    return ctx


def _core_tool_defs(
    *,
    include_task_tool: bool = True,
    include_ask_user: bool = True,
    include_enable_loops: bool = True,
    subagent_type_names: Sequence[str] | None = None,
    catalog_mcp_servers: Sequence[str] | None = None,
    background_tasks_available: bool = False,
    background_jobs_survive_turn: bool = False,
    max_background_job_seconds: int = DEFAULT_MAX_JOB_SECONDS,
) -> list[ToolDef]:
    """Static core tools always available before MCP extensions."""
    default_lines = AGENT_READ_DEFAULT_LINES
    read_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Repo-relative path under the workspace root.",
            },
            "offset": {
                "type": "integer",
                "description": (
                    "1-based start line (optional). Continue a truncated read from "
                    "the payload's next_offset — do not page the file in tiny chunks."
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    f"Max lines to return. Defaults to {default_lines} when omitted; "
                    f"prefer omitting limit (or >= {default_lines}) over many small reads. "
                    f"Pass a larger value when you need more of the file. Large reads are "
                    f"additionally bounded by a context-derived char budget; check "
                    f"truncated / next_offset. Avoid small limits (e.g. 40) with repeated "
                    f"read_file calls — one larger read is cheaper."
                ),
            },
        },
        "required": ["path"],
    }
    write_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string", "description": "Full file contents (may be empty)."},
        },
        "required": ["path"],
    }
    replace_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Repo-relative path under the workspace root.",
            },
            "old_string": {
                "type": "string",
                "description": (
                    "Substring to replace. Prefer an exact unique match; the tool also "
                    "tries light fuzzy matching (line-trim / whitespace) when exact fails."
                ),
            },
            "new_string": {"type": "string", "description": "Replacement text (may be empty)."},
            "replace_all": {
                "type": "boolean",
                "description": "When true, replace every match (default false: require a unique match).",
            },
        },
        "required": ["path", "old_string", "new_string"],
    }
    glob_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Glob pattern (e.g. **/*.html, *.md).",
            },
            "root": {
                "type": "string",
                "description": "Optional repo-relative directory to search under.",
            },
            "files_only": {
                "type": "boolean",
                "description": "Return files only (default true); false also returns directories.",
            },
        },
        "required": ["pattern"],
    }
    grep_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Python regex to search for in file contents. Prefer simple patterns: "
                    "ripgrep may accelerate the search when available, but constructs that "
                    "need Python re (lookaround, backreferences) always use the Python engine."
                ),
            },
            "root": {
                "type": "string",
                "description": (
                    "Optional repo-relative directory or file to search under "
                    "(default workspace root). A file path searches just that file."
                ),
            },
            "path": {
                "type": "string",
                "description": (
                    "Alias of root: a repo-relative directory or file to search. "
                    "root wins when both are set."
                ),
            },
            "ignore_case": {
                "type": "boolean",
                "description": "Case-insensitive search (default false).",
            },
            "file_glob": {
                "description": (
                    'Optional filename filter: a string (e.g. "*.py", "*.{ts,tsx}") or a list '
                    "of globs. Brace expansion is supported. An unparseable glob is an error "
                    "(never a silent empty match)."
                ),
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
            },
            "max_matches": {
                "type": "integer",
                "description": (
                    "Cap on returned matches in this page (default server limit). "
                    "Does not stop the scan; check total_match_count and next_offset."
                ),
            },
            "offset": {
                "type": "integer",
                "description": (
                    "Skip this many matches before collecting the returned page "
                    "(default 0). Continue from a prior response's next_offset."
                ),
            },
            "context": {
                "type": "integer",
                "minimum": 0,
                "maximum": 3,
                "description": (
                    "Lines of surrounding context to return with each match, as "
                    "`before` / `after` (default 0, max 3)."
                ),
            },
            "files_only": {
                "type": "boolean",
                "description": (
                    "Return only the paths of files that match, in `files` (default false). "
                    "match_count / total_match_count then count files."
                ),
            },
            "respect_gitignore": {
                "type": "boolean",
                "description": (
                    "Skip paths ignored by .gitignore files in the workspace "
                    "(default true; noise directories like node_modules are always skipped)."
                ),
            },
        },
        "required": ["pattern"],
    }
    list_dir_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Directory to list: repo-relative, or an absolute / `~` path under the home "
                    "folder or a granted folder (default: the workspace root)."
                ),
            },
        },
    }
    apply_patch_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "patch_text": {
                "type": "string",
                "description": (
                    "Full Codex-style patch between *** Begin Patch and *** End Patch, "
                    "with *** Add File: / *** Update File: / *** Delete File: sections."
                ),
            },
        },
        "required": ["patch_text"],
    }
    if background_jobs_survive_turn:
        background_field = (
            "When true, start the command and return immediately with job_id and "
            "log_path. The job keeps running after this turn. Tell the user it is "
            "running and end the turn. A harness note wakes you when it finishes. "
            "Stop it with kill_command."
        )
        background_run_text = (
            "Set background true for a long command (image build, large test "
            "suite, migration) so the call returns immediately with job_id and "
            "log_path. The job keeps running after this turn. Tell the user it is "
            "running and end the turn. A harness note wakes you when it finishes. "
            f"Omit timeout to run up to the {max_background_job_seconds}s job ceiling. "
            "Pass timeout up to the job ceiling; a job that reaches the ceiling is killed."
        )
    else:
        background_field = (
            "When true, start the command and return immediately with job_id and "
            "log_path. Poll with await_command or stop it with kill_command. "
            "Do not finish the turn while the job is still running."
        )
        background_run_text = (
            "Set background true for a long command (image build, large test "
            "suite, migration) so the call returns immediately with job_id and "
            "log_path. Then call await_command until it exits, or kill_command "
            "to stop it. Do not end the turn while a background job is still "
            "running — running jobs are killed when the turn ends. "
            f"Omit timeout to run up to the {max_background_job_seconds}s job ceiling. "
            "Pass timeout up to the job ceiling; a job that reaches the ceiling is killed."
        )
    run_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "argv": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Command as [binary, ...args]. Preferred over a combined command string."
                ),
            },
            "command": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
            "arguments": {"type": "array", "items": {"type": "string"}},
            "shell": {"type": "string"},
            "script": {"type": "string"},
            "cwd": {
                "type": "string",
                "description": (
                    "Optional workspace-relative working directory (defaults to workspace root). "
                    "Use for subdirectory commands (npm, nested pytest, subrepo git) instead of cd."
                ),
            },
            "timeout": {
                "type": "integer",
                "description": (
                    "Seconds before the command is killed. Foreground default is 60. "
                    f"Background default is {max_background_job_seconds}, which is also "
                    "the job ceiling; a background timeout is clamped to that ceiling. "
                    "Checking a background job with await_command does not use this value "
                    "and does not kill the job."
                ),
            },
            "background": {
                "type": "boolean",
                "description": background_field,
            },
        },
        "required": [],
    }
    await_command_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "job_id": {
                "type": "string",
                "description": "job_id returned by run_command with background true.",
            },
            "wait_seconds": {
                "type": "integer",
                "description": (
                    "Block until the job exits or this many seconds pass. Default 300, maximum 600. "
                    "Pass 0 for a non-blocking status and log check. Returning while the job is "
                    "still running does not kill it."
                ),
            },
            "cursor": {
                "type": "integer",
                "description": (
                    "Byte offset from the previous await_command result. "
                    "Omit or pass 0 to start at the beginning of the log."
                ),
            },
        },
        "required": ["job_id"],
    }
    kill_command_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "job_id": {
                "type": "string",
                "description": "job_id returned by run_command with background true.",
            },
        },
        "required": ["job_id"],
    }
    list_skills_schema: dict[str, object] = {"type": "object", "properties": {}}
    task_props: dict[str, object] = {
        "task": {
            "type": "string",
            "description": "Focused objective or question for the subagent to complete.",
        },
        "context": {
            "type": "string",
            "description": "Optional background the parent already gathered (constraints, paths, prior tool output).",
        },
        "expect_files": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Workspace-relative files the subagent is expected to create or update. "
                "The result reports artifact_exists plus a per-path artifacts list, so you "
                "do not need to check with a follow-up read_file or glob. "
                "Do not edit these files yourself while a background child that owns them is running."
            ),
        },
        "background": {
            "type": "boolean",
            "description": (
                "When true, start the subagent and return immediately with status running, "
                "run_id, and child_thread_id. Use this for long independent work when the user "
                "may want to keep talking. After it returns, tell the user it is running and "
                "end this turn. Do not call await_task in the same turn. On a later turn, "
                "answer the user. Call await_task only when they ask for the result, or when "
                "a harness note says the child finished. Do not spin-poll."
            ),
        },
    }
    type_names = sorted({n.strip() for n in (subagent_type_names or []) if n and str(n).strip()})
    subagent_type_schema: dict[str, object] = {
        "type": "string",
        "description": (
            "Named subagent persona from monkeybot.yaml subagents.personas. "
            "Omit to use the default subagent AGENT.md."
        ),
    }
    if type_names:
        subagent_type_schema["enum"] = type_names
    task_props["subagent_type"] = subagent_type_schema
    task_schema: dict[str, object] = {
        "type": "object",
        "properties": task_props,
        "required": ["task"],
    }
    tools: list[ToolDef] = [
        ToolDef(
            "ask_user",
            (
                "Ask the user a question and wait for their answer. Call this when you "
                "need a decision before you can continue. Pass choices when a short list "
                "of answers would help. Call it once, then wait. Do not invent the answer."
            ),
            {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "minLength": 1,
                        "description": "The question to show the user.",
                    },
                    "choices": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 6,
                        "items": {"type": "string", "minLength": 1},
                        "description": "Optional distinct answers the user can pick.",
                    },
                },
                "required": ["question"],
            },
        ),
        ToolDef(
            "run_command",
            (
                "Run an allowlisted shell command with optional timeout. Paths "
                "inside the workspace run directly. A path under the user's home "
                "outside the workspace asks the user to grant that folder for "
                "writing; pass an absolute or `~` path. Credential paths and "
                "paths outside the home stay denied. Do not copy or move a file "
                "into the workspace to avoid the ask. "
                'Pass argv as a list with the binary first (e.g. ["ls", "."]); '
                "do not pass a combined string as the binary. Shell starts in "
                "workspace root unless cwd (workspace-relative, or a granted folder) is set. "
                "cd is a builtin and is not a valid command — pass cwd or "
                "workspace-relative paths to the binary instead. "
                f"{background_run_text}"
            ),
            run_schema,
        ),
        ToolDef(
            "await_command",
            (
                "Wait for a background command started with run_command background true. "
                "Blocks until the job exits or wait_seconds elapses (default 300, max 600) "
                "and returns status, exit_code, timeout_seconds, the next chunk of new output "
                "(up to 16 KiB), a cursor, and has_more. Pass wait_seconds 0 for a non-blocking "
                "status and log check. A result with status running does not kill the job; only "
                "kill_command, reaching the job's timeout, or session close stops it. "
                "Pass the previous cursor to read only output "
                "you have not seen; when has_more is true, call again with the returned "
                "cursor for the rest (or read log_path). "
                "Several await_command calls may run in parallel. "
                "Repeating await_command on a job that is still running is expected."
            ),
            await_command_schema,
            parallel_safe=True,
            read_only=True,
            doom_loop_exempt=True,
        ),
        ToolDef(
            "kill_command",
            "Stop a background command started with run_command background true.",
            kill_command_schema,
        ),
        ToolDef(
            "read_file",
            (
                f"Read a UTF-8 text file with path validation. Workspace paths and "
                f"non-credential files under the user's home (absolute or `~`) "
                f"are readable in place. "
                f"Without limit, returns up to {default_lines} lines from offset. "
                f"Prefer that default (or a larger limit) over many small reads; "
                f"use offset+limit only to continue from next_offset when truncated. "
                f"When several paths are already known and the reads do not depend "
                f"on each other, issue one read_file call per path in the same "
                f"response. Do not take one file per turn. "
                f"Do not copy or move an outside file into the workspace first."
            ),
            read_schema,
            parallel_safe=True,
            read_only=True,
        ),
        ToolDef(
            "write_file",
            (
                "Write or replace a UTF-8 text file in the workspace, or in a home "
                "folder the user has granted for writing. An ungranted folder "
                "under the user's home asks first. "
                "You have a writable workspace — do not claim you lack filesystem "
                "access or are chat-only; use this tool for file deliverables."
            ),
            write_schema,
        ),
        ToolDef(
            "replace_in_file",
            "Replace old_string with new_string in an existing file. Requires a unique match "
            "unless replace_all is true. Uses exact match first, then light fuzzy fallbacks. "
            "A path under the user's home outside the workspace asks for a folder write grant. "
            "Returns `line` and a numbered `snippet` of the edited region.",
            replace_schema,
        ),
        ToolDef(
            "glob",
            "List file paths matching a glob pattern. Defaults to the workspace; "
            "an absolute or `~` root under the user's home searches that folder "
            "(credential paths are skipped). Noise directories "
            "(node_modules, .git, build, ...) are skipped unless the pattern names them. "
            "Prefer over run_command+ls for discovery. For content questions ('how does X work?'), use `grep`, then `read_file`. "
            "A path list is evidence of absence only when the call succeeds with ok:true "
            "(incomplete scans return ok:false / incomplete_scan — narrow root or pattern).",
            glob_schema,
            parallel_safe=True,
            read_only=True,
        ),
        ToolDef(
            "grep",
            "Search file contents with a Python regex. Prefer over run_command+grep. "
            "Defaults to the workspace; an absolute or `~` root under the user's home "
            "searches that folder (credential paths are skipped). "
            "Use this for exact identifiers and for conceptual or cross-file questions: pick "
            "distinctive terms, then `read_file` the matching paths in the same "
            "response once you have them. "
            "Matches are always returned. An empty match list is evidence of absence only when "
            "scan_complete=true; when false, `incomplete` lists what was not searched and how to "
            "finish. Capped pages still report total_match_count and next_offset. "
            "Use `context` to see lines around a match and `files_only` to just list files.",
            grep_schema,
            parallel_safe=True,
            read_only=True,
        ),
        ToolDef(
            "list_dir",
            "List the immediate children of a directory (directory and file names): the "
            "workspace, or a non-credential folder under the user's home. Credential entries "
            "are left out. Use it to see a project's layout; use `glob` to find files by "
            "pattern and `grep` to find content.",
            list_dir_schema,
            parallel_safe=True,
            read_only=True,
        ),
        ToolDef(
            "apply_patch",
            "Apply a multi-file Codex-style patch (Add / Update / Delete / Move). "
            "A path under the user's home outside the workspace asks for a folder write grant. "
            "Fail-closed: nothing is written if any hunk fails to validate.",
            apply_patch_schema,
        ),
        ToolDef(
            "list_skills",
            "List installed skills with names, descriptions, and entry points.",
            list_skills_schema,
            parallel_safe=True,
            read_only=True,
        ),
        ToolDef(
            "memory_search",
            (
                "Search past-session memory and return matching drawers. "
                "Pass query as the words to recall. "
                "Optional results is how many drawers to return. "
                "Read-only. Do not read palace files. "
                "When memory is disabled this call fails; do not retry it."
            ),
            {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "description": "What to recall from past sessions.",
                    },
                    "results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "description": "How many drawers to return. Omit for the default.",
                    },
                },
                "required": ["query"],
            },
            parallel_safe=True,
            read_only=True,
        ),
    ]
    if include_task_tool:
        tools.append(
            ToolDef(
                "task",
                (
                    "Spawn a subprocess subagent with the same workspace, memory, and MCP configuration "
                    "to work on a delegated objective. Pass subagent_type to select a named persona "
                    "(see harness Subagent personas). Omit background (or pass false) to wait for the "
                    "result in this turn. Pass background true for long independent work when the user "
                    "may want to keep talking: the call returns immediately with status running. "
                    "Tell the user it is running and end the turn. Do not call await_task in that "
                    "same turn. On a later turn, answer the user. Call await_task only when they "
                    "ask for the result, or when a harness note says the child finished. "
                    "Do not edit files a running child owns (expect_files). "
                    "Nested task calls are disabled inside the subagent."
                ),
                task_schema,
            ),
        )
        if background_tasks_available:
            tools.extend(
                [
                    ToolDef(
                        "await_task",
                        (
                            "Wait for a background subagent started with task background true. "
                            "Call this only when the user asked for that result, or a harness note says "
                            "the child finished. Blocks until the child finishes or wait_seconds elapses "
                            "(default 300, max 600) and returns status running, completed, failed, or "
                            "timeout. A terminal status includes the normal task payload. Do not call "
                            "this to wait out a child the user did not ask about. Do not spin-poll."
                        ),
                        {
                            "type": "object",
                            "properties": {
                                "run_id": {
                                    "type": "string",
                                    "description": "run_id returned by task with background true.",
                                },
                                "wait_seconds": {
                                    "type": "integer",
                                    "description": (
                                        "Block until the child finishes or this many seconds pass. "
                                        "Default 300, maximum 600."
                                    ),
                                },
                            },
                            "required": ["run_id"],
                        },
                        parallel_safe=True,
                        read_only=True,
                        doom_loop_exempt=True,
                    ),
                    ToolDef(
                        "kill_task",
                        "Stop a background subagent started with task background true.",
                        {
                            "type": "object",
                            "properties": {
                                "run_id": {
                                    "type": "string",
                                    "description": "run_id returned by task with background true.",
                                },
                            },
                            "required": ["run_id"],
                        },
                    ),
                ]
            )
    catalog_names = list(normalize_catalog_mcp_names(catalog_mcp_servers))
    if catalog_names:
        tools.extend(
            [
                ToolDef(
                    "enable_mcp",
                    "Connect a catalogued MCP server by name from the harness MCP list. "
                    "Do not read config files to discover servers. On success returns "
                    "connection status and discovered tools; on failure returns the error "
                    "(no separate status check needed). New server tools and MCP "
                    "resource/prompt tools appear on the next model step this turn.",
                    {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "Catalogued MCP server name from the harness list.",
                                "enum": catalog_names,
                            },
                        },
                        "required": ["name"],
                    },
                ),
                ToolDef(
                    "disable_mcp",
                    "Disconnect a connected MCP server by name and drop its tools from the "
                    "next model step this turn.",
                    {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": "Connected MCP server name to disconnect.",
                            },
                        },
                        "required": ["name"],
                    },
                ),
            ]
        )
    if include_enable_loops:
        tools.append(
            ToolDef(
                "enable_loops",
                "Advertise scheduled-loop tools (`start_loop`, `loop_status`, "
                "`pause_loop`, `resume_loop`, `stop_loop`, `disable_loops`) on the "
                "next model step this turn. Requires durable storage (DB_URL). "
                "Prefer the loop skill for procedure before starting a loop.",
                {"type": "object", "properties": {}, "required": []},
            ),
        )
    if not include_ask_user:
        tools = [tool for tool in tools if tool.name != "ask_user"]
    return tools


def _first_body_line(lines: list[str], start: int, skill_name: str) -> str:
    """Return the first non-empty body line, stripping a leading markdown heading."""
    i = start
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return f"Skill {skill_name}"
    line = lines[i].strip()
    if line.startswith("#"):
        line = line.lstrip("#").strip()
    return line or f"Skill {skill_name}"


def _extract_frontmatter(lines: list[str]) -> tuple[dict[str, Any] | None, int]:
    """Return ``(frontmatter_dict_or_none, body_start_index)``."""
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines) or lines[i].strip() != "---":
        return None, i

    frontmatter_end = i + 1
    while frontmatter_end < len(lines) and lines[frontmatter_end].strip() != "---":
        frontmatter_end += 1
    if frontmatter_end >= len(lines):
        return None, i

    frontmatter_text = "\n".join(lines[i + 1 : frontmatter_end])
    try:
        meta = yaml.safe_load(frontmatter_text)
    except yaml.YAMLError:
        return None, frontmatter_end + 1
    return (meta if isinstance(meta, dict) else None), frontmatter_end + 1


def _parse_bool_flag(meta: dict[str, Any] | None, key: str, skill_name: str) -> bool:
    """Parse a boolean frontmatter flag safely without Python truthiness pitfalls."""
    if not meta or key not in meta or meta[key] is None:
        return False
    raw = meta[key]
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm == "true":
            return True
        if norm == "false":
            return False
    _log.warning(
        "Ignoring invalid %s value %r in skill %r SKILL.md (expected true/false)",
        key,
        raw,
        skill_name,
    )
    return False


def _parse_skill_metadata(body: str, skill_name: str) -> tuple[str, bool]:
    """Return ``(short_description, disable_model_invocation)`` from ``SKILL.md``."""
    lines = body.splitlines()
    meta, body_start = _extract_frontmatter(lines)
    desc = meta.get("description") if meta else None
    if isinstance(desc, str) and desc.strip():
        description = desc.strip()
    else:
        description = _first_body_line(lines, body_start, skill_name)
    disable_model_invocation = _parse_bool_flag(meta, "disable-model-invocation", skill_name)
    return description, disable_model_invocation


def _parse_skill_description(body: str, skill_name: str) -> str:
    """Return short description from SKILL.md YAML frontmatter or first body line."""
    description, _ = _parse_skill_metadata(body, skill_name)
    return description


def _discover_skills(skills_path: Path) -> list[SkillRef]:
    """List skills as immediate subdirectories containing ``SKILL.md``."""
    if not skills_path.is_dir():
        return []

    result: list[SkillRef] = []
    for child in sorted(skills_path.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        skill_md = child / "SKILL.md"
        if not skill_md.is_file():
            continue
        text = skill_md.read_text(encoding="utf-8")
        desc, disable_model_invocation = _parse_skill_metadata(text, child.name)
        result.append(
            SkillRef(
                name=child.name,
                description=desc,
                disable_model_invocation=disable_model_invocation,
            )
        )
    return result


def _load_agent_md(agent_md_path: Path) -> str:
    """Read AGENT.md; trailing newlines stripped; fail if blank."""
    raw = agent_md_path.read_text(encoding="utf-8")
    content = raw.rstrip("\n")
    if not content.strip():
        raise ValueError(f"AGENT.md is empty or whitespace-only: {agent_md_path}")
    return content


def _load_agent_and_skills(
    agent_md_path: Path,
    skills_path: Path,
    prompt_append_path: Path | None = None,
) -> tuple[str, list[SkillRef]]:
    """Read AGENT.md and the skill folders. Called from a worker thread.

    Both are disk reads, and a slow or network filesystem has no upper bound.
    One hop covers both, and an empty AGENT.md still raises before anything else.
    """
    content = _load_agent_md(agent_md_path)
    if prompt_append_path is not None:
        append_text = prompt_append_path.read_text(encoding="utf-8").strip()
        if append_text:
            content = f"{content}\n\n{append_text}"
    return content, _discover_skills(skills_path)


def _coding_project_context(workspace_root: Path, names: Sequence[str]) -> tuple[str, str]:
    return load_project_instructions(workspace_root, names), repo_overview(workspace_root)


@dataclass(frozen=True)
class ResolvedModeContext:
    """Resolved per-turn context overrides for a configured :class:`SessionModeConfig`."""

    agent_md_path: Path
    tool_scope: ToolScope
    include_task_tool: bool
    subagent_registry: dict[str, SubagentConfig] | None
    skill_names: tuple[str, ...] | None
    verification_gate_override: bool | None
    restrict_subagents: bool
    preserved_scope_tools: frozenset[str]
    prompt_append_path: Path | None = None


def resolve_mode_overrides(
    mode: SessionModeConfig,
    *,
    default_agent_md_path: Path,
    agent_root: Path,
    subagent_registry: Mapping[str, SubagentConfig] | None,
) -> ResolvedModeContext:
    """Resolve effective prompt path, tool scope, subagent registry, and gate flags for ``mode``."""
    agent_md_path = (
        resolve_agent_path(mode.agent_md, agent_root) if mode.agent_md else default_agent_md_path
    )
    prompt_append_path = (
        resolve_agent_path(mode.prompt_append_file, agent_root) if mode.prompt_append_file else None
    )
    filtered_registry: dict[str, SubagentConfig] | None
    if mode.allowed_subagents is None and mode.tool_scope.mode != "read_only":
        filtered_registry = dict(subagent_registry) if subagent_registry is not None else None
    else:
        reg = dict(subagent_registry or {})
        if mode.allowed_subagents is not None:
            allowed = set(mode.allowed_subagents)
            reg = {name: cfg for name, cfg in reg.items() if name in allowed}
        if mode.tool_scope.mode == "read_only":
            reg = {name: cfg for name, cfg in reg.items() if cfg.tool_scope.mode == "read_only"}
        filtered_registry = reg

    restrict_subagents = (mode.allowed_subagents is not None) or (
        mode.tool_scope.mode == "read_only"
    )
    if not mode.allow_task or mode.tool_scope.mode == "read_only" and not filtered_registry:
        include_task_tool = False
    else:
        include_task_tool = True

    preserved = (
        frozenset({"task", "await_task", "kill_task"})
        if (include_task_tool and mode.tool_scope.mode == "read_only")
        else frozenset()
    )
    return ResolvedModeContext(
        agent_md_path=agent_md_path,
        tool_scope=mode.tool_scope,
        include_task_tool=include_task_tool,
        subagent_registry=filtered_registry,
        skill_names=mode.skills,
        verification_gate_override=mode.verification_gate,
        restrict_subagents=restrict_subagents,
        preserved_scope_tools=preserved,
        prompt_append_path=prompt_append_path,
    )


async def build_context(
    thread_id: str,
    request_id: str,
    *,
    agent_md_path: Path,
    memory: MemorySubsystem | None,
    skills_path: Path,
    mcp_client: MCPClientPort,
    user_id: str | None = None,
    parent_run_id: str | None = None,
    model: str = "gemini-2.5-flash",
    include_task_tool: bool = True,
    include_ask_user: bool = True,
    include_enable_loops: bool = True,
    background_tasks_available: bool = False,
    background_jobs_survive_turn: bool = False,
    cancelled: asyncio.Event | None = None,
    context_window_tokens: int = 200_000,
    workspace_root: Path | None = None,
    sse_bus: PendingResponseBusPort | None = None,
    event_publisher: EventPublisherPort | None = None,
    extra_tools: Sequence[CustomTool] | None = None,
    subagent_registry: dict[str, SubagentConfig] | None = None,
    scheduled_loops_available: bool = False,
    loops_advertised: bool = False,
    todo_store: TodoListStore | None = None,
    approvals_persist: Callable[[str, str], bool] | None = None,
    grants_persist: Callable[..., bool] | None = None,
    config: RuntimeConfig | None = None,
    goal_ledger: GoalLedger | None = None,
    verdict_mailbox: VerdictMailbox | None = None,
    session_id: str | None = None,
    read_ledger: FileReadLedger | None = None,
    skill_names: Sequence[str] | None = None,
    background_runs_view: Callable[[], str] | None = None,
    background_jobs_view: Callable[[], str] | None = None,
    mcp_visibility: MCPSessionVisibility | None = None,
    tool_scope: ToolScope = ALL_TOOLS,
    active_mode: str | None = None,
    verification_gate_override: bool | None = None,
    restrict_subagents: bool = False,
    preserved_scope_tools: Collection[str] = (),
    active_plan_path: str | None = None,
    swarm_prompt_block: str | None = None,
    prompt_append_path: Path | None = None,
) -> TurnContext:
    """Assemble a TurnContext from filesystem paths and the MCP client snapshot.

    Args:
        thread_id: History thread id.
        request_id: Per-request correlation id.
        agent_md_path: Path to AGENT.md (must be non-empty).
        memory: Optional memory subsystem; when set, L0+L1 wake-up is loaded.
        skills_path: Root directory for skill folders (each with ``SKILL.md``).
        skill_names: When set, only these skill directory names are visible on the turn.
            ``None`` keeps every skill under ``skills_path``.
        mcp_client: Client exposing ``all_tools()`` for MCP-registered tools.
            ``wait_until_ready`` runs before the catalog and tool list are read, so a
            background autoConnect still in flight is included in this turn.
        user_id: Optional authenticated user.
        parent_run_id: Optional parent run for subagent linkage.
        model: Model id for this turn. History summarization and chat titles use it too.
        include_task_tool: When False, omit the ``task`` tool (used by the subagent worker).
        include_ask_user: When False, omit ``ask_user``. A subagent has no chat to ask.
        include_enable_loops: When False, omit ``enable_loops``. A subagent has no loop store.
        cancelled: Optional cooperative-cancel handle for the parent turn (gateway / CLI).
        context_window_tokens: Model context budget for pre-flight and summarization triggers.
        workspace_root: Optional workspace root for tools/spill paths (``paths.workspace_root``).
        sse_bus: Optional gateway bus for pending UI responses.
        event_publisher: Optional parent SSE publisher for nested subagent progress.
        extra_tools: Optional list of in-process :class:`CustomTool` implementations.
            Their ``tool_def`` is appended to the tool list advertised to the model and
            their ``execute`` method is dispatched by :class:`CoreToolExecutor`.
        subagent_registry: Optional map of named subagent personas from monkeybot.yaml.
        scheduled_loops_available: True when durable loop storage is wired.
        loops_advertised: True when the caller's ``LoopsToolRegistry`` has ``enable_loops``
            active; includes scheduled-loop lifecycle tools immediately for this turn.
        todo_store: Optional session-scoped todo list store (parent agent); enables volatile
            ``## Todo list`` injection. Pass the same store to ``TodoListTool`` via ``extra_tools``.
        approvals_persist: Optional hook to durably persist "Always allow" approvals
            beyond the in-memory session cache; see ``TurnContext.approvals_persist``.
        grants_persist: Optional hook to durably persist command/path grants;
            see ``TurnContext.grants_persist``.
        config: Optional pinned ``RuntimeConfig`` for this turn. When omitted the
            turn is not snapshot-aware (tests / callers that only need env).
        goal_ledger: Optional goal ledger for intent capture and compaction facts.
        read_ledger: Optional coding-mode file read/write ledger shared with the executor.
        session_id: Chat session when it differs from ``thread_id``; see
            ``TurnContext.session_id``.
        mcp_visibility: Optional per-session idle hiding. Connected servers in
            its hidden set are left out of this turn's tool list. ``None``
            shows every connected server.

    Returns:
        Frozen :class:`TurnContext`.

    Raises:
        ValueError: When AGENT.md is missing or empty after normalization.
    """
    agent_md, skills = await asyncio.to_thread(
        _load_agent_and_skills, agent_md_path, skills_path, prompt_append_path
    )
    memory_index = await memory.load_index(thread_id=thread_id) if memory is not None else []
    if skill_names is not None:
        allowed = {name for name in skill_names if name}
        skills = [skill for skill in skills if skill.name in allowed]
    registry = subagent_registry or {}
    type_names = sorted(registry)
    personas = tuple(
        (
            name,
            (
                f"[read-only] {registry[name].description}"
                if registry[name].tool_scope.mode == "read_only"
                and "[read-only]" not in registry[name].description.lower()
                else registry[name].description
            ),
        )
        for name in type_names
    )
    await mcp_client.wait_until_ready()
    if mcp_visibility is not None:
        deferred_fn = getattr(mcp_client, "deferred_server_names", None)
        if callable(deferred_fn):
            mcp_visibility.apply_initial_deferred(deferred_fn())
    all_skills_fn = getattr(mcp_client, "all_skills", None)
    if callable(all_skills_fn):
        existing_names = {s.name for s in skills}
        allowed_names = {name for name in skill_names if name} if skill_names is not None else None
        for entry in all_skills_fn():
            if entry.name in existing_names:
                continue
            if allowed_names is not None and entry.name not in allowed_names:
                continue
            skills.append(
                SkillRef(
                    name=entry.name,
                    description=entry.description,
                    mcp_server=entry.server,
                    mcp_uri=entry.uri,
                )
            )
            existing_names.add(entry.name)
        skills.sort(key=lambda s: s.name)
    catalog_names = normalize_catalog_mcp_names(mcp_client.catalog_names())
    from monkeybot.core.tools.sandbox_executor import SandboxConfig

    max_job_seconds = SandboxConfig.from_env(config).max_job_seconds
    tools = list(
        _core_tool_defs(
            include_task_tool=include_task_tool,
            include_ask_user=include_ask_user,
            include_enable_loops=include_enable_loops,
            subagent_type_names=type_names,
            catalog_mcp_servers=catalog_names,
            background_tasks_available=background_tasks_available,
            background_jobs_survive_turn=background_jobs_survive_turn,
            max_background_job_seconds=max_job_seconds,
        )
    )
    if attachments_enabled_from_env():
        tools.append(load_file_tool_def())
    tools.extend(_visible_mcp_tools(mcp_client, mcp_visibility))
    if _any_mcp_connected(mcp_client, mcp_visibility):
        tools.extend(MCP_PROGRESSIVE_META_TOOL_DEFS)
    if loops_advertised and scheduled_loops_available:
        tools.extend(SCHEDULED_LOOP_TOOL_DEFS)
    for ct in extra_tools or []:
        tools.append(ct.tool_def)
    preserved_set = frozenset(preserved_scope_tools)
    tools = filter_tools(tools, tool_scope, preserve_names=preserved_set)
    project_instructions = ""
    overview = ""
    if config is not None and workspace_root is not None:
        project_instructions, overview = await asyncio.to_thread(
            _coding_project_context, workspace_root, config.coding.project_instructions_files
        )
    return TurnContext(
        thread_id=thread_id,
        request_id=request_id,
        agent_md=agent_md,
        memory_index=memory_index,
        skills=skills,
        tools=tools,
        user_id=user_id,
        parent_run_id=parent_run_id,
        model=model,
        cancelled=cancelled,
        context_window_tokens=context_window_tokens,
        workspace_root=workspace_root,
        memory=memory,
        sse_bus=sse_bus,
        event_publisher=event_publisher,
        subagent_personas=personas,
        catalog_mcp_servers=catalog_names,
        mcp_visibility=mcp_visibility,
        scheduled_loops_available=scheduled_loops_available,
        todo_store=todo_store,
        approvals_persist=approvals_persist,
        grants_persist=grants_persist,
        config=config,
        goal_ledger=goal_ledger,
        verdict_mailbox=verdict_mailbox,
        project_instructions=project_instructions,
        repo_overview=overview,
        read_ledger=read_ledger,
        session=session_id,
        background_runs_view=background_runs_view,
        background_jobs_view=background_jobs_view,
        tool_scope=tool_scope,
        active_mode=active_mode,
        verification_gate_override=verification_gate_override,
        restrict_subagents=restrict_subagents,
        preserved_scope_tools=preserved_set,
        active_plan_path=active_plan_path,
        swarm_prompt_block=swarm_prompt_block,
    )


async def refresh_memory_index(ctx: TurnContext) -> TurnContext:
    """Re-read MemPalace wake-up via ``ctx.memory``; on failure return ``ctx`` unchanged."""
    if ctx.memory is None:
        return ctx

    try:
        fresh = await ctx.memory.load_index(thread_id=ctx.thread_id)
        return dataclasses.replace(ctx, memory_index=fresh)
    except Exception as exc:
        _log.warning(
            "[MEMORY] Index refresh FAILED — serving stale index. "
            "thread_id=%s memory_uri=%s error=%r",
            ctx.thread_id,
            ctx.memory.uri,
            exc,
        )
        return ctx
