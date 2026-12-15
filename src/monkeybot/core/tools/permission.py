"""Permission ruleset DSL: last-match-wins allow / ask / deny + session approvals.

Soft preflight layer on top of hard execution constraints (command allowlists +
sandbox). Patterns use ``fnmatch`` wildcards (``*``, ``?``) against tool name and
a normalized resource string.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

import yaml

from monkeybot.core.context import TurnContext
from monkeybot.core.logging_utils import kv
from monkeybot.core.tools.inspector import (
    Decision,
    InspectorToolCall,
    norm_run_command_line,
)
from monkeybot.core.types.interfaces import MonkeybotError

logger = logging.getLogger(__name__)

Effect = Literal["allow", "ask", "deny"]


class PermissionConfigError(MonkeybotError):
    """Invalid or unloadable permissions YAML."""

    def __init__(self, path: Path, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


@dataclass(frozen=True)
class PermissionRule:
    """One ruleset entry. Evaluation is last-match-wins across the ordered list."""

    tool: str
    pattern: str
    effect: Effect
    message: str | None = None


@dataclass(frozen=True)
class PermissionRuleset:
    """Loaded permissions config."""

    rules: tuple[PermissionRule, ...]
    default: Effect = "allow"


def resource_for_call(call: InspectorToolCall) -> str:
    """Normalize a tool call into a single resource string for pattern matching."""
    if call.name == "run_command":
        try:
            line = norm_run_command_line(call.args)
        except ValueError as e:
            logger.debug(
                "permission: argv coerce failed for resource string %s",
                kv(tool=call.name, call_id=call.call_id, error=str(e)),
            )
            line = None
        if line:
            return line
    path = call.args.get("path")
    if isinstance(path, str) and path.strip():
        return path.strip()
    argv = call.args.get("argv")
    if isinstance(argv, list) and argv:
        return shlex.join(str(x) for x in argv)
    command = call.args.get("command")
    if isinstance(command, str) and command.strip():
        return " ".join(command.strip().split())
    # Lowest-priority lookups, and scoped to computer_* tool names specifically
    # (not any tool with a "url"/"app" arg — an MCP tool happening to use one of
    # those names must not have its resource string silently change underneath
    # it): computer_open_url / computer_open_app take a url/app arg instead of a
    # path, and still deserve a readable resource string for permission rules.
    if call.name.startswith("computer_"):
        url = call.args.get("url")
        if isinstance(url, str) and url.strip():
            return url.strip()
        app = call.args.get("app")
        if isinstance(app, str) and app.strip():
            return app.strip()
    # Stable fallback for tool calls with none of the recognized shapes above.
    # Sort keys so the same logical args produce the same resource string
    # regardless of dict insertion order (e.g. across provider round-trips).
    return json.dumps(call.args, sort_keys=True, default=str)


def _match(rule: PermissionRule, tool: str, resource: str) -> bool:
    return fnmatch.fnmatchcase(tool, rule.tool) and fnmatch.fnmatchcase(resource, rule.pattern)


def evaluate(tool: str, resource: str, rules: tuple[PermissionRule, ...]) -> PermissionRule | None:
    """Return the last matching rule, or ``None`` if nothing matched."""
    matched: PermissionRule | None = None
    for rule in rules:
        if _match(rule, tool, resource):
            matched = rule
    return matched


def load_permissions(path: Path) -> PermissionRuleset:
    """Load ``permissions.yaml`` (``default`` + ordered ``rules``)."""
    raw_bytes = path.read_bytes()
    try:
        data = yaml.safe_load(raw_bytes)
    except yaml.YAMLError as e:
        raise PermissionConfigError(path, f"invalid YAML: {e}") from e

    if data is None:
        return PermissionRuleset(rules=(), default="allow")
    if not isinstance(data, dict):
        raise PermissionConfigError(path, "root must be a mapping")

    default_raw = data.get("default", "allow")
    if default_raw not in ("allow", "ask", "deny"):
        raise PermissionConfigError(path, f"'default' must be allow|ask|deny, got {default_raw!r}")
    default = cast(Effect, default_raw)

    rules_raw = data.get("rules", [])
    if rules_raw is None:
        rules_raw = []
    if not isinstance(rules_raw, list):
        raise PermissionConfigError(path, "'rules' must be a list")

    rules: list[PermissionRule] = []
    for i, item in enumerate(rules_raw):
        if not isinstance(item, dict):
            raise PermissionConfigError(path, f"rules[{i}] must be a mapping")
        tool = item.get("tool")
        pattern = item.get("pattern", "*")
        effect = item.get("effect")
        message = item.get("message")
        if not isinstance(tool, str) or not tool.strip():
            raise PermissionConfigError(path, f"rules[{i}].tool must be a non-empty string")
        if not isinstance(pattern, str) or not pattern.strip():
            raise PermissionConfigError(path, f"rules[{i}].pattern must be a non-empty string")
        if effect not in ("allow", "ask", "deny"):
            raise PermissionConfigError(
                path, f"rules[{i}].effect must be allow|ask|deny, got {effect!r}"
            )
        if message is not None and not isinstance(message, str):
            raise PermissionConfigError(path, f"rules[{i}].message must be a string")
        rules.append(
            PermissionRule(
                tool=tool.strip(),
                pattern=pattern.strip(),
                effect=cast(Effect, effect),
                message=message,
            )
        )

    return PermissionRuleset(rules=tuple(rules), default=default)


@dataclass
class SessionApprovals:
    """In-memory session-scoped 'always allow' rememberies (OpenCode ``reply: always``).

    Process-local only (same durability class as ``SessionBus.admission``): not
    shared across gateway replicas and lost on restart.
    """

    _keys: set[tuple[str, str]] = field(default_factory=set)

    def is_allowed(self, tool: str, resource: str) -> bool:
        return (tool, resource) in self._keys

    def remember(self, tool: str, resource: str) -> None:
        self._keys.add((tool, resource))

    def clear(self) -> None:
        """Drop all remembered approvals.

        Used when a durable rule source backing this session changes underneath
        it (e.g. the ``computer_*`` approvals overlay is revoked) — the session
        cache would otherwise keep masking the ruleset until the gateway restarts.
        """
        self._keys.clear()

    def clear_matching(self, predicate: Callable[[str], bool]) -> None:
        """Drop only remembered approvals whose ``tool`` name satisfies ``predicate``.

        Same purpose as :meth:`clear`, but scoped — a durable rule source that
        only covers *some* tools (e.g. the ``computer_*`` approvals overlay)
        must not discard unrelated approvals the user granted this session for
        other tools when it reloads.
        """
        self._keys = {(tool, resource) for tool, resource in self._keys if not predicate(tool)}


def grant_session_access(ctx: object, *, kind: str | None, resource: str) -> None:
    """Remember a folder or command the user just approved, for this turn and the session.

    ``Allow once`` and ``Always allow`` both land here. Durable ``Always allow``
    still goes through :func:`remember_always_approval`. A subagent copies the
    session sets at spawn, because it has no prompt of its own.
    """
    if kind == "command":
        turn_name, session_name = "turn_command_grants", "command_grants"
    elif kind == "path":
        turn_name, session_name = "turn_path_grants", "path_grants"
    elif kind == "path_write":
        turn_name, session_name = "turn_write_path_grants", "write_path_grants"
    else:
        return
    turn_grants = getattr(ctx, turn_name, None)
    if isinstance(turn_grants, set):
        turn_grants.add(resource)
    bus = getattr(ctx, "sse_bus", None)
    session_grants = getattr(bus, session_name, None) if bus is not None else None
    if isinstance(session_grants, set):
        session_grants.add(resource)
    if kind == "path_write":
        # A folder the user allowed writes in is also readable.
        read_turn = getattr(ctx, "turn_path_grants", None)
        if isinstance(read_turn, set):
            read_turn.add(resource)
        read_session = getattr(bus, "path_grants", None) if bus is not None else None
        if isinstance(read_session, set):
            read_session.add(resource)


def seed_turn_grants(ctx: object, bus: object | None) -> None:
    """Copy the session's approved folders and commands onto a new turn."""
    if bus is None:
        return
    for turn_name, session_name in (
        ("turn_path_grants", "path_grants"),
        ("turn_write_path_grants", "write_path_grants"),
        ("turn_command_grants", "command_grants"),
    ):
        turn_grants = getattr(ctx, turn_name, None)
        session_grants = getattr(bus, session_name, None)
        if isinstance(turn_grants, set) and isinstance(session_grants, set):
            turn_grants.update(session_grants)


