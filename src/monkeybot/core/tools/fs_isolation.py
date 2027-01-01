from __future__ import annotations

import functools
import json
import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from monkeybot.core.tools.credential_rules import credential_name_rules

logger = logging.getLogger(__name__)

ISOLATION_FAILURE_EXIT_CODE = 126
ISOLATION_ERROR_PREFIX = "monkeybot-isolation:"

_PROBE_TIMEOUT_SEC = 15.0

_LINUX_BOOTSTRAP = r"""
import ctypes, json, os, sys

CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000
MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_REC = 16384
MS_PRIVATE = 1 << 18
PREFIX = "monkeybot-isolation:"


def _fail(message):
    sys.stderr.write(PREFIX + " " + message + "\n")
    raise SystemExit(126)


hidden = json.loads(sys.argv[1])
argv = sys.argv[2:]
if not argv:
    _fail("no command to execute")

libc = ctypes.CDLL(None, use_errno=True)
libc.unshare.argtypes = [ctypes.c_int]
libc.mount.argtypes = [
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_ulong,
    ctypes.c_void_p,
]

uid = os.getuid()
gid = os.getgid()
if libc.unshare(CLONE_NEWNS | CLONE_NEWUSER) != 0:
    _fail("unshare failed: " + os.strerror(ctypes.get_errno()))
try:
    with open("/proc/self/setgroups", "w") as fh:
        fh.write("deny")
except OSError:
    pass
try:
    with open("/proc/self/uid_map", "w") as fh:
        fh.write("0 %d 1" % uid)
    with open("/proc/self/gid_map", "w") as fh:
        fh.write("0 %d 1" % gid)
except OSError as exc:
    _fail("cannot map namespace user: " + str(exc))
if libc.mount(b"none", b"/", None, MS_REC | MS_PRIVATE, None) != 0:
    _fail("cannot detach mount namespace: " + os.strerror(ctypes.get_errno()))

for target in hidden:
    # Mount namespaces isolate mounts, not the directory tree: makedirs here
    # still creates the path on the host. Use owner-writable mode so a later
    # memory-on session can initialize the palace; never leave a 0o500 stub.
    # Mounting over the nearest existing ancestor would avoid creation but
    # would also hide siblings (workspace under the agent dir, or $HOME).
    if not os.path.isdir(target):
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
        except OSError as exc:
            _fail("cannot prepare hide mount point " + target + ": " + str(exc))
    flags = MS_RDONLY | MS_NOSUID | MS_NODEV
    if libc.mount(b"tmpfs", target.encode(), b"tmpfs", flags, b"size=0,mode=0500") != 0:
        _fail("cannot hide " + target + ": " + os.strerror(ctypes.get_errno()))

try:
    if os.sep in argv[0]:
        os.execv(argv[0], argv)
    else:
        os.execvp(argv[0], argv)
except OSError as exc:
    _fail("cannot exec " + argv[0] + ": " + str(exc))
"""


@dataclass(frozen=True)
class IsolationSupport:
    mechanism: str
    detail: str

    @property
    def available(self) -> bool:
        return self.mechanism != "none"


_SEATBELT_PATH_METACHARS = frozenset('"()\\')


def _seatbelt_subpath(path: str) -> str:
    if _SEATBELT_PATH_METACHARS.intersection(path):
        raise ValueError(
            "hidden path contains seatbelt metacharacters and cannot be isolated: " + repr(path)
        )
    return path


def _sandbox_exec_profile(hidden: Sequence[str]) -> str:
    denies = "\n".join(
        f'(deny file-read* file-write* (subpath "{_seatbelt_subpath(path)}"))' for path in hidden
    )
    return f"(version 1)\n(allow default)\n{denies}\n"


def _namespace_argv(executable: str, args: Sequence[str], hidden: Sequence[str]) -> list[str]:
    return [
        sys.executable,
        "-S",
        "-E",
        "-c",
        _LINUX_BOOTSTRAP,
        json.dumps(list(hidden)),
        executable,
        *args,
    ]


def _sandbox_exec_argv(executable: str, args: Sequence[str], hidden: Sequence[str]) -> list[str]:
    return ["sandbox-exec", "-p", _sandbox_exec_profile(hidden), executable, *args]


