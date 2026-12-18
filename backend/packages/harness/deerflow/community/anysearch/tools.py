"""Opt-in AnySearch provider for DeerFlow's existing web tools."""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated

import httpx
from langchain.tools import tool
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue

from deerflow.community.fetch_signals import coerce_max_chars, truncate_markdown
from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.search_max_results import coerce_max_results
from deerflow.community.url_safety import (
    safe_public_result_url,
    validate_hosted_fetch_url,
)
from deerflow.config import get_app_config
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)

_API_ROOT = "https://api.anysearch.com"
_DEFAULT_MAX_RESULTS = 5
_MAX_RESULTS = 10
_TIMEOUT_SECONDS = 15.0
_FETCH_TIMEOUT = httpx.Timeout(_TIMEOUT_SECONDS, read=60.0)


def _decode_search_params(value: object) -> object:
    if not isinstance(value, str):
        # Existing programmatic callers may still provide a dictionary.
        return value
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        raise ValueError("params must be a JSON object encoded as a string") from None
    if not isinstance(decoded, dict):
        raise ValueError("params must be a JSON object encoded as a string")
    return decoded


# A JSON string keeps dynamic catalog fields portable across model schemas.
# The validator is field metadata so LangChain's projected tool schema retains
# its input type; REST requests still receive a validated JSON object.
_SearchParams = Annotated[dict[str, JsonValue] | None, BeforeValidator(_decode_search_params, json_schema_input_type=str | None)]


class _SearchArguments(BaseModel):
    """Search the public web with AnySearch.

    Leave tag and params unset for general search. Discover available tags and
    parameter definitions with anysearch_capabilities for targeted search.
    """

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    query: str = Field(description="Search keywords describing the information to find.")
    max_results: int | None = Field(default=None, description="Maximum results, from 1 to 10. Defaults to the configured value or 5.")
    tag: str | None = Field(default=None, description="Optional capability tag returned by AnySearch discovery.")
    params: _SearchParams = Field(
        default=None,
        description=('Optional JSON object encoded as a string, matching the discovered tag\'s parameters. For example: {"topic":"maths","region":""}. Keep required keys; use an empty string only for a known inapplicable value.'),
    )


class _AnySearchError(Exception):
    """A safe tool error, without upstream content or credentials."""


@cache
def _client_name() -> str:
    try:
        installed = version("deerflow-harness")
    except PackageNotFoundError:
        installed = "unknown"
    return f"deerflow/{installed}"


def _read_settings(tool_name: str) -> tuple[str | None, object, str, dict]:
    config = get_app_config()

    def anysearch_config(name: str) -> dict:
        tool_config = config.get_tool_config(name)
        if tool_config is None or not tool_config.use.startswith(f"{__package__}."):
            return {}
        return tool_config.model_extra or {}

    extra = anysearch_config(tool_name)
    if tool_name in {"anysearch_capabilities", "anysearch_batch_search"}:
        # Inherit only from this provider. Another configured search provider's
        # key must never be forwarded to AnySearch.
        search = anysearch_config("web_search")
    else:
        search = {}
    key = resolve_api_key(extra.get("api_key")) or resolve_api_key(search.get("api_key")) or resolve_api_key(os.getenv("ANYSEARCH_API_KEY"))
    count = extra.get("max_results")
    return key, count if count is not None else search.get("max_results"), _client_name(), extra


def _settings(tool_name: str) -> tuple[str | None, object, str]:
    key, count, client_name, _ = _read_settings(tool_name)
    return key, count, client_name


def _fetch_settings() -> tuple[str | None, str, int]:
    key, _, client_name, extra = _read_settings("web_fetch")
    max_chars = coerce_max_chars(extra.get("max_chars"), provider_name="AnySearch", log=logger)
    return key, client_name, max_chars


def _format_error(container: str, value: object) -> _AnySearchError:
    logger.warning("AnySearch returned an unexpected %s type: %s", container, type(value).__name__)
    return _AnySearchError("AnySearch returned an unexpected response format")


@asynccontextmanager
async def _new_client(timeout: float | httpx.Timeout = _TIMEOUT_SECONDS) -> AsyncIterator[httpx.AsyncClient]:
    # TLS setup blocks. Own the worker so cancellation cannot abandon the
    # client it eventually creates before the caller enters its context.
    construction = asyncio.create_task(asyncio.to_thread(httpx.AsyncClient, timeout=timeout))
    try:
        client = await asyncio.shield(construction)
    except asyncio.CancelledError:

        async def close_after_construction() -> None:
            try:
                client = await construction
                await client.aclose()
            except Exception as exc:
                logger.error("AnySearch HTTP client cleanup after cancellation failed (%s)", type(exc).__name__)

        await await_drained(close_after_construction())
        raise

    try:
        yield client
    finally:
        # HTTPX marks the client closed before closing each connection. Own the
        # first close through completion so cancellation cannot abandon sockets.
        await await_drained(client.aclose())


