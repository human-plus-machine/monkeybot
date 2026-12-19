"""Hard security boundary for the ``computer_*`` tools.

The ``computer_*`` tools are not ``run_command`` — they never pass through the
binary/path allowlist in ``core/tools/terminal.py`` or ``CommandTierInspector``.
``permissions.yaml`` (see ``core/tools/permission.py``) is a *soft*, user-editable
ask/allow layer; it decides whether to *prompt*, not whether an action is *safe*.
It is also fail-open (a missing or broken file disables prompting entirely), so
it must never be the only thing standing between the model and the filesystem.

Everything that must never be allowed regardless of approval lives here instead,
and cannot be bypassed by an "Always allow" rule or a broken config file:

- escaping the user's home directory (or an explicitly allowed extra root)
- touching credentials, keychains, browser profiles, or the app's own config
  (the last one specifically prevents the agent from editing its way to more
  permissions than it was granted)
- executing code via ``open`` — ``open foo.command`` / ``open -a Terminal x.sh``
  runs arbitrary code and would otherwise be a complete bypass of the
  ``run_command`` allowlist the rest of the harness depends on
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ErrorKind = Literal["validation", "policy", "runtime"]

MAX_CLIPBOARD_CHARS = 20_000
MAX_LIST_ENTRIES = 500
MAX_FIND_RESULTS = 200
DEFAULT_TIMEOUT_SEC = 10.0
FIND_TIMEOUT_SEC = 10.0
FIND_MAX_DIRS = 15_000
FIND_MAX_ENTRIES = 150_000

_ENV_APP_HOME = "MONKEYBOT_APP_HOME"

# The only root the tools may operate under is the user's home directory.
# An earlier version also allowed "/Volumes" for external-disk access, but the
# denylist below matches by *path string*, anchored at Path.home() — it was
# never asked for, and macOS routinely exposes the boot volume itself under
# /Volumes/<name> (a different mount of the same filesystem), which would
# reach ~/Library/Keychains and friends by a path the denylist never sees
# without following through the mount alias. No allowlisted alternate root
# means no alternate path into a denied directory; a real "external volumes
# too" feature needs an inode/device-identity-based check, not a path-prefix
# one, and should get its own dedicated design + tests when someone asks.

# Relative to the real user's home directory (``Path.home()``), resolved lazily
# so this module has no import-time filesystem dependency.
_DENIED_HOME_SUBDIRS: tuple[str, ...] = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".config/gcloud",
    ".monkeybot",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Messages",
    "Library/Mail",
    "Library/Application Support/MobileSync",
    "Library/Application Support/com.apple.TCC",
    "Library/Group Containers",
    "Library/Containers/com.apple.Safari",
    "Library/Safari",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Monkeybot",
)

# Single-segment entries from _DENIED_HOME_SUBDIRS above (".ssh", ".aws", ...)
# are unambiguous credential-store directory names on their own, so they're
# denied wherever they appear in the tree — not only directly under home.
# ``~/Downloads/some-repo/.ssh`` is just as much a key store as ``~/.ssh``.
# Multi-segment entries (e.g. "Library/Keychains") stay location-specific:
# a bare folder named "Keychains" somewhere unrelated isn't the same thing.
_DENIED_BASENAMES_ANYWHERE: frozenset[str] = frozenset(
    d for d in _DENIED_HOME_SUBDIRS if "/" not in d
)

# fnmatch'd (case-insensitive) against the final path component only.
_DENIED_FILENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "*.p12",
    "*.keychain*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials",
    "credentials.json",
    "*.mobileprovision",
)

# Suffixes that make ``open`` execute code rather than merely display a file.
# ``open`` on any of these is equivalent to running it — refusing this closes
# the single biggest hole in a naive implementation of this tool family.
_EXEC_SUFFIXES: frozenset[str] = frozenset(
    {
        ".command",
        ".sh",
        ".bash",
        ".zsh",
        ".app",
        ".scpt",
        ".scptd",
        ".applescript",
        ".workflow",
        ".term",
        ".terminal",
        ".fileloc",
        ".webloc",
        ".inetloc",
        ".pkg",
        ".mpkg",
        ".dmg",
        ".jar",
        ".action",
        ".prefpane",
        ".osax",
        ".py",
        ".rb",
        ".pl",
        ".exe",
    }
)

# Workspace open/export is a read carve-out for generated documents, not a
# general ``open`` of whatever ``write_file`` just dropped in the workspace.
_WORKSPACE_DOCUMENT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".heic",
        ".tif",
        ".tiff",
        ".bmp",
        ".txt",
        ".md",
        ".csv",
        ".rtf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".mp3",
        ".mp4",
        ".mov",
        ".wav",
        ".m4a",
        ".webm",
    }
)

# Apps that are themselves code-execution surfaces — never launched by name,
# even though they're ordinary installed applications.
_DENIED_APP_NAMES: frozenset[str] = frozenset(
    {
        "terminal",
        "iterm",
        "iterm2",
        "warp",
        "ghostty",
        "hyper",
        "alacritty",
        "kitty",
        "wezterm",
        "script editor",
        "script debugger",
        "automator",
        "console",
        "xcode",
        "activity monitor",
        "visual studio code",
        "vscode",
        "code",
        "cursor",
        "android studio",
    }
)

_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "mailto"})

_OPEN_BIN = "/usr/bin/open"
_PBCOPY_BIN = "/usr/bin/pbcopy"
_PBPASTE_BIN = "/usr/bin/pbpaste"


class ComputerToolError(Exception):
    """Raised by ``computer_*`` tool bodies; carries the harness error envelope."""

    def __init__(self, kind: ErrorKind, message: str, hint: str) -> None:
        self.kind = kind
        self.message = message
        self.hint = hint
        super().__init__(message)


def require_macos() -> None:
    if sys.platform != "darwin":
        raise ComputerToolError(
            "policy",
            "Computer-control tools are only supported on macOS.",
            "This gateway is not running on macOS; computer_* tools should not be enabled here.",
        )


def _expand_tilde(raw: str) -> Path:
    """Expand a leading ``~`` against :func:`Path.home` — never ``Path.expanduser()``.

    ``expanduser()`` resolves against ``os.path.expanduser`` (the ``HOME`` env var
    / pwd database), a *different* source of truth than ``Path.home()``, which
    every other check in this module (denylist roots, allowed roots) is built on.
    Using two different notions of "home" for the same path would let a
    discrepancy between them become a policy bypass; expanding by hand against
    the same ``Path.home()`` call closes that gap. Only ``~`` and ``~/...`` are
    expanded — ``~otheruser/...`` is left alone (and will simply fail the
    allowed-roots check, since it isn't this user's home).
    """
    if raw == "~":
        return Path.home()
    if raw.startswith("~/"):
        return Path.home() / raw[2:]
    return Path(raw)


def expand_user_tilde(raw: str | os.PathLike[str]) -> Path:
    """Strict, shared ``~`` expansion for every path-policy boundary.

    ``~`` and ``~/...`` expand against :func:`Path.home` (see
    :func:`_expand_tilde` for why not ``expanduser``). Any *other* leading
    ``~`` (``~otheruser/...``, ``~nosuchuser/../..``) raises ``ValueError``
    instead of being left relative — a relative result would later be
    ``resolve()``d against the gateway's own cwd (and ``Path.expanduser()``
    raises ``RuntimeError`` for an unknown user), so each boundary would
    answer differently for the same string. Callers translate the error into
    their own "invalid path" / deny result.
    """
    text = os.fspath(raw)
    if text.startswith("~") and text != "~" and not text.startswith("~/"):
        raise ValueError(f"unsupported home-directory form: {text!r}")
    return _expand_tilde(text)


def _app_home() -> Path | None:
    raw = os.environ.get(_ENV_APP_HOME)
    if not raw or not raw.strip():
        return None
    try:
        return _expand_tilde(raw.strip()).resolve()
    except OSError:
        return None


def _denied_dirs() -> tuple[Path, ...]:
    home = Path.home().resolve()
    dirs = [(home / rel).resolve() for rel in _DENIED_HOME_SUBDIRS]
    app_home = _app_home()
    if app_home is not None:
        dirs.append(app_home)
    # The agent's own config directory (permissions.yaml, approvals.json,
    # command_allowlist.yaml) must never be writable/readable by these tools —
    # otherwise "Always allow" is one `computer_move` away from "always allow
    # everything", regardless of what the user actually approved.
    config_dir = os.environ.get("MONKEYBOT_CONFIG")
    if config_dir:
        with contextlib.suppress(OSError):
            dirs.append(_expand_tilde(config_dir).resolve().parent)
    # Unconditional, not just under MONKEYBOT_APP_HOME: the desktop app's own
    # workspaces are already covered via app_home above, but a CLI-scaffolded
    # agent's workspace_root can sit anywhere the user chose — including
    # under $HOME — and has no app_home to fall back on. Without this,
    # `computer_move`/`computer_trash` could relocate a file straight into
    # (or out of) that workspace, one click away from smuggling the exact
    # thing the read-only file tools' workspace boundary exists to prevent.
    workspace_root = _configured_workspace_root()
    if workspace_root is not None:
        dirs.append(workspace_root)
    return tuple(dirs)


def _configured_workspace_root() -> Path | None:
    from monkeybot.core.config.snapshot import current_env

    workspace_root = current_env("MONKEYBOT_WORKSPACE_ROOT", "")
    if not workspace_root:
        return None
    with contextlib.suppress(OSError):
        return _expand_tilde(workspace_root).resolve()
    return None


def is_workspace_path(path: Path) -> bool:
    """True when ``path`` is the configured workspace root or a file under it."""
    root = _configured_workspace_root()
    if root is None:
        return False
    return path == root or is_within(path, root)


def _allowed_roots() -> tuple[Path, ...]:
    return (Path.home().resolve(),)


def is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _check_filename_denied(path: Path) -> None:
    name = path.name
    for pattern in _DENIED_FILENAME_PATTERNS:
        if fnmatch.fnmatch(name.lower(), pattern.lower()):
            raise ComputerToolError(
                "policy",
                f"Refusing to touch a credential-shaped file: {name!r}",
                "Files matching common secret/credential naming patterns are always denied.",
            )


def _check_denied_dirs(path: Path, *, allow_workspace: bool = False) -> None:
    workspace_root = _configured_workspace_root()
    under_workspace = bool(
        allow_workspace
        and workspace_root is not None
        and (path == workspace_root or is_within(path, workspace_root))
    )
    # Skip denied roots that *are* the workspace or that contain it (e.g.
    # ~/.monkeybot wrapping a desktop workspace). Nested credential stores
    # (.ssh, .aws, …) stay denied because they neither equal the workspace
    # nor contain it.
    for denied_root in _denied_dirs():
        if (
            under_workspace
            and workspace_root is not None
            and (denied_root == workspace_root or is_within(workspace_root, denied_root))
        ):
            continue
        if path == denied_root or is_within(path, denied_root):
            raise ComputerToolError(
                "policy",
                f"Path is inside a protected directory: {path}",
                "This directory holds credentials, browser data, or app-internal state and is always denied.",
            )
    parts = (
        path.relative_to(workspace_root).parts
        if under_workspace and workspace_root is not None
        else path.parts
    )
    for part in parts:
        if part in _DENIED_BASENAMES_ANYWHERE:
            raise ComputerToolError(
                "policy",
                f"Path passes through a protected directory name: {part!r}",
                "This directory name is always treated as a credential store, wherever it appears.",
            )


def resolve_user_path(
    raw: str,
    *,
    must_exist: bool = False,
    allow_workspace: bool = False,
) -> Path:
    """Expand, resolve, and hard-validate a user-supplied path.

    Rejects anything outside the user's home directory after following
    symlinks, and anything under the denylisted subdirectories or matching a
    denylisted filename pattern.

    ``allow_workspace`` lets *read/export* callers (``computer_open``,
    ``computer_move`` source) touch files inside ``MONKEYBOT_WORKSPACE_ROOT``
    even when that root sits under ``~/.monkeybot``. Nested credential stores
    (``.ssh``, ``.aws``, …) inside the workspace stay denied. Callers still
    have to pass generated documents (see ``check_workspace_document``).
    Destinations, trash, and find still use the default so the agent cannot
    smuggle files *into* the workspace around ``write_file``.
    """
    if not raw or not raw.strip():
        raise ComputerToolError("validation", "path is required", "Pass a non-empty path.")

    resolved = _expand_tilde(raw.strip()).resolve()

    if not any(is_within(resolved, root) or resolved == root for root in _allowed_roots()):
        raise ComputerToolError(
            "policy",
            f"Path is outside allowed locations: {resolved}",
            "computer_* tools only operate within the user's home directory.",
        )

    _check_denied_dirs(resolved, allow_workspace=allow_workspace)
    _check_filename_denied(resolved)

    if must_exist and not resolved.exists():
        raise ComputerToolError(
            "validation",
            f"Path does not exist: {resolved}",
            "Check the path and try again.",
        )

    return resolved


def credential_directories() -> tuple[Path, ...]:
    """Resolved directories that stay hidden even inside a folder write grant."""
    return _denied_dirs()


def credential_name_rules() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(basenames, filename_patterns)`` that mark a credential path anywhere in a tree.

    Basenames (``.ssh``, ``.aws``, ...) are denied as a directory component at
    any depth; filename patterns are ``fnmatch`` globs on the final component.
    Exposed for enforcement layers that cannot call :func:`is_credential_path`
    per path (the Seatbelt profile for ``run_command``).
    """
    return tuple(sorted(_DENIED_BASENAMES_ANYWHERE)), _DENIED_FILENAME_PATTERNS


