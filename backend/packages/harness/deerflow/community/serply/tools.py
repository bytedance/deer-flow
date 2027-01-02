"""
Web search tool powered by the Serply API.

Serply returns live Google results as JSON. One API key covers the regular
web SERP plus the Google News and Google Scholar verticals, so a research run
can be pointed at recent coverage or at papers by switching ``vertical`` in
config.yaml. An API key is required. Sign up at https://serply.io and see
https://serply.io/docs for the endpoint reference.
"""

import html
import json
import logging
import os
import re

import httpx
from langchain.tools import tool

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.search_filters import domain_list, matches_domain_scope
from deerflow.community.search_max_results import coerce_max_results
from deerflow.community.url_safety import safe_public_result_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

_SERPLY_BASE_URL = "https://api.serply.io/v1"
_DEFAULT_MAX_RESULTS = 5
# Serply accepts ``num`` values from 1 to 100 per request.
_SERPLY_MAX_RESULTS = 100
_DEFAULT_VERTICAL = "search"
# vertical -> (URL path segment, response key that holds the result rows)
_VERTICALS: dict[str, tuple[str, str]] = {
    "search": ("search", "results"),
    "news": ("news", "entries"),
    "scholar": ("scholar", "articles"),
}
# Optional request parameters that are passed through from config.yaml as-is.
_PASSTHROUGH_PARAMS = ("gl", "hl")
_TAG_RE = re.compile(r"<[^>]+>")
_api_key_warned: set[str] = set()


def _get_api_key(tool_name: str = "web_search") -> str | None:
    config = get_app_config().get_tool_config(tool_name)
    configured = resolve_api_key((config.model_extra or {}).get("api_key")) if config is not None else None
    return configured or resolve_api_key(os.getenv("SERPLY_API_KEY"))


def _count_for_request(value: object) -> int:
    """Coerce ``max_results`` via the shared owner, then mirror Serply's clamp.

    ``deerflow.community.search_max_results.coerce_max_results`` owns what
    "invalid" means (booleans, non-integral floats and ``OverflowError`` all
    fall back to the default); the 1-100 cap stays here because clamping
    policy is deliberately per-provider.
    """
    return min(
        coerce_max_results(value, provider="Serply", logger=logger, default=_DEFAULT_MAX_RESULTS),
        _SERPLY_MAX_RESULTS,
    )


def _coerce_vertical(value: object) -> str:
    if value is None:
        return _DEFAULT_VERTICAL
    if isinstance(value, str) and value.strip().lower() in _VERTICALS:
        return value.strip().lower()
    logger.warning("Invalid Serply vertical=%r; using %r (one of %s)", value, _DEFAULT_VERTICAL, sorted(_VERTICALS))
    return _DEFAULT_VERTICAL


def _clean_query(query: str, *, max_length: int = 500) -> str:
    query = query.strip()
    if len(query) > max_length:
        query = query[:max_length]
    return query


def _clean_text(value: object) -> str:
    """Flatten a Serply text field to plain text (news summaries arrive as HTML)."""
    if not isinstance(value, str):
        return ""
    return html.unescape(_TAG_RE.sub("", value)).strip()


def _missing_key_error(query: str, tool_name: str) -> str:
    if tool_name not in _api_key_warned:
        _api_key_warned.add(tool_name)
        logger.warning(
            "Serply API key is not set for '%s'. Set SERPLY_API_KEY in your environment or provide api_key in config.yaml. Sign up at https://serply.io",
            tool_name,
        )
    return json.dumps({"error": "SERPLY_API_KEY is not configured", "query": query}, ensure_ascii=False)


def _unexpected_format_error(query: str) -> str:
    return json.dumps({"error": "Serply returned an unexpected response format", "query": query}, ensure_ascii=False)


def _response_rows(data: dict, rows_key: str, query: str) -> tuple[list[dict], str | None]:
    """Return the object rows of a Serply vertical container, or a format error.

    A missing or null container is an empty search. A container that is not a
    list, or a non-empty list holding no objects, is malformed: the caller
    reports the provider's format error rather than "No results found", which
    would tell the agent the query legitimately matched nothing — the
    containment rule the sibling providers already apply (brave, groundroute,
    tavily, sofya). Non-object entries in an otherwise valid list are skipped
    in order so the valid rows survive.
    """
    rows = data.get(rows_key)
    if rows is None:
        return [], None
    if not isinstance(rows, list):
        logger.error("Serply returned unexpected '%s' payload type: %s", rows_key, type(rows).__name__)
        return [], _unexpected_format_error(query)
    usable = [row for row in rows if isinstance(row, dict)]
    if rows and not usable:
        logger.error("Serply returned '%s' with no usable result objects", rows_key)
        return [], _unexpected_format_error(query)
    return usable, None