def _probe(mechanism: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="monkeybot-isolation-probe-") as tmp:
        secret_dir = Path(tmp) / "secret"
        secret_dir.mkdir()
        secret_file = secret_dir / "probe.txt"
        secret_file.write_text("probe", encoding="utf-8")
        check = "import os, sys; sys.exit(0 if not os.path.exists(sys.argv[1]) else 3)"
        inner = [sys.executable, "-c", check, str(secret_file.resolve())]
        hidden = [secret_dir]
        argv_exec, argv_rest = isolated_argv(
            inner[0],
            inner[1:],
            hidden,
            support=IsolationSupport(mechanism, "probe"),
        )
        argv = [argv_exec, *argv_rest]
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                timeout=_PROBE_TIMEOUT_SEC,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0


def _detect_support() -> IsolationSupport:
    if sys.platform.startswith("linux"):
        if _probe("namespace"):
            return IsolationSupport("namespace", "linux user + mount namespace")
        return IsolationSupport(
            "none",
            "unprivileged user namespaces are unavailable on this host",
        )
    if sys.platform == "darwin":
        if _probe("sandbox-exec"):
            return IsolationSupport("sandbox-exec", "macos seatbelt profile")
        return IsolationSupport("none", "sandbox-exec is unavailable on this host")
    return IsolationSupport("none", f"no supported mechanism for platform {sys.platform!r}")


_cached_support: IsolationSupport | None = None


def isolation_support() -> IsolationSupport:
    global _cached_support
    if _cached_support is None:
        _cached_support = _detect_support()
        logger.info(
            "filesystem isolation support: %s (%s)",
            _cached_support.mechanism,
            _cached_support.detail,
        )
    return _cached_support


def reset_isolation_support_cache() -> None:
    global _cached_support
    _cached_support = None


def isolated_argv(
    executable: str,
    args: Sequence[str],
    hidden_paths: Sequence[Path | str],
    *,
    support: IsolationSupport,
) -> tuple[str, list[str]]:
    if not support.available:
        raise ValueError(f"isolation is unavailable: {support.detail}")
    hidden = [str(Path(path).expanduser().resolve()) for path in hidden_paths]
    if not hidden:
        return executable, list(args)
    if support.mechanism == "namespace":
        argv = _namespace_argv(executable, args, hidden)
    else:
        argv = _sandbox_exec_argv(executable, args, hidden)
    return argv[0], argv[1:]


def isolation_failed(exit_code: int, stderr: str) -> bool:
    return exit_code == ISOLATION_FAILURE_EXIT_CODE and ISOLATION_ERROR_PREFIX in stderr


def memory_hidden_paths(workspace_root: Path) -> tuple[Path, ...]:
    resolved_workspace = workspace_root.expanduser().resolve()
    agent_palace = (workspace_root / ".." / "memory").expanduser().resolve()
    candidates: list[Path] = []
    if agent_palace != resolved_workspace:
        candidates.append(agent_palace)
    try:
        candidates.append(Path.home() / ".mempalace")
    except RuntimeError:
        logger.debug("no home directory to hide; skipping the shared MemPalace home")
    for key in ("MEMPALACE_PALACE_PATH", "MEMORY_PATH", "MEMORY_STORAGE_URI"):
        raw = os.environ.get(key, "").strip()
        if not raw or ("://" in raw and not raw.startswith("local://")):
            continue
        candidates.append(Path(raw.removeprefix("local://")).expanduser())
    resolved: list[Path] = []
    for candidate in candidates:
        path = candidate.expanduser().resolve()
        if path not in resolved:
            resolved.append(path)
    return tuple(resolved)


_HOME_DOTFILE_READ_EXCEPTIONS: tuple[str, ...] = (
    ".gitconfig",
    ".config/git/config",
    ".config/git/ignore",
)

_JAIL_DEVICE_NODES: tuple[str, ...] = (
    "/dev/null",
    "/dev/zero",
    "/dev/urandom",
    "/dev/random",
    "/dev/tty",
    "/dev/dtracehelper",
    "/dev/stdin",
    "/dev/stdout",
    "/dev/stderr",
)


@dataclass(frozen=True)
class JailRoots:
    read_write: tuple[Path, ...] = ()
    read_only: tuple[Path, ...] = ()
    shared_write: tuple[Path, ...] = ()
    deny: tuple[Path, ...] = ()
    always_deny: tuple[Path, ...] = ()
    credential_scopes: tuple[Path, ...] = ()

    def is_empty(self) -> bool:
        return not (
            self.read_write or self.read_only or self.shared_write or self.deny or self.always_deny
        )