def credential_exclude_globs() -> tuple[str, ...]:
    """Case-insensitive gitignore-style globs covering the credential denylist.

    For subprocess searchers (``rg --iglob '!<glob>'``) that must never open a
    credential file or descend into a credential store: filtering their output
    afterwards still leaks match counts and still triggers macOS TCC prompts for
    ``~/Library/Mail`` and friends. A superset of :func:`is_credential_path`
    for relative paths — multi-segment home subdirs match at any depth.
    """
    globs: list[str] = []
    for rel in _DENIED_HOME_SUBDIRS:
        globs.append(f"**/{rel}")
        globs.append(f"**/{rel}/**")
    globs.extend(f"**/{pattern}" for pattern in _DENIED_FILENAME_PATTERNS)
    return tuple(dict.fromkeys(globs))


@dataclass(frozen=True)
class PathPolicySnapshot:
    """Precomputed path-policy roots for one directory listing/walk.

    Built once per tool call so monkeypatched ``Path.home()`` and env vars
    stay live across calls without repeating ~24 ``Path.resolve()`` syscalls
    on every visited directory entry.
    """

    home: Path
    allowed_roots: tuple[Path, ...]
    denied_dirs: tuple[Path, ...]
    denied_basenames: frozenset[str]
    denied_filename_patterns: tuple[str, ...]

    def is_credential_path(self, path: Path) -> bool:
        try:
            for denied_root in self.denied_dirs:
                if path == denied_root or is_within(path, denied_root):
                    return True
            for part in path.parts:
                if part in self.denied_basenames:
                    return True
            name_lower = path.name.lower()
            for pattern in self.denied_filename_patterns:
                if fnmatch.fnmatch(name_lower, pattern):
                    return True
        except (OSError, ValueError):
            return True
        return False

    def is_path_denied(self, path: Path) -> bool:
        try:
            if not any(is_within(path, root) or path == root for root in self.allowed_roots):
                return True
        except (OSError, ValueError):
            return True
        return self.is_credential_path(path)


