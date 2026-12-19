"""GroundRoute community web search + fetch tools.

GroundRoute (https://groundroute.ai) is a meta search layer: one API in front of
six search engines (Serper, Brave, Exa, Tavily, Firecrawl, Perplexity). It routes
each query to the cheapest engine that clears a quality bar and caches repeats, so
high-volume research runs keep working when one engine is down and pay no more than
going to a single engine direct. Pricing is gain-share: the caller keeps about half
of any cache savings.

This module is self-contained (httpx only, no GroundRoute SDK). The /v1/search
request and response mapping mirrors the GroundRoute MCP server and the verified
Langflow component:
  results[] = {url, title, snippet, content, source_engine, published_at}

`web_search` returns a normalized JSON list of {title, url, snippet, source_engine}.
`web_fetch` reads one URL via GroundRoute mode=page and returns its extracted text.
"""

import asyncio
import json
import logging
import os

import httpx
from langchain.tools import tool

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.url_safety import safe_public_result_url, validate_hosted_fetch_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

_GROUNDROUTE_ENDPOINT = "https://api.groundroute.ai/v1/search"
_DEFAULT_MAX_RESULTS = 5
# GroundRoute clamps max_results to 1-50 server-side; clamp here too to mirror it.
_MAX_RESULTS_CAP = 50
_TIMEOUT_S = 30.0
_FETCH_SNIPPET_LIMIT = 4096
# Warn at most once per tool ("web_search" / "web_fetch") about a missing key.
_api_key_warned: set[str] = set()


def _resolve_tool_settings(tool_name: str) -> tuple[str | None, object]:
    """Resolve the API key and the configured `max_results` in one config read.

    Config resolution stats the config file, so callers must run this off the
    agent event loop. Reading the key and the result count from a single
    resolution keeps the tool from touching the config file twice per call.

    `tool_name` is the config section to read (web_search vs web_fetch) so a
    flow that runs GroundRoute for fetch but a different engine for search
    still reads the right key.
    """
    tool_config = get_app_config().get_tool_config(tool_name)
    max_results = None
    api_key = None
    if tool_config is not None:
        extra = tool_config.model_extra or {}
        max_results = extra.get("max_results")
        api_key = resolve_api_key(extra.get("api_key"))
    if api_key is None:
        api_key = resolve_api_key(os.getenv("GROUNDROUTE_API_KEY"))
    return api_key, max_results


def _coerce_max_results(value: object, *, default: int = _DEFAULT_MAX_RESULTS) -> int:
    try:
        coerced = int(value)
    except (TypeError, ValueError, OverflowError):
        logger.warning("Invalid GroundRoute max_results=%r; using default %s", value, default)
        coerced = default
    return max(1, min(coerced, _MAX_RESULTS_CAP))


def _missing_key_error(tool_name: str, **context: str) -> str:
    if tool_name not in _api_key_warned:
        _api_key_warned.add(tool_name)
        logger.warning(
            "GroundRoute API key is not set for '%s'. Set GROUNDROUTE_API_KEY in your environment or provide api_key in config.yaml. Get a free key at https://groundroute.ai/keys",
            tool_name,
        )
    return json.dumps({"error": "GROUNDROUTE_API_KEY is not configured", **context}, ensure_ascii=False)


def _unexpected_format_error(query: str) -> str:
    return json.dumps({"error": "GroundRoute returned an unexpected response format", "query": query}, ensure_ascii=False)


def _response_results(data: object) -> list[dict] | None:
    """Return the result objects of a GroundRoute response, or None if malformed.

    A missing or null ``results`` is an empty search. A non-list container, or a
    non-empty list holding no objects, is malformed: the caller reports a format
    error rather than "No results found", which would tell the agent the query
    legitimately matched nothing.
    """
    if not isinstance(data, dict):
        logger.error("GroundRoute returned unexpected payload type: %s", type(data).__name__)
        return None
    results = data.get("results")
    if results is None:
        return []
    if not isinstance(results, list):
        logger.error("GroundRoute returned unexpected 'results' payload type: %s", type(results).__name__)
        return None
    usable = [item for item in results if isinstance(item, dict)]
    if results and not usable:
        logger.error("GroundRoute returned 'results' with no usable result objects")
        return None
    return usable


