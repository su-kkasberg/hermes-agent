"""SearXNG search — plugin form.

Subclasses :class:`agent.web_search_provider.WebSearchProvider`. Same JSON
API call (``/search?format=json``), same result normalization. The legacy
in-tree module ``tools.web_providers.searxng`` was removed in the same
commit that moved this code under ``plugins/``; this file is now the
canonical implementation.

Search-only — SearXNG aggregates results from upstream engines but does not
fetch/extract arbitrary URLs. ``supports_extract()`` returns False.

Config keys this provider responds to::

    web:
      search_backend: "searxng"     # explicit per-capability
      backend: "searxng"            # shared fallback

Env var::

    SEARXNG_URL=http://localhost:8080
"""

from __future__ import annotations

import logging
import os
import re
from html import unescape
from typing import Any, Dict, List

from agent.web_search_provider import WebSearchProvider

logger = logging.getLogger(__name__)


def _searxng_url() -> str:
    """Return SEARXNG_URL from Hermes config-aware env, falling back to process env."""
    try:
        from hermes_cli.config import get_env_value

        val = get_env_value("SEARXNG_URL")
    except Exception:
        val = None
    if val is None:
        val = os.getenv("SEARXNG_URL", "")
    return (val or "").strip()


def _strip_html(text: str) -> str:
    """Remove HTML tags and normalize whitespace from a snippet."""
    text = unescape(text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _parse_html_results(html_text: str, limit: int) -> List[Dict[str, Any]]:
    """Extract SearXNG result cards from the rendered HTML page."""
    results: List[Dict[str, Any]] = []
    article_pattern = re.compile(
        r'<article\s+class="result[^\"]*"[^>]*>.*?'
        r'<h3><a\s+href="([^"]+)"[^>]*>(.*?)</a></h3>.*?'
        r'<p\s+class="content">\s*(.*?)\s*</p>',
        re.S | re.I,
    )

    for idx, match in enumerate(article_pattern.finditer(html_text), start=1):
        results.append(
            {
                "title": _strip_html(match.group(2)),
                "url": unescape(match.group(1)).strip(),
                "description": _strip_html(match.group(3)),
                "position": idx,
            }
        )
        if len(results) >= limit:
            break

    return results


class SearXNGWebSearchProvider(WebSearchProvider):
    """Search via a user-hosted SearXNG instance."""

    @property
    def name(self) -> str:
        return "searxng"

    @property
    def display_name(self) -> str:
        return "SearXNG"

    def is_available(self) -> bool:
        """Return True when ``SEARXNG_URL`` is set."""
        return bool(_searxng_url())

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return False

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        """Execute a search against the configured SearXNG instance."""
        import httpx

        base_url = _searxng_url().rstrip("/")
        if not base_url:
            return {"success": False, "error": "SEARXNG_URL is not set"}

        def _json_search() -> Dict[str, Any]:
            params: Dict[str, Any] = {
                "q": query,
                "format": "json",
                "pageno": 1,
            }
            resp = httpx.get(
                f"{base_url}/search",
                params=params,
                timeout=15,
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            raw_results = data.get("results", [])
            sorted_results = sorted(
                raw_results,
                key=lambda r: float(r.get("score", 0)),
                reverse=True,
            )[:limit]
            web_results = [
                {
                    "title": str(r.get("title", "")),
                    "url": str(r.get("url", "")),
                    "description": str(r.get("content", "")),
                    "position": i + 1,
                }
                for i, r in enumerate(sorted_results)
            ]
            logger.info(
                "SearXNG search '%s': %d results (from %d raw, limit %d) via JSON",
                query,
                len(web_results),
                len(raw_results),
                limit,
            )
            return {"success": True, "data": {"web": web_results}}

        def _html_search() -> Dict[str, Any]:
            resp = httpx.get(
                f"{base_url}/search",
                params={"q": query},
                timeout=15,
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
            resp.raise_for_status()
            web_results = _parse_html_results(resp.text, limit)
            if not web_results:
                return {
                    "success": False,
                    "error": "SearXNG returned HTML but no search results could be parsed",
                }
            logger.info(
                "SearXNG search '%s': %d results via HTML fallback",
                query,
                len(web_results),
            )
            return {"success": True, "data": {"web": web_results}}

        try:
            return _json_search()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            logger.warning("SearXNG JSON search failed with HTTP %s; trying HTML fallback", status)
            if status in {403, 404, 405}:
                try:
                    return _html_search()
                except httpx.HTTPStatusError as html_exc:
                    logger.warning("SearXNG HTML fallback failed: %s", html_exc)
                    return {
                        "success": False,
                        "error": f"SearXNG returned HTTP {html_exc.response.status_code}",
                    }
                except httpx.RequestError as html_exc:
                    logger.warning("SearXNG HTML fallback request error: %s", html_exc)
                    return {
                        "success": False,
                        "error": f"Could not reach SearXNG at {base_url}: {html_exc}",
                    }
            return {
                "success": False,
                "error": f"SearXNG returned HTTP {status}",
            }
        except httpx.RequestError as exc:
            logger.warning("SearXNG request error: %s", exc)
            return {
                "success": False,
                "error": f"Could not reach SearXNG at {base_url}: {exc}",
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("SearXNG search parse error: %s", exc)
            return {
                "success": False,
                "error": f"Could not parse SearXNG response: {exc}",
            }

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": "SearXNG",
            "badge": "free · self-hosted",
            "tag": "Free, privacy-respecting metasearch. Point SEARXNG_URL at your instance.",
            "env_vars": [
                {
                    "key": "SEARXNG_URL",
                    "prompt": "SearXNG instance URL (e.g. http://localhost:8080)",
                    "url": "https://searx.space/",
                },
            ],
        }