def build_path_policy_snapshot() -> PathPolicySnapshot:
    """Snapshot the current home/allowed/denied path roots for one scan."""
    return PathPolicySnapshot(
        home=Path.home().resolve(),
        allowed_roots=_allowed_roots(),
        denied_dirs=_denied_dirs(),
        denied_basenames=_DENIED_BASENAMES_ANYWHERE,
        denied_filename_patterns=tuple(pattern.lower() for pattern in _DENIED_FILENAME_PATTERNS),
    )


def is_credential_path(path: Path) -> bool:
    """Non-raising credential/keychain/browser-profile/app-state denylist check.

    Unlike ``is_path_denied``, this does *not* also enforce the home-directory
    boundary — callers that already established (or don't need) that boundary
    on their own, such as ``core/tools/workspace_service.py``'s per-result
    filter for a granted external folder, use this to apply just the
    credential-pattern half of the policy.
    """
    try:
        for denied_root in _denied_dirs():
            if path == denied_root or is_within(path, denied_root):
                return True
        for part in path.parts:
            if part in _DENIED_BASENAMES_ANYWHERE:
                return True
        for pattern in _DENIED_FILENAME_PATTERNS:
            if fnmatch.fnmatch(path.name.lower(), pattern.lower()):
                return True
    except (OSError, ValueError):
        return True
    return False


