"""Pluggable web search for monkeybot.

Usage
-----
Call :func:`build_backend` once at startup (reads the runtime snapshot).  Pass the
returned backend to :class:`~monkeybot.core.tools.core_tool_executor.CoreToolExecutor`
via ``extra_tools``.  ``None`` means web search is disabled.

Bring-your-own backend
-----------------------
Implement :class:`~monkeybot.web_search.protocol.WebSearchBackend` and wrap it
in a :class:`~monkeybot.core.context.CustomTool`::

    class MyBackend:
        name = "my_search"
        async def search(self, query, *, max_results=5): ...

    tool = web_search_custom_tool(MyBackend())
    executor = CoreToolExecutor(..., extra_tools=[tool])
"""

from __future__ import annotations

import os

from monkeybot.core.config.snapshot import (
    RuntimeConfig,
    get_config_store,
    resolve_web_search_backend,
)
from monkeybot.web_search.backends.duckduckgo import DuckDuckGoBackend
from monkeybot.web_search.backends.firecrawl import FirecrawlBackend
from monkeybot.web_search.backends.tavily import TavilyBackend
from monkeybot.web_search.protocol import SearchResult, WebSearchBackend
from monkeybot.web_search.tool import WebSearchTool

__all__ = [
    "SearchResult",
    "WebSearchBackend",
    "DuckDuckGoBackend",
    "TavilyBackend",
    "FirecrawlBackend",
    "WebSearchTool",
    "build_backend",
]


def build_backend(cfg: RuntimeConfig | None = None) -> WebSearchBackend | None:
    """Construct the configured backend from the runtime snapshot.

    ``web_search.backend`` selects the implementation:

    * ``duckduckgo`` (default) — no API key required; uses the ``ddgs`` package.
    * ``tavily`` — requires ``TAVILY_API_KEY``.
    * ``firecrawl`` — requires ``FIRECRAWL_API_KEY``.
    * ``none`` — disables web search entirely.

    Returns ``None`` when the backend is ``none``.
    """
    if cfg is None:
        cfg = get_config_store().current_or_none()
    backend_name = resolve_web_search_backend(cfg)

    if backend_name == "none":
        return None

    if backend_name == "tavily":
        api_key = os.environ.get("TAVILY_API_KEY", "").strip()
        if not api_key:
            raise ValueError("web_search.backend=tavily requires TAVILY_API_KEY to be set.")
        return TavilyBackend(api_key=api_key)

    if backend_name == "firecrawl":
        api_key = os.environ.get("FIRECRAWL_API_KEY", "").strip()
        if not api_key:
            raise ValueError("web_search.backend=firecrawl requires FIRECRAWL_API_KEY to be set.")
        return FirecrawlBackend(api_key=api_key)

    if backend_name == "duckduckgo":
        return DuckDuckGoBackend()

    raise ValueError(
        f"Unknown web_search.backend={backend_name!r}. "
        "Choose one of: duckduckgo, tavily, firecrawl, none."
    )
