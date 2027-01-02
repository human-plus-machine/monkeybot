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
    def __init__(self, path: Path, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")


@dataclass(frozen=True)
class PermissionRule:
    tool: str
    pattern: str
    effect: Effect
    message: str | None = None


@dataclass(frozen=True)
class PermissionRuleset:
    rules: tuple[PermissionRule, ...]
    default: Effect = "allow"


def resource_for_call(call: InspectorToolCall) -> str:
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
    if call.name.startswith("computer_"):
        url = call.args.get("url")
        if isinstance(url, str) and url.strip():
            return url.strip()
        app = call.args.get("app")
        if isinstance(app, str) and app.strip():
            return app.strip()
    return json.dumps(call.args, sort_keys=True, default=str)


def _match(rule: PermissionRule, tool: str, resource: str) -> bool:
    return fnmatch.fnmatchcase(tool, rule.tool) and fnmatch.fnmatchcase(resource, rule.pattern)


def evaluate(tool: str, resource: str, rules: tuple[PermissionRule, ...]) -> PermissionRule | None:
    matched: PermissionRule | None = None
    for rule in rules:
        if _match(rule, tool, resource):
            matched = rule
    return matched


def load_permissions(path: Path) -> PermissionRuleset:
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
    _keys: set[tuple[str, str]] = field(default_factory=set)

    def is_allowed(self, tool: str, resource: str) -> bool:
        return (tool, resource) in self._keys

    def remember(self, tool: str, resource: str) -> None:
        self._keys.add((tool, resource))

    def clear(self) -> None:
        self._keys.clear()

    def clear_matching(self, predicate: Callable[[str], bool]) -> None:
        self._keys = {(tool, resource) for tool, resource in self._keys if not predicate(tool)}


def grant_session_access(ctx: object, *, kind: str | None, resource: str) -> None:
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
        read_turn = getattr(ctx, "turn_path_grants", None)
        if isinstance(read_turn, set):
            read_turn.add(resource)
        read_session = getattr(bus, "path_grants", None) if bus is not None else None
        if isinstance(read_session, set):
            read_session.add(resource)


def seed_turn_grants(ctx: object, bus: object | None) -> None:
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