def is_path_denied(path: Path) -> bool:
    """Non-raising check used to filter listing/search results.

    ``list_dir``/``find`` must filter denied entries out of their results, not
    merely refuse a denied *root* — otherwise listing a parent directory leaks
    the existence and names of things inside a denied subdirectory.
    """
    try:
        if not any(is_within(path, root) or path == root for root in _allowed_roots()):
            return True
    except (OSError, ValueError):
        return True
    return is_credential_path(path)


def check_workspace_document(path: Path, *, allow_dir: bool) -> None:
    """Limit the workspace carve-out to generated documents (and optional dirs)."""
    if allow_dir and path.is_dir():
        return
    if path.suffix.lower() in _WORKSPACE_DOCUMENT_SUFFIXES:
        return
    raise ComputerToolError(
        "policy",
        f"Refusing a non-document workspace path: {path.suffix or path.name}",
        "Workspace open/export is limited to generated documents (PDF, images, office files).",
    )


def check_not_exec_surface(path: Path) -> None:
    """Refuse a path that ``open`` would execute rather than merely display."""
    if path.suffix.lower() in _EXEC_SUFFIXES:
        raise ComputerToolError(
            "policy",
            f"Refusing to open an executable file type: {path.suffix}",
            "computer_open only displays/launches documents, never runs scripts, apps, or installers.",
        )
    try:
        if path.is_file() and os.access(path, os.X_OK):
            raise ComputerToolError(
                "policy",
                f"Refusing to open an executable file: {path.name}",
                "The file has the executable bit set.",
            )
    except OSError:
        pass


