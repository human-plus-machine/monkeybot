from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version
from pathlib import Path

from monkeybot_cli.compat import (
    COMPATIBLE_CORE_LOWER_VERSION,
    COMPATIBLE_CORE_RANGE,
    COMPATIBLE_CORE_UPPER_VERSION,
)
from monkeybot_cli.extras_catalog import FEATURE_CHOICES, provider_extra_name
from monkeybot_cli.providers import PROVIDER_SPECS, extra_installed, extra_module

DEFAULT_PORT = 8080
_log = logging.getLogger(__name__)
SSE_GATEWAY_MODULE = "monkeybot.gateway.main"
COMBINED_GATEWAY_MODULE = "monkeybot.gateway.realtime_main"

_VERSION_RE = (
    r"^\s*v?"
    r"(?:(?P<epoch>[0-9]+)!)?"
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_\.]?(?P<pre_l>alpha|beta|preview|pre|rc|a|b|c)[-_\.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:(?:[-_\.]?(?:post|rev|r)[-_\.]?(?P<post>[0-9]*))|-(?P<post2>[0-9]+))?"
    r"(?:[-_\.]?dev[-_\.]?(?P<dev>[0-9]*))?"
    r"\s*$"
)
CORE_PROBE = f"""
from importlib.metadata import version
import re
_PRE = {{"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}}
_RX = re.compile({_VERSION_RE!r}, re.I)

def _key(v):
    p = v.split("+", 1)[0]
    m = _RX.fullmatch(p)
    if not m:
        raise ValueError(v)
    rel = [int(x) for x in m["release"].split(".")]
    while len(rel) > 1 and rel[-1] == 0:
        rel.pop()
    pl = m["pre_l"]
    if pl:
        pre = (1, _PRE[pl.lower()], int(m["pre_n"] or 0))
    elif m["dev"] is not None:
        pre = (0, 0, 0)
    else:
        pre = (2, 0, 0)
    pn = m["post"] if m["post"] is not None else m["post2"]
    post = (1, int(pn or 0)) if pn is not None else (0, 0)
    dev = (0, int(m["dev"] or 0)) if m["dev"] is not None else (1, 0)
    return (int(m["epoch"] or 0), tuple(rel), pre, post, dev)

ver = version("monkeybot")
if not (_key({COMPATIBLE_CORE_LOWER_VERSION!r}) <= _key(ver) < _key({COMPATIBLE_CORE_UPPER_VERSION!r})):
    raise SystemExit(ver)
""".strip()
MEMORY_PROBE = f"import mempalace\n{CORE_PROBE}"
BROWSER_MCP_PROBE = "import browser_mcp"
WEB_SEARCH_PROBE = "import ddgs"


class RuntimeUpgradeError(RuntimeError): ...


def report_runtime_upgrade_error(exc: RuntimeUpgradeError) -> int:
    print(f"error: {exc}", file=sys.stderr)
    return 2


def _venv_python(agent_root: Path) -> Path | None:
    venv = agent_root / ".venv"
    for candidate in (venv / "bin" / "python", venv / "Scripts" / "python.exe"):
        if candidate.is_file():
            return candidate
    return None


@dataclass(frozen=True)
class RuntimePython:
    argv: list[str]
    source: str
    agent_root: Path | None = None


def resolve_runtime_python(
    agent_root: Path,
    *,
    memory_enabled: bool = False,
    config_path: Path | str | None = None,
) -> RuntimePython:
    venv_py = _venv_python(agent_root)
    if venv_py is not None:
        return RuntimePython([str(venv_py)], "venv", agent_root)
    if (agent_root / "pyproject.toml").is_file():
        return RuntimePython(["uv", "run", "python"], "uv", agent_root)
    if memory_enabled:
        cached = _existing_managed_runtime(agent_root, config_path=config_path)
        if cached is not None:
            return cached
    return RuntimePython([sys.executable], "cli", agent_root)


def _runtime_cwd(runtime: RuntimePython) -> dict[str, object]:
    if runtime.source == "uv" and runtime.agent_root is not None:
        return {"cwd": str(runtime.agent_root)}
    return {}


