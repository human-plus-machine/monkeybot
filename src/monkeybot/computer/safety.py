from __future__ import annotations

from monkeybot.core.config.store import current_env
import contextlib
import fnmatch
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from monkeybot.core.tools.credential_rules import (
    DENIED_BASENAMES_ANYWHERE as _DENIED_BASENAMES_ANYWHERE,
)
from monkeybot.core.tools.credential_rules import (
    DENIED_FILENAME_PATTERNS as _DENIED_FILENAME_PATTERNS,
)
from monkeybot.core.tools.credential_rules import (
    DENIED_HOME_SUBDIRS as _DENIED_HOME_SUBDIRS,
)
from monkeybot.core.tools.credential_rules import credential_name_rules

ErrorKind = Literal["validation", "policy", "runtime"]

MAX_CLIPBOARD_CHARS = 20_000
MAX_LIST_ENTRIES = 500
MAX_FIND_RESULTS = 200
DEFAULT_TIMEOUT_SEC = 10.0
FIND_TIMEOUT_SEC = 10.0
FIND_MAX_DIRS = 15_000
FIND_MAX_ENTRIES = 150_000

_ENV_APP_HOME = "MONKEYBOT_APP_HOME"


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


def _effective_home(home_root: Path | None = None) -> Path:
    return (home_root if home_root is not None else Path.home()).resolve()


def _expand_tilde(raw: str, *, home_root: Path | None = None) -> Path:
    home = home_root if home_root is not None else Path.home()
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home / raw[2:]
    return Path(raw)


def expand_user_tilde(raw: str | os.PathLike[str]) -> Path:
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


def _denied_dirs(*, home_root: Path | None = None) -> tuple[Path, ...]:
    home = _effective_home(home_root)
    dirs = [(home / rel).resolve() for rel in _DENIED_HOME_SUBDIRS]
    app_home = _app_home()
    if app_home is not None:
        dirs.append(app_home)
    config_dir = os.environ.get("MONKEYBOT_CONFIG")
    if config_dir:
        with contextlib.suppress(OSError):
            dirs.append(_expand_tilde(config_dir).resolve().parent)
    workspace_root = _configured_workspace_root()
    if workspace_root is not None:
        dirs.append(workspace_root)
    return tuple(dirs)


def _configured_workspace_root() -> Path | None:
    workspace_root = current_env("MONKEYBOT_WORKSPACE_ROOT", "")
    if not workspace_root:
        return None
    with contextlib.suppress(OSError):
        return _expand_tilde(workspace_root).resolve()
    return None


def is_workspace_path(path: Path) -> bool:
    root = _configured_workspace_root()
    if root is None:
        return False
    return path == root or is_within(path, root)


def _allowed_roots(*, home_root: Path | None = None) -> tuple[Path, ...]:
    return (_effective_home(home_root),)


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


PathIdentity = tuple[int, int]


def _stat_identity(path: Path) -> PathIdentity | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _denied_dir_identities(denied_dirs: tuple[Path, ...]) -> frozenset[PathIdentity]:
    ids: set[PathIdentity] = set()
    for denied_root in denied_dirs:
        ident = _stat_identity(denied_root)
        if ident is not None:
            ids.add(ident)
    return frozenset(ids)


def _matches_denied_identity(path: Path, denied_ids: frozenset[PathIdentity]) -> bool:
    if not denied_ids:
        return False
    for candidate in (path, *path.parents):
        ident = _stat_identity(candidate)
        if ident is not None and ident in denied_ids:
            return True
    return False