def check_app_name_allowed(app_name: str) -> None:
    normalized = app_name.strip().lower().removesuffix(".app")
    if normalized in _DENIED_APP_NAMES:
        raise ComputerToolError(
            "policy",
            f"Refusing to launch {app_name!r}: this app is itself a code-execution surface.",
            "Terminal, script editors, and similar apps cannot be launched by computer_* tools.",
        )


def validate_url(raw: str) -> str:
    if not raw or not raw.strip():
        raise ComputerToolError("validation", "url is required", "Pass a non-empty URL.")
    url = raw.strip()
    scheme = url.split(":", 1)[0].lower() if ":" in url else ""
    if scheme not in _ALLOWED_URL_SCHEMES:
        raise ComputerToolError(
            "policy",
            f"URL scheme not allowed: {scheme!r}",
            f"Only {', '.join(sorted(_ALLOWED_URL_SCHEMES))} URLs may be opened.",
        )
    return url


def resolve_app_bundle(app_name: str) -> Path:
    if not app_name or not app_name.strip():
        raise ComputerToolError("validation", "app_name is required", "Pass an application name.")
    check_app_name_allowed(app_name)
    name = app_name.strip()
    if "/" in name or ".." in name:
        raise ComputerToolError(
            "validation", "app_name must be a plain application name", "No paths or '..'."
        )
    if not name.endswith(".app"):
        name = f"{name}.app"
    for root in (Path("/Applications"), Path.home() / "Applications"):
        if not root.exists():
            continue
        candidate = (root / name).resolve()
        if (
            candidate.exists()
            and candidate.suffix == ".app"
            and is_within(candidate, root.resolve())
        ):
            return candidate
    raise ComputerToolError(
        "validation",
        f"No installed application found matching {app_name!r}",
        "Check the application name and that it is installed in /Applications.",
    )


@dataclass(frozen=True)
class RunResult:
    stdout: str
    stderr: str
    returncode: int


