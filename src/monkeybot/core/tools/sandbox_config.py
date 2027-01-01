from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

from monkeybot.core.config.snapshot import RuntimeConfig, env_value_or_current
from monkeybot.core.tools.background_jobs import (
    DEFAULT_AWAIT_MAX_WAIT_SECONDS,
    DEFAULT_AWAIT_WAIT_SECONDS,
    DEFAULT_MAX_BACKGROUND_JOBS,
    DEFAULT_MAX_JOB_SECONDS,
    DEFAULT_RENEW_INTERVAL_SECONDS,
)


def _int_at_least(raw: str, default: int, min_: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value >= min_ else default


_VOLUME_NAME_MAX = 63
_VOLUME_HASH_LEN = 8


def _volume_name(path: str, fallback: str) -> str:
    digest = hashlib.sha1(path.encode(), usedforsecurity=False).hexdigest()[:_VOLUME_HASH_LEN]
    prefix = re.sub(r"[^a-z0-9-]+", "-", path.lower()).strip("-")
    prefix = prefix[: _VOLUME_NAME_MAX - _VOLUME_HASH_LEN - 1].strip("-") or fallback
    return f"{prefix}-{digest}"


@dataclass
class SandboxConfig:
    enabled: bool
    server_url: str
    api_key: str | None
    image: str
    ttl_seconds: int
    use_server_proxy: bool = True
    shared_filesystem: bool = True
    max_background_jobs: int = DEFAULT_MAX_BACKGROUND_JOBS
    max_job_seconds: int = DEFAULT_MAX_JOB_SECONDS
    renew_interval_seconds: int = DEFAULT_RENEW_INTERVAL_SECONDS
    await_default_wait_seconds: int = DEFAULT_AWAIT_WAIT_SECONDS
    await_max_wait_seconds: int = DEFAULT_AWAIT_MAX_WAIT_SECONDS
    prewarm: bool = True

    @classmethod
    def from_env(cls, config: RuntimeConfig | None = None) -> SandboxConfig:
        raw_ttl = env_value_or_current(config, "SANDBOX_TTL_SECONDS", "1800")
        try:
            ttl = int(raw_ttl)
        except ValueError:
            raise ValueError(f"SANDBOX_TTL_SECONDS must be an integer, got: {raw_ttl!r}") from None
        api_key = os.getenv("SANDBOX_API_KEY") or os.getenv("SANDBOX_AUTH_TOKEN") or None
        proxy_raw = os.getenv("SANDBOX_USE_SERVER_PROXY", "true").strip().lower()
        use_server_proxy = proxy_raw not in ("0", "false", "no", "off")
        shared_raw = (
            env_value_or_current(config, "SANDBOX_SHARED_FILESYSTEM", "true").strip().lower()
        )
        shared_filesystem = shared_raw not in ("0", "false", "no", "off")
        prewarm_raw = env_value_or_current(config, "SANDBOX_PREWARM", "true").strip().lower()
        prewarm = prewarm_raw not in ("0", "false", "no", "off")
        max_jobs = _int_at_least(
            env_value_or_current(
                config, "SANDBOX_MAX_BACKGROUND_JOBS", str(DEFAULT_MAX_BACKGROUND_JOBS)
            ),
            DEFAULT_MAX_BACKGROUND_JOBS,
            1,
        )
        max_job_seconds = _int_at_least(
            env_value_or_current(config, "SANDBOX_MAX_JOB_SECONDS", str(DEFAULT_MAX_JOB_SECONDS)),
            DEFAULT_MAX_JOB_SECONDS,
            1,
        )
        renew_interval = _int_at_least(
            env_value_or_current(
                config, "SANDBOX_RENEW_INTERVAL_SECONDS", str(DEFAULT_RENEW_INTERVAL_SECONDS)
            ),
            DEFAULT_RENEW_INTERVAL_SECONDS,
            0,
        )
        await_default = _int_at_least(
            env_value_or_current(
                config, "SANDBOX_AWAIT_DEFAULT_WAIT_SECONDS", str(DEFAULT_AWAIT_WAIT_SECONDS)
            ),
            DEFAULT_AWAIT_WAIT_SECONDS,
            1,
        )
        await_max = _int_at_least(
            env_value_or_current(
                config, "SANDBOX_AWAIT_MAX_WAIT_SECONDS", str(DEFAULT_AWAIT_MAX_WAIT_SECONDS)
            ),
            DEFAULT_AWAIT_MAX_WAIT_SECONDS,
            1,
        )
        if await_default > await_max:
            await_default = await_max
        return cls(
            enabled=env_value_or_current(config, "SANDBOX_ENABLED", "false").lower() == "true",
            server_url=env_value_or_current(config, "SANDBOX_SERVER_URL", "http://localhost:8080"),
            api_key=api_key,
            image=env_value_or_current(config, "SANDBOX_IMAGE", "python:3.12"),
            ttl_seconds=ttl,
            use_server_proxy=use_server_proxy,
            shared_filesystem=shared_filesystem,
            max_background_jobs=max_jobs,
            max_job_seconds=max_job_seconds,
            renew_interval_seconds=renew_interval,
            await_default_wait_seconds=await_default,
            await_max_wait_seconds=await_max,
            prewarm=prewarm,
        )
