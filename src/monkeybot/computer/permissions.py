from __future__ import annotations

import datetime
import logging
from collections.abc import Callable
from pathlib import Path
from typing import cast

from monkeybot.computer import ALWAYS_SCOPE, is_computer_tool_name
from monkeybot.computer.approvals import add_approval, load_approvals, to_permission_rules
from monkeybot.computer.safety import precheck_policy
from monkeybot.core.context import TurnContext
from monkeybot.core.tools.inspector import Decision, InspectorToolCall
from monkeybot.core.tools.permission import (
    Effect,
    PermissionRule,
    PermissionRuleset,
    SessionApprovals,
    evaluate,
    load_permissions,
    resource_for_call,
)

logger = logging.getLogger(__name__)

COMPUTER_BASELINE_RULES: tuple[PermissionRule, ...] = (
    PermissionRule(
        tool="computer_*",
        pattern="*",
        effect="ask",
        message="Allow this action on your computer?",
    ),
)


def _load_ruleset_fail_open(path: Path) -> PermissionRuleset:
    try:
        return load_permissions(path)
    except FileNotFoundError:
        logger.info("permissions.yaml missing (%s); user ruleset empty", path)
    except Exception:
        logger.exception("permission ruleset load failed (%s)", path)
    return PermissionRuleset(rules=(), default="allow")


class ComputerAwarePermissionInspector:
    def __init__(
        self,
        *,
        base_ruleset: PermissionRuleset,
        approvals_path: Path,
        allow_ask: bool = True,
        home_root: Path | None = None,
    ) -> None:
        self._base_ruleset = base_ruleset
        self._approvals_path = approvals_path
        self._allow_ask = allow_ask
        self._home_root = home_root
        self._overlay_rules: tuple[PermissionRule, ...] = ()
        self._overlay_stamp: tuple[int, int, int] | None = None

    @property
    def ruleset_default(self) -> Effect:
        return self._base_ruleset.default

    def _stat_stamp(self) -> tuple[int, int, int] | None:
        try:
            st = self._approvals_path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _reload_overlay_if_stale(self, bus: object | None) -> None:
        stamp = self._stat_stamp()
        if stamp == self._overlay_stamp:
            return
        records = load_approvals(self._approvals_path)
        triples = to_permission_rules(records)
        self._overlay_rules = tuple(
            PermissionRule(tool=t, pattern=p, effect=cast(Effect, e)) for t, p, e in triples
        )
        if self._overlay_stamp is not None:
            approvals = getattr(bus, "session_approvals", None)
            if isinstance(approvals, SessionApprovals):
                approvals.clear_matching(is_computer_tool_name)
        self._overlay_stamp = stamp

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        precheck_error = precheck_policy(call.name, call.args, home_root=self._home_root)
        if precheck_error is not None:
            return Decision(
                kind="deny",
                message=precheck_error.message,
                error_kind=precheck_error.kind,
            )

        resource = resource_for_call(call)
        bus = ctx.sse_bus
        self._reload_overlay_if_stale(bus)

        if bus is not None:
            approvals = getattr(bus, "session_approvals", None)
            if isinstance(approvals, SessionApprovals) and approvals.is_allowed(
                call.name, resource
            ):
                return Decision(kind="allow")

        combined = (*COMPUTER_BASELINE_RULES, *self._overlay_rules, *self._base_ruleset.rules)
        matched = evaluate(call.name, resource, combined)
        effect: Effect = self._base_ruleset.default if matched is None else matched.effect
        message = None if matched is None else matched.message

        if effect == "ask" and not self._allow_ask:
            return Decision(
                kind="deny", message=message or "ask effect requires an interactive session; denied"
            )
        if effect == "allow":
            return Decision(kind="allow")
        if effect == "deny":
            return Decision(kind="deny", message=message or "denied by permission ruleset")
        return Decision(kind="confirm", message=message or "Approval required for this tool call")


def build_computer_permission_inspector(
    permission_config_path: Path,
    approvals_path: Path,
    *,
    allow_ask: bool = True,
    home_root: Path | None = None,
) -> ComputerAwarePermissionInspector:
    base_ruleset = _load_ruleset_fail_open(permission_config_path)
    return ComputerAwarePermissionInspector(
        base_ruleset=base_ruleset,
        approvals_path=approvals_path,
        allow_ask=allow_ask,
        home_root=home_root,
    )


def build_persist_hook(approvals_path: Path) -> Callable[[str, str], bool]:

    def _persist(tool: str, resource: str) -> bool:
        if not is_computer_tool_name(tool):
            return True
        scope = ALWAYS_SCOPE.get(tool)
        if scope is None:
            return False
        add_approval(
            approvals_path,
            tool=tool,
            resource=resource,
            scope=scope,
            created_at=datetime.datetime.now(datetime.UTC).isoformat(),
        )
        return True

    return _persist