async def _request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    key: str | None,
    client_name: str,
    *,
    payload: dict[str, object] | None = None,
    params: Sequence[tuple[str, str]] | None = None,
) -> dict:
    headers = {"Accept": "application/json", "X-Anysearch-Client": client_name}
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"

    try:
        response = await client.request(method, f"{_API_ROOT}{path}", json=payload, params=params, headers=headers)
        response.raise_for_status()
    except UnicodeEncodeError as exc:
        raise _AnySearchError("AnySearch request contains invalid Unicode") from exc
    except httpx.HTTPStatusError as exc:
        raise _AnySearchError(f"AnySearch API error: HTTP {exc.response.status_code}") from exc
    except httpx.TimeoutException as exc:
        raise _AnySearchError("AnySearch request timed out") from exc
    except httpx.RequestError as exc:
        raise _AnySearchError("Could not reach AnySearch") from exc

    try:
        envelope = response.json()
    except (ValueError, RecursionError) as exc:
        raise _AnySearchError("AnySearch returned invalid JSON") from exc
    if not isinstance(envelope, dict):
        raise _format_error("response", envelope)
    code = envelope.get("code")
    if type(code) is not int:
        raise _format_error("code", code)
    if code != 0:
        raise _AnySearchError(f"AnySearch API error: code {code}")
    data = envelope.get("data")
    if not isinstance(data, dict):
        raise _format_error("data", data)
    return data


def _safe_output(text: str) -> str:
    # Escaped lone surrogates can survive JSON decoding, then break the next
    # model request when its SDK encodes the tool message as UTF-8.
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _search_results(data: dict, *, allow_uncited: bool = False) -> list[dict[str, str]]:
    results = data.get("results")
    if results is None:
        return []
    if not isinstance(results, list):
        raise _format_error("results", results)
    objects = [result for result in results if isinstance(result, dict)]
    if results and not objects:
        raise _format_error("results entry", results[0])

    normalized = []
    for item in objects:
        raw_url = item.get("url")
        url = safe_public_result_url(raw_url)
        title = _string(item.get("title"))
        content = _string(item.get("content"))
        snippet = _string(item.get("snippet")) or content
        if url:
            normalized.append({"title": title, "url": url, "snippet": snippet})
        elif allow_uncited and (raw_url is None or raw_url == "") and snippet.strip():
            # Some vertical results are provider data, not references to web
            # pages. Never promote a malformed or unsafe URL to that result kind.
            provider_data = {"title": title, "snippet": snippet, "source_type": "provider_data"}
            if content and content != snippet:
                provider_data["content"] = content
            normalized.append(provider_data)
    return normalized


def _result_count(max_results: int | None, configured_count: object) -> int:
    requested_count = max_results if max_results is not None else configured_count
    if requested_count is None:
        requested_count = _DEFAULT_MAX_RESULTS
    return min(coerce_max_results(requested_count, provider="AnySearch", logger=logger, default=_DEFAULT_MAX_RESULTS), _MAX_RESULTS)


@tool("web_search", args_schema=_SearchArguments, parse_docstring=True)
async def web_search_tool(query: str, max_results: int | None = None, tag: str | None = None, params: dict[str, JsonValue] | None = None) -> str:
    """Search the public web with AnySearch.

    Leave tag and params unset for general search. Discover available tags and
    parameter definitions with anysearch_capabilities for targeted search.

    Args:
        query: Search keywords describing the information to find.
        max_results: Maximum results, from 1 to 10. Defaults to the configured value or 5.
        tag: Optional capability tag returned by AnySearch discovery.
        params: Optional JSON object encoded as a string, matching the discovered tag's parameters.
    """
    from .advanced import _search

    key, configured_count, client_name = await asyncio.to_thread(_settings, "web_search")
    try:
        async with _new_client() as client:
            results = await _search(client, key, client_name, query, _result_count(max_results, configured_count), tag, params)
    except _AnySearchError as exc:
        return _safe_output(json.dumps({"error": str(exc)}, ensure_ascii=False))
    return _safe_output(json.dumps(results, ensure_ascii=False))


@tool("web_fetch", parse_docstring=True)
async def web_fetch_tool(url: str) -> str:
    """Extract text from a public web page with AnySearch.

    Only fetch exact URLs from the user or web search results. This tool cannot
    read pages that require authentication. Output states when page text is truncated.

    Args:
        url: The absolute HTTP(S) URL to extract.
    """
    if error := validate_hosted_fetch_url(url):
        return error

    key, client_name, max_chars = await asyncio.to_thread(_fetch_settings)
    try:
        async with _new_client(timeout=_FETCH_TIMEOUT) as client:
            data = await _request(client, "POST", "/v1/extract", key, client_name, payload={"url": url})
        title = _string(data.get("title"))
        content = data.get("content")
        if not isinstance(content, str):
            raise _format_error("content", content)
    except _AnySearchError as exc:
        return f"Error: {exc}"
    if not content.strip():
        return "Error: AnySearch found no readable content at that URL"
    content = truncate_markdown(content, max_chars)
    return _safe_output(f"# {title}\n\n{content}" if title else content)