def _resolved_strs(paths: Sequence[Path]) -> list[str]:
    return [str(Path(p).expanduser().resolve()) for p in paths]


def _is_strict_child(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return path != root


def _resolved_deny_roots(deny: Sequence[Path]) -> list[Path]:
    roots: list[Path] = []
    for root in deny:
        try:
            roots.append(Path(root).expanduser().resolve())
        except (OSError, RuntimeError):
            continue
    return roots


def readable_bin_dirs_under_deny(
    deny: Sequence[Path],
    *,
    path_env: str | None = None,
) -> tuple[Path, ...]:
    if path_env is None:
        path_env = os.environ.get("PATH", "")
    deny_roots = _resolved_deny_roots(deny)
    if not deny_roots:
        return ()
    found: list[Path] = []
    seen: set[Path] = set()
    for part in path_env.split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        try:
            path = Path(part).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if path.name != "bin" or not path.is_dir():
            continue
        if _SEATBELT_PATH_METACHARS.intersection(str(path)):
            logger.debug("skipping PATH bin dir with seatbelt metacharacters: %s", path)
            continue
        if not any(_is_strict_child(path, root) for root in deny_roots):
            continue
        if path in seen:
            continue
        seen.add(path)
        found.append(path)
    return tuple(found)


def _nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError as exc:
        logger.debug("skipping whisper model file %s: %s", path, exc)
        return False


def _whisper_weights_present(model_dir: Path) -> bool:
    try:
        return any(_nonempty_file(path) for path in model_dir.glob("ggml-*.bin"))
    except OSError as exc:
        logger.debug("skipping whisper model dir %s: %s", model_dir, exc)
        return False


def local_whisper_model_dirs(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    deny: Sequence[Path] = (),
) -> tuple[Path, ...]:
    values = os.environ if env is None else env
    deny_roots = _resolved_deny_roots(deny)
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            logger.debug("skipping whisper model path %s: %s", path, exc)
            return
        if not resolved.is_dir():
            return
        if _SEATBELT_PATH_METACHARS.intersection(str(resolved)):
            logger.debug(
                "skipping whisper model dir with seatbelt metacharacters: %s",
                resolved,
            )
            return
        if any(root.is_relative_to(resolved) for root in deny_roots):
            logger.debug("skipping whisper model dir that would expose a deny root: %s", resolved)
            return
        if resolved in seen:
            return
        seen.add(resolved)
        found.append(resolved)

    explicit = (values.get("WHISPER_MODEL") or "").strip()
    if explicit:
        model = Path(explicit).expanduser()
        if model.match("ggml-*.bin") and _nonempty_file(model):
            _add(model.parent)

    raw_home = (values.get("MONKEYBOT_HOME") or "").strip()
    if raw_home:
        base = Path(raw_home).expanduser()
    elif home is not None:
        base = home
    else:
        try:
            base = Path.home() / ".monkeybot"
        except RuntimeError as exc:
            logger.debug("whisper model dir lookup skipped: %s", exc)
            base = None
    if base is not None:
        model_dir = base / "models" / "whisper"
        if _whisper_weights_present(model_dir):
            _add(model_dir)
    return tuple(found)


def chroma_onnx_model_dirs(*, home: Path | None = None) -> tuple[Path, ...]:
    if home is None:
        try:
            home = Path.home()
        except RuntimeError as exc:
            logger.debug("chroma model dir lookup skipped: %s", exc)
            return ()
    model_dir = home / ".cache" / "chroma" / "onnx_models" / "all-MiniLM-L6-v2"
    if not _nonempty_file(model_dir / "onnx" / "model.onnx"):
        return ()
    try:
        resolved = model_dir.resolve()
    except (OSError, RuntimeError) as exc:
        logger.debug("skipping chroma model dir %s: %s", model_dir, exc)
        return ()
    if _SEATBELT_PATH_METACHARS.intersection(str(resolved)):
        logger.debug("skipping chroma model dir with seatbelt metacharacters: %s", resolved)
        return ()
    return (resolved,)


def _sb_regex_literal(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch.isalpha():
            out.append(f"[{ch.lower()}{ch.upper()}]")
        elif ch in "^$.|?*+()[]{}":
            out.append(f"[{ch}]")
        else:
            out.append(ch)
    return "".join(out)


def _sb_fnmatch_regex(pattern: str) -> str:
    out: list[str] = []
    for ch in pattern:
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(_sb_regex_literal(ch))
    return "".join(out)


def _seatbelt_credential_name_rules(scopes: Sequence[str]) -> list[str]:
    if not scopes:
        return []

    basenames, filename_patterns = credential_name_rules()
    rules: list[str] = []
    for scope in scopes:
        prefix = "".join(_sb_regex_literal(ch) for ch in _seatbelt_subpath(scope).rstrip("/"))
        names = "|".join(_sb_fnmatch_regex(p) for p in filename_patterns)
        dirs = "|".join(_sb_regex_literal(b) for b in basenames)
        rules.append(f'(deny file-read* file-write* (regex #"^{prefix}/(.*/)?({names})$"))')
        rules.append(f'(deny file-read* file-write* (regex #"^{prefix}/(.*/)?({dirs})(/.*)?$"))')
    return rules


def _seatbelt_jail_profile(roots: JailRoots) -> str:
    deny = _resolved_strs(roots.deny)
    read_write = _resolved_strs(roots.read_write)
    read_only = _resolved_strs(roots.read_only)
    shared_write = _resolved_strs(roots.shared_write)
    always_deny = _resolved_strs(roots.always_deny)
    deny_excludes = " ".join(f'(require-not (subpath "{_seatbelt_subpath(p)}"))' for p in deny)

    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow process-exec)",
        "(allow signal (target self))",
        "(allow signal (target same-sandbox))",
        '(allow iokit-open (iokit-user-client-class "RootDomainUserClient"))',
        '(allow iokit-open (iokit-user-client-class "IOSurfaceRootUserClient"))',
        '(allow mach-register (global-name-regex #"^org\\.chromium\\."))',
        "(allow mach-lookup)",
        "(allow sysctl-read)",
        "(allow file-read-metadata)",
        "(allow ipc-posix-shm)",
        "(allow ipc-sysv-sem)",
        "(allow ipc-posix-sem)",
    ]
    if deny:
        lines.append(f'(allow file-read* (require-all (subpath "/") {deny_excludes}))')
    else:
        lines.append('(allow file-read* (subpath "/"))')

    device_literals = " ".join(f'(literal "{p}")' for p in _JAIL_DEVICE_NODES)
    lines.append(f"(allow file-read* file-write* {device_literals})")

    for rel in _HOME_DOTFILE_READ_EXCEPTIONS:
        try:
            home_path = (Path.home() / rel).resolve()
        except RuntimeError:
            continue
        lines.append(f'(allow file-read* (literal "{_seatbelt_subpath(str(home_path))}"))')

    lines.append("(allow network*)")

    for p in read_write:
        lines.append(f'(allow file-read* file-write* (subpath "{_seatbelt_subpath(p)}"))')
    for p in read_only:
        lines.append(f'(allow file-read* (subpath "{_seatbelt_subpath(p)}"))')

    for p in shared_write:
        subpath = _seatbelt_subpath(p)
        if deny:
            lines.append(
                f'(allow file-read* file-write* (require-all (subpath "{subpath}") {deny_excludes}))'
            )
        else:
            lines.append(f'(allow file-read* file-write* (subpath "{subpath}"))')

    for p in always_deny:
        subpath = _seatbelt_subpath(p)
        lines.append(f'(deny file-read* file-write* (subpath "{subpath}"))')
    lines.extend(_seatbelt_credential_name_rules(_resolved_strs(roots.credential_scopes)))

    return "\n".join(lines) + "\n"


