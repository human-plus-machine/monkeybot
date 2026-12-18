"""DuckDuckGo web search backend (zero-config default via the ``ddgs`` package)."""

from __future__ import annotations

import asyncio
from typing import Any

from monkeybot.web_search.protocol import SearchResult


class DuckDuckGoBackend:
    name = "duckduckgo"

    async def search(self, query: str, *, max_results: int = 5) -> list[SearchResult]:
        try:
            from ddgs import DDGS
        except ImportError as exc:
            raise ImportError(
                "ddgs is required for the DuckDuckGo backend. Install with: uv add ddgs"
            ) from exc

        def _query() -> list[dict[str, Any]]:
            try:
                return list(DDGS().text(query, max_results=max_results))
            except Exception as exc:
                # ddgs >= 7 raises DDGSException("No results found.") on zero hits
                # instead of returning []. Treat zero hits as empty; re-raise
                # transport, rate-limit, and other backend failures.
                if type(exc).__name__ == "DDGSException" and "no results" in str(exc).lower():
                    return []
                raise

        raw = await asyncio.to_thread(_query)
        return [
            SearchResult(
                title=r.get("title", ""),
                url=r.get("href", ""),
                snippet=r.get("body", ""),
            )
            for r in raw
        ]
