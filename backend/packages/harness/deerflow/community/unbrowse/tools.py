"""
Web fetch tool powered by Unbrowse.

Unbrowse is a hosted service that turns websites into APIs for agents. This
provider calls its ``unbrowse.scrape`` tool, which returns a page as markdown:
over plain HTTP when that is enough, or through a cloud browser when the page
needs JavaScript to render. Calls go to Unbrowse's MCP endpoint as a single
JSON-RPC ``tools/call`` POST. An API key is required. Get one at
https://unbrowse.ai/app.
"""

import json
import logging
import os
from typing import Self
from urllib.parse import urlsplit, urlunsplit

import httpx
from langchain.tools import tool

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.community.url_safety import validate_hosted_fetch_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

_UNBROWSE_MCP_URL = "https://unbrowse.ai/api/mcp"
_UNBROWSE_SCRAPE_TOOL = "unbrowse.scrape"
_UNBROWSE_TIMEOUT = 90
_UNBROWSE_FETCH_MAX_CHARS = 4096
_UNBROWSE_FINAL_URL_MAX_CHARS = 500
_DEFAULT_RENDER = "auto"
_RENDER_MODES = ("auto", "never", "always")
_api_key_warned: set[str] = set()


class UnbrowseHTTPFailure(str):
    """Keep the client error string contract while carrying the Unbrowse HTTP status."""

    status_code: int

    def __new__(cls, message: str, status_code: int) -> Self:
        failure = super().__new__(cls, message)
        failure.status_code = status_code
        return failure

    def __getnewargs__(self) -> tuple[str, int]:
        return str(self), self.status_code


def _valid_http_status(status: object) -> int | None:
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        return status
    return None


def _provider_failure_artifact(error: str) -> dict | None:
    if isinstance(error, UnbrowseHTTPFailure):
        status = _valid_http_status(error.status_code)
        if status is not None and 400 <= status <= 599:
            return {"deerflow_http_response": {"status_code": status}}
    return None


def _get_api_key(tool_name: str) -> str | None:
    config = get_app_config().get_tool_config(tool_name)
    configured = resolve_api_key(config.model_extra.get("api_key")) if config is not None else None
    return configured or resolve_api_key(os.getenv("UNBROWSE_API_KEY"))


def _resolve_render(value: object) -> str:
    """Return a supported render mode, falling back to the default with a warning."""
    if value is None:
        return _DEFAULT_RENDER
    render = str(value).strip().lower()
    if render in _RENDER_MODES:
        return render
    logger.warning("Ignoring unsupported Unbrowse render %r; using %r (supported: %s)", value, _DEFAULT_RENDER, ", ".join(_RENDER_MODES))
    return _DEFAULT_RENDER


def _missing_key_message(tool_name: str) -> str:
    if tool_name not in _api_key_warned:
        _api_key_warned.add(tool_name)
        logger.warning("Unbrowse API key is not set for '%s'. Set UNBROWSE_API_KEY in your environment or provide api_key in config.yaml. Get a key at https://unbrowse.ai/app", tool_name)
    return "UNBROWSE_API_KEY is not configured"


def _tool_result_text(result: dict) -> str:
    """Join the text blocks of an MCP tool result."""
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content if isinstance(block, dict) and isinstance(block.get("text"), str))