def _sandbox_exec_jail_argv(executable: str, args: Sequence[str], roots: JailRoots) -> list[str]:
    return ["sandbox-exec", "-p", _seatbelt_jail_profile(roots), executable, *args]


_LINUX_JAIL_BOOTSTRAP = r"""
import ctypes, json, os, sys

CLONE_NEWNS = 0x00020000
CLONE_NEWUSER = 0x10000000
MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_REC = 16384
MS_BIND = 4096
MS_REMOUNT = 32
MS_PRIVATE = 1 << 18
PREFIX = "monkeybot-isolation:"


def _fail(message):
    sys.stderr.write(PREFIX + " " + message + "\n")
    raise SystemExit(126)


spec = json.loads(sys.argv[1])
deny = spec["deny"]
read_write = spec["read_write"]
read_only = spec["read_only"]
shared_write = spec["shared_write"]
always_deny = spec["always_deny"]
argv = sys.argv[2:]
if not argv:
    _fail("no command to execute")

libc = ctypes.CDLL(None, use_errno=True)
libc.unshare.argtypes = [ctypes.c_int]
libc.mount.argtypes = [
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_ulong,
    ctypes.c_void_p,
]

uid = os.getuid()
gid = os.getgid()
if libc.unshare(CLONE_NEWNS | CLONE_NEWUSER) != 0:
    _fail("unshare failed: " + os.strerror(ctypes.get_errno()))
try:
    with open("/proc/self/setgroups", "w") as fh:
        fh.write("deny")
except OSError:
    pass
try:
    with open("/proc/self/uid_map", "w") as fh:
        fh.write("0 %d 1" % uid)
    with open("/proc/self/gid_map", "w") as fh:
        fh.write("0 %d 1" % gid)
except OSError as exc:
    _fail("cannot map namespace user: " + str(exc))
if libc.mount(b"none", b"/", None, MS_REC | MS_PRIVATE, None) != 0:
    _fail("cannot detach mount namespace: " + os.strerror(ctypes.get_errno()))

if libc.mount(b"/", b"/", None, MS_BIND | MS_REC, None) != 0:
    _fail("cannot self-bind root: " + os.strerror(ctypes.get_errno()))
if libc.mount(None, b"/", None, MS_REMOUNT | MS_BIND | MS_REC | MS_RDONLY, None) != 0:
    _fail("cannot make root read-only: " + os.strerror(ctypes.get_errno()))

for target in deny:
    if not os.path.isdir(target):
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
        except OSError as exc:
            _fail("cannot prepare deny mount point " + target + ": " + str(exc))
    flags = MS_RDONLY | MS_NOSUID | MS_NODEV
    if libc.mount(b"tmpfs", target.encode(), b"tmpfs", flags, b"size=0,mode=0500") != 0:
        _fail("cannot deny " + target + ": " + os.strerror(ctypes.get_errno()))

for target in read_write:
    if not os.path.isdir(target):
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
        except OSError as exc:
            _fail("cannot prepare read_write mount point " + target + ": " + str(exc))
    enc = target.encode()
    if libc.mount(enc, enc, None, MS_BIND | MS_REC, None) != 0:
        _fail("cannot expose read_write " + target + ": " + os.strerror(ctypes.get_errno()))

for target in read_only:
    if not os.path.isdir(target):
        continue
    enc = target.encode()
    if libc.mount(enc, enc, None, MS_BIND | MS_REC, None) != 0:
        _fail("cannot expose read_only " + target + ": " + os.strerror(ctypes.get_errno()))
    if libc.mount(None, enc, None, MS_REMOUNT | MS_BIND | MS_REC | MS_RDONLY, None) != 0:
        _fail("cannot make read_only " + target + ": " + os.strerror(ctypes.get_errno()))

# shared_write roots (OS temp dirs) are generic infrastructure, not a
# deliberate grant: expose them for write, then re-apply the deny mounts so
# any deny root nested inside one (e.g. a memory palace relocated under
# /tmp) stays hidden. Mount order determines precedence, so the re-hide
# below — applied after shared_write is exposed — is what makes deny win
# for exactly that nested case, matching the seatbelt profile's
# require-not-deny treatment of shared_write.
for target in shared_write:
    if not os.path.isdir(target):
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
        except OSError as exc:
            _fail("cannot prepare shared_write mount point " + target + ": " + str(exc))
    enc = target.encode()
    if libc.mount(enc, enc, None, MS_BIND | MS_REC, None) != 0:
        _fail("cannot expose shared_write " + target + ": " + os.strerror(ctypes.get_errno()))

for target in deny:
    nested_under_shared = any(
        target == shared or target.startswith(shared.rstrip("/") + "/") for shared in shared_write
    )
    if not nested_under_shared:
        continue
    flags = MS_RDONLY | MS_NOSUID | MS_NODEV
    if libc.mount(b"tmpfs", target.encode(), b"tmpfs", flags, b"size=0,mode=0500") != 0:
        _fail("cannot re-deny " + target + ": " + os.strerror(ctypes.get_errno()))

# always_deny must win unconditionally, including nesting inside
# read_write/read_only/shared_write above — mount order determines
# precedence, so mounting these last (unlike the nested-only re-deny for
# `deny` above) is what makes them stick regardless of where they sit.
for target in always_deny:
    if not os.path.isdir(target):
        continue
    flags = MS_RDONLY | MS_NOSUID | MS_NODEV
    if libc.mount(b"tmpfs", target.encode(), b"tmpfs", flags, b"size=0,mode=0500") != 0:
        _fail("cannot deny " + target + ": " + os.strerror(ctypes.get_errno()))

try:
    if os.sep in argv[0]:
        os.execv(argv[0], argv)
    else:
        os.execvp(argv[0], argv)
except OSError as exc:
    _fail("cannot exec " + argv[0] + ": " + str(exc))
"""


