"""Context.dev community web search + fetch tools.

Context.dev (https://context.dev) provides web search (``POST /v1/search``) and
clean Markdown page extraction (``POST /v1/web/scrape``) for AI agents.

This module is self-contained (``httpx`` only, no Context.dev SDK required).
``web_search`` returns a normalized JSON list of ``{title, url, snippet}``.
``web_fetch`` scrapes one URL via ``/v1/web/scrape`` and returns Markdown text.
"""

import asyncio
import json
import logging
import os

import httpx
from langchain.tools import tool

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.search_max_results import DEFAULT_MAX_RESULTS, coerce_max_results
from deerflow.community.url_safety import safe_public_result_url, validate_hosted_fetch_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

_CONTEXT_SEARCH_ENDPOINT = "https://api.context.dev/v1/search"
_CONTEXT_SCRAPE_ENDPOINT = "https://api.context.dev/v1/web/scrape"
_MAX_RESULTS_CAP = 100
_TIMEOUT_S = 30.0
_FETCH_SNIPPET_LIMIT = 4096
# Warn at most once per tool ("web_search" / "web_fetch") about a missing key.
_api_key_warned: set[str] = set()


def _resolve_tool_settings(tool_name: str) -> tuple[str | None, object]:
    """Resolve the API key and configured ``max_results`` in one config read."""
    tool_config = get_app_config().get_tool_config(tool_name)
    max_results = None
    api_key = None
    if tool_config is not None:
        extra = tool_config.model_extra or {}
        max_results = extra.get("max_results")
        api_key = resolve_api_key(extra.get("api_key"))
    if api_key is None:
        api_key = resolve_api_key(os.getenv("CONTEXT_DEV_API_KEY")) or resolve_api_key(os.getenv("CONTEXT_API_KEY"))
    return api_key, max_results


def _missing_key_error(tool_name: str, **context: str) -> str:
    if tool_name not in _api_key_warned:
        _api_key_warned.add(tool_name)
        logger.warning(
            "Context.dev API key is not set for '%s'. Set CONTEXT_DEV_API_KEY in your environment or provide api_key in config.yaml. Get a key at https://context.dev/",
            tool_name,
        )
    return json.dumps({"error": "CONTEXT_DEV_API_KEY is not configured", **context}, ensure_ascii=False)


def _unexpected_format_error(query: str) -> str:
    return json.dumps({"error": "Context.dev returned an unexpected response format", "query": query}, ensure_ascii=False)


def _response_results(data: object) -> list[dict] | None:
    """Validate and extract the ``results`` list from a Context.dev search response."""
    if not isinstance(data, dict):
        logger.error("Context.dev returned unexpected payload type: %s", type(data).__name__)
        return None
    results = data.get("results")
    if results is None:
        return []
    if not isinstance(results, list):
        logger.error("Context.dev returned unexpected 'results' payload type: %s", type(results).__name__)
        return None
    usable = [item for item in results if isinstance(item, dict)]
    if results and not usable:
        logger.error("Context.dev returned 'results' with no usable result objects")
        return None
    return usable


