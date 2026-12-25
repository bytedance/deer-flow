"""Async adapter for the Webz.io News Search context endpoint."""

import asyncio
import json
import logging
import os
from datetime import UTC, date, datetime, timedelta
from typing import Literal

import httpx
from langchain.tools import tool

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.search_time_range import SearchTimeRange
from deerflow.community.url_safety import safe_public_result_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)


def _options() -> dict:
    config = get_app_config().get_tool_config("web_search")
    return dict(config.model_extra or {}) if config else {}


def _count(value: object) -> int:
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError("Expected an integer")
        return max(1, min(100, int(value)))
    except (TypeError, ValueError, OverflowError):
        logger.warning("Invalid Webz max_results=%r; using default 5", value)
        return 5


def _normalize(payload: object, count: int) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError("Invalid results")
    results = []
    for index, item in enumerate(payload["results"][:count]):
        try:
            if not isinstance(item, dict) or not isinstance(item.get("article"), dict):
                raise ValueError("Invalid article")
            article = item["article"]
            chunk, metadata = item.get("chunk", {}), item.get("metadata", {})
            if not isinstance(chunk, dict) or not isinstance(metadata, dict):
                raise ValueError("Invalid metadata")
            result = {
                "title": article.get("title", ""),
                "url": article.get("url", ""),
                "content": chunk.get("text") or article.get("summary") or "",
                "published_at": article.get("published_at", ""),
            }
            if any(not isinstance(value, str) for value in result.values()):
                raise ValueError("Invalid article fields")
            result["url"] = safe_public_result_url(result["url"])
        except ValueError:
            logger.warning("Skipping malformed Webz result at index %d", index)
            continue
        results.append({**result, "source": metadata})
    if payload["results"] and not results:
        raise ValueError("No valid articles")
    return results


@tool("web_search", parse_docstring=True, response_format="content_and_artifact")
async def web_search_tool(
    query: str,
    max_results: int | None = None,
    time_range: SearchTimeRange | None = None,
    published_from: str | None = None,
    published_to: str | None = None,
    language: list[str] | None = None,
    country: list[str] | None = None,
    source: list[str] | None = None,
    sentiment: list[Literal["positive", "negative", "neutral"]] | None = None,
    category: list[str] | None = None,
) -> tuple[str, dict | None]:
    """Search recent news with Webz.io and return matching passages and source metadata.

    This provider searches news, not the general web. Date filters do not extend
    the provider's available news coverage.

    Args:
        query: News search query, at most 750 characters and 100 words.
        max_results: Maximum results, clamped to 1-100; uses configuration or 5 when omitted.
        time_range: Optional recency window: day, week, month, or year (UTC).
        published_from: Inclusive lower publication date in YYYY-MM-DD; overrides time_range.
        published_to: Inclusive upper publication date in YYYY-MM-DD.
        language: Optional language names, for example ["english"].
        country: Optional country codes, for example ["US"].
        source: Optional source domains, for example ["cnn.com"].
        sentiment: Optional positive, negative, or neutral sentiments.
        category: Optional news categories.

    Returns:
        JSON containing query, returned_results (the returned page size) and results, or an error.
        The artifact contains the status code for non-2xx responses and is otherwise None.
    """
    query = query.strip()
    if not query or len(query) > 750 or len(query.split()) > 100:
        return json.dumps({"error": "Webz query must contain 1-750 characters and at most 100 words"}), None
    if published_from is None and time_range:
        days = {"day": 1, "week": 7, "month": 30, "year": 365}[time_range]
        published_from = (datetime.now(UTC).date() - timedelta(days=days)).isoformat()
    try:
        for value in (published_from, published_to):
            if value is not None and date.fromisoformat(value).isoformat() != value:
                raise ValueError("Non-canonical date")
        if published_from and published_to and published_from > published_to:
            raise ValueError("Reversed dates")
    except ValueError:
        return json.dumps({"error": "Webz dates must use YYYY-MM-DD with published_from <= published_to"}), None

    # Lazy configuration resolution can read files; keep it off the event loop.
    options = await asyncio.to_thread(_options)
    key = resolve_api_key(options.get("api_key")) or resolve_api_key(os.getenv("WEBZ_API_KEY"))
    if not key:
        return json.dumps({"error": "Webz API key is missing; configure api_key or WEBZ_API_KEY"}), None
    count = _count(max_results if max_results is not None else options.get("max_results", 5))
    body = {"query": query, "k": count}
    filters = {
        name: value
        for name, value in {
            "published_from": published_from,
            "published_to": published_to,
            "language": language,
            "country": country,
            "domain": source,
            "sentiment": sentiment,
            "category": category,
        }.items()
        if value is not None
    }
    if filters:
        body["filters"] = filters
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, timeout=30.0, follow_redirects=False) as client:
            response = await client.post(
                "https://api.webz.io/api/news/context",
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                json=body,
            )
            response.raise_for_status()
            results = _normalize(response.json(), count)
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        return json.dumps({"error": f"Webz request failed (HTTP {status_code})"}), {"deerflow_http_response": {"status_code": status_code}}
    except httpx.TimeoutException:
        return json.dumps({"error": "Webz request timed out"}), None
    except httpx.RequestError:
        return json.dumps({"error": "Webz request failed"}), None
    except ValueError:
        logger.warning("Webz returned an unexpected response")
        return json.dumps({"error": "Webz returned an unexpected response"}), None
    return json.dumps({"query": query, "returned_results": len(results), "results": results}, ensure_ascii=False), None