def run_argv(
    argv: list[str], *, input_text: str | None = None, timeout: float = DEFAULT_TIMEOUT_SEC
) -> RunResult:
    """Execute an absolute-path binary with a fixed argv. Never a shell string."""
    if not argv or not argv[0].startswith("/"):
        raise ComputerToolError(
            "runtime",
            "internal error: computer tool built a non-absolute argv",
            "This is a bug in the tool implementation, not user input.",
        )
    try:
        proc = subprocess.run(  # noqa: S603 - argv is a fixed absolute-path list, shell=False
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired as e:
        raise ComputerToolError(
            "runtime", f"Command timed out after {timeout}s", "Try again or check system state."
        ) from e
    except OSError as e:
        raise ComputerToolError(
            "runtime", f"Failed to execute: {e}", "Check the binary is present."
        ) from e
    return RunResult(stdout=proc.stdout, stderr=proc.stderr, returncode=proc.returncode)


def open_path(path: Path, *, reveal: bool = False) -> None:
    check_not_exec_surface(path)
    if is_workspace_path(path):
        check_workspace_document(path, allow_dir=True)
    argv = [_OPEN_BIN, "-R", str(path)] if reveal else [_OPEN_BIN, str(path)]
    result = run_argv(argv)
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime",
            f"open failed: {result.stderr.strip() or result.returncode}",
            "Check the path exists.",
        )


def open_path_with_app(path: Path, app_name: str) -> None:
    check_not_exec_surface(path)
    if is_workspace_path(path):
        check_workspace_document(path, allow_dir=True)
    bundle = resolve_app_bundle(app_name)
    result = run_argv([_OPEN_BIN, "-a", str(bundle), str(path)])
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime",
            f"open failed: {result.stderr.strip() or result.returncode}",
            "Check the path and app.",
        )


def open_url(url: str) -> None:
    result = run_argv([_OPEN_BIN, url])
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime",
            f"open failed: {result.stderr.strip() or result.returncode}",
            "Check the URL.",
        )


def open_app(bundle: Path) -> None:
    result = run_argv([_OPEN_BIN, "-a", str(bundle)])
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime",
            f"open failed: {result.stderr.strip() or result.returncode}",
            "Check the app is installed.",
        )


def read_clipboard() -> str:
    result = run_argv([_PBPASTE_BIN])
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime", f"pbpaste failed: {result.stderr.strip()}", "Check clipboard access."
        )
    text = result.stdout
    if len(text) > MAX_CLIPBOARD_CHARS:
        text = text[:MAX_CLIPBOARD_CHARS]
    return text


def write_clipboard(text: str) -> None:
    result = run_argv([_PBCOPY_BIN], input_text=text)
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime", f"pbcopy failed: {result.stderr.strip()}", "Check clipboard access."
        )


# Directories directly under home that must never be trashed wholesale.
_PROTECTED_TOP_LEVEL_DIRS: frozenset[str] = frozenset(
    {
        "desktop",
        "documents",
        "downloads",
        "library",
        "applications",
        "movies",
        "music",
        "pictures",
        "public",
    }
)
_TRASH_MAX_ITEMS = 10_000


def _count_items(path: Path, cap: int) -> int:
    if path.is_file():
        return 1
    count = 0
    for _root, dirs, files in os.walk(path):
        count += len(dirs) + len(files)
        if count > cap:
            return count
    return count


def check_trashable_cheap(path: Path) -> None:
    """The O(1) subset of :func:`check_trashable` — no directory walk.

    Split out so ``precheck_policy`` (which runs on *every* call, approved or
    not) can reject an obviously-protected path without paying for an
    ``os.walk`` over a potentially huge directory just to show (or skip) an
    approval card. The item-count check is deferred to :func:`check_trashable`,
    which still runs unconditionally at actual execution time.
    """
    home = Path.home().resolve()
    if path == home:
        raise ComputerToolError(
            "policy", "Refusing to trash the home directory.", "Pick a specific item."
        )
    if path.parent == home and path.name.lower() in _PROTECTED_TOP_LEVEL_DIRS:
        raise ComputerToolError(
            "policy",
            f"Refusing to trash a top-level folder: {path.name}",
            "Trash a specific file or subfolder instead.",
        )
    if path.parent == path or str(path) in {"/", str(Path("/Volumes"))}:
        raise ComputerToolError(
            "policy", "Refusing to trash a volume root.", "Pick a specific item."
        )


def check_trashable(path: Path) -> None:
    check_trashable_cheap(path)
    if _count_items(path, _TRASH_MAX_ITEMS) > _TRASH_MAX_ITEMS:
        raise ComputerToolError(
            "policy",
            f"Refusing to trash more than {_TRASH_MAX_ITEMS} items at once.",
            "Trash a narrower path.",
        )