def _call_unbrowse_tool(name: str, api_key: str, arguments: dict) -> tuple[dict | None, str | None]:
    """Call an Unbrowse MCP tool with one JSON-RPC ``tools/call`` request.

    Returns a ``(data, error)`` tuple: on success ``data`` is the tool's JSON
    payload and ``error`` is ``None``; on failure ``data`` is ``None`` and
    ``error`` is a message the caller can hand back to the model.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }

    try:
        with httpx.Client(timeout=_UNBROWSE_TIMEOUT) as client:
            response = client.post(_UNBROWSE_MCP_URL, headers=headers, json=request)
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPStatusError as e:
        logger.error("Unbrowse API returned HTTP %s: %s", e.response.status_code, (e.response.text or "")[:500])
        return None, UnbrowseHTTPFailure(f"Unbrowse API error: HTTP {e.response.status_code}", e.response.status_code)
    except Exception as e:
        logger.error("Unbrowse request failed: %s: %s", type(e).__name__, str(e)[:500])
        return None, str(e)[:500]

    if not isinstance(data, dict):
        logger.error("Unbrowse returned an unexpected payload type: %s", type(data).__name__)
        return None, "Unbrowse returned an unexpected response format"

    rpc_error = data.get("error")
    if rpc_error is not None:
        message = rpc_error.get("message") if isinstance(rpc_error, dict) else None
        message = str(message or rpc_error).strip()[:500]
        logger.error("Unbrowse %s failed: %s", name, message)
        return None, f"Unbrowse error: {message}"

    result = data.get("result")
    if not isinstance(result, dict):
        logger.error("Unbrowse returned an unexpected 'result' payload type: %s", type(result).__name__)
        return None, "Unbrowse returned an unexpected response format"

    text = _tool_result_text(result)
    if result.get("isError"):
        message = text.strip()[:500] or "tool call failed"
        logger.error("Unbrowse %s returned a tool error: %s", name, message)
        return None, f"Unbrowse error: {message}"

    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured, None

    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        logger.error("Unbrowse %s returned non-JSON content", name)
        return None, "Unbrowse returned an unexpected response format"
    if not isinstance(payload, dict):
        logger.error("Unbrowse %s returned an unexpected content type: %s", name, type(payload).__name__)
        return None, "Unbrowse returned an unexpected response format"
    return payload, None


def _clip(value: object, limit: int) -> str:
    """Coerce a result field to text and truncate it. A limit of 0 means no truncation."""
    text = value if isinstance(value, str) else str(value)
    return text if limit <= 0 else text[:limit]


def _strip_url_userinfo(url: str) -> str:
    """Remove URL credentials; omit unparseable HTTP(S) destinations."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return ""
    except ValueError:
        # Never echo raw credentials when parsing the authority fails.
        return ""
    if "@" not in parsed.netloc:
        return url
    return urlunsplit(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]))


@tool("web_fetch", parse_docstring=True, response_format="content_and_artifact")
def web_fetch_tool(url: str) -> tuple[str, dict | None]:
    """Fetch the contents of a web page at a given URL.
    Only fetch EXACT URLs that have been provided directly by the user or have been returned in results from the web_search and web_fetch tools.
    This tool can NOT access content that requires authentication, such as private Google Docs or pages behind login walls.
    Do NOT add www. to URLs that do NOT have them.
    URLs must include the schema: https://example.com is a valid URL while example.com is an invalid URL.

    Args:
        url: The URL to fetch the contents of.
    """
    url_error = validate_hosted_fetch_url(url)
    if url_error:
        return url_error, None

    api_key = _get_api_key("web_fetch")
    if not api_key:
        return f"Error: {_missing_key_message('web_fetch')}", None

    config = get_app_config().get_tool_config("web_fetch")
    config_extra = (config.model_extra or {}) if config is not None else {}
    render = _resolve_render(config_extra.get("render"))

    arguments = {"url": url, "formats": ["markdown"], "render": render}
    data, error = _call_unbrowse_tool(_UNBROWSE_SCRAPE_TOOL, api_key, arguments)
    if error is not None:
        return f"Error: {error}", _provider_failure_artifact(error)

    metadata = data.get("metadata")
    valid_status = _valid_http_status(metadata.get("statusCode") if isinstance(metadata, dict) else None)
    artifact = {"deerflow_http_response": {"status_code": valid_status}} if valid_status is not None else None
    failure = ""
    if valid_status is not None and 400 <= valid_status <= 599:
        failure = f"target page responded with HTTP {valid_status}"
        final_url = data.get("finalUrl")
        if isinstance(final_url, str) and (safe_final_url := _strip_url_userinfo(final_url.strip())):
            failure += f" (final URL: {_clip(safe_final_url, _UNBROWSE_FINAL_URL_MAX_CHARS)})"

    content = _clip(data.get("markdown") or "", _UNBROWSE_FETCH_MAX_CHARS)
    if not content:
        return (f"Error: No content found ({failure})" if failure else "Error: No content found"), artifact

    title = (metadata.get("title") if isinstance(metadata, dict) else None) or "Untitled"
    warning = f"Warning: {failure}.\n\n" if failure else ""
    return f"{warning}# {title}\n\n{content}", artifact
