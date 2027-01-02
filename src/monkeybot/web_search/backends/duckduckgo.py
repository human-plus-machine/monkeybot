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

        ddgs_error_type: type[Exception] | None = None
        try:
            from ddgs.exceptions import DDGSException as imported_ddgs_error

            ddgs_error_type = imported_ddgs_error
        except ImportError:
            pass

        def _query() -> list[dict[str, Any]]:
            try:
                return list(DDGS().text(query, max_results=max_results))
            except Exception as exc:
                is_ddgs_error = (
                    isinstance(exc, ddgs_error_type)
                    if ddgs_error_type is not None
                    else type(exc).__name__ == "DDGSException"
                )
                if is_ddgs_error and "no results" in str(exc).lower():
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
