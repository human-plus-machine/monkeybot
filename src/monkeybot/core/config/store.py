from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from monkeybot.core.config.snapshot import ConfigDiff, RuntimeConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SnapshotOps:
    build_runtime_config: Callable[..., RuntimeConfig]
    diff_runtime_configs: Callable[[RuntimeConfig, RuntimeConfig], ConfigDiff]
    apply_overlays: Callable[..., RuntimeConfig]
    snapshot_with_env: Callable[..., RuntimeConfig]
    flag_restart_keys_hidden_by_overlay: Callable[..., ConfigDiff]
    unchanged_diff: Callable[[], ConfigDiff]
    env_tiers: Mapping[str, Any]
    load_into_store: Callable[..., RuntimeConfig]
    pinned_env_names: Callable[[], frozenset[str]]


_ops: SnapshotOps | None = None


def register_snapshot_ops(ops: SnapshotOps) -> None:
    global _ops
    _ops = ops


def _require_snapshot_ops() -> SnapshotOps:
    global _ops
    if _ops is None:
        import monkeybot.core.config.snapshot as _snapshot  # noqa: F401
    assert _ops is not None
    return _ops


class ConfigStore:
    __slots__ = (
        "_current",
        "_config_path",
        "_agent_root",
        "_lock",
        "_source_digest",
        "_overlays",
        "_prepared_disk",
    )

    def __init__(self) -> None:
        self._current: RuntimeConfig | None = None
        self._config_path: Path | None = None
        self._agent_root: Path | None = None
        self._lock = threading.Lock()
        self._source_digest: str | None = None
        self._overlays: dict[str, str] = {}
        self._prepared_disk: dict[int, str] = {}

    def current(self) -> RuntimeConfig:
        with self._lock:
            cfg = self._current
        if cfg is None:
            raise RuntimeError("RuntimeConfig has not been loaded")
        return cfg

    def current_or_none(self) -> RuntimeConfig | None:
        with self._lock:
            return self._current

    def prepare_reload(
        self, *, config_path: Path | None = None, agent_root: Path | None = None
    ) -> tuple[RuntimeConfig, ConfigDiff]:
        ops = _require_snapshot_ops()
        with self._lock:
            path = self._config_path if config_path is None else config_path
            root = self._agent_root if agent_root is None else agent_root
            current = self._current
            source_digest = self._source_digest
            overlays = dict(self._overlays)
        built = ops.build_runtime_config(config_path=path, agent_root=root, revision=0)
        if current is not None and source_digest is not None and built.digest == source_digest:
            logger.info(
                "config snapshot prepared revision=%s digest=%s noop=true",
                current.revision,
                current.digest,
            )
            return current, ops.unchanged_diff()
        prepared = ops.apply_overlays(built, overlays, base_digest=built.digest)
        if current is not None:
            diff = ops.diff_runtime_configs(current, prepared)
            diff = ops.flag_restart_keys_hidden_by_overlay(diff, built, overlays)
        else:
            from monkeybot.core.config.snapshot import ConfigDiff

            diff = ConfigDiff(
                noop=False,
                changed_env_keys=frozenset(prepared.env_values),
                changed_content=frozenset(),
                tiers=frozenset(
                    ops.env_tiers[k] for k in prepared.env_values if k in ops.env_tiers
                ),
                warnings=prepared.warnings,
            )
        with self._lock:
            self._prepared_disk[id(prepared)] = built.digest
        return prepared, diff

    def commit(
        self,
        cfg: RuntimeConfig,
        *,
        config_path: Path | None = None,
        agent_root: Path | None = None,
    ) -> RuntimeConfig:
        from dataclasses import replace

        ops = _require_snapshot_ops()
        with self._lock:
            path = self._config_path if config_path is None else config_path
            root = self._agent_root if agent_root is None else agent_root
            current = self._current
            revision = 1 if current is None else current.revision + 1
            disk_digest = self._prepared_disk.pop(id(cfg), cfg.digest)
            published = ops.apply_overlays(
                replace(cfg, revision=revision),
                self._overlays,
                base_digest=disk_digest,
            )
            self._current = published
            self._config_path = path
            self._agent_root = root
            self._source_digest = disk_digest
        logger.info(
            "config snapshot published revision=%s digest=%s noop=false",
            published.revision,
            published.digest,
        )
        return published

    def reload(
        self, *, config_path: Path | None = None, agent_root: Path | None = None
    ) -> tuple[RuntimeConfig, ConfigDiff]:
        cfg, diff = self.prepare_reload(config_path=config_path, agent_root=agent_root)
        if not diff.noop:
            cfg = self.commit(cfg, config_path=config_path, agent_root=agent_root)
        return cfg, diff

    def _set(
        self,
        cfg: RuntimeConfig,
        *,
        config_path: Path | None,
        agent_root: Path | None,
    ) -> None:
        with self._lock:
            self._current = cfg
            self._config_path = config_path
            self._agent_root = agent_root
            self._source_digest = cfg.digest

    def _overlay_env(self, updates: Mapping[str, str]) -> None:
        ops = _require_snapshot_ops()
        with self._lock:
            cfg = self._current
            if cfg is None:
                return
            merged = dict(cfg.env_values)
            changed = False
            for key, value in updates.items():
                self._overlays[key] = value
                if merged.get(key) != value:
                    merged[key] = value
                    changed = True
            if not changed:
                return
            base = self._source_digest or cfg.digest
            self._current = ops.snapshot_with_env(cfg, merged, base_digest=base)

    def _reset(self) -> None:
        with self._lock:
            self._current = None
            self._config_path = None
            self._agent_root = None
            self._source_digest = None
            self._overlays = {}
            self._prepared_disk = {}


