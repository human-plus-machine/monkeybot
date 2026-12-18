"""Ollama provider via the OpenAI-compatible Chat Completions API.

Runs against a local Ollama server, a self-hosted host, or Ollama Cloud.
Ollama exposes an OpenAI-compatible endpoint at ``/v1`` on top of its native
API, so this adapter reuses the same request/response plumbing as
``OpenAIProvider`` and ``HuggingFaceProvider``.

YAML ``model.provider``:

- ``ollama-cloud`` — always ``https://ollama.com``. Ignores a leftover local
  ``OLLAMA_BASE_URL``. Requires ``OLLAMA_API_KEY``.
- ``ollama-local`` — always the local/self-hosted host. Ignores a cloud URL.
- ``ollama`` — legacy auto-route: a key with no URL means cloud; an explicit
  URL always wins (including ``http://127.0.0.1:11434``).

Configuration (environment variables or ``monkeybot.yaml``):

- ``OLLAMA_BASE_URL`` — OpenAI-compat base host. Used by ``ollama-local`` and
  legacy ``ollama``. Ignored by ``ollama-cloud`` unless it already points at
  ollama.com. ``/v1`` is appended when missing.
- ``OLLAMA_API_KEY`` — required for Ollama Cloud (ollama.com/settings/keys).
  Local Ollama ignores it; the OpenAI SDK still needs a non-empty string, so a
  dummy is used when unset.
- ``model.name`` — model id passed to the API (e.g. ``llama3.1``, ``qwen2.5``,
  or a cloud id such as ``glm-5.3-flash``). Local models must already be pulled
  (``ollama pull <model>``).
- ``model.temperature`` — sampling temperature (default: ``0.7``; YAML-only)
- ``model.max_tokens`` — max output tokens (default: ``60000``; YAML-only)
- ``model.thinking_budget`` — thinking control for reasoning models (e.g. Gemma 4):
  ``-1`` = Ollama default (thinking on when supported), ``0`` = off via
  ``reasoning_effort: none``, ``N > 0`` = on (no token budget on Ollama).
- ``model.reasoning_effort`` — when set, sent as ``reasoning_effort`` and wins
  over ``thinking_budget``. ``off`` / ``none`` / ``disabled`` map to ``none``.
- ``model.keep_alive`` (YAML only) — local only. How long Ollama keeps the model
  (and its KV prefix cache) loaded after a request. Default ``24h``. Set ``"0"``
  (or empty) to omit the field. Cloud mode never sends it. Distinct from the
  *server* env ``OLLAMA_KEEP_ALIVE``.
- ``model.num_ctx`` (YAML only) — local only. Optional pinned ``num_ctx``.
  Omitted = Ollama Modelfile / server default. **Not** ``model.context_window``
  (that drives summarization/spill). Changing this between requests reloads
  the model and drops the prefix cache.

Install the required extra::

    uv sync --extra ollama
    # or: pip install "monkeybot[ollama]"
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any, Literal
from urllib.parse import urlparse

from monkeybot.core.llm.provider import (
    Message,
    ProviderCallHints,
    ProviderEvent,
)
from monkeybot.core.logging_utils import kv
from monkeybot.core.types.types_tools import ToolDef
from monkeybot.providers._openai_compat import (
    cached_async_openai,
    count_input_tokens_tiktoken,
    openai_tools,
    stream_chat_completions_with_tool_fallback,
    warm_openai_compat_connection,
)
from monkeybot.providers.request_budget import configured_request_byte_budget
from monkeybot.providers.sampling import normalize_reasoning_effort, resolve_model_sampling

OllamaMode = Literal["auto", "cloud", "local"]

_DEFAULT_LOCAL_URL = "http://localhost:11434"
_DEFAULT_CLOUD_URL = "https://ollama.com"
_DUMMY_API_KEY = "ollama"
_DEFAULT_LOCAL_KEEP_ALIVE = "24h"
_DISABLE_KEEP_ALIVE = frozenset({"", "0"})
_OLLAMA_CLOUD_MAX_REQUEST_BYTES = 8 * 1024 * 1024
_OLLAMA_LOCAL_MAX_REQUEST_BYTES = 32 * 1024 * 1024
_PREFIX_WARM_TTL_S = 600.0
_PREFIX_WARM_TIMEOUT_S = 120.0
_log = logging.getLogger(__name__)


def _is_cloud_host(url: str) -> bool:
    host = urlparse(url if "://" in url else f"https://{url}").hostname or ""
    host = host.lower()
    return host == "ollama.com" or host.endswith(".ollama.com")


def _normalize_cloud_base(url: str) -> str:
    """Return a usable https URL for an Ollama Cloud host.

    Scheme-less values get ``https://``. Plaintext ``http://`` is upgraded so
    the API key never travels in the clear.
    """
    if "://" not in url:
        return f"https://{url}"
    parsed = urlparse(url)
    if parsed.scheme == "http":
        upgraded = parsed._replace(scheme="https").geturl()
        _log.warning(
            "ollama-cloud upgrading plaintext OLLAMA_BASE_URL %s",
            kv(ignored=url, host=upgraded),
        )
        return upgraded
    return url


def _resolve_host_and_key(mode: OllamaMode = "auto") -> tuple[str, str]:
    """Pick local vs cloud host from env and provider mode.

    ``cloud`` ignores a leftover localhost URL so a prior local-runtime persist
    cannot steal cloud traffic. ``local`` ignores a cloud URL and never forwards
    ``OLLAMA_API_KEY`` (an authenticating reverse proxy uses legacy ``ollama``
    plus an explicit URL). ``auto`` keeps the legacy rule: an explicit URL
    always wins.
    """
    api_key = (os.environ.get("OLLAMA_API_KEY") or "").strip()
    base = (os.environ.get("OLLAMA_BASE_URL") or "").strip().rstrip("/")
    if mode == "cloud":
        if not api_key:
            raise ValueError(
                "OLLAMA_API_KEY is not set. Create a key at "
                "https://ollama.com/settings/keys and add it to your .env or "
                "environment (required for model.provider ollama-cloud)."
            )
        if base and _is_cloud_host(base):
            return _normalize_cloud_base(base), api_key
        if base:
            _log.warning(
                "ollama-cloud ignoring non-cloud OLLAMA_BASE_URL %s",
                kv(ignored=base, host=_DEFAULT_CLOUD_URL),
            )
        return _DEFAULT_CLOUD_URL, api_key
    if mode == "local":
        if base and not _is_cloud_host(base):
            return base, _DUMMY_API_KEY
        if base:
            _log.warning(
                "ollama-local ignoring cloud OLLAMA_BASE_URL %s",
                kv(ignored=base, host=_DEFAULT_LOCAL_URL),
            )
        return _DEFAULT_LOCAL_URL, _DUMMY_API_KEY
    if base:
        return base, api_key or _DUMMY_API_KEY
    if api_key:
        _log.warning(
            "OLLAMA_API_KEY set with no OLLAMA_BASE_URL; using Ollama Cloud %s "
            "(set model.provider to ollama-local, or OLLAMA_BASE_URL, for a "
            "local reverse proxy)",
            kv(host=_DEFAULT_CLOUD_URL),
        )
        return _DEFAULT_CLOUD_URL, api_key
    return _DEFAULT_LOCAL_URL, _DUMMY_API_KEY


def _is_local_runtime(mode: OllamaMode, host: str) -> bool:
    """True when this provider instance talks to a local/self-hosted Ollama."""
    if mode == "cloud":
        return False
    if mode == "local":
        return True
    return not _is_cloud_host(host)


def _ollama_max_request_bytes(mode: OllamaMode, host: str) -> int:
    """JSON body cap for Ollama Chat Completions requests."""
    default = (
        _OLLAMA_LOCAL_MAX_REQUEST_BYTES
        if _is_local_runtime(mode, host)
        else _OLLAMA_CLOUD_MAX_REQUEST_BYTES
    )
    return configured_request_byte_budget(default)


def reasoning_effort_for_thinking_budget(budget: int) -> str | None:
    """Map monkeybot ``thinking_budget`` to Ollama OpenAI-compat ``reasoning_effort``.

    Returns ``None`` when the field should be omitted (negative = server default).
    """
    if budget < 0:
        return None
    if budget == 0:
        return "none"
    if budget <= 2048:
        return "low"
    if budget <= 8192:
        return "medium"
    return "high"


def ollama_reasoning_effort(
    configured: str | None,
    budget: int,
    *,
    budget_override: int | None = None,
) -> str | None:
    """Prefer a per-call budget override, then explicit effort, then configured budget.

    ``off`` / ``none`` / ``disabled`` become ``none``.
    """
    if budget_override is not None:
        return reasoning_effort_for_thinking_budget(budget_override)
    if configured:
        return normalize_reasoning_effort(configured)
    return reasoning_effort_for_thinking_budget(budget)


def _resolve_thinking_budget(
    configured: int | None,
    *,
    override: int | None,
) -> int:
    if override is not None:
        return override
    if configured is not None:
        return configured
    from monkeybot.core.config.snapshot import current_env

    return int(current_env("MODEL_THINKING_BUDGET", "-1"))


class OllamaProvider:
    """Local, self-hosted, or Ollama Cloud models via the OpenAI-compatible endpoint.

    Requires ``monkeybot[ollama]`` (``openai`` + ``tiktoken``). Local use needs a
    reachable Ollama server with the model pulled; cloud use needs
    ``OLLAMA_API_KEY``.
    """

    @property
    def name(self) -> str:
        if self._mode == "cloud":
            return "ollama-cloud"
        if self._mode == "local":
            return "ollama-local"
        return "ollama"

    @property
    def supports_streaming(self) -> bool:
        return True

    def __init__(
        self,
        *,
        mode: OllamaMode = "auto",
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking_budget: int | None = None,
        reasoning_effort: str | None = None,
        keep_alive: str | None = None,
        num_ctx: int | None = None,
    ) -> None:
        self._mode = mode
        self._base_url, self._api_key = _resolve_host_and_key(mode)
        self._warmed_prefixes: dict[str, float] = {}
        sampling = resolve_model_sampling(
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        self._temperature = sampling.temperature
        self._max_tokens = sampling.max_tokens
        self._reasoning_effort = sampling.reasoning_effort
        if thinking_budget is not None:
            self._thinking_budget = thinking_budget
        else:
            from monkeybot.core.config.snapshot import current_env

            self._thinking_budget = int(current_env("MODEL_THINKING_BUDGET", "-1"))
        local = _is_local_runtime(mode, self._base_url)
        if not local:
            self._keep_alive = None
            self._num_ctx = None
        else:
            if keep_alive is None:
                self._keep_alive = _DEFAULT_LOCAL_KEEP_ALIVE
            else:
                s = str(keep_alive).strip()
                self._keep_alive = None if s.lower() in _DISABLE_KEEP_ALIVE else s
            if num_ctx is None:
                self._num_ctx = None
            elif num_ctx < 1:
                raise ValueError(f"num_ctx must be a positive integer, got {num_ctx!r}")
            else:
                self._num_ctx = num_ctx
        _log.info(
            "ollama host resolved %s",
            kv(
                mode=self._mode,
                host=self._base_url,
                keep_alive=self._keep_alive,
                num_ctx=self._num_ctx,
            ),
        )

    def _resolve_base_url(self, model: str) -> str:
        """Return the OpenAI-compat base URL for ``model``.

        ``OLLAMA_BASE_URL`` is used as-is when it already ends in ``/v1``;
        otherwise ``/v1`` is appended. Host selection is mode-driven
        (``ollama-cloud`` / ``ollama-local`` / legacy ``ollama``).
        """
        del model  # model id is passed per request; base URL is env-driven
        host = self._base_url
        if host.endswith("/v1"):
            return host
        return f"{host}/v1"

    async def count_input_tokens(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: ProviderCallHints | None = None,
    ) -> int:
        return await count_input_tokens_tiktoken(
            messages,
            tools,
            model=model,
            provider=self.name,
            max_request_bytes=_ollama_max_request_bytes(self._mode, self._base_url),
            thinking_budget=thinking_budget,
            hints=hints,
        )

    async def warm_connection(self) -> None:
        """Open the cached client's socket with a models list, not a completion."""
        await warm_openai_compat_connection(
            base_url=self._resolve_base_url(""),
            api_key=self._api_key,
            provider=self.name,
        )

    def is_local(self) -> bool:
        """True when requests target a local or self-hosted Ollama server (not Ollama Cloud)."""
        return _is_local_runtime(self._mode, self._base_url)

    def _extra_body(self) -> dict[str, Any] | None:
        if self._keep_alive is None and self._num_ctx is None:
            return None
        extra_body: dict[str, Any] = {}
        if self._keep_alive is not None:
            extra_body["keep_alive"] = self._keep_alive
        if self._num_ctx is not None:
            extra_body["options"] = {"num_ctx": self._num_ctx}
        return extra_body

    async def warm_prefix(
        self,
        *,
        system: str,
        tools: Sequence[ToolDef],
        model: str,
    ) -> bool:
        """Pre-warm Ollama's in-memory KV cache for the static system+tools prefix.

        No-op for Ollama Cloud or empty inputs. Deduplicated per
        ``(base_url, model, num_ctx, system, tools)`` for ``_PREFIX_WARM_TTL_S``
        seconds. Propagates ``asyncio.CancelledError``; logs and swallows all
        other errors.
        """
        if not self.is_local():
            return False
        model_id = model.strip()
        if not model_id or not system.strip():
            return False

        tool_dicts = openai_tools(tools) if tools else []
        payload_key = json.dumps(
            {
                "base_url": self._resolve_base_url(model_id),
                "model": model_id,
                "num_ctx": self._num_ctx,
                "system": system,
                "tools": tool_dicts,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        fingerprint = hashlib.sha256(payload_key.encode("utf-8")).hexdigest()
        now = time.monotonic()
        last_warmed = self._warmed_prefixes.get(fingerprint)
        if last_warmed is not None and (now - last_warmed) < _PREFIX_WARM_TTL_S:
            return False

        from monkeybot.providers._sdk_client import sdk_env  # noqa: PLC0415

        base_url = self._resolve_base_url(model_id)
        client = cached_async_openai(
            ("openai-compat", base_url),
            base_url=base_url,
            api_key=self._api_key,
            fingerprint=(self._api_key, sdk_env("OPENAI_")),
        )
        kwargs: dict[str, Any] = {
            "model": model_id,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": "."},
            ],
            "max_tokens": 1,
            "stream": False,
        }
        if tool_dicts:
            kwargs["tools"] = tool_dicts
        extra_body = self._extra_body()
        if extra_body:
            kwargs["extra_body"] = extra_body

        try:
            await asyncio.wait_for(
                client.chat.completions.create(**kwargs),
                timeout=_PREFIX_WARM_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.debug(
                "ollama prefix warm skipped %s",
                kv(provider=self.name, model=model_id, error=str(exc)),
            )
            return False

        self._warmed_prefixes[fingerprint] = time.monotonic()
        _log.debug("ollama prefix warmed %s", kv(provider=self.name, model=model_id))
        return True

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolDef],
        *,
        model: str,
        thinking_budget: int | None = None,
        hints: ProviderCallHints | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        budget = _resolve_thinking_budget(self._thinking_budget, override=thinking_budget)
        extra_body = self._extra_body()
        async for event in stream_chat_completions_with_tool_fallback(
            base_url=self._resolve_base_url(model),
            api_key=self._api_key,
            provider=self.name,
            messages=messages,
            tools=tools,
            model=model,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            reasoning_effort=ollama_reasoning_effort(
                self._reasoning_effort, budget, budget_override=thinking_budget
            ),
            extra_body=extra_body,
            max_request_bytes=_ollama_max_request_bytes(self._mode, self._base_url),
            hints=hints,
        ):
            yield event
