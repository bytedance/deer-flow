"""You.com community web search tool.

You.com (https://you.com) runs its own web index and exposes it as an
LLM-oriented Search API: each hit carries the page title, URL, and a set of
extracted snippets rather than a single meta description, so a research loop
gets usable context without a follow-up fetch.

The provider talks to two endpoints and picks between them by whether a key is
configured, so a research run works out of the box and scales up when the
operator adds a key:

* **No key** — ``/v1/agents/search``, no auth header, free tier (currently 100
  searches/day). This is what a fresh ``make setup`` install gets.
* **``YDC_API_KEY`` set** (env var or the tool's ``api_key`` config) —
  ``/v1/search`` with an ``X-API-Key`` header: higher limits and the full
  Search API surface.

Endpoint and headers are always chosen together: the keyless endpoint rejects an
``X-API-Key`` header, so a stale key must never be sent there.

Both endpoints return the same body — ``{"results": {"web": [...], "news":
[...]}}`` — so one normalizer covers both. ``web_search`` returns a JSON list of
``{title, url, snippet}``.

This module is self-contained (httpx only, no You.com SDK and no new
dependency). Requests to You.com carry a ``User-Agent`` identifying DeerFlow so
You.com can attribute integration traffic; it is sent only to You.com hosts.

The tool is a coroutine and sends its request through ``httpx.AsyncClient``. A
sync client would run the whole tool on the default executor and hold one of
that pool's threads for the network round-trip, so several providers queried in
parallel queued behind each other. Config reads and optional domain matching
run off the event loop. The ``User-Agent`` reads installed package metadata
on an executor thread on its first, cold call only.
Later calls hit the in-memory cache and are read directly, so the hot path
does not pay an executor round-trip for a string it already has.
``backend/tests/blocking_io/test_youcom_search_async.py`` pins the result — the
request is awaited on the loop thread, and disk reads run off it.
"""

import asyncio
import json
import logging
import os
from functools import cache
from importlib.metadata import PackageNotFoundError, version

import httpx
from langchain.tools import tool

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.search_filters import domain_list, matches_domain_scope
from deerflow.community.search_max_results import coerce_max_results
from deerflow.community.search_time_range import SearchTimeRange
from deerflow.community.url_safety import safe_public_result_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

# Keyed Search API: full surface, higher limits, needs YDC_API_KEY.
_YOUCOM_SEARCH_ENDPOINT = "https://api.you.com/v1/search"
# Keyless endpoint: no auth header, free tier. Sending a key here is rejected.
_YOUCOM_KEYLESS_ENDPOINT = "https://api.you.com/v1/agents/search"
_DEFAULT_MAX_RESULTS = 5
# You.com clamps `count` to 1-100 server-side; clamp here too to mirror it.
_MAX_RESULTS_CAP = 100
_TIMEOUT_S = 30.0
# Actionable hints for the failures an operator can actually fix. Any other
# status just reports its code.
_STATUS_HINTS = {
    401: "invalid or expired YDC_API_KEY",
    402: "You.com credit balance depleted",
    429: "rate limit reached — set YDC_API_KEY for higher limits",
}


@cache
def _user_agent() -> str:
    """Identify DeerFlow to You.com. Only ever sent to You.com hosts."""
    try:
        harness_version = version("deerflow-harness")
    except PackageNotFoundError:  # pragma: no cover - source checkouts only
        harness_version = "unknown"
    return f"deerflow-harness/{harness_version} youdotcom-integration/bytedance-deer-flow"


class _DomainFilterError(ValueError):
    """Only the shared filter validator's diagnostics are safe to return."""


def _resolve_tool_settings(tool_name: str) -> tuple[str | None, object, list[str], list[str]]:
    """Read the config once and keep the first IDNA table load off the loop."""
    config = get_app_config().get_tool_config(tool_name)
    extra = (config.model_extra or {}) if config is not None else {}
    api_key = resolve_api_key(extra.get("api_key")) or resolve_api_key(os.getenv("YDC_API_KEY"))
    try:
        include = domain_list(extra, "include_domains")
        exclude = domain_list(extra, "exclude_domains")
    except ValueError as exc:
        raise _DomainFilterError(str(exc)) from exc
    return api_key, extra.get("max_results"), include, exclude


async def _resolve_user_agent() -> str:
    """Return the DeerFlow User-Agent, keeping the cold metadata read off the loop.

    The first call reads the installed package metadata from disk, so it runs
    on an executor thread. Every later call is an in-memory cache hit and is
    read directly, so the hot path costs no executor round-trip.
    """
    if _user_agent.cache_info().currsize:
        return _user_agent()
    return await asyncio.to_thread(_user_agent)