async def _post_search(api_key: str, body: dict) -> dict:
    async with await asyncio.to_thread(httpx.AsyncClient, timeout=_TIMEOUT_S) as client:
        response = await client.post(
            _GROUNDROUTE_ENDPOINT,
            json=body,
            headers={"Authorization": f"Bearer {api_key}"},
        )
    response.raise_for_status()
    return response.json()


def _http_artifact(status_code: int) -> dict | None:
    if 400 <= status_code <= 599:
        return {"deerflow_http_response": {"status_code": status_code}}
    return None


@tool("web_search", parse_docstring=True, response_format="content_and_artifact")
async def web_search_tool(query: str, max_results: int | None = None) -> tuple[str, dict | None]:
    """Search the web for information using GroundRoute.

    GroundRoute routes the query across six search engines and returns the result
    set from the engine it selected, with failover if one engine is unavailable.

    Args:
        query: Search keywords describing what you want to find. Be specific for better results.
        max_results: Maximum number of search results to return. If omitted, uses the configured value (default 5). Clamped to 1-50.
    """
    # Config resolution can read files; keep it off the event loop.
    api_key, configured_max_results = await asyncio.to_thread(_resolve_tool_settings, "web_search")
    # Honor the caller-supplied max_results; fall back to config only when omitted.
    if max_results is None:
        max_results = configured_max_results
    count = _DEFAULT_MAX_RESULTS if max_results is None else _coerce_max_results(max_results)

    if not api_key:
        return _missing_key_error("web_search", query=query), None

    try:
        data = await _post_search(api_key, {"query": query, "max_results": count})
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.error("GroundRoute search returned HTTP %s", status)
        content = json.dumps({"error": f"GroundRoute API error: HTTP {status}", "query": query}, ensure_ascii=False)
        return content, _http_artifact(status)
    except Exception as e:
        logger.error("GroundRoute search failed: %s: %s", type(e).__name__, e)
        return json.dumps({"error": str(e), "query": query}, ensure_ascii=False), None

    results = _response_results(data)
    if results is None:
        return _unexpected_format_error(query), None
    if not results:
        return json.dumps({"error": "No results found", "query": query}, ensure_ascii=False), None

    normalized_results = [
        {
            "title": r.get("title", ""),
            "url": safe_public_result_url(r.get("url")),
            "snippet": r.get("snippet", ""),
            "source_engine": r.get("source_engine", ""),
        }
        for r in results
    ]
    return json.dumps(normalized_results, indent=2, ensure_ascii=False), None


@tool("web_fetch", parse_docstring=True, response_format="content_and_artifact")
async def web_fetch_tool(url: str) -> tuple[str, dict | None]:
    """Fetch the contents of a web page at a given URL via GroundRoute.
    Only fetch EXACT URLs that have been provided directly by the user or have been returned in results from the web_search and web_fetch tools.
    This tool can NOT access content that requires authentication, such as private Google Docs or pages behind login walls.
    Do NOT add www. to URLs that do NOT have them.
    URLs must include the schema: https://example.com is a valid URL while example.com is an invalid URL.

    Args:
        url: The URL to fetch the contents of.
    """
    target_error = validate_hosted_fetch_url(url)
    if target_error:
        return target_error, None
    api_key, _ = await asyncio.to_thread(_resolve_tool_settings, "web_fetch")
    if not api_key:
        return _missing_key_error("web_fetch", url=url), None

    try:
        data = await _post_search(api_key, {"query": url, "mode": "page", "max_results": 1})
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.error("GroundRoute fetch returned HTTP %s", status)
        return f"Error: GroundRoute API error: HTTP {status}", _http_artifact(status)
    except Exception as e:
        logger.error("GroundRoute fetch failed: %s: %s", type(e).__name__, e)
        return f"Error: {e}", None

    results = _response_results(data)
    if results is None:
        return "Error: GroundRoute returned an unexpected response format", None
    if not results:
        return "Error: No results found", None

    result = results[0]
    content = result.get("content") or result.get("snippet") or ""
    content = content if isinstance(content, str) else str(content)
    title = result.get("title") or ""
    return f"# {title}\n\n{content[:_FETCH_SNIPPET_LIMIT]}", None
