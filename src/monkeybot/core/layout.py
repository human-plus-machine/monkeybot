from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from monkeybot.core.memory.uri import (
    DEFAULT_LOCAL_MEMORY_RELPATH,
    object_store_memory_scheme,
)

_log = logging.getLogger(__name__)


def _env_value(name: str, default: str | None = None) -> str | None:
    from monkeybot.core.config.snapshot import current_env_or_none

    val = current_env_or_none(name)
    if val is not None:
        return val
    return os.environ.get(name, default)


def _config_root(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    return resolved.parent.parent if resolved.parent.name == "monkeybot_config" else resolved.parent


def resolve_agent_root(*, cwd: Path | None = None, config_path: Path | None = None) -> Path:
    if config_path is not None:
        return _config_root(config_path)

    raw_config = os.environ.get("MONKEYBOT_CONFIG", "").strip()
    if raw_config:
        candidate = Path(raw_config).expanduser()
        if candidate.is_file():
            return _config_root(candidate)

    base = (cwd or Path.cwd()).expanduser().resolve()
    for candidate in (base, *base.parents):
        if (candidate / "monkeybot_config").is_dir():
            return candidate

    legacy_root = (_env_value("MONKEYBOT_AGENT_ROOT") or "").strip()
    if legacy_root:
        return Path(legacy_root).expanduser().resolve()
    return base


def resolve_config_path(*, agent_root: Path, explicit: str | Path | None = None) -> Path | None:
    raw = explicit if explicit is not None else os.environ.get("MONKEYBOT_CONFIG", "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = agent_root / path
        return path.resolve() if path.is_file() else None
    default = agent_root / "monkeybot_config" / "monkeybot.yaml"
    return default.resolve() if default.is_file() else None


def resolve_agent_path(raw: str | Path, agent_root: Path) -> Path:
    path = Path(raw).expanduser()
    return path.resolve() if path.is_absolute() else (agent_root / path).resolve()


def resolve_workspace_root_override() -> Path | None:
    raw = os.environ.get("MONKEYBOT_WORKSPACE_ROOT_OVERRIDE", "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        _log.warning(
            "Ignoring relative MONKEYBOT_WORKSPACE_ROOT_OVERRIDE=%r (must be absolute)",
            raw,
        )
        return None
    resolved = path.resolve()
    _log.info(
        "Workspace root remapped via MONKEYBOT_WORKSPACE_ROOT_OVERRIDE to %s",
        resolved,
    )
    return resolved


def resolve_workspace_root(*, agent_root: Path, config_path: Path | None = None) -> Path:
    if override := resolve_workspace_root_override():
        return override

    workspace_raw = "workspace"
    if config_path is not None:
        from monkeybot.core.config.yaml_loader import load_monkeybot_yaml_dict

        _, doc = load_monkeybot_yaml_dict(config_path)
        paths = doc.get("paths") if isinstance(doc, dict) else None
        if isinstance(paths, dict):
            wr = paths.get("workspace_root")
            if isinstance(wr, str) and wr.strip():
                workspace_raw = wr.strip()
    return resolve_agent_path(workspace_raw, agent_root)


def resolve_sqlite_url(raw: str, agent_root: Path) -> str:
    prefix = "sqlite:///"
    if not raw.lower().startswith(prefix):
        return raw
    remainder = raw[len(prefix) :]
    if not remainder or remainder == ":memory:":
        return raw
    path = Path(remainder)
    if path.is_absolute():
        return raw
    return f"{prefix}{resolve_agent_path(path, agent_root)}"


def resolve_memory_storage_uri(raw: str, agent_root: Path) -> str:
    value = raw.strip()
    remote = object_store_memory_scheme(value)
    if remote:
        fallback = f"local://{resolve_agent_path(DEFAULT_LOCAL_MEMORY_RELPATH, agent_root)}"
        _log.warning(
            "unsupported memory URI %r (%s); falling back to %s",
            value,
            remote,
            fallback,
        )
        return fallback
    scheme, _, rest = value.partition("://")
    local_path = rest if rest and scheme.lower() in {"local", "file"} else value
    return f"local://{resolve_agent_path(local_path or DEFAULT_LOCAL_MEMORY_RELPATH, agent_root)}"


def _resolve_grants_path(agent_root: Path) -> Path:
    explicit = (_env_value("MONKEYBOT_GRANTS_CONFIG") or "").strip()
    if explicit:
        return resolve_agent_path(explicit, agent_root)
    app_home = os.environ.get("MONKEYBOT_APP_HOME", "").strip()
    if app_home:
        return (Path(app_home).expanduser() / "grants.json").resolve()
    return resolve_agent_path("monkeybot_config/grants.json", agent_root)


@dataclass(frozen=True)
class AgentLayout:
    agent_root: Path
    config_path: Path | None
    config_dir: Path
    workspace_root: Path
    skills_path: Path
    artifacts_path: Path | None
    data_root: Path
    agent_md_path: Path
    mcp_config_path: Path
    command_allowlist_path: Path
    permission_config_path: Path
    approvals_path: Path
    grants_path: Path
    db_url: str
    memory_storage_uri: str
    agent_id: str
    links_file: Path | None = None
    runtime_dir: Path | None = None

    @classmethod
    def from_environment(
        cls, *, agent_root: Path | None = None, config_path: Path | None = None
    ) -> "AgentLayout":
        root = (agent_root or resolve_agent_root(config_path=config_path)).resolve()
        cfg = config_path or resolve_config_path(agent_root=root)

        def path_env(name: str, default: str) -> Path:
            raw = _env_value(name)
            return resolve_agent_path(raw if raw is not None else default, root)

        workspace = resolve_workspace_root(agent_root=root, config_path=cfg)
        data = root / "data"

        artifacts_env = _env_value("ARTIFACTS_PATH")
        artifacts_path = resolve_agent_path(artifacts_env, root) if artifacts_env else None
        links_env = (_env_value("MONKEYBOT_LINKS_FILE") or "").strip()
        links_file = (
            Path(links_env).expanduser().resolve()
            if links_env and Path(links_env).expanduser().is_absolute()
            else None
        )
        runtime_env = (_env_value("MONKEYBOT_RUNTIME_DIR") or "").strip()
        runtime_dir = (
            Path(runtime_env).expanduser().resolve()
            if runtime_env and Path(runtime_env).expanduser().is_absolute()
            else None
        )
        db_url_raw = _env_value("DB_URL")
        memory_uri_raw = _env_value("MEMORY_STORAGE_URI")
        if memory_uri_raw is None:
            memory_uri_raw = _env_value("MEMORY_PATH")
        agent_id_raw = (_env_value("MONKEYBOT_AGENT_ID") or "").strip()

        return cls(
            agent_root=root,
            config_path=cfg,
            config_dir=root / "monkeybot_config",
            workspace_root=workspace,
            skills_path=path_env("SKILLS_PATH", "skills"),
            artifacts_path=artifacts_path,
            data_root=data.resolve(),
            agent_md_path=path_env("AGENT_MD", "monkeybot_config/AGENT.md"),
            mcp_config_path=path_env("MCP_CONFIG", "monkeybot_config/mcp.json"),
            command_allowlist_path=path_env(
                "COMMAND_ALLOWLIST_CONFIG", "monkeybot_config/command_allowlist.yaml"
            ),
            permission_config_path=path_env(
                "PERMISSION_CONFIG", "monkeybot_config/permissions.yaml"
            ),
            approvals_path=path_env(
                "MONKEYBOT_APPROVALS_CONFIG", "monkeybot_config/approvals.json"
            ),
            grants_path=_resolve_grants_path(root),
            db_url=resolve_sqlite_url(
                db_url_raw if db_url_raw is not None else "sqlite:///data/monkeybot.db",
                root,
            ),
            memory_storage_uri=resolve_memory_storage_uri(
                memory_uri_raw if memory_uri_raw is not None else "memory/mempalace",
                root,
            ),
            agent_id=agent_id_raw or str(root),
            links_file=links_file,
            runtime_dir=runtime_dir,
        )

    def export_environment(self) -> None:
        values = {
            "MONKEYBOT_AGENT_ROOT": str(self.agent_root),
            "MONKEYBOT_AGENT_ID": self.agent_id,
            "MONKEYBOT_WORKSPACE_ROOT": str(self.workspace_root),
            "SKILLS_PATH": str(self.skills_path),
            "AGENT_MD": str(self.agent_md_path),
            "MCP_CONFIG": str(self.mcp_config_path),
            "COMMAND_ALLOWLIST_CONFIG": str(self.command_allowlist_path),
            "PERMISSION_CONFIG": str(self.permission_config_path),
            "MONKEYBOT_APPROVALS_CONFIG": str(self.approvals_path),
            "MONKEYBOT_GRANTS_CONFIG": str(self.grants_path),
            "DB_URL": self.db_url,
            "MEMORY_STORAGE_URI": self.memory_storage_uri,
            "MONKEYBOT_PYTHON": sys.executable,
        }
        if self.artifacts_path is not None:
            values["ARTIFACTS_PATH"] = str(self.artifacts_path)
        if self.links_file is not None:
            values["MONKEYBOT_LINKS_FILE"] = str(self.links_file)
        if self.runtime_dir is not None:
            values["MONKEYBOT_RUNTIME_DIR"] = str(self.runtime_dir)
        from monkeybot.core.memory.config import memory_enabled_from_config

        if memory_enabled_from_config():
            values["MEMPALACE_PALACE_PATH"] = self.memory_storage_uri.removeprefix("local://")
            values["MEMPALACE_BACKEND"] = _env_value("MEMPALACE_BACKEND") or "chroma"
        from monkeybot.core.config.snapshot import (
            get_config_store,
            load_into_store,
            overlay_env_values,
        )

        if get_config_store().current_or_none() is None:
            load_into_store(config_path=self.config_path, agent_root=self.agent_root)
        overlay_env_values(values)


def bootstrap_agent_layout(
    *, cwd: Path | None = None, config_path: Path | None = None
) -> AgentLayout:
    root = resolve_agent_root(cwd=cwd, config_path=config_path)

    try:
        from monkeybot.core.memory.migrate_layout import (
            migrate_all_local_agent_memory_layouts,
        )

        migrate_all_local_agent_memory_layouts(include=root)
    except Exception as exc:  # noqa: BLE001 — layout must still boot
        _log.warning("Memory layout migrate skipped: %r", exc)

    try:
        from monkeybot.core.memory.migrate_embedding import migrate_all_agent_embeddings

        migrate_all_agent_embeddings(include=root)
    except Exception as exc:  # noqa: BLE001 — layout must still boot
        _log.warning("Embedding model migrate skipped: %r", exc)

    env_file = root / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    resolved_config = config_path or resolve_config_path(agent_root=root)
    from monkeybot.core.config.runtime_env import apply_monkeybot_runtime_env

    apply_monkeybot_runtime_env(config_path=resolved_config, agent_root=root, mutate_os_env=False)
    layout = AgentLayout.from_environment(agent_root=root, config_path=resolved_config)
    layout.export_environment()
    return layout


__all__ = [
    "AgentLayout",
    "bootstrap_agent_layout",
    "resolve_agent_path",
    "resolve_agent_root",
    "resolve_config_path",
    "resolve_memory_storage_uri",
    "resolve_sqlite_url",
    "resolve_workspace_root",
    "resolve_workspace_root_override",
]
