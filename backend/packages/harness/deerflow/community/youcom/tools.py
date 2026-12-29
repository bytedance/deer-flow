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
_FORMAT_ERROR = "You.com returned an unexpected response format"
_ERROR_ENVELOPE_KEYS = ("detail", "error", "errors", "error_code", "message")


class _YoucomDecodeError(Exception):
    """Raised when a You.com 200 response body cannot be decoded as JSON."""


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


async def _search(api_key: str | None, query: str, count: int) -> object:
    """GET the keyed endpoint when a key is configured, else the keyless one."""
    headers = {"Accept": "application/json", "User-Agent": await _resolve_user_agent()}
    if api_key:
        endpoint = _YOUCOM_SEARCH_ENDPOINT
        headers["X-API-Key"] = api_key
    else:
        endpoint = _YOUCOM_KEYLESS_ENDPOINT

    async with await asyncio.to_thread(httpx.AsyncClient, timeout=_TIMEOUT_S) as client:
        response = await client.get(endpoint, params={"query": query, "count": count}, headers=headers)
    response.raise_for_status()
    try:
        return response.json()
    except ValueError as exc:
        # Covers both JSONDecodeError and non-UTF-8 UnicodeDecodeError (both subclass ValueError).
        raise _YoucomDecodeError from exc


def _filter_results(results: list[dict], include: list[str], exclude: list[str]) -> list[dict]:
    """Matching an internationalized host can load the Punycode codec from disk."""
    return [r for r in results if matches_domain_scope(r.get("url"), include, exclude)]


def _unexpected_format_error(query: str) -> str:
    return json.dumps({"error": _FORMAT_ERROR, "query": query}, ensure_ascii=False)


def _envelope_error(data: dict) -> bool:
    error_key = next((key for key in _ERROR_ENVELOPE_KEYS if data.get(key)), None)
    if error_key is not None:
        logger.error("You.com returned an error envelope (%s)", error_key)
        return True
    return False


def _response_results(data: object) -> list[dict] | None:
    """Return merged web and news result objects, or None when the payload is malformed.

    Missing, null, or empty ``results``, ``web``, or ``news`` containers
    represent an empty search, unless the top-level object carries an explicit
    error envelope field (such as ``detail`` or ``error``). A wrong-typed
    container, an error envelope without usable results, or a non-empty
    section holding no object entries is malformed so a 200-wrapped error
    payload is surfaced as a format error rather than "No results found" —
    matching the containment rule the sibling bundled providers follow.
    Non-object entries in an otherwise valid section list are skipped in order
    and logged by position only.
    """
    if not isinstance(data, dict):
        logger.error("You.com returned an unexpected payload type: %s", type(data).__name__)
        return None
    sections = data.get("results")
    if sections is None:
        return None if _envelope_error(data) else []
    if not isinstance(sections, dict):
        logger.error("You.com returned an unexpected 'results' payload type: %s", type(sections).__name__)
        return None

    # `count` applies per section, so web + news together can exceed it. Web
    # results lead; the caller trims the merged list back to what was requested.
    merged: list[dict] = []
    for section in ("web", "news"):
        raw = sections.get(section)
        if raw is None:
            continue
        if not isinstance(raw, list):
            logger.error("You.com returned an unexpected 'results.%s' payload type: %s", section, type(raw).__name__)
            return None
        usable: list[dict] = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                logger.warning("Skipping malformed You.com result entry at results.%s[%d]", section, index)
                continue
            usable.append(item)
        if raw and not usable:
            logger.error("You.com returned 'results.%s' with no usable result objects", section)
            return None
        merged.extend(usable)
    if not merged and _envelope_error(data):
        return None
    return merged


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
async def web_search_tool(query: str, max_results: int | None = None) -> tuple[str, dict | None]:
    """Search the web for information using You.com.

    Each result carries extracted snippets from the page, not just a meta
    description, so the content is usable without fetching the page.

    Args:
        query: Search keywords describing what you want to find. Be specific for better results.
        max_results: Maximum number of search results to return. If omitted, uses the configured value (default 5). Clamped to 1-100.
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
        data = await _search(api_key, query, count)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.error("You.com API returned HTTP %s", status)
        hint = _STATUS_HINTS.get(status)
        message = f"You.com API error: HTTP {status}"
        if hint:
            message = f"{message} ({hint})"
        return json.dumps({"error": message, "query": query}, ensure_ascii=False), {"deerflow_http_response": {"status_code": status}}
    except _YoucomDecodeError:
        logger.error("You.com returned a non-JSON response")
        return _unexpected_format_error(query), None
    except Exception as e:
        logger.error("You.com search failed: %s: %s", type(e).__name__, e)
        return json.dumps({"error": str(e), "query": query}, ensure_ascii=False), None

    results = _response_results(data)
    if results is None:
        return _unexpected_format_error(query), None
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