async def _post_json(endpoint: str, api_key: str, body: dict) -> object:
    # Build the HTTPX client off the event loop (TLS setup is synchronous).
    async with await asyncio.to_thread(httpx.AsyncClient, timeout=_TIMEOUT_S) as client:
        response = await client.post(
            endpoint,
            json=body,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    response.raise_for_status()
    return response.json()


@tool("web_search", parse_docstring=True)
async def web_search_tool(query: str, max_results: int | None = None) -> str:
    """Search the web for information using Context.dev.

    Args:
        query: Search keywords describing what you want to find. Be specific for better results.
        max_results: Maximum number of search results to return. If omitted, uses the configured value (default 5). Clamped to 1-100.
    """
    api_key, configured_max_results = await asyncio.to_thread(_resolve_tool_settings, "web_search")
    if max_results is None:
        max_results = configured_max_results
    count = (
        DEFAULT_MAX_RESULTS
        if max_results is None
        else min(coerce_max_results(max_results, provider="Context.dev", logger=logger), _MAX_RESULTS_CAP)
    )

    if not api_key:
        return _missing_key_error("web_search", query=query)

    try:
        data = await _post_json(
            _CONTEXT_SEARCH_ENDPOINT,
            api_key,
            {"query": str(query)[:500], "index": {"id": "web"}, "limit": count},
        )
    except httpx.HTTPStatusError as e:
        logger.error("Context.dev API returned HTTP %s", e.response.status_code)
        return json.dumps(
            {"error": f"Context.dev API error: HTTP {e.response.status_code}", "query": query},
            ensure_ascii=False,
        )
    except Exception as e:
        logger.error("Context.dev search failed: %s", type(e).__name__)
        return json.dumps({"error": str(e), "query": query}, ensure_ascii=False)

    results = _response_results(data)
    if results is None:
        return _unexpected_format_error(query)
    if not results:
        return json.dumps({"error": "No results found", "query": query}, ensure_ascii=False)

    normalized_results = []
    for r in results[:count]:
        safe_url = safe_public_result_url(r.get("url"))
        if not safe_url:
            continue
        highlights = r.get("highlights")
        if isinstance(highlights, list) and highlights:
            snippet = "\n".join(str(h) for h in highlights if h)
        else:
            snippet = r.get("description") or r.get("snippet") or ""
        normalized_results.append(
            {
                "title": r.get("title") or "",
                "url": safe_url,
                "snippet": snippet if isinstance(snippet, str) else str(snippet),
            }
        )
    if not normalized_results:
        return json.dumps({"error": "No results found", "query": query}, ensure_ascii=False)
    return json.dumps(normalized_results, indent=2, ensure_ascii=False)


@tool("web_fetch", parse_docstring=True)
async def web_fetch_tool(url: str) -> str:
    """Fetch the contents of a web page at a given URL via Context.dev.
    Only fetch EXACT URLs that have been provided directly by the user or have been returned in results from the web_search and web_fetch tools.
    This tool can NOT access content that requires authentication, such as private Google Docs or pages behind login walls.
    Do NOT add www. to URLs that do NOT have them.
    URLs must include the schema: https://example.com is a valid URL while example.com is an invalid URL.

    Args:
        url: The URL to fetch the contents of.
    """
    target_error = validate_hosted_fetch_url(url)
    if target_error:
        return target_error
    api_key, _ = await asyncio.to_thread(_resolve_tool_settings, "web_fetch")
    if not api_key:
        return _missing_key_error("web_fetch", url=url)

    try:
        data = await _post_json(
            _CONTEXT_SCRAPE_ENDPOINT,
            api_key,
            {"url": url, "formats": {"markdown": True}, "sharedParams": {"mainContentOnly": True}},
        )
    except httpx.HTTPStatusError as e:
        logger.error("Context.dev fetch returned HTTP %s", e.response.status_code)
        return f"Error: Context.dev API error: HTTP {e.response.status_code}"
    except Exception as e:
        logger.error("Context.dev fetch failed: %s", type(e).__name__)
        return f"Error: {e}"

    if not isinstance(data, dict):
        logger.error("Context.dev fetch returned unexpected payload type: %s", type(data).__name__)
        return "Error: Context.dev returned an unexpected response format"

    markdown = data.get("markdown")
    if not isinstance(markdown, dict):
        logger.error("Context.dev fetch returned unexpected 'markdown' payload type: %s", type(markdown).__name__)
        return "Error: Context.dev returned an unexpected response format"

    if markdown.get("success") is False:
        return f"Error: {markdown.get('message') or 'Failed to scrape URL'}"

    content = markdown.get("data") or ""
    if not isinstance(content, str) or not content.strip():
        return "Error: No content found"

    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    title = metadata.get("title") or ""
    if title:
        return f"# {title}\n\n{content[:_FETCH_SNIPPET_LIMIT]}"
    return content[:_FETCH_SNIPPET_LIMIT]
