from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from monkeybot.core.config.yaml_loader import (
    load_monkeybot_yaml_dict,
    resolve_monkeybot_config_path,
)
from monkeybot.core.layout import resolve_agent_root as _resolve_agent_root


def resolve_agent_root(*, cwd: Path | None = None, config_path: Path | None = None) -> Path:
    if cwd is not None:
        return cwd.expanduser().resolve()
    return _resolve_agent_root(config_path=config_path)


def load_agent_dotenv(*, cwd: Path | None = None, config_path: Path | None = None) -> Path | None:
    root = resolve_agent_root(cwd=cwd, config_path=config_path)
    env_file = root / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)
        return env_file
    return None


def resolve_config(explicit: str | None, *, cwd: Path | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p.resolve() if p.is_file() else None
    if cwd is not None:
        candidate = cwd.expanduser().resolve() / "monkeybot_config" / "monkeybot.yaml"
        return candidate.resolve() if candidate.is_file() else None
    return resolve_monkeybot_config_path()


def load_config_doc(config_path: str | Path | None = None) -> tuple[Path | None, dict]:
    path, doc = load_monkeybot_yaml_dict(config_path)
    return path, doc if isinstance(doc, dict) else {}
