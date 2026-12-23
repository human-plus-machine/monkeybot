"""Out-of-workspace path policy for file tools and ``run_command``.

Reads of a non-credential path under the user's home directory are allowed
without a prompt. Writes, and any ``run_command`` path under home and outside
the workspace, ask once for that folder (``grant_kind="path_write"``). Paths
outside home, and credential / keychain / browser-profile paths, are denied
regardless of approval.

A workspace-relative path never reaches the ask: it can only resolve inside
the workspace. ``WorkspaceFileService`` then enforces the same split at
execution time (``allow_home_reads`` / ``extra_write_roots``).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from monkeybot.computer.safety import expand_user_tilde, is_credential_path, is_within
from monkeybot.core.context import TurnContext
from monkeybot.core.tools.grant_store import (
    PATH_GRANT_TOOLS,
    WRITE_PATH_GRANT_TOOLS,
    GrantStoreCache,
)
from monkeybot.core.tools.inspector import Decision, InspectorToolCall, parse_run_command
from monkeybot.core.tools.linked_roots import LinkedRootsStore, default_links_file
from monkeybot.core.tools.terminal import _path_candidates, argv_values

_CREDENTIAL_DENY = Decision(
    kind="deny",
    message=(
        "This path is inside a protected directory (credentials, "
        "keychains, browser profiles, or app-internal state) and "
        "is always denied, regardless of approval."
    ),
    error_code="credential_denied",
)
_OUTSIDE_HOME_DENY = Decision(
    kind="deny",
    message="This path is outside the user's home directory and is always denied.",
    error_code="path_needs_grant",
)
_SANDBOX_PATH_DENY = Decision(
    kind="deny",
    message=(
        "run_command runs in the OpenSandbox container, which mounts only the workspace: "
        "a folder outside it is not available there, and no grant changes that. "
        "Use read_file/write_file/list_dir for that path, or work inside the workspace."
    ),
    error_code="path_needs_grant",
)
_HOME_ROOT_DENY = Decision(
    kind="deny",
    message=(
        "Refusing to grant write access to the entire home directory. "
        "Choose a subfolder such as Desktop or Documents."
    ),
    error_code="path_needs_grant",
)


def _resolve_user_path(raw: str) -> Path | None:
    """``raw`` expanded (``~``/``~/...`` only) and resolved, or None when it names
    another user's home (``~bob``) or cannot be resolved — callers deny those
    rather than let them resolve against the gateway's cwd.
    """
    try:
        return expand_user_tilde(raw).resolve()
    except (ValueError, RuntimeError, OSError):
        return None


# Argument names ``CoreToolExecutor`` accepts for a path (its ``_str_arg(args,
# "path", "file_path", "file")`` / ``("path", "root", "dir")`` / ``("root",
# "path")`` calls). The inspector must screen every alias the executor might
# read, or a model that spells the argument differently skips the prompt and
# then hard-fails inside ``WorkspaceFileService`` with ``path_needs_grant``.
_FILE_PATH_ARGS = ("path", "file_path", "file")
_READ_PATH_ARGS = ("path", "file_path", "file", "root", "dir")


def _home() -> Path | None:
    try:
        return Path.home().resolve()
    except RuntimeError:
        return None


def _looks_absolute_or_home(raw: str) -> bool:
    s = raw.replace("\\", "/")
    return s.startswith("/") or s.startswith("~")


def _string_args(call: InspectorToolCall, keys: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    for key in keys:
        value = call.args.get(key)
        if isinstance(value, str) and value.strip():
            found.append(value.strip())
    return found


def _apply_patch_paths(call: InspectorToolCall) -> list[str]:
    text = call.args.get("patch_text")
    if text is None:
        text = call.args.get("patch") or call.args.get("text") or ""
    if not isinstance(text, str) or not text.strip():
        return []
    from monkeybot.core.tools.patch import PatchError, parse_patch

    try:
        hunks = parse_patch(text)
    except PatchError:
        return []
    paths: list[str] = []
    for hunk in hunks:
        paths.append(hunk.path)
        move = getattr(hunk, "move_path", None)
        if isinstance(move, str) and move.strip():
            paths.append(move)
    return paths


def _run_command_paths(call: InspectorToolCall) -> list[str]:
    try:
        cmd, rest = parse_run_command(call.args)
    except ValueError:
        return []
    paths = list(_path_candidates(cmd, rest))
    cwd = call.args.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and _looks_absolute_or_home(cwd.strip()):
        paths.append(cwd.strip())
    return paths


class PathGrantInspector:
    """``ToolInspector`` for home-directory reads and folder write grants."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        grants_path: Path | None = None,
        sandbox_active: Callable[[], bool] | None = None,
        links_file: Path | None = None,
    ) -> None:
        # ``sandbox_active`` is asked per call: the session's sandbox setting can
        # change on a config reload. While it is on, ``run_command`` cannot see a
        # granted host folder, so asking for one would only fail afterwards.
        self._sandbox_active = sandbox_active
        self._workspace_root = workspace_root.resolve()
        self._grants_cache = GrantStoreCache(grants_path) if grants_path is not None else None
        self._links_store = LinkedRootsStore(
            links_file if links_file is not None else default_links_file()
        )

    def _write_granted(self, folder: Path, ctx: TurnContext) -> bool:
        names = list(ctx.turn_write_path_grants)
        if self._grants_cache is not None:
            names.extend(self._grants_cache.write_path_names())
        granted = {r for r in (_resolve_user_path(p) for p in names) if r is not None}
        return any(folder == root or is_within(folder, root) for root in granted)

    def _in_workspace(self, resolved: Path) -> bool:
        return resolved == self._workspace_root or is_within(resolved, self._workspace_root)

    def _in_linked_root(self, resolved: Path) -> bool:
        return self._links_store.contains_path(resolved)

    def _write_folder_decision(self, resolved: Path, ctx: TurnContext) -> Decision:
        if self._in_workspace(resolved):
            return Decision(kind="allow")
        if is_credential_path(resolved):
            return _CREDENTIAL_DENY
        if self._in_linked_root(resolved):
            return Decision(kind="allow")
        home = _home()
        if home is None or not (resolved == home or is_within(resolved, home)):
            return _OUTSIDE_HOME_DENY
        folder = resolved if resolved.is_dir() else resolved.parent
        try:
            folder = folder.resolve()
        except OSError:
            return _OUTSIDE_HOME_DENY
        if is_credential_path(folder):
            return _CREDENTIAL_DENY
        if home is not None and folder == home:
            return _HOME_ROOT_DENY
        if self._write_granted(folder, ctx):
            return Decision(kind="allow")
        return Decision(
            kind="confirm",
            message=f"Allow writing files in {folder}?",
            grant_key=str(folder),
            grant_kind="path_write",
        )

    def _write_decision(self, raw: str, ctx: TurnContext) -> Decision:
        if not _looks_absolute_or_home(raw):
            return Decision(kind="allow")
        resolved = _resolve_user_path(raw)
        if resolved is None:
            return _OUTSIDE_HOME_DENY
        return self._write_folder_decision(resolved, ctx)

    def _read_decision(self, raw: str) -> Decision:
        if not _looks_absolute_or_home(raw):
            return Decision(kind="allow")
        resolved = _resolve_user_path(raw)
        if resolved is None:
            return _OUTSIDE_HOME_DENY
        if self._in_workspace(resolved):
            return Decision(kind="allow")
        if is_credential_path(resolved):
            return _CREDENTIAL_DENY
        home = _home()
        if home is None or not (resolved == home or is_within(resolved, home)):
            return _OUTSIDE_HOME_DENY
        return Decision(kind="allow")

    def _relative_credential_arg(self, call: InspectorToolCall) -> bool:
        """A bare/relative argv value (``.env``, ``repo/.ssh/id_rsa``) that resolves,
        against a cwd outside the workspace, onto a credential path.

        ``_path_candidates`` only inspects values that *look* like paths, so
        ``cat .env`` with ``cwd="~/Projects"`` would otherwise sail through.
        """
        raw_cwd = call.args.get("cwd")
        if not (isinstance(raw_cwd, str) and _looks_absolute_or_home(raw_cwd.strip())):
            return False  # no cwd, or a workspace-relative one: workspace files are the agent's
        cwd = _resolve_user_path(raw_cwd.strip())
        if cwd is None or self._in_workspace(cwd):
            return False
        try:
            cmd, rest = parse_run_command(call.args)
        except ValueError:
            return False
        for value in argv_values(cmd, rest):
            if _looks_absolute_or_home(value):
                continue  # screened below with the other absolute paths
            resolved = (cwd / value).resolve()
            if not self._in_workspace(resolved) and is_credential_path(resolved):
                return True
        return False

    def _first_decision(self, decisions: list[Decision]) -> Decision:
        for decision in decisions:
            if decision.kind == "deny":
                return decision
        for decision in decisions:
            if decision.kind == "confirm":
                return decision
        return Decision(kind="allow")

    async def check(self, call: InspectorToolCall, ctx: TurnContext) -> Decision:
        if call.name in PATH_GRANT_TOOLS:
            raws = _string_args(call, _READ_PATH_ARGS)
            if not raws:
                return Decision(kind="allow")
            return self._first_decision([self._read_decision(raw) for raw in raws])

        if call.name in WRITE_PATH_GRANT_TOOLS:
            raws = (
                _apply_patch_paths(call)
                if call.name == "apply_patch"
                else _string_args(call, _FILE_PATH_ARGS)
            )
            if not raws:
                return Decision(kind="allow")
            return self._first_decision([self._write_decision(raw, ctx) for raw in raws])

        if call.name == "run_command":
            if self._relative_credential_arg(call):
                return _CREDENTIAL_DENY
            decisions: list[Decision] = []
            for raw in _run_command_paths(call):
                if not _looks_absolute_or_home(raw):
                    continue
                resolved = _resolve_user_path(raw)
                if resolved is None:
                    return _OUTSIDE_HOME_DENY
                if self._in_workspace(resolved):
                    continue
                if is_credential_path(resolved):
                    return _CREDENTIAL_DENY
                if self._in_linked_root(resolved):
                    if self._sandbox_active is not None and self._sandbox_active():
                        return _SANDBOX_PATH_DENY
                    continue
                home = _home()
                if home is None or not (resolved == home or is_within(resolved, home)):
                    continue
                if self._sandbox_active is not None and self._sandbox_active():
                    return _SANDBOX_PATH_DENY
                decisions.append(self._write_folder_decision(resolved, ctx))
            if not decisions:
                return Decision(kind="allow")
            return self._first_decision(decisions)

        return Decision(kind="allow")
