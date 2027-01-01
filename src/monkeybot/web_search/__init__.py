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