def _namespace_jail_argv(executable: str, args: Sequence[str], roots: JailRoots) -> list[str]:
    spec = {
        "deny": _resolved_strs(roots.deny),
        "read_write": _resolved_strs(roots.read_write),
        "read_only": _resolved_strs(roots.read_only),
        "shared_write": _resolved_strs(roots.shared_write),
        "always_deny": _resolved_strs(roots.always_deny),
    }
    return [
        sys.executable,
        "-S",
        "-E",
        "-c",
        _LINUX_JAIL_BOOTSTRAP,
        json.dumps(spec),
        executable,
        *args,
    ]


_TOOLCHAIN_CACHE_DIRS: tuple[tuple[str, str, bool], ...] = (
    ("XDG_CACHE_HOME", "xdg", True),
    ("UV_CACHE_DIR", "uv", True),
    ("UV_PYTHON_INSTALL_DIR", "uv-python", True),
    ("UV_TOOL_DIR", "uv-tools", True),
    ("UV_TOOL_BIN_DIR", "uv-bin", True),
    ("PLAYWRIGHT_BROWSERS_PATH", "playwright", False),
    ("MPLCONFIGDIR", "matplotlib", True),
)


def toolchain_cache_directory(workspace: Path) -> Path:
    return (Path(workspace) / ".monkeybot" / "tool-cache").resolve()


