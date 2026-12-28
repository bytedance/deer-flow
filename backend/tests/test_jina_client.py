"""Tests for JinaClient async crawl method."""

import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

import deerflow.community.jina_ai.jina_client as jina_client_module
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message
from deerflow.community.jina_ai import tools as jina_tools
from deerflow.community.jina_ai.jina_client import JinaClient
from deerflow.community.jina_ai.tools import (
    _coerce_bool,
    _coerce_proxy,
    _coerce_timeout,
    web_fetch_tool,
)


@pytest.fixture
def jina_client():
    return JinaClient()


@pytest.mark.anyio
async def test_crawl_success(jina_client, monkeypatch):
    """Test successful crawl returns response text."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="<html><body>Hello</body></html>", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result == "<html><body>Hello</body></html>"


@pytest.mark.anyio
@pytest.mark.parametrize("max_retries", [0, 1])
async def test_crawl_follows_jina_api_redirect(jina_client, monkeypatch, max_retries):
    """A redirected Jina API endpoint should still return fetched content."""
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.read()) == {"url": "https://example.com"}
        requests.append(request)
        if request.url.path == "/":
            return httpx.Response(307, headers={"Location": "https://r.jina.ai/reader"})
        return httpx.Response(200, text="Fetched page")

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=transport, **kwargs))

    result = await jina_client.crawl("https://example.com", max_retries=max_retries)

    assert result == "Fetched page"
    assert [request.url.path for request in requests] == ["/", "/reader"]
    assert all(request.method == "POST" for request in requests)


@pytest.mark.anyio
@pytest.mark.parametrize("max_retries", [0, 1])
async def test_crawl_strips_api_key_on_cross_host_redirect(jina_client, monkeypatch, max_retries):
    """A redirected host must not receive the Jina bearer credential."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.read()) == {"url": "https://example.com"}
        requests.append(request)
        if request.url.host == "r.jina.ai":
            return httpx.Response(307, headers={"Location": "https://redirect.example/final"})
        return httpx.Response(200, text="Fetched page")

    original_client = httpx.AsyncClient
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=transport, **kwargs))
    monkeypatch.setenv("JINA_API_KEY", "test-key")

    result = await jina_client.crawl("https://example.com", max_retries=max_retries)

    assert result == "Fetched page"
    assert [request.url.host for request in requests] == ["r.jina.ai", "redirect.example"]
    assert [request.method for request in requests] == ["POST", "POST"]
    assert requests[0].headers["Authorization"] == "Bearer test-key"
    assert "Authorization" not in requests[1].headers


@pytest.mark.anyio
async def test_crawl_non_200_status(jina_client, monkeypatch):
    """Test that non-200 status returns error message."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(429, text="Rate limited", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "429" in result


@pytest.mark.anyio
async def test_crawl_empty_response(jina_client, monkeypatch):
    """Test that empty response returns error message."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "empty" in result.lower()