_PROCESS_STORE = ConfigStore()


def get_config_store() -> ConfigStore:
    return _PROCESS_STORE


def env_value(cfg: RuntimeConfig | None, key: str, default: str = "") -> str:
    if cfg is not None:
        val = cfg.env_values.get(key)
        return val if val is not None else default
    return os.environ.get(key, default)


def env_flag(cfg: RuntimeConfig | None, key: str, *, default: bool) -> bool:
    raw = env_value(cfg, key, "true" if default else "false").strip().lower()
    if default:
        return raw not in {"0", "false", "no", "off"}
    return raw in {"1", "true", "yes", "on"}


def current_env(key: str, default: str = "") -> str:
    return env_value(get_config_store().current_or_none(), key, default)


def env_value_or_current(cfg: RuntimeConfig | None, key: str, default: str = "") -> str:
    if cfg is not None:
        return env_value(cfg, key, default)
    return current_env(key, default)


def current_env_flag(key: str, *, default: bool) -> bool:
    return env_flag(get_config_store().current_or_none(), key, default=default)


def current_env_or_none(key: str) -> str | None:
    cfg = get_config_store().current_or_none()
    if cfg is not None:
        return cfg.env_values.get(key)
    return os.environ.get(key)


def context_window_tokens(cfg: RuntimeConfig | None = None, default: int = 200_000) -> int:
    if cfg is None:
        cfg = get_config_store().current_or_none()
    raw = env_value(cfg, "MODEL_CONTEXT_WINDOW", str(default)).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        logger.warning("invalid MODEL_CONTEXT_WINDOW %s", raw)
        return default


def overlay_env_values(updates: Mapping[str, str]) -> None:
    get_config_store()._overlay_env(updates)


def load_into_store(
    *, config_path: Path | None = None, agent_root: Path | None = None
) -> RuntimeConfig:
    return _require_snapshot_ops().load_into_store(config_path=config_path, agent_root=agent_root)


def pinned_env_names() -> frozenset[str]:
    return _require_snapshot_ops().pinned_env_names()


__all__ = [
    "ConfigStore",
    "SnapshotOps",
    "_PROCESS_STORE",
    "context_window_tokens",
    "current_env",
    "current_env_flag",
    "current_env_or_none",
    "env_flag",
    "env_value",
    "env_value_or_current",
    "get_config_store",
    "load_into_store",
    "overlay_env_values",
    "pinned_env_names",
    "register_snapshot_ops",
]
