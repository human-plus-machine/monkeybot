from __future__ import annotations

from pathlib import Path

from monkeybot.core.layout import resolve_agent_root, resolve_config_path, resolve_workspace_root


def resolve_agent_workspace_root() -> Path:
    root = resolve_agent_root()
    return resolve_workspace_root(agent_root=root, config_path=resolve_config_path(agent_root=root))