def trash_path(path: Path) -> Path:
    """Move ``path`` into ``~/.Trash``, never a hard delete."""
    check_trashable(path)

    home_trash = (Path.home() / ".Trash").resolve()
    home_trash.mkdir(exist_ok=True)
    dest = home_trash / path.name
    if dest.exists():
        dest = home_trash / f"{path.stem}-{int(time.time())}{path.suffix}"
    if _cross_device(path, dest):
        _move_cross_device(path, dest)
    else:
        path.rename(dest)
    return dest


def _cross_device(src: Path, dest: Path) -> bool:
    try:
        return src.stat().st_dev != dest.parent.stat().st_dev
    except OSError:
        return False


def _move_cross_device(src: Path, dest: Path) -> None:
    import shutil

    shutil.move(str(src), str(dest))


def _str_arg(args: dict[str, object], key: str) -> str | None:
    value = args.get(key)
    return value if isinstance(value, str) and value.strip() else None


def precheck_policy(tool: str, args: dict[str, object]) -> ComputerToolError | None:
    """Run the hard policy checks a call *would* fail, without executing anything.

    Used by ``computer/permissions.py`` so a call to e.g. ``computer_open`` on
    ``~/.ssh/id_rsa`` is denied *before* the user ever sees an approval card —
    matching the design intent that these hard limits can't be bypassed by
    approving anything, and shouldn't even look askable. Only ``ComputerToolError``
    with ``kind == "policy"`` is returned; validation problems (missing args, a
    path that doesn't exist yet) are not policy violations and are left for the
    tool itself to report after approval, same as any other bad tool call.

    Deliberately duplicates a fraction of each tool's own validation rather than
    executing anything — this function must never touch the filesystem beyond
    ``resolve()``/``exists()``/``stat()`` (no ``open``, no subprocess), since it
    runs for *every* call of a tool, approved or not.
    """

    def _policy_error_from_path(
        raw: str,
        *,
        exec_surface: bool,
        trashable: bool,
        allow_workspace: bool = False,
        workspace_dirs: bool = False,
    ) -> ComputerToolError | None:
        try:
            resolved = resolve_user_path(raw, allow_workspace=allow_workspace)
            if exec_surface:
                check_not_exec_surface(resolved)
            if allow_workspace and is_workspace_path(resolved):
                check_workspace_document(resolved, allow_dir=workspace_dirs)
            if trashable:
                check_trashable_cheap(resolved)
        except ComputerToolError as e:
            return e if e.kind == "policy" else None
        return None

    def _policy_error_from_app(app_name: str) -> ComputerToolError | None:
        try:
            check_app_name_allowed(app_name)
        except ComputerToolError as e:
            return e if e.kind == "policy" else None
        return None

    if tool == "computer_open":
        path = _str_arg(args, "path")
        app = _str_arg(args, "app")
        if path is not None:
            err = _policy_error_from_path(
                path,
                exec_surface=True,
                trashable=False,
                allow_workspace=True,
                workspace_dirs=True,
            )
            if err is not None:
                return err
        if app is not None:
            err = _policy_error_from_app(app)
            if err is not None:
                return err
        return None
    if tool == "computer_open_url":
        url = _str_arg(args, "url")
        if url is None:
            return None
        try:
            validate_url(url)
        except ComputerToolError as e:
            return e if e.kind == "policy" else None
        return None
    if tool == "computer_open_app":
        app = _str_arg(args, "app")
        if app is None:
            return None
        return _policy_error_from_app(app)
    if tool in ("computer_list_dir", "computer_find"):
        path = _str_arg(args, "path")
        if path is None:
            return None
        return _policy_error_from_path(path, exec_surface=False, trashable=False)
    if tool == "computer_move":
        src = _str_arg(args, "path")
        dest = _str_arg(args, "destination")
        if src is not None:
            err = _policy_error_from_path(
                src, exec_surface=False, trashable=False, allow_workspace=True
            )
            if err is not None:
                return err
        if dest is not None:
            err = _policy_error_from_path(dest, exec_surface=False, trashable=False)
            if err is not None:
                return err
        return None
    if tool == "computer_trash":
        path = _str_arg(args, "path")
        if path is None:
            return None
        return _policy_error_from_path(path, exec_surface=False, trashable=True)
    return None