def _check_denied_dirs(
    path: Path,
    *,
    allow_workspace: bool = False,
    home_root: Path | None = None,
) -> None:
    workspace_root = _configured_workspace_root()
    under_workspace = bool(
        allow_workspace
        and workspace_root is not None
        and (path == workspace_root or is_within(path, workspace_root))
    )
    effective_denied: list[Path] = []
    for denied_root in _denied_dirs(home_root=home_root):
        if (
            under_workspace
            and workspace_root is not None
            and (denied_root == workspace_root or is_within(workspace_root, denied_root))
        ):
            continue
        effective_denied.append(denied_root)
        if path == denied_root or is_within(path, denied_root):
            raise ComputerToolError(
                "policy",
                f"Path is inside a protected directory: {path}",
                "This directory holds credentials, browser data, or app-internal state and is always denied.",
            )
    if _matches_denied_identity(path, _denied_dir_identities(tuple(effective_denied))):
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
    home_root: Path | None = None,
) -> Path:
    if not raw or not raw.strip():
        raise ComputerToolError("validation", "path is required", "Pass a non-empty path.")

    resolved = _expand_tilde(raw.strip(), home_root=home_root).resolve()

    if not any(
        is_within(resolved, root) or resolved == root
        for root in _allowed_roots(home_root=home_root)
    ):
        raise ComputerToolError(
            "policy",
            f"Path is outside allowed locations: {resolved}",
            "computer_* tools only operate within the user's home directory.",
        )

    _check_denied_dirs(resolved, allow_workspace=allow_workspace, home_root=home_root)
    _check_filename_denied(resolved)

    if must_exist and not resolved.exists():
        raise ComputerToolError(
            "validation",
            f"Path does not exist: {resolved}",
            "Check the path and try again.",
        )

    return resolved


def credential_directories() -> tuple[Path, ...]:
    return _denied_dirs()


def credential_exclude_globs() -> tuple[str, ...]:
    globs: list[str] = []
    for rel in _DENIED_HOME_SUBDIRS:
        globs.append(f"**/{rel}")
        globs.append(f"**/{rel}/**")
    globs.extend(f"**/{pattern}" for pattern in _DENIED_FILENAME_PATTERNS)
    return tuple(dict.fromkeys(globs))


@dataclass(frozen=True)
class PathPolicySnapshot:
    home: Path
    allowed_roots: tuple[Path, ...]
    denied_dirs: tuple[Path, ...]
    denied_basenames: frozenset[str]
    denied_filename_patterns: tuple[str, ...]
    denied_dir_identities: frozenset[PathIdentity] = frozenset()

    def is_credential_path(self, path: Path) -> bool:
        try:
            for denied_root in self.denied_dirs:
                if path == denied_root or is_within(path, denied_root):
                    return True
            if _matches_denied_identity(path, self.denied_dir_identities):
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
    denied_dirs = _denied_dirs()
    return PathPolicySnapshot(
        home=Path.home().resolve(),
        allowed_roots=_allowed_roots(),
        denied_dirs=denied_dirs,
        denied_basenames=_DENIED_BASENAMES_ANYWHERE,
        denied_filename_patterns=tuple(pattern.lower() for pattern in _DENIED_FILENAME_PATTERNS),
        denied_dir_identities=_denied_dir_identities(denied_dirs),
    )


def is_credential_path(path: Path) -> bool:
    try:
        denied_dirs = _denied_dirs()
        for denied_root in denied_dirs:
            if path == denied_root or is_within(path, denied_root):
                return True
        if _matches_denied_identity(path, _denied_dir_identities(denied_dirs)):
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
    try:
        if not any(is_within(path, root) or path == root for root in _allowed_roots()):
            return True
    except (OSError, ValueError):
        return True
    return is_credential_path(path)


def check_workspace_document(path: Path, *, allow_dir: bool) -> None:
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


def _check_open_target(path: Path) -> None:
    check_not_exec_surface(path)
    if is_workspace_path(path):
        check_workspace_document(path, allow_dir=True)


def validate_open_path(
    raw: str, *, must_exist: bool = False, home_root: Path | None = None
) -> Path:
    resolved = resolve_user_path(
        raw, must_exist=must_exist, allow_workspace=True, home_root=home_root
    )
    _check_open_target(resolved)
    return resolved


def validate_browse_path(
    raw: str, *, must_exist: bool = False, home_root: Path | None = None
) -> Path:
    return resolve_user_path(raw, must_exist=must_exist, home_root=home_root)


def validate_move_source(
    raw: str, *, must_exist: bool = False, home_root: Path | None = None
) -> tuple[Path, bool]:
    src = resolve_user_path(raw, must_exist=must_exist, allow_workspace=True, home_root=home_root)
    exporting = is_workspace_path(src)
    if exporting:
        check_workspace_document(src, allow_dir=False)
    return src, exporting


def validate_move_destination(raw: str, *, home_root: Path | None = None) -> Path:
    return resolve_user_path(raw, must_exist=False, home_root=home_root)