def _probe(runtime: RuntimePython, code: str, *, timeout: float = 15.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [*runtime.argv, "-c", code],
            capture_output=True,
            text=True,
            timeout=timeout,
            **_runtime_cwd(runtime),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip()
    text = (proc.stderr or proc.stdout or "").strip()
    if not text:
        return False, f"probe exit {proc.returncode}"
    return False, text[-500:]


def _probe_failure_detail(runtime: RuntimePython, probe: str, *, timeout: float = 15.0) -> str:
    _ok, detail = _probe(runtime, probe, timeout=timeout)
    return detail


def _upgrade_error(
    *,
    agent_root: Path,
    memory_enabled: bool,
    has_project: bool,
    detail: str,
) -> RuntimeUpgradeError:
    range_ = COMPATIBLE_CORE_RANGE
    extra = "[memory]" if memory_enabled else ""
    if has_project:
        how = (
            f"pin monkeybot{extra}{range_} in {agent_root}/pyproject.toml, "
            f"then `cd {agent_root} && uv sync`"
        )
    elif memory_enabled:
        how = (
            f"install monkeybot[memory]{range_} in this environment, or set `memory.enabled: false`"
        )
    else:
        how = f"install monkeybot{range_} in this environment"
    capability = "MemPalace and MonkeyBot" if memory_enabled else "MonkeyBot"
    suffix = f" ({detail})" if detail else ""
    return RuntimeUpgradeError(
        f"gateway interpreter is missing a compatible {capability} {range_}; "
        f"refusing to start{suffix}. {how}"
    )


MANAGED_RUNTIME_SOURCE = "cli-managed"

_UNMIRRORED_EXTRAS = frozenset({"memory", "cli", "cli-realtime"})

_BASE_PROBE_MODULES = frozenset({"google.genai"})


def _cache_root() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg)
    if sys.platform.startswith("win"):
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data)
    return Path.home() / ".cache"


def _sanitize_key_part(value: str) -> str:
    return "".join(char if (char.isalnum() or char in "._-") else "-" for char in value)


def _mirrorable_extras() -> frozenset[str]:
    extras = {spec.extra for spec in PROVIDER_SPECS.values() if spec.extra}
    extras.update(choice.key for choice in FEATURE_CHOICES)
    return frozenset(extras - _UNMIRRORED_EXTRAS)


def mirrored_monkeybot_extras() -> tuple[str, ...]:
    return tuple(
        sorted(
            extra
            for extra in _mirrorable_extras()
            if extra_module(extra) not in _BASE_PROBE_MODULES and extra_installed(extra)
        )
    )


def _newest_mtime_ns(root: Path) -> int:
    if not root.is_dir():
        return 0
    newest = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name != "__pycache__" and name != ".git"]
        for name in filenames:
            if name.endswith((".pyc", ".pyo")):
                continue
            try:
                newest = max(newest, Path(dirpath, name).stat().st_mtime_ns)
            except OSError:
                continue
    return newest


def _checkout_source_mtime_ns(checkout: Path) -> int:
    newest = 0
    pyproject = checkout / "pyproject.toml"
    try:
        newest = max(newest, pyproject.stat().st_mtime_ns)
    except OSError:
        pass
    newest = max(newest, _newest_mtime_ns(checkout / "src"))
    newest = max(newest, _newest_mtime_ns(checkout / "integrations" / "browser-mcp"))
    return newest


def _browser_mcp_requirement(checkout: Path | None) -> str | None:
    if checkout is not None:
        package = checkout / "integrations" / "browser-mcp"
        if (package / "pyproject.toml").is_file():
            return f"monkeybot-browser-mcp @ {package.resolve().as_uri()}"
    try:
        version = _package_version("monkeybot-browser-mcp")
    except PackageNotFoundError:
        return None
    return f"monkeybot-browser-mcp=={version}"


def managed_memory_runtime_dir(
    monkeybot_version: str,
    extras: Sequence[str] = (),
    *,
    checkout: Path | None = None,
    browser_requirement: str | None = None,
) -> Path:
    key = (
        f"memory-{_sanitize_key_part(monkeybot_version)}"
        f"-py{sys.version_info.major}.{sys.version_info.minor}"
    )
    digest_parts = sorted(extra.lower() for extra in extras)
    if checkout is not None:
        resolved = checkout.resolve()
        digest_parts.append(f"checkout:{resolved.as_posix()}:{_checkout_source_mtime_ns(resolved)}")
    if browser_requirement:
        digest_parts.append(f"browser:{browser_requirement}")
    if digest_parts:
        digest = hashlib.sha256(",".join(digest_parts).encode()).hexdigest()[:8]
        key = f"{key}-{digest}"
    return _cache_root() / "monkeybot" / "runtimes" / key


