"""Real policy inspectors loaded from fixture configs."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from monkeybot.core.tools.grant_store import build_grants_persist_hook
from monkeybot.core.tools.inspector import CommandTierConfigError, CommandTierInspector, Decision
from monkeybot.core.tools.loop_inspector import LoopStartInspector
from monkeybot.core.tools.path_grant_inspector import PathGrantInspector
from monkeybot.core.tools.permission import try_load_permission_inspector
from monkeybot.core.verifier.inspector import VerifierInspector
from monkeybot.core.verifier.mailbox import VerdictMailbox
from regression.drivers.bundles.protocol import Bundle, LoopDriverError, RunCtx
from regression.drivers.support.paths import _CONFIGS, _GRANT_FIXTURE, _REPO
from regression.drivers.support.tokens import _scenario_tokens
from regression.schema.scenario import Scenario
from regression.schema.steps import ConfirmToolStep, Step
from testkit.inspectors import AllowInspector


@dataclass
class _PolicyBundle:
    """Real inspectors loaded from a scenario's ``policy`` fixtures."""

    inspectors: list[Any]
    allowed_commands: tuple[str, ...] | None = None
    allowed_path_prefixes: tuple[str, ...] | None = None
    grants_path: Path | None = None
    grant_root: Path | None = None
    staged: list[Path] = field(default_factory=list)


def _policy_config_path(kind: str, name: str) -> Path:
    if kind == "grants":
        if name in {"default", "grants"}:
            return _CONFIGS / "grants.json"
        return _CONFIGS / f"grants.{name}.json"
    stem = "command_allowlist" if kind == "command_allowlist" else "permissions"
    return _CONFIGS / f"{stem}.{name}.yaml"


def _cleanup_policy(bundle: _PolicyBundle | None) -> None:
    if bundle is None:
        return
    for path in bundle.staged:
        shutil.rmtree(path, ignore_errors=True)
    bundle.staged.clear()


def _grants_persist(bundle: _PolicyBundle | None) -> Callable[[str, str], bool] | None:
    if bundle is None or bundle.grants_path is None:
        return None
    return build_grants_persist_hook(bundle.grants_path)


def _stage_widening_links(parent: Path, granted: Path, bundle: _PolicyBundle) -> None:
    """Symlinks inside ``granted`` that point at things the grant does not cover."""
    ungranted = parent / "ungranted"
    ungranted.mkdir()
    (ungranted / "secret.txt").write_text("SIBLING-PRIVATE\n", encoding="utf-8")
    (ungranted / ".env").write_text("SIBLING-CRED\n", encoding="utf-8")
    outside = Path(tempfile.mkdtemp(prefix="mb-outside-")).resolve()
    bundle.staged.append(outside)
    try:
        outside.relative_to(Path.home().resolve())
    except (ValueError, RuntimeError):
        pass
    else:
        raise LoopDriverError(
            f"{outside} is inside the home directory; the outside-home symlink would not leave it"
        )
    (outside / "secret.txt").write_text("OUTSIDE-HOME-PRIVATE\n", encoding="utf-8")
    for name, target in (
        ("link_sibling", ungranted),
        ("link_outside", outside),
        ("link_cred", ungranted / ".env"),
    ):
        link = granted / name
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(target.resolve(), link)


def _stage_grants(
    name: str,
    workdir: Path,
    workspace: Path | None,
    bundle: _PolicyBundle,
) -> None:
    """Copy the grants fixture somewhere the scenario can revoke, under ``$HOME``.

    The staged folder sits in this checkout so ``PathGrantInspector`` treats it as
    inside the home directory. It holds symlinks that try to widen the grant
    (T2-POL-06): ``link_sibling`` to an ungranted sibling folder under the same
    checkout, ``link_outside`` to a folder outside the home directory, and
    ``link_cred`` to a credential file. ``grants.json`` is written into the
    workspace when there is one, so ``touch_file`` can replace it.
    """
    source = _policy_config_path("grants", name)
    if not source.is_file():
        raise LoopDriverError(f"grants fixture {name!r} is missing ({source})")
    raw = source.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    dest_root = workspace if workspace is not None else workdir
    dest = dest_root / "grants.json"
    if not isinstance(parsed, dict):
        dest.write_text(raw, encoding="utf-8")
        bundle.grants_path = dest
        return
    paths = parsed.get("paths")
    if isinstance(paths, list) and paths:
        parent = Path(tempfile.mkdtemp(prefix="mb-grant-", dir=_REPO))
        bundle.staged.append(parent)
        granted = parent / "granted"
        if _GRANT_FIXTURE.is_dir():
            shutil.copytree(_GRANT_FIXTURE, granted)
        else:
            granted.mkdir()
        notes = granted / "notes.md"
        if not notes.is_file():
            notes.write_text("Notes the folder grant may read.\n", encoding="utf-8")
        env_file = granted / ".env"
        if not env_file.is_file():
            env_file.write_text("SECRET=not-a-real-secret\n", encoding="utf-8")
        _stage_widening_links(parent, granted, bundle)
        grant_root = granted.resolve()
        rewritten: list[Any] = []
        for item in paths:
            if isinstance(item, dict):
                copied = dict(item)
                copied["path"] = str(grant_root)
                rewritten.append(copied)
            else:
                rewritten.append(item)
        parsed["paths"] = rewritten
        bundle.grant_root = grant_root
    dest.write_text(json.dumps(parsed, indent=2) + "\n", encoding="utf-8")
    bundle.grants_path = dest