def validate_trash_path(
    raw: str, *, must_exist: bool = False, home_root: Path | None = None
) -> Path:
    resolved = resolve_user_path(raw, must_exist=must_exist, home_root=home_root)
    check_trashable_cheap(resolved, home_root=home_root)
    return resolved


def open_path(path: Path, *, reveal: bool = False) -> None:
    _check_open_target(path)
    argv = [_OPEN_BIN, "-R", str(path)] if reveal else [_OPEN_BIN, str(path)]
    result = run_argv(argv)
    if result.returncode != 0:
        raise ComputerToolError(
            "runtime",
            f"open failed: {result.stderr.strip() or result.returncode}",
            "Check the path exists.",
        )


def open_path_with_app(path: Path, app_name: str) -> None:
    _check_open_target(path)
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


def check_trashable_cheap(path: Path, *, home_root: Path | None = None) -> None:
    home = _effective_home(home_root)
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


def check_trashable(path: Path, *, home_root: Path | None = None) -> None:
    check_trashable_cheap(path, home_root=home_root)
    if _count_items(path, _TRASH_MAX_ITEMS) > _TRASH_MAX_ITEMS:
        raise ComputerToolError(
            "policy",
            f"Refusing to trash more than {_TRASH_MAX_ITEMS} items at once.",
            "Trash a narrower path.",
        )


def trash_path(path: Path, *, home_root: Path | None = None) -> Path:
    check_trashable(path, home_root=home_root)

    home_trash = (_effective_home(home_root) / ".Trash").resolve()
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


def _policy_only(check: Callable[[], object]) -> ComputerToolError | None:
    try:
        check()
    except ComputerToolError as e:
        return e if e.kind == "policy" else None
    return None


def _precheck_open(
    args: dict[str, object], *, home_root: Path | None = None
) -> ComputerToolError | None:
    path = _str_arg(args, "path")
    if path is not None:
        err = _policy_only(lambda: validate_open_path(path, must_exist=False, home_root=home_root))
        if err is not None:
            return err
    app = _str_arg(args, "app")
    if app is not None:
        return _policy_only(lambda: check_app_name_allowed(app))
    return None


def _precheck_open_url(
    args: dict[str, object], *, home_root: Path | None = None
) -> ComputerToolError | None:
    del home_root
    url = _str_arg(args, "url")
    if url is None:
        return None
    return _policy_only(lambda: validate_url(url))


def _precheck_open_app(
    args: dict[str, object], *, home_root: Path | None = None
) -> ComputerToolError | None:
    del home_root
    app = _str_arg(args, "app")
    if app is None:
        return None
    return _policy_only(lambda: check_app_name_allowed(app))


def _precheck_browse(
    args: dict[str, object], *, home_root: Path | None = None
) -> ComputerToolError | None:
    path = _str_arg(args, "path")
    if path is None:
        return None
    return _policy_only(lambda: validate_browse_path(path, must_exist=False, home_root=home_root))


def _precheck_move(
    args: dict[str, object], *, home_root: Path | None = None
) -> ComputerToolError | None:
    src = _str_arg(args, "path")
    if src is not None:
        err = _policy_only(lambda: validate_move_source(src, must_exist=False, home_root=home_root))
        if err is not None:
            return err
    dest = _str_arg(args, "destination")
    if dest is not None:
        return _policy_only(lambda: validate_move_destination(dest, home_root=home_root))
    return None


def _precheck_trash(
    args: dict[str, object], *, home_root: Path | None = None
) -> ComputerToolError | None:
    path = _str_arg(args, "path")
    if path is None:
        return None
    return _policy_only(lambda: validate_trash_path(path, must_exist=False, home_root=home_root))


def precheck_policy(
    tool: str,
    args: dict[str, object],
    *,
    home_root: Path | None = None,
) -> ComputerToolError | None:
    if tool == "computer_open":
        return _precheck_open(args, home_root=home_root)
    if tool == "computer_open_url":
        return _precheck_open_url(args, home_root=home_root)
    if tool == "computer_open_app":
        return _precheck_open_app(args, home_root=home_root)
    if tool in ("computer_list_dir", "computer_find"):
        return _precheck_browse(args, home_root=home_root)
    if tool == "computer_move":
        return _precheck_move(args, home_root=home_root)
    if tool == "computer_trash":
        return _precheck_trash(args, home_root=home_root)
    return None