def _managed_interpreter(runtime_dir: Path) -> Path | None:
    for candidate in (runtime_dir / "bin" / "python", runtime_dir / "Scripts" / "python.exe"):
        if candidate.is_file():
            return candidate
    return None


def _managed_runtime(runtime_dir: Path, agent_root: Path) -> RuntimePython | None:
    interpreter = _managed_interpreter(runtime_dir)
    if interpreter is None:
        return None
    return RuntimePython([str(interpreter)], MANAGED_RUNTIME_SOURCE, agent_root)


def _managed_runtime_cache_dir(
    monkeybot_version: str,
    extras: Sequence[str],
    checkout: Path | None,
) -> Path:
    return managed_memory_runtime_dir(
        monkeybot_version,
        extras,
        checkout=checkout,
        browser_requirement=_browser_mcp_requirement(checkout),
    )


def _browser_mcp_importable(runtime: RuntimePython, checkout: Path | None) -> bool:
    if _browser_mcp_requirement(checkout) is None:
        return True
    return run_probe(runtime, BROWSER_MCP_PROBE)


def _managed_if_ready(
    runtime_dir: Path, agent_root: Path, checkout: Path | None
) -> RuntimePython | None:
    runtime = _managed_runtime(runtime_dir, agent_root)
    if runtime is None:
        return None
    if not run_probe(runtime, MEMORY_PROBE):
        return None
    if not _browser_mcp_importable(runtime, checkout):
        return None
    if not run_probe(runtime, WEB_SEARCH_PROBE):
        return None
    return runtime


def _agent_provider_extras(
    agent_root: Path,
    config_path: Path | str | None = None,
    *,
    fail_closed: bool = False,
) -> tuple[str, ...]:
    from monkeybot.core.config.yaml_loader import load_monkeybot_yaml_dict

    effective = (
        Path(config_path).expanduser().resolve()
        if config_path is not None
        else agent_root / "monkeybot_config" / "monkeybot.yaml"
    )
    if not effective.is_file():
        return ()
    try:
        _path, data = load_monkeybot_yaml_dict(effective)
    except Exception as exc:
        if fail_closed:
            raise _managed_runtime_error(f"could not read {effective}: {exc}") from exc
        _log.debug("skipping provider extras; could not read %s: %s", effective, exc)
        return ()
    model = data.get("model")
    if model is None:
        return ()
    if not isinstance(model, dict):
        if fail_closed:
            raise _managed_runtime_error(f"{effective} model is not a mapping")
        _log.debug("skipping provider extras; %s model is not a mapping", effective)
        return ()
    raw = model.get("provider")
    extra = provider_extra_name(raw if isinstance(raw, str) else None)
    return (extra,) if extra else ()


def _managed_runtime_extras(
    agent_root: Path,
    config_path: Path | str | None = None,
    *,
    fail_closed: bool = False,
) -> tuple[str, ...]:
    extras = set(mirrored_monkeybot_extras())
    extras.update(_agent_provider_extras(agent_root, config_path, fail_closed=fail_closed))
    return tuple(sorted(extras))


def _existing_managed_runtime(
    agent_root: Path,
    config_path: Path | str | None = None,
) -> RuntimePython | None:
    try:
        monkeybot_version = _package_version("monkeybot")
    except PackageNotFoundError:
        return None
    extras = _managed_runtime_extras(agent_root, config_path, fail_closed=False)
    checkout = _monkeybot_checkout_root()
    return _managed_runtime(
        _managed_runtime_cache_dir(monkeybot_version, extras, checkout),
        agent_root,
    )


@contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def _managed_runtime_error(detail: str) -> RuntimeUpgradeError:
    return RuntimeUpgradeError(
        "memory is enabled but MemPalace could not be provisioned for this "
        "config-only agent"
        + (f" ({detail})" if detail else "")
        + f"; install monkeybot[memory]{COMPATIBLE_CORE_RANGE} in this "
        "environment, or set `memory.enabled: false` in "
        "monkeybot_config/monkeybot.yaml. Note that some platforms "
        "(manylinux2014, musl) ship no onnxruntime wheel for Python "
        f"{sys.version_info.major}.{sys.version_info.minor}, so chromadb — "
        "and therefore MemPalace — cannot be installed there."
    )