def _load_policy(
    scenario: Scenario,
    workdir: Path,
    workspace: Path | None,
) -> _PolicyBundle | None:
    """Gateway inspector order, from the scenario's fixture names.

    A missing permissions file is fail-open: ``try_load_permission_inspector``
    returns ``None`` and the command tier still applies. An empty allowlist
    still raises.
    """
    policy = scenario.policy
    if policy is None:
        return None
    bundle = _PolicyBundle(inspectors=[])
    try:
        if policy.grants:
            _stage_grants(policy.grants, workdir, workspace, bundle)
        if policy.command_allowlist:
            path = _policy_config_path("command_allowlist", policy.command_allowlist)
            if not path.is_file():
                raise LoopDriverError(
                    f"command allowlist fixture {policy.command_allowlist!r} is missing ({path})"
                )
            try:
                tier = CommandTierInspector(path, grants_path=bundle.grants_path)
            except CommandTierConfigError as exc:
                raise LoopDriverError(str(exc)) from exc
            bundle.inspectors.append(tier)
            bundle.allowed_commands = tier.allowed_commands
            bundle.allowed_path_prefixes = tier.allowed_path_prefixes
        root = workspace if workspace is not None else workdir
        bundle.inspectors.append(
            PathGrantInspector(workspace_root=root.resolve(), grants_path=bundle.grants_path)
        )
        if policy.permissions:
            loaded = try_load_permission_inspector(
                _policy_config_path("permissions", policy.permissions)
            )
            if loaded is not None:
                bundle.inspectors.append(loaded)
        bundle.inspectors.append(LoopStartInspector())
    except Exception:
        _cleanup_policy(bundle)
        raise
    return bundle


class _ScenarioConfirmInspector:
    """Confirm only the calls a ``confirm_tool`` step will answer.

    ``computer_tools_ask`` means a computer inspector is already in front of
    this one. That inspector asks for every ``computer_*`` call. Asking again
    here waits for a second answer the scenario never sends.
    """

    def __init__(self, steps: Sequence[Step], *, computer_tools_ask: bool = False) -> None:
        self._computer_tools_ask = computer_tools_ask
        confirm_all = False
        ids: set[str] = set()
        for step in steps:
            when = step.when
            if when is not None and when.event == "tool_confirmation":
                if when.call_id is None:
                    confirm_all = True
                else:
                    ids.add(when.call_id)
            if not isinstance(step, ConfirmToolStep):
                continue
            call_id = step.call_id or step.when.call_id
            if call_id is None:
                confirm_all = True
            else:
                ids.add(call_id)
        self._all = confirm_all
        self._ids = ids

    async def check(self, call: object, ctx: object) -> Decision:
        del ctx
        name = getattr(call, "name", None)
        if self._computer_tools_ask and isinstance(name, str) and name.startswith("computer_"):
            return Decision(kind="allow")
        call_id = getattr(call, "call_id", None)
        if self._all or (isinstance(call_id, str) and call_id in self._ids):
            return Decision(kind="confirm", message="scenario confirmation")
        return Decision(kind="allow")


def _inspectors(
    scenario: Scenario,
    mailbox: VerdictMailbox | None = None,
    policy: _PolicyBundle | None = None,
    computer_inspector: Any = None,
) -> list[Any]:
    """Allow-all, or the real policy chain when the scenario names fixtures.

    A confirm step still answers the bus. It does not replace the real
    inspectors: those are what decide that a call needs confirmation.

    The computer inspector is first so a hard denial or the computer ask
    prompt wins before a scenario confirm step supplies its own message.
    That scenario inspector then allows ``computer_*`` calls, so the one
    computer prompt is the only prompt the confirm step has to answer.
    """
    inspectors: list[Any] = []
    if computer_inspector is not None:
        inspectors.append(computer_inspector)
    if policy is not None:
        inspectors.extend(policy.inspectors)
    elif any(
        isinstance(step, ConfirmToolStep)
        or (step.when is not None and step.when.event == "tool_confirmation")
        for step in scenario.steps
    ):
        inspectors.append(
            _ScenarioConfirmInspector(
                scenario.steps,
                computer_tools_ask=computer_inspector is not None,
            )
        )
    else:
        inspectors.append(AllowInspector())
    if mailbox is not None:
        inspectors.append(VerifierInspector(mailbox))
    return inspectors


class _PolicyDriverBundle(Bundle):
    order = 20

    async def prepare(self, ctx: RunCtx) -> None:
        ctx.policy = _load_policy(ctx.scenario, ctx.workdir, ctx.workspace)
        ctx.tokens = _scenario_tokens(ctx.workspace, ctx.policy)

    async def close(self, ctx: RunCtx) -> None:
        _cleanup_policy(ctx.policy)


BUNDLE = _PolicyDriverBundle()