def remember_always_approval(
    bus: object | None,
    tool: str,
    resource: str,
    *,
    persist: Callable[..., bool] | None = None,
    grant_kind: str | None = None,
) -> None:
    """Record a session "always allow" approval on ``bus.session_approvals`` if present.

    Shared by the text (``tool_dispatch.py``) and realtime (``realtime_loop.py``) HITL
    confirm paths so the ``payload.get("always")`` handling isn't duplicated across both.
    No-op when ``bus`` is ``None`` or has no ``session_approvals`` attribute.

    ``persist``, when given, is called with ``(tool, resource)`` and, when
    ``grant_kind`` is set, ``(tool, resource, grant_kind)``. It decides whether
    this approval should be remembered **at all** — not just durably. Returning
    ``False`` skips the in-memory ``session_approvals.remember`` too, not only the
    durable write: a caller that must refuse a durable rule for some ``(tool,
    resource)`` (e.g. the ``computer_*`` tools' mutating tools — see
    ``computer/permissions.py``, whose resource is derived from a *source* path
    only, so an in-session-only remember would just as wrongly let it act on any
    destination for the rest of the session) needs that same refusal to hold for
    the session cache, or the durable exclusion accomplishes nothing. A caller
    that only ever wants durability (never a broader veto) should simply always
    return ``True`` after writing. An exception from ``persist`` also skips the
    remember (fail closed — the user is asked again next time; safer than
    silently granting a standing approval a broken hook couldn't actually persist).
    """
    should_remember = True
    if persist is not None:
        try:
            if grant_kind is not None:
                try:
                    should_remember = persist(tool, resource, grant_kind)
                except TypeError:
                    should_remember = persist(tool, resource)
            else:
                should_remember = persist(tool, resource)
        except Exception:
            logger.exception(
                "remember_always_approval: persist hook failed %s",
                kv(tool=tool, resource=resource),
            )
            should_remember = False
    if not should_remember:
        return
    approvals = getattr(bus, "session_approvals", None)
    if approvals is not None:
        approvals.remember(tool, resource)