def _command_failure_detail(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    text = ((proc.stderr or "") or (proc.stdout or "")).strip()
    return f"{label} exited {proc.returncode}" + (f": {text[-500:]}" if text else "")


def _run_provisioning(argv: list[str], label: str) -> None:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise _managed_runtime_error(f"{label} failed: {exc}") from exc
    if proc.returncode != 0:
        raise _managed_runtime_error(_command_failure_detail(label, proc))


def _is_monkeybot_project(root: Path) -> bool:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    project = data.get("project")
    return isinstance(project, dict) and project.get("name") == "monkeybot"


def _checkout_from_module_file(module_file: str | None) -> Path | None:
    if not module_file:
        return None
    path = Path(module_file).resolve()
    for parent in path.parents:
        if _is_monkeybot_project(parent):
            return parent
    return None


def _monkeybot_checkout_root() -> Path | None:
    override = os.environ.get("MONKEYBOT_CHECKOUT", "").strip()
    if override:
        candidate = Path(override).expanduser()
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = None
        if resolved is not None and _is_monkeybot_project(resolved):
            return resolved
    for mod_name in ("monkeybot_cli", "monkeybot"):
        mod = sys.modules.get(mod_name)
        if mod is None:
            try:
                mod = __import__(mod_name)
            except ImportError:
                continue
        found = _checkout_from_module_file(getattr(mod, "__file__", None))
        if found is not None:
            return found
    return None


def _managed_memory_requirement(
    monkeybot_version: str,
    extra_spec: str,
    *,
    checkout: Path | None = None,
) -> str:
    extras = f"[{extra_spec}]" if extra_spec else ""
    root = checkout if checkout is not None else _monkeybot_checkout_root()
    if root is not None:
        return f"monkeybot{extras} @ {root.resolve().as_uri()}"
    return f"monkeybot{extras}=={monkeybot_version}"


def provision_managed_memory_runtime(
    agent_root: Path,
    config_path: Path | str | None = None,
) -> RuntimePython:
    try:
        monkeybot_version = _package_version("monkeybot")
    except PackageNotFoundError as exc:
        raise _managed_runtime_error("the running monkeybot core version is unknown") from exc

    extras = _managed_runtime_extras(agent_root, config_path, fail_closed=True)
    checkout = _monkeybot_checkout_root()
    runtime_dir = _managed_runtime_cache_dir(monkeybot_version, extras, checkout)
    cached = _managed_if_ready(runtime_dir, agent_root, checkout)
    if cached is not None:
        return cached

    if shutil.which("uv") is None:
        raise _managed_runtime_error("uv was not found on PATH")
    extra_spec = ",".join(dict.fromkeys(("memory", "web-search", *extras)))
    requirements = [_managed_memory_requirement(monkeybot_version, extra_spec, checkout=checkout)]
    browser = _browser_mcp_requirement(checkout)
    if browser is not None:
        requirements.append(browser)
    print(
        "agent memory runtime is missing MemPalace; provisioning "
        f"{' '.join(requirements)} in {runtime_dir}",
        flush=True,
    )
    runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_file_lock(runtime_dir.parent / f".{runtime_dir.name}.lock"):
        cached = _managed_if_ready(runtime_dir, agent_root, checkout)
        if cached is not None:
            return cached
        ready = _install_managed_runtime(runtime_dir, agent_root, requirements, checkout)
        cleanup_retired_runtime_dirs(runtime_dir.parent)
        return ready


_RETIRED_RUNTIME_MAX_AGE_SEC = 24 * 60 * 60


def cleanup_retired_runtime_dirs(
    runtimes_root: Path | None = None,
    *,
    max_age_sec: float = _RETIRED_RUNTIME_MAX_AGE_SEC,
    now: float | None = None,
) -> list[Path]:
    root = runtimes_root if runtimes_root is not None else _cache_root() / "monkeybot" / "runtimes"
    if not root.is_dir():
        return []
    cutoff = (time.time() if now is None else now) - max_age_sec
    removed: list[Path] = []
    try:
        entries = list(root.glob(".*.retired-*"))
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime > cutoff:
            continue
        try:
            shutil.rmtree(entry)
        except OSError:
            continue
        removed.append(entry)
    return removed


def _retire_runtime_dir(runtime_dir: Path) -> None:
    retired = runtime_dir.with_name(f".{runtime_dir.name}.retired-{uuid.uuid4().hex[:8]}")
    os.replace(runtime_dir, retired)


def _install_managed_runtime(
    runtime_dir: Path,
    agent_root: Path,
    requirements: Sequence[str],
    checkout: Path | None,
) -> RuntimePython:
    staging: Path | None = Path(
        tempfile.mkdtemp(prefix=f".{runtime_dir.name}.tmp-", dir=runtime_dir.parent)
    )
    try:
        _run_provisioning(
            ["uv", "venv", "--python", sys.executable, "--relocatable", str(staging)],
            "uv venv",
        )
        interpreter = _managed_interpreter(staging)
        if interpreter is None:
            raise _managed_runtime_error(f"no interpreter was created in {staging}")
        overrides = Path(__file__).resolve().parent / "overrides.txt"
        _run_provisioning(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(interpreter),
                "--overrides",
                str(overrides),
                *requirements,
            ],
            "uv pip install",
        )
        staged = RuntimePython([str(interpreter)], MANAGED_RUNTIME_SOURCE, agent_root)
        if not run_probe(staged, MEMORY_PROBE):
            raise _managed_runtime_error(_probe_failure_detail(staged, MEMORY_PROBE))
        if not _browser_mcp_importable(staged, checkout):
            raise _managed_runtime_error(
                _probe_failure_detail(staged, BROWSER_MCP_PROBE) or "browser_mcp did not import"
            )
        if not run_probe(staged, WEB_SEARCH_PROBE):
            raise _managed_runtime_error(
                _probe_failure_detail(staged, WEB_SEARCH_PROBE) or "ddgs did not import"
            )
        if runtime_dir.exists():
            _retire_runtime_dir(runtime_dir)
        os.replace(staging, runtime_dir)
        staging = None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
    ready = _managed_runtime(runtime_dir, agent_root)
    if ready is None:
        raise _managed_runtime_error(f"no interpreter was created in {runtime_dir}")
    return ready