def _count_for_request(value: object) -> int:
    """Coerce ``max_results`` via the shared owner, then mirror You.com's clamp.

    ``deerflow.community.search_max_results.coerce_max_results`` owns what
    "invalid" means (booleans, non-integral floats and ``OverflowError`` all
    fall back to the default); the 1-100 cap stays here because clamping
    policy is deliberately per-provider.
    """
    return min(
        coerce_max_results(value, provider="You.com", logger=logger, default=_DEFAULT_MAX_RESULTS),
        _MAX_RESULTS_CAP,
    )


async def _search(api_key: str | None, query: str, count: int, time_range: SearchTimeRange | None) -> dict:
    """GET the keyed endpoint when a key is configured, else the keyless one."""
    headers = {"Accept": "application/json", "User-Agent": await _resolve_user_agent()}
    if api_key:
        endpoint = _YOUCOM_SEARCH_ENDPOINT
        headers["X-API-Key"] = api_key
    else:
        endpoint = _YOUCOM_KEYLESS_ENDPOINT

    params: dict[str, str | int] = {"query": query, "count": count}
    if time_range is not None:
        params["freshness"] = time_range
    async with await asyncio.to_thread(httpx.AsyncClient, timeout=_TIMEOUT_S) as client:
        response = await client.get(endpoint, params=params, headers=headers)
    response.raise_for_status()
    return response.json()


def _filter_results(results: list[dict], include: list[str], exclude: list[str]) -> list[dict]:
    """Matching an internationalized host can load the Punycode codec from disk."""
    return [r for r in results if matches_domain_scope(r.get("url"), include, exclude)]


def _snippet(result: dict) -> str:
    """Prefer the extracted snippets; fall back to the meta description.

    Web hits carry `snippets`; news hits only carry `description`.
    """
    snippets = result.get("snippets")
    if isinstance(snippets, list):
        joined = "\n".join(s for s in snippets if isinstance(s, str) and s.strip())
        if joined:
            return joined
    description = result.get("description")
    return description if isinstance(description, str) else ""


@tool("web_search", parse_docstring=True, response_format="content_and_artifact")
async def web_search_tool(query: str, max_results: int | None = None, time_range: SearchTimeRange | None = None) -> tuple[str, dict | None]:
    """Search the web for information using You.com.

    Each result carries extracted snippets from the page, not just a meta
    description, so the content is usable without fetching the page.

    Args:
        query: Search keywords describing what you want to find. Be specific for better results.
        max_results: Maximum number of search results to return. If omitted, uses the configured value (default 5). Clamped to 1-100.
        time_range: Optional relative publication/update window. Use only when the request requires recent results.
    """
    try:
        api_key, configured_max_results, include, exclude = await asyncio.to_thread(_resolve_tool_settings, "web_search")
    except _DomainFilterError as exc:
        logger.error("Invalid You.com domain filters: %s", exc)
        return json.dumps({"error": str(exc), "query": query}, ensure_ascii=False), None

    # Honor the caller-supplied max_results; fall back to config only when omitted.
    if max_results is None:
        max_results = configured_max_results
    count = _DEFAULT_MAX_RESULTS if max_results is None else _count_for_request(max_results)

    try:
        data = await _search(api_key, query, count, time_range)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.error("You.com API returned HTTP %s", status)
        hint = _STATUS_HINTS.get(status)
        message = f"You.com API error: HTTP {status}"
        if hint:
            message = f"{message} ({hint})"
        return json.dumps({"error": message, "query": query}, ensure_ascii=False), {"deerflow_http_response": {"status_code": status}}
    except Exception as e:
        logger.error("You.com search failed: %s: %s", type(e).__name__, e)
        return json.dumps({"error": str(e), "query": query}, ensure_ascii=False), None

    if not isinstance(data, dict):
        logger.error("You.com returned an unexpected payload type: %s", type(data).__name__)
        return json.dumps({"error": "You.com returned an unexpected response format", "query": query}, ensure_ascii=False), None

    sections = data.get("results")
    if not isinstance(sections, dict):
        sections = {}
    # `count` applies per section, so web + news together can exceed it. Web
    # results lead; the merged list is trimmed back to what the caller asked for.
    results = [r for section in ("web", "news") for r in (sections.get(section) or []) if isinstance(r, dict)]
    if not results and not (include or exclude):
        return json.dumps({"error": "No results found", "query": query}, ensure_ascii=False), None

    # Filter before the combined limit so matching news can replace excluded web hits.
    if results and (include or exclude):
        results = await asyncio.to_thread(_filter_results, results, include, exclude)

    normalized_results = [
        {
            "title": r.get("title", ""),
            "url": safe_public_result_url(r.get("url")),
            "snippet": _snippet(r),
        }
        for r in results[:count]
    ]
    return json.dumps(normalized_results, indent=2, ensure_ascii=False), None