def _decision_from_effect(effect: Effect, message: str | None) -> Decision:
    if effect == "allow":
        return Decision(kind="allow")
    if effect == "deny":
        return Decision(kind="deny", message=message or "denied by permission ruleset")
    return Decision(kind="confirm", message=message or "Approval required for this tool call")


class PermissionInspector:
    """``ToolInspector`` that evaluates a last-match-wins permission ruleset.

    Session approvals (when present on ``ctx.sse_bus.session_approvals``) short-circuit
    to allow before ruleset evaluation.

    ``allow_ask`` controls whether an ``ask`` effect may prompt interactively
    (``confirm``, the default) or must resolve deterministically. Set
    ``allow_ask=False`` for non-interactive callers (e.g. subagents) that have
    no session to prompt: ``ask`` is then treated as ``deny`` rather than
    surfacing a confirmation that can never be answered.
    """

    def __init__(self, ruleset: PermissionRuleset, *, allow_ask: bool = True) -> None:
        self._ruleset = ruleset
        self._allow_ask = allow_ask

    @property
    def ruleset(self) -> PermissionRuleset:
        return self._ruleset

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        resource = resource_for_call(call)
        bus = ctx.sse_bus
        if bus is not None:
            approvals = getattr(bus, "session_approvals", None)
            if isinstance(approvals, SessionApprovals) and approvals.is_allowed(
                call.name, resource
            ):
                logger.debug(
                    "permission session allow %s",
                    kv(tool=call.name, call_id=call.call_id, resource=resource),
                )
                return Decision(kind="allow")

        matched = evaluate(call.name, resource, self._ruleset.rules)
        effect = self._ruleset.default if matched is None else matched.effect
        message = None if matched is None else matched.message
        if effect == "ask" and not self._allow_ask:
            logger.debug(
                "permission ask->deny (no interactive session) %s",
                kv(tool=call.name, call_id=call.call_id, resource=resource),
            )
            return Decision(
                kind="deny",
                message=message or "ask effect requires an interactive session; denied",
            )
        return _decision_from_effect(effect, message)


def try_load_permission_inspector(
    path: Path, *, allow_ask: bool = True
) -> PermissionInspector | None:
    """Load ``permissions.yaml`` into an inspector, or ``None`` if missing/invalid.

    Missing file → ``None`` (logged at info). Invalid YAML → ``None`` (logged at
    exception). Soft ruleset is fail-open; hard allowlists/sandbox still apply.
    ``allow_ask`` is forwarded to :class:`PermissionInspector` (set ``False`` for
    non-interactive callers such as subagents; ``ask`` then resolves to ``deny``).
    """
    try:
        ruleset = load_permissions(path)
    except FileNotFoundError:
        logger.info("permissions.yaml missing (%s); soft ruleset disabled", path)
        return None
    except PermissionConfigError:
        logger.exception("permission ruleset load failed (%s)", path)
        return None
    except Exception:
        logger.exception("permission ruleset load failed (%s)", path)
        return None
    logger.info(
        "permission ruleset loaded (%s rules, default=%s, allow_ask=%s)",
        len(ruleset.rules),
        ruleset.default,
        allow_ask,
    )
    return PermissionInspector(ruleset, allow_ask=allow_ask)


__all__ = [
    "Effect",
    "PermissionConfigError",
    "PermissionInspector",
    "PermissionRule",
    "PermissionRuleset",
    "SessionApprovals",
    "evaluate",
    "load_permissions",
    "grant_session_access",
    "remember_always_approval",
    "seed_turn_grants",
    "resource_for_call",
    "try_load_permission_inspector",
]
