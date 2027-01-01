from __future__ import annotations

from contextvars import ContextVar

memory_context_dir_ctx: ContextVar[str | None] = ContextVar("memory_context_dir_ctx", default=None)