def prepare_runtime_python(
    agent_root: Path,
    config_path: Path | str | None = None,
) -> RuntimePython:
    from monkeybot.core.memory.config import memory_enabled_from_config

    has_project = (agent_root / "pyproject.toml").is_file()
    effective_config = (
        Path(config_path).expanduser().resolve()
        if config_path is not None
        else agent_root / "monkeybot_config" / "monkeybot.yaml"
    )
    memory_enabled = memory_enabled_from_config(
        str(effective_config) if effective_config.is_file() else None
    )
    runtime = resolve_runtime_python(
        agent_root, memory_enabled=memory_enabled, config_path=config_path
    )
    probe = MEMORY_PROBE if memory_enabled else CORE_PROBE
    ok, detail = _probe(runtime, probe)
    if (
        ok
        and memory_enabled
        and runtime.source == MANAGED_RUNTIME_SOURCE
        and not _browser_mcp_importable(runtime, _monkeybot_checkout_root())
    ):
        ok = False
        detail = "managed runtime is missing browser_mcp"
    if (
        ok
        and memory_enabled
        and runtime.source == MANAGED_RUNTIME_SOURCE
        and not run_probe(runtime, WEB_SEARCH_PROBE)
    ):
        ok = False
        detail = "managed runtime is missing ddgs"
    if ok:
        return runtime
    if not has_project:
        if memory_enabled and runtime.source in {"cli", MANAGED_RUNTIME_SOURCE}:
            return provision_managed_memory_runtime(agent_root, config_path=config_path)
        raise _upgrade_error(
            agent_root=agent_root,
            memory_enabled=memory_enabled,
            has_project=False,
            detail=detail,
        )
    print(
        f"agent runtime is missing harness packages; running uv sync in {agent_root}",
        flush=True,
    )
    try:
        sync = subprocess.run(["uv", "sync"], cwd=agent_root, check=False)
    except FileNotFoundError as exc:
        raise _upgrade_error(
            agent_root=agent_root,
            memory_enabled=memory_enabled,
            has_project=True,
            detail=str(exc),
        ) from exc
    runtime = resolve_runtime_python(
        agent_root, memory_enabled=memory_enabled, config_path=config_path
    )
    ok, detail = _probe(runtime, probe)
    if sync.returncode != 0 or not ok:
        raise _upgrade_error(
            agent_root=agent_root,
            memory_enabled=memory_enabled,
            has_project=True,
            detail=detail,
        )
    return runtime


def gateway_argv(
    runtime: RuntimePython,
    *,
    module: str = COMBINED_GATEWAY_MODULE,
) -> list[str]:
    return [*runtime.argv, "-m", module]


def run_probe(runtime: RuntimePython, code: str, *, timeout: float = 15.0) -> bool:
    ok, _detail = _probe(runtime, code, timeout=timeout)
    return ok