def _serply_get(path: str, api_key: str, query: str, params: dict[str, object]) -> tuple[dict | None, str | None, dict[str, dict[str, int]] | None]:
    """Send a GET request to a Serply endpoint.

    Returns a ``(data, error_json, artifact)`` tuple: on success ``data`` is the parsed
    JSON response and ``error_json`` is ``None``; on failure ``data`` is ``None``
    and ``error_json`` is a serialized structured error ready to return.
    Only HTTP 4xx and 5xx responses carry a status artifact.
    """
    headers = {
        "X-Api-Key": api_key,
        "Accept": "application/json",
        "User-Agent": "deerflow",
    }
    try:
        with httpx.Client(timeout=30) as client:
            response = client.get(f"{_SERPLY_BASE_URL}/{path}/", headers=headers, params=params)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            logger.error("Serply returned an unexpected payload type: %s", type(data).__name__)
            return None, _unexpected_format_error(query), None
        return data, None, None
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code
        logger.error("Serply API returned HTTP %s", status_code)
        artifact = {"deerflow_http_response": {"status_code": status_code}} if 400 <= status_code <= 599 else None
        return None, json.dumps({"error": f"Serply API error: HTTP {status_code}", "query": query}, ensure_ascii=False), artifact
    except Exception as e:
        logger.error("Serply request failed: %s: %s", type(e).__name__, str(e)[:500])
        return None, json.dumps({"error": str(e)[:500], "query": query}, ensure_ascii=False), None


def _normalize_row(vertical: str, row: dict, *, domain_scope: tuple[list[str], list[str]] | None = None) -> dict:
    """Map one Serply row onto the common ``title``/``url``/``content`` shape.

    News and Scholar rows carry a few extra fields worth surfacing to the model.
    """
    result = {"title": row.get("title", ""), "url": safe_public_result_url(row.get("link"))}
    if vertical == "news":
        result["content"] = _clean_text(row.get("summary"))
        result["published"] = row.get("published", "")
        source = row.get("source") if isinstance(row.get("source"), dict) else {}
        result["source"] = source.get("title", "")
    elif vertical == "scholar":
        result["content"] = row.get("description", "")
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        authors = author.get("authors") if isinstance(author.get("authors"), list) else []
        result["authors"] = [a.get("name", "") for a in authors if isinstance(a, dict)]
        extras = row.get("extras") if isinstance(row.get("extras"), dict) else {}
        citations = extras.get("citations") if isinstance(extras.get("citations"), dict) else {}
        result["cited_by"] = citations.get("count", 0)
        doc = row.get("doc") if isinstance(row.get("doc"), dict) else {}
        pdf_link = doc.get("link")
        if domain_scope is not None and not matches_domain_scope(pdf_link, *domain_scope):
            pdf_link = None
        result["pdf_url"] = safe_public_result_url(pdf_link)
    else:
        result["content"] = row.get("description", "")
    return result


@tool("web_search", parse_docstring=True, response_format="content_and_artifact")
def web_search_tool(query: str, max_results: int = 5) -> tuple[str, dict[str, dict[str, int]] | None]:
    """Search the web for information using Google Search via Serply.

    Args:
        query: Search keywords describing what you want to find. Be specific for better results.
        max_results: Maximum number of search results to return. Default is 5, capped at 100.

    Returns:
        JSON content and an HTTP status artifact for 4xx or 5xx responses, otherwise None for the artifact.
    """
    config = get_app_config().get_tool_config("web_search")
    extra = (config.model_extra or {}) if config is not None else {}
    if "max_results" in extra:
        max_results = extra["max_results"]
    max_results = _count_for_request(max_results)
    vertical = _coerce_vertical(extra.get("vertical"))
    query = _clean_query(query)

    try:
        include = domain_list(extra, "include_domains")
        exclude = domain_list(extra, "exclude_domains")
    except ValueError as exc:
        logger.error("Invalid Serply domain filters: %s", exc)
        return json.dumps({"error": str(exc), "query": query}, ensure_ascii=False), None

    api_key = _get_api_key("web_search")
    if not api_key:
        return _missing_key_error(query, "web_search"), None

    path, rows_key = _VERTICALS[vertical]
    params: dict[str, object] = {"q": query, "num": max_results}
    for key in _PASSTHROUGH_PARAMS:
        if key in extra:
            params[key] = extra[key]

    data, error_json, artifact = _serply_get(path, api_key, query, params)
    if error_json is not None:
        return error_json, artifact

    rows, error_json = _response_rows(data, rows_key, query)
    if error_json is not None:
        return error_json, None

    # Match raw links before safe_public_result_url strips surrounding whitespace.
    domain_scope = (include, exclude) if include or exclude else None
    if domain_scope is not None:
        rows = [row for row in rows if matches_domain_scope(row.get("link"), *domain_scope)]
    elif not rows:
        return json.dumps({"error": "No results found", "query": query}, ensure_ascii=False), None

    # The news feed ignores ``num`` server-side, so the cap is also applied here.
    normalized_results = [_normalize_row(vertical, row, domain_scope=domain_scope) for row in rows[:max_results]]

    output = {
        "query": query,
        "total_results": len(normalized_results),
        "results": normalized_results,
    }
    return json.dumps(output, indent=2, ensure_ascii=False), None