@pytest.mark.anyio
async def test_crawl_whitespace_only_response(jina_client, monkeypatch):
    """Test that whitespace-only response returns error message."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="   \n  ", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "empty" in result.lower()


@pytest.mark.anyio
async def test_crawl_network_error(jina_client, monkeypatch):
    """Test that network errors are handled gracefully."""

    async def mock_post(self, url, **kwargs):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "failed" in result.lower()


@pytest.mark.anyio
async def test_crawl_transient_failure_logs_without_traceback(jina_client, monkeypatch, caplog):
    """Transient network failures must log at WARNING without a traceback and include the exception type."""

    # Keep the missing-key warning independent of test order and shard placement.
    monkeypatch.setenv("JINA_API_KEY", "test-key")

    async def mock_post(self, url, **kwargs):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.jina_ai.jina_client"):
        result = await jina_client.crawl("https://example.com")

    jina_records = [r for r in caplog.records if r.name == "deerflow.community.jina_ai.jina_client" and r.levelno >= logging.WARNING]
    assert len(jina_records) == 1, f"expected exactly one log record, got {len(jina_records)}"
    record = jina_records[0]
    assert record.levelno == logging.WARNING, f"expected WARNING, got {record.levelname}"
    assert record.exc_info is None, "transient failures must not attach a traceback"
    assert "ConnectTimeout" in record.getMessage()
    assert result.startswith("Error:")
    assert "ConnectTimeout" in result


@pytest.mark.anyio
async def test_crawl_passes_headers(jina_client, monkeypatch):
    """Test that correct headers are sent."""
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    await jina_client.crawl("https://example.com", return_format="markdown", timeout=30)
    assert captured_headers["X-Return-Format"] == "markdown"
    assert captured_headers["X-Timeout"] == "30"


@pytest.mark.anyio
async def test_crawl_passes_proxy_to_httpx_client(jina_client, monkeypatch):
    """Explicit proxy config should be passed to httpx.AsyncClient."""
    captured_client_kwargs = {}

    class MockAsyncClient:
        def __init__(self, **kwargs):
            captured_client_kwargs.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, **kwargs):
            return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    result = await jina_client.crawl("https://example.com", proxy="http://127.0.0.1:7890")

    assert result == "ok"
    assert captured_client_kwargs["proxy"] == "http://127.0.0.1:7890"
    assert captured_client_kwargs["trust_env"] is True
    assert captured_client_kwargs["follow_redirects"] is True


@pytest.mark.anyio
async def test_crawl_can_disable_trust_env(jina_client, monkeypatch):
    """Callers can disable environment proxy lookup for deterministic networking."""
    captured_client_kwargs = {}

    class MockAsyncClient:
        def __init__(self, **kwargs):
            captured_client_kwargs.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, **kwargs):
            return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    result = await jina_client.crawl("https://example.com", trust_env=False)

    assert result == "ok"
    assert captured_client_kwargs == {"trust_env": False, "follow_redirects": True}


@pytest.mark.anyio
async def test_crawl_includes_api_key_when_set(jina_client, monkeypatch):
    """Test that Authorization header is set when JINA_API_KEY is available."""
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.setenv("JINA_API_KEY", "test-key-123")
    await jina_client.crawl("https://example.com")
    assert captured_headers["Authorization"] == "Bearer test-key-123"


@pytest.mark.anyio
async def test_crawl_uses_the_anonymous_tier_when_env_holds_the_template_placeholder(jina_client, monkeypatch):
    """A fresh ``make config`` leaves ``JINA_API_KEY=your-jina-api-key``; sending it makes every fetch a 401."""
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.setenv("JINA_API_KEY", "your-jina-api-key")
    assert await jina_client.crawl("https://example.com") == "ok"
    assert "Authorization" not in captured_headers


@pytest.mark.anyio
async def test_crawl_warns_once_when_api_key_missing(jina_client, monkeypatch, caplog):
    """Test that the missing API key warning is logged only once."""
    jina_client_module._api_key_warned = False

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.delenv("JINA_API_KEY", raising=False)

    with caplog.at_level(logging.WARNING, logger="deerflow.community.jina_ai.jina_client"):
        await jina_client.crawl("https://example.com")
        await jina_client.crawl("https://example.com")

    warning_count = sum(1 for record in caplog.records if "Jina API key is not set" in record.message)
    assert warning_count == 1


@pytest.mark.anyio
async def test_crawl_no_auth_header_without_api_key(jina_client, monkeypatch):
    """Test that no Authorization header is set when JINA_API_KEY is not available."""
    jina_client_module._api_key_warned = False
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    await jina_client.crawl("https://example.com")
    assert "Authorization" not in captured_headers


@pytest.mark.anyio
async def test_web_fetch_screens_target_before_post(monkeypatch, caplog):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content)["url"])
        return httpx.Response(200, text="<html><body><p>Public article.</p></body></html>")

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(jina_client_module, "httpx", SimpleNamespace(AsyncClient=client))
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: pytest.fail("Hosted fetch must leave DNS to the provider"))
    monkeypatch.setenv("JINA_API_KEY", "synthetic-test-key")
    caplog.set_level(logging.DEBUG, logger="deerflow.community.jina_ai")

    result = await web_fetch_tool.ainvoke({"url": "https://jina-test-marker.localhost/article"})
    assert requests == []
    assert result.startswith("Error:")
    assert "jina-test-marker" not in result
    assert "jina-test-marker" not in caplog.text

    url = "https://reader.example.com/articles/a%2Fb?view=full&tag=a%20b"
    assert "Public article." in await web_fetch_tool.ainvoke({"url": url})
    assert requests == [url]


@pytest.mark.anyio
async def test_web_fetch_tool_returns_error_on_crawl_failure(monkeypatch):
    """Test that web_fetch_tool short-circuits and returns the error string when crawl fails."""

    async def mock_crawl(self, url, **kwargs):
        return "Error: Jina API returned status 429: Rate limited"

    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = None
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    result = await web_fetch_tool.ainvoke("https://example.com")
    assert result.startswith("Error:")
    assert "429" in result


@pytest.fixture
def install_jina_fetch_transport(monkeypatch):
    def install(handle, **options):
        local_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs),
            ConnectError=httpx.ConnectError,
            ConnectTimeout=httpx.ConnectTimeout,
        )
        monkeypatch.setattr(jina_client_module, "httpx", local_httpx)
        monkeypatch.delenv("JINA_API_KEY", raising=False)
        config = SimpleNamespace(model_extra={"max_retries": 2, **options})
        monkeypatch.setattr(jina_tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))

    return install


@pytest.mark.anyio
@pytest.mark.parametrize("body", ["undefined", "undefined is a JavaScript primitive."])
async def test_web_fetch_reader_envelope(install_jina_fetch_transport, body):
    url = "https://example.com/report.pdf"
    envelope = f"Title: report.pdf\n\nURL Source: {url}\n\nPublished Time: Thu, 19 Mar 2026 08:18:06 GMT\n\nMarkdown Content:\n{body}\n"
    install_jina_fetch_transport(lambda _: httpx.Response(200, text=envelope))
    result = await web_fetch_tool.ainvoke(url)
    if body == "undefined":
        assert result == "Error: Jina API returned empty response"
    else:
        assert body in result


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("http_status", "body", "expected_status", "expected_category"),
    [
        (401, '{"code":401,"status":40103,"name":"AuthenticationRequiredError"}', "error", "auth"),
        (429, "Rate limited", "error", "rate_limited"),
        (200, "<html><body><p>401 AuthenticationRequiredError explained</p></body></html>", "success", None),
    ],
)
async def test_web_fetch_tool_preserves_jina_http_failure_status(install_jina_fetch_transport, http_status, body, expected_status, expected_category):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(http_status, text=body)

    install_jina_fetch_transport(handle)
    url = "https://example.com"
    message = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "fetch-1", "args": {"url": url}})
    assert len(requests) == 1
    assert str(requests[0].url) == "https://r.jina.ai/"
    meta = normalize_tool_message(message).additional_kwargs[TOOL_META_KEY]
    assert (meta["status"], meta["error_type"]) == (expected_status, expected_category)
    if expected_status == "error":
        assert message.artifact["deerflow_http_response"]["status_code"] == http_status
    if http_status == 401:
        assert "JINA_API_KEY" in message.content
        assert message.content == await web_fetch_tool.ainvoke({"url": url})
    if http_status == 200:
        assert message.artifact is None
        assert "401 AuthenticationRequiredError explained" in message.content


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "category"), [(200, "unknown"), (401, "auth")])
async def test_tool_response_limit_retains_http_status(install_jina_fetch_transport, status, category):
    class OversizedResponse(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"provider-body:" + b"x" * 256
            pytest.fail("web_fetch continued reading after reaching the response limit")

        async def aclose(self):
            self.closed = True

    stream = OversizedResponse()
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, stream=stream)

    install_jina_fetch_transport(handle, max_response_bytes=256)
    message = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "fetch-1", "args": {"url": "https://example.com"}})

    assert stream.closed and len(requests) == 1
    assert message.content.startswith("Error: Jina API response exceeds max_response_bytes (256)")
    assert "provider-body" not in message.content
    meta = normalize_tool_message(message).additional_kwargs[TOOL_META_KEY]
    assert (meta["status"], meta["error_type"]) == ("error", category)
    assert message.artifact["deerflow_http_response"]["status_code"] == status
    assert ("JINA_API_KEY" in message.content) == (status == 401)


@pytest.mark.anyio
async def test_web_fetch_tool_returns_markdown_on_success(monkeypatch):
    """Test that web_fetch_tool returns extracted markdown on successful crawl."""

    async def mock_crawl(self, url, **kwargs):
        return "<html><body><p>Hello world</p></body></html>"

    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = None
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    result = await web_fetch_tool.ainvoke("https://example.com")
    assert "Hello world" in result
    assert not result.startswith("Error:")


@pytest.mark.anyio
async def test_web_fetch_tool_forwards_proxy_and_trust_env(monkeypatch):
    """web_fetch tool config should be forwarded to JinaClient.crawl."""
    captured_crawl_kwargs = {}

    async def mock_crawl(self, url, **kwargs):
        captured_crawl_kwargs.update(kwargs)
        return "<html><body><p>Hello world</p></body></html>"

    mock_config = MagicMock()
    mock_tool_config = MagicMock()
    mock_tool_config.model_extra = {
        "timeout": "20",
        "proxy": "http://host.docker.internal:7890",
        "trust_env": "false",
    }
    mock_config.get_tool_config.return_value = mock_tool_config
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)

    result = await web_fetch_tool.ainvoke("https://example.com")

    assert "Hello world" in result
    assert captured_crawl_kwargs == {
        "return_format": "html",
        "timeout": 20,
        "proxy": "http://host.docker.internal:7890",
        "trust_env": False,
    }


@pytest.mark.anyio
async def test_web_fetch_tool_ignores_empty_proxy(monkeypatch):
    """Empty proxy values from unresolved env vars should not be passed to httpx."""
    captured_crawl_kwargs = {}

    async def mock_crawl(self, url, **kwargs):
        captured_crawl_kwargs.update(kwargs)
        return "<html><body><p>Hello world</p></body></html>"

    mock_config = MagicMock()
    mock_tool_config = MagicMock()
    mock_tool_config.model_extra = {"proxy": "   ", "trust_env": True}
    mock_config.get_tool_config.return_value = mock_tool_config
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)

    result = await web_fetch_tool.ainvoke("https://example.com")

    assert "Hello world" in result
    assert captured_crawl_kwargs["proxy"] is None
    assert captured_crawl_kwargs["trust_env"] is True


@pytest.mark.anyio
async def test_web_fetch_tool_offloads_extraction_to_thread(monkeypatch):
    """Test that readability extraction is offloaded via asyncio.to_thread to avoid blocking the event loop."""
    import asyncio

    async def mock_crawl(self, url, **kwargs):
        return "<html><body><p>threaded</p></body></html>"

    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = None
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)

    to_thread_called = False
    original_to_thread = asyncio.to_thread

    async def tracking_to_thread(func, *args, **kwargs):
        nonlocal to_thread_called
        to_thread_called = True
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("deerflow.community.jina_ai.tools.asyncio.to_thread", tracking_to_thread)
    result = await web_fetch_tool.ainvoke("https://example.com")
    assert to_thread_called, "extract_article must be called via asyncio.to_thread to avoid blocking the event loop"
    assert "threaded" in result


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (True, False, True),
        (False, True, False),
        ("true", False, True),
        ("YES", False, True),
        (" on ", False, True),
        ("1", False, True),
        ("false", True, False),
        ("No", True, False),
        ("off", True, False),
        ("0", True, False),
        ("maybe", True, True),
        ("maybe", False, False),
        (None, True, True),
        (123, False, False),
    ],
)
def test_coerce_bool(value, default, expected):
    """_coerce_bool normalizes booleans, known strings, and falls back to the default."""
    assert _coerce_bool(value, default) is expected


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (30, 10, 30),
        ("45", 10, 45),
        ("not-a-number", 10, 10),
        (True, 10, 10),
        (False, 10, 10),
        (None, 10, 10),
        (1.5, 10, 10),
    ],
)
def test_coerce_timeout(value, default, expected):
    """_coerce_timeout accepts ints and numeric strings, rejecting bools and junk."""
    assert _coerce_timeout(value, default) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("  http://proxy:8080  ", "http://proxy:8080"),
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
    ],
)
def test_coerce_proxy(value, expected):
    """_coerce_proxy trims strings and treats empty/non-string values as None."""
    assert _coerce_proxy(value) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_chars_cfg", "expected_cap"),
    [
        (None, 4096),
        (6000, 6000),
        ("6000", 6000),
        pytest.param("６０００", 6000, id="fullwidth-decimal"),
        (0, 4096),
        (True, 4096),
        pytest.param("²", 4096, id="nondecimal-digit"),
    ],
)
async def test_web_fetch_tool_truncates_to_max_chars_consistently(install_jina_fetch_transport, monkeypatch, max_chars_cfg, expected_cap):
    """Jina web_fetch shares Crawl4AI's max_chars parsing (including Unicode decimals) and truncation note."""
    body = "Sentence for cap regression test. " * 260  # > 8000 chars
    html = f"<html><body><article><p>{body}</p></article></body></html>"
    monkeypatch.setattr("deerflow.utils.readability._readability_js_available", lambda: False)
    extras = {} if max_chars_cfg is None else {"max_chars": max_chars_cfg}
    install_jina_fetch_transport(lambda request: httpx.Response(200, text=html, request=request), **extras)

    message = await web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "fetch-cap", "args": {"url": "https://example.com/long"}})
    assert f"[web_fetch: truncated to the first {expected_cap} of " in message.content
    assert message.artifact["deerflow_fetch_signals"]["retained_chars"] == expected_cap