def _jail_allows(value: str, roots: JailRoots, *, write: bool) -> bool:
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        return True
    try:
        path = raw.resolve()
    except (OSError, RuntimeError):
        return False

    def under(paths: Sequence[Path]) -> bool:
        return any(path.is_relative_to(r) for r in _resolved_deny_roots(paths))

    if under(roots.always_deny):
        return False
    if under(roots.read_write):
        return True
    denied = under(roots.deny)
    if write:
        return under(roots.shared_write) and not denied
    return under(roots.read_only) or not denied


@functools.cache
def _created_cache_dirs(root: Path) -> frozenset[str]:
    created: set[str] = set()
    for key, name, _ in _TOOLCHAIN_CACHE_DIRS:
        path = root / name
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("toolchain cache dir %s unavailable for %s: %s", path, key, exc)
            continue
        created.add(name)
    return frozenset(created)


def toolchain_cache_env(
    workspace: Path,
    roots: JailRoots | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    if environ is None:
        environ = os.environ
    root = toolchain_cache_directory(workspace)
    created = _created_cache_dirs(root)
    env: dict[str, str] = {}
    for key, name, write in _TOOLCHAIN_CACHE_DIRS:
        host = (environ.get(key) or "").strip()
        if host and roots is not None and _jail_allows(host, roots, write=write):
            continue
        if name not in created:
            continue
        env[key] = str(root / name)
    if "UV_TOOL_BIN_DIR" in env:
        base_path = environ.get("PATH", "")
        bin_dir = env["UV_TOOL_BIN_DIR"]
        env["PATH"] = f"{base_path}{os.pathsep}{bin_dir}" if base_path else bin_dir
    return env


def jailed_argv(
    executable: str,
    args: Sequence[str],
    roots: JailRoots,
    *,
    support: IsolationSupport,
) -> tuple[str, list[str]]:
    if not support.available:
        raise ValueError(f"isolation is unavailable: {support.detail}")
    if roots.is_empty():
        return executable, list(args)
    if support.mechanism == "namespace":
        argv = _namespace_jail_argv(executable, args, roots)
    else:
        argv = _sandbox_exec_jail_argv(executable, args, roots)
    return argv[0], argv[1:]
