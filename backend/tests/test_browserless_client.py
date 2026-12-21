"""Tests for Browserless community tools."""

import ipaddress
import json
import logging
from copy import deepcopy
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import httpx
import pytest

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_result
from deerflow.community.browserless import browserless_client, tools
from deerflow.community.browserless.browserless_client import BrowserlessClient, BrowserlessFetchResult, BrowserlessHTTPFailure, BrowserlessScreenshotResult


class AsyncMock(MagicMock):
    """Mock that supports async call."""

    async def __call__(self, *args, **kwargs):
        return super().__call__(*args, **kwargs)


def test_http_failure_requires_status_and_preserves_it_when_copied():
    with pytest.raises(TypeError):
        BrowserlessHTTPFailure("upstream error")
    failure = BrowserlessHTTPFailure("upstream error", 429)
    assert failure == "upstream error"
    assert deepcopy(failure).status_code == 429


def test_web_fetch_tool_declares_content_and_artifact_return_contract():
    assert tools.web_fetch_tool.response_format == "content_and_artifact"


@pytest.mark.asyncio
async def test_direct_web_fetch_call_returns_content_and_artifact(monkeypatch):
    client = MagicMock()
    client.fetch_html_with_status = AsyncMock(
        return_value=BrowserlessFetchResult(
            html="<html><body>page</body></html>",
            target_status_code="200",
            target_status="OK",
        )
    )
    monkeypatch.setattr(tools, "_get_tool_config", lambda *_args: {"base_url": "https://browserless.invalid"})
    monkeypatch.setattr(tools, "_get_browserless_client", lambda *_args: client)
    monkeypatch.setattr(tools, "validate_public_http_url", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tools, "_validate_backend_base_url", lambda *_args: None)
    monkeypatch.setattr(tools._readability_extractor, "extract_article", lambda *_args, **_kwargs: SimpleNamespace(to_markdown=lambda: "page content"))

    result = await tools.web_fetch_tool.coroutine(url="https://example.com")

    assert result == ("page content", {"deerflow_http_response": {"status_code": 200}})


@pytest.mark.asyncio
class TestBrowserlessClient:
    """Tests for the BrowserlessClient class."""

    async def test_fetch_html_success(self):
        """fetch_html returns the rendered HTML as a plain string on success.

        Regression guard for the fetch_html() public string contract:
        BrowserlessClient is re-exported from deerflow.community.browserless.__all__,
        so harness consumers that call string methods, compare the result, or pass
        it directly to a parser must keep getting a str back. Status-aware callers
        (e.g. web_fetch_tool) use fetch_html_with_status() instead - see
        test_fetch_html_with_status_surfaces_target_status_headers below.
        """
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "<html><body>Page content</body></html>"
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.fetch_html("https://example.com")

            assert isinstance(result, str)
            assert result == "<html><body>Page content</body></html>"
            call_kwargs = mock_ctx.post.call_args.kwargs
            assert call_kwargs["json"]["url"] == "https://example.com"
            assert "waitUntil" not in call_kwargs["json"]
            assert "gotoTimeout" not in call_kwargs["json"]
            assert "bestAttempt" not in call_kwargs["json"]

    async def test_fetch_html_returns_plain_string_even_when_target_page_errored(self):
        """fetch_html stays a plain string even when the target page itself errored.

        Browserless returns HTTP 200 for the render request itself even when the
        target page responded with a 404 (or an anti-bot block page). Before this
        fix, a successful fetch_html() call started returning a BrowserlessFetchResult
        object instead of a string in exactly this case, breaking existing callers
        (.lower(), string concatenation, parsers expecting str) even though their
        fetch technically succeeded. fetch_html() must keep unwrapping to the plain
        HTML string regardless of the target status; only fetch_html_with_status()
        exposes the richer result.
        """
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "<html><body>Access Denied</body></html>"
            mock_resp.headers = {
                "X-Response-Code": "404",
                "X-Response-Status": "Not Found",
            }
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.fetch_html("https://example.com/blocked")

            assert isinstance(result, str)
            assert result == "<html><body>Access Denied</body></html>"

    async def test_fetch_html_with_status_surfaces_target_status_headers(self):
        """fetch_html_with_status carries the target page's real status headers on the result.

        Browserless returns HTTP 200 for the render request itself even when the
        target page responded with a 404 (or an anti-bot block page), so status-aware
        callers need the X-Response-Code/X-Response-Status headers to tell the two
        apart. This richer result is opt-in via fetch_html_with_status(); plain
        fetch_html() stays a str (see test_fetch_html_success above).
        """
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "<html><body>Access Denied</body></html>"
            mock_resp.headers = {
                "X-Response-Code": "404",
                "X-Response-Status": "Not Found",
            }
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.fetch_html_with_status("https://example.com/blocked")

            assert isinstance(result, BrowserlessFetchResult)
            assert result.html == "<html><body>Access Denied</body></html>"
            assert result.target_status_code == "404"
            assert result.target_status == "Not Found"

    async def test_fetch_html_empty_response(self):
        """fetch_html returns error for empty response."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "   "
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.fetch_html("https://example.com")
            assert result == "Error: Browserless returned empty response"

    async def test_fetch_html_http_error(self):
        """fetch_html returns error for non-200 status."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 500
            mock_resp.text = "Internal error"
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.fetch_html("https://example.com")
            assert "Error: Browserless HTTP 500" in result

    async def test_fetch_html_timeout(self):
        """fetch_html returns timeout error."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx
            import httpx

            mock_ctx.post = AsyncMock(side_effect=httpx.TimeoutException("Timed out"))

            client = BrowserlessClient(base_url="http://browserless:3000", timeout_s=10)
            result = await client.fetch_html("https://example.com")
            assert "timed out" in result.lower() or "timeout" in result.lower()

    async def test_fetch_html_with_token(self):
        """fetch_html sends the token as a query parameter, never in the body."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "<html>OK</html>"
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000", token="my-token")
            await client.fetch_html("https://example.com")

            call = mock_ctx.post.call_args
            assert call.kwargs["params"] == {"token": "my-token"}
            assert "token" not in call.kwargs["json"]

    async def test_fetch_html_with_wait_for_selector(self):
        """fetch_html sends waitForSelector when selector is set."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "<html>OK</html>"
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            await client.fetch_html("https://example.com", wait_for_selector="article")

            payload = mock_ctx.post.call_args.kwargs["json"]
            assert payload["waitForSelector"]["selector"] == "article"

    async def test_fetch_html_with_reject_params(self):
        """fetch_html sends reject params when set."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "<html>OK</html>"
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            await client.fetch_html(
                "https://example.com",
                reject_resource_types=["image"],
                reject_request_pattern=[r"\.css$"],
            )

            payload = mock_ctx.post.call_args.kwargs["json"]
            assert payload["rejectResourceTypes"] == ["image"]
            assert payload["rejectRequestPattern"] == [r"\.css$"]

    async def test_capture_screenshot_success(self):
        """capture_screenshot posts to /screenshot and returns image bytes."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.content = b"\x89PNG\r\n\x1a\nimage"
            mock_resp.text = "<binary>"
            mock_resp.headers = {
                "Content-Type": "image/png",
                "X-Response-Code": "200",
                "X-Response-Status": "OK",
                "X-Response-URL": "https://example.com/final",
            }
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000", token="secret-token")
            result = await client.capture_screenshot(
                "https://example.com",
                full_page=True,
                output_format="png",
                viewport={"width": 1280, "height": 720},
                wait_for_selector="main",
                wait_for_selector_timeout_ms=3000,
                wait_for_timeout_ms=500,
                best_attempt=True,
            )

            assert isinstance(result, BrowserlessScreenshotResult)
            assert result.content == b"\x89PNG\r\n\x1a\nimage"
            assert result.content_type == "image/png"
            assert result.target_status_code == "200"
            assert result.target_status == "OK"
            assert result.final_url == "https://example.com/final"

            call = mock_ctx.post.call_args
            assert call.args == ("http://browserless:3000/screenshot",)
            payload = call.kwargs["json"]
            assert payload["url"] == "https://example.com"
            assert payload["options"] == {
                "fullPage": True,
                "type": "png",
            }
            assert call.kwargs["params"] == {"token": "secret-token"}
            assert payload["viewport"] == {"width": 1280, "height": 720}
            assert payload["waitForSelector"] == {"selector": "main", "timeout": 3000}
            assert payload["waitForTimeout"] == 500
            assert payload["bestAttempt"] is True

    async def test_capture_screenshot_http_error(self):
        """capture_screenshot returns a bounded error on non-200 responses."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 500
            mock_resp.text = "Internal browserless error"
            mock_resp.headers = {}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.capture_screenshot("https://example.com")

        assert isinstance(result, str)
        assert "Error: Browserless HTTP 500" in result
        assert "Internal browserless error" in result

    async def test_capture_screenshot_empty_response(self):
        """capture_screenshot returns a clear error for empty binary content."""
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.content = b""
            mock_resp.text = ""
            mock_resp.headers = {"Content-Type": "image/png"}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = BrowserlessClient(base_url="http://browserless:3000")
            result = await client.capture_screenshot("https://example.com")

        assert result == "Error: Browserless returned empty screenshot response"


def _browserless_transport(server_token: str | None) -> httpx.MockTransport:
    """Stand-in for a Browserless server's request gate.

    Browserless authenticates from the ``token`` query parameter or an
    ``Authorization`` header only, before it reads the body, and its body
    schemas reject unknown keys such as ``token``.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if server_token is not None:
            bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if server_token not in (request.url.params.get("token"), bearer):
                return httpx.Response(401, text="Bad or missing authentication.")
        if "token" in json.loads(request.content):
            return httpx.Response(400, text="POST Body validation failed: must NOT have additional properties")
        if request.url.path == "/screenshot":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"Content-Type": "image/png"})
        return httpx.Response(200, text="<html><body>OK</body></html>")

    return httpx.MockTransport(handler)


async def _fetch(client: BrowserlessClient):
    return await client.fetch_html_with_status("https://example.com")


async def _capture(client: BrowserlessClient):
    return await client.capture_screenshot("https://example.com")


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_fetch, _capture], ids=["fetch", "capture"])
@pytest.mark.parametrize("server_token", ["secret-token", None], ids=["server-requires-token", "server-without-token"])
async def test_configured_token_passes_browserless_request_gate(call, server_token) -> None:
    transport = _browserless_transport(server_token)
    real_client = httpx.AsyncClient

    def client_with_transport(**kwargs):
        return real_client(transport=transport, **kwargs)

    with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient", side_effect=client_with_transport):
        result = await call(BrowserlessClient(base_url="http://browserless:3000", token="secret-token"))

    assert not isinstance(result, str), result


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_fetch, _capture], ids=["fetch", "capture"])
async def test_http_error_redacts_raw_and_encoded_token_before_truncation(call) -> None:
    """Non-200 bodies echoing the request URL or token must be redacted before slicing."""
    token = "bl_tok+secret/42="
    encoded = quote(token, safe="")

    def handler(request: httpx.Request) -> httpx.Response:
        # Echo both the encoded query parameter and raw token, then pad from
        # len(prefix) so the final token straddles the 200-char cutoff
        # (starts before index 200 and ends after it).
        prefix = f"Upstream rejected {request.url} (raw={token}) "
        padding = "x" * (200 - len(prefix) - 6)
        body = f"{prefix}{padding}{token}"
        final_start = len(prefix) + len(padding)
        assert final_start < 200 < final_start + len(token)
        return httpx.Response(502, text=body)

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def client_with_transport(**kwargs):
        return real_client(transport=transport, **kwargs)

    with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient", side_effect=client_with_transport):
        result = await call(BrowserlessClient(base_url="http://browserless:3000", token=token))

    assert isinstance(result, str)
    assert result.startswith("Error: Browserless HTTP 502:")
    assert token not in result
    assert encoded not in result
    assert "bl_tok" not in result
    assert result.count("[REDACTED]") == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_fetch, _capture], ids=["fetch", "capture"])
async def test_response_status_headers_are_validated_and_redacted_for_logs_and_results(call, caplog) -> None:
    """X-Response-Code is validated and X-Response-Status is redacted before logging or returning."""
    token = "bl_tok+secret/42="
    encoded = quote(token, safe="")

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {
            "X-Response-Code": " 403 ",
            "X-Response-Status": f"Forbidden for {request.url} (raw={token})",
        }
        if request.url.path == "/screenshot":
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\n",
                headers={"Content-Type": "image/png", **headers},
            )
        return httpx.Response(200, text="<html><body>Blocked</body></html>", headers=headers)

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def client_with_transport(**kwargs):
        return real_client(transport=transport, **kwargs)

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.browserless.browserless_client"):
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient", side_effect=client_with_transport):
            result = await call(BrowserlessClient(base_url="http://browserless:3000", token=token))

    assert not isinstance(result, str)
    assert result.target_status_code == "403"
    assert token not in result.target_status
    assert encoded not in result.target_status
    assert "[REDACTED]" in result.target_status
    warning = tools._target_status_warning(result)
    assert "403" in warning
    assert token not in warning
    assert encoded not in warning
    assert token not in caplog.text
    assert encoded not in caplog.text
    assert "[REDACTED]" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_fetch, _capture], ids=["fetch", "capture"])
@pytest.mark.parametrize("bad_code", ["500 bl_tok+secret/42=", "999", "not-a-code"])
@pytest.mark.parametrize("http_status", [200, 502])
async def test_invalid_response_code_header_is_dropped_before_logging_and_returning(call, bad_code, http_status, caplog) -> None:
    """Non-HTTP-status X-Response-Code values never reach debug logs or returned results."""
    token = "bl_tok+secret/42="

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {
            "X-Response-Code": bad_code,
            "X-Response-Status": f"Upstream failed ({token})",
        }
        if http_status != 200:
            return httpx.Response(http_status, text="gateway failure", headers=headers)
        if request.url.path == "/screenshot":
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\n",
                headers={"Content-Type": "image/png", **headers},
            )
        return httpx.Response(200, text="<html><body>OK</body></html>", headers=headers)

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def client_with_transport(**kwargs):
        return real_client(transport=transport, **kwargs)

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.browserless.browserless_client"):
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient", side_effect=client_with_transport):
            result = await call(BrowserlessClient(base_url="http://browserless:3000", token=token))

    assert token not in caplog.text
    assert bad_code not in caplog.text
    if http_status == 200:
        assert not isinstance(result, str)
        assert result.target_status_code == ""
        assert token not in result.target_status
        assert "[REDACTED]" in result.target_status
    else:
        assert isinstance(result, str)
        assert token not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_fetch, _capture], ids=["fetch", "capture"])
@pytest.mark.parametrize("error_kind", ["request_error", "unexpected_error"])
async def test_client_errors_redact_token_in_result_and_logs(call, error_kind, caplog) -> None:
    """Transport and unexpected failures must scrub raw and encoded tokens from returns and logs."""
    token = "bl_tok+secret/42="
    encoded = quote(token, safe="")

    def handler(request: httpx.Request) -> httpx.Response:
        if error_kind == "request_error":
            raise httpx.ConnectError(f"Failed connecting to {request.url}", request=request)
        raise RuntimeError(f"Proxy error for {request.url} ({token})")

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def client_with_transport(**kwargs):
        return real_client(transport=transport, **kwargs)

    with caplog.at_level(logging.ERROR, logger="deerflow.community.browserless.browserless_client"):
        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient", side_effect=client_with_transport):
            result = await call(BrowserlessClient(base_url="http://browserless:3000", token=token))

    assert isinstance(result, str)
    assert token not in result
    assert encoded not in result
    assert "[REDACTED]" in result
    assert token not in caplog.text
    assert encoded not in caplog.text
    assert "[REDACTED]" in caplog.text


@pytest.mark.asyncio
async def test_tools_redact_token_in_outer_error_handlers(caplog, tmp_path) -> None:
    """Outer tool catch-alls scrub the configured Browserless token from logs and messages."""
    token = "bl_tok+secret/42="
    encoded = quote(token, safe="")
    client = BrowserlessClient(base_url="https://production-sfo.browserless.io", token=token)

    with (
        patch("deerflow.community.browserless.tools._get_tool_config", return_value={"base_url": "https://production-sfo.browserless.io", "token": token}),
        patch("deerflow.community.browserless.tools._resolve_host_addresses", return_value=[ipaddress.ip_address("93.184.216.34")]),
        patch("deerflow.community.browserless.tools._validate_backend_base_url", return_value=None),
        patch("deerflow.community.browserless.tools._get_browserless_client", return_value=client),
        caplog.at_level(logging.ERROR, logger="deerflow.community.browserless.tools"),
    ):
        with patch.object(client, "fetch_html_with_status", side_effect=RuntimeError(f"boom {token} {encoded}")):
            fetch_result, artifact = await tools.web_fetch_tool.coroutine(url="https://example.com")
        assert artifact is None
        assert token not in fetch_result
        assert encoded not in fetch_result
        assert "[REDACTED]" in fetch_result

        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(tmp_path)}})
        with patch.object(client, "capture_screenshot", side_effect=RuntimeError(f"boom {token} {encoded}")):
            capture_cmd = await tools.web_capture_tool.coroutine(runtime=runtime, url="https://example.com", tool_call_id="tc-1")
        capture_text = capture_cmd.update["messages"][0].content
        assert token not in capture_text
        assert encoded not in capture_text
        assert "[REDACTED]" in capture_text

    assert token not in caplog.text
    assert encoded not in caplog.text
    assert "[REDACTED]" in caplog.text


@pytest.mark.asyncio
class TestBrowserlessTools:
    """Tests for the Browserless tool functions."""

    @pytest.fixture(autouse=True)
    def _resolve_example_com(self):
        """Keep tool tests offline while preserving URL-safety validation."""
        with patch(
            "deerflow.community.browserless.tools._resolve_host_addresses",
            return_value=[ipaddress.ip_address("93.184.216.34")],
        ):
            yield

    @pytest.fixture(autouse=True)
    def _backend_isolation_confirmed(self):
        """Assume the delegated backend's egress is isolated for these tests.

        These tests exercise fetch/capture behavior, not backend isolation; the
        fail-closed backend guard is covered in TestBrowserlessBackendIsolation.
        """
        with patch("deerflow.community.browserless.tools._validate_backend_base_url", return_value=None):
            yield

    @pytest.mark.parametrize("name", ["web_fetch", "web_capture"])
    @pytest.mark.parametrize(("status", "category"), [(401, "auth"), (429, "rate_limited"), (503, "transient")])
    async def test_browserless_http_failure_keeps_provider_status(self, monkeypatch, tmp_path, name, status, category):
        def respond(request):
            return httpx.Response(status, headers={"X-Response-Code": "404"}, text="upstream error")

        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
        monkeypatch.setattr(browserless_client, "httpx", SimpleNamespace(AsyncClient=client))
        monkeypatch.setattr(tools, "_get_tool_config", lambda _: {"token": ""})
        url = "https://example.com"
        if name == "web_fetch":
            result = await tools.web_fetch_tool.ainvoke({"name": name, "args": {"url": url}, "id": "tc-1", "type": "tool_call"})
        else:
            runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(tmp_path)}})
            result = await tools.web_capture_tool.coroutine(runtime=runtime, url=url, tool_call_id="tc-1")
            assert "artifacts" not in result.update

        normalize_tool_result(result, tool_call_id="tc-1")
        message = result if name == "web_fetch" else result.update["messages"][0]
        assert message.content == f"Error: Browserless HTTP {status}: upstream error"
        meta = message.additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == ("error", category)
        assert message.artifact == {"deerflow_http_response": {"status_code": status}}

    async def test_get_browserless_client_uses_env_token_fallback(self):
        """Browserless tools use BROWSERLESS_TOKEN when config omits token."""
        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {"base_url": "https://production-sfo.browserless.io"}
            with patch.dict("os.environ", {"BROWSERLESS_TOKEN": "env-token"}, clear=True):
                client = tools._get_browserless_client("web_capture")

        assert client.token == "env-token"

    def _client_with_config(self, cfg: dict):
        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = cfg
            with patch.dict("os.environ", {}, clear=True):
                return tools._get_browserless_client("web_capture")

    async def test_timeout_s_config_key_is_honored(self):
        """The documented `timeout_s` key keeps working (back-compat)."""
        assert self._client_with_config({"timeout_s": 45}).timeout_s == 45.0

    async def test_timeout_config_key_is_honored(self):
        """`timeout` is accepted too: it is what crawl4ai and jina_ai read.

        Copying that spelling across providers previously produced a silently
        ignored key and the 30s default.
        """
        assert self._client_with_config({"timeout": 45}).timeout_s == 45.0

    async def test_timeout_s_wins_when_both_keys_are_present(self):
        """`timeout_s` is this provider's documented key, so it takes precedence."""
        assert self._client_with_config({"timeout_s": 45, "timeout": 10}).timeout_s == 45.0

    async def test_invalid_timeout_falls_back_to_default(self):
        """A non-numeric timeout must not crash tool construction."""
        assert self._client_with_config({"timeout_s": "not-a-number"}).timeout_s == 30.0

    async def test_boolean_timeout_falls_back_to_default(self):
        """YAML `timeout_s: off` parses as False; 0.0 would time out every request."""
        assert self._client_with_config({"timeout_s": False}).timeout_s == 30.0

    @pytest.mark.parametrize(
        "value",
        [
            0,
            0.0,
            -1,
            -0.5,
            float("inf"),
            float("-inf"),
            float("nan"),
            "0",
            "-1",
            "inf",
            "-inf",
            "nan",
            "1e400",
            pytest.param(10**400, id="int-overflow"),
        ],
    )
    async def test_unusable_timeout_falls_back_to_default(self, value):
        """A value `httpx` cannot use as a deadline must never reach it.

        Measured with httpx 0.28.1 against a backend that accepts the connection
        and then never answers: `0` and the negatives fail every fetch with
        `ConnectTimeout`, `nan` raises `ValueError: deadline must not be NaN`,
        and `inf` leaves the request without a deadline so it never completes.
        Either way a healthy Browserless backend looks broken.
        """
        assert self._client_with_config({"timeout_s": value}).timeout_s == 30.0

    @pytest.mark.parametrize("value", [1, 0.001, 45, 12.5, "1", "45", "12.5", pytest.param(1e308, id="large-finite")])
    async def test_usable_timeout_is_kept(self, value):
        """Preserve positive finite timeout values without an upper limit."""
        assert self._client_with_config({"timeout_s": value}).timeout_s == float(value)

    async def test_unusable_timeout_warns(self, caplog):
        """Swapping in the default silently would hide the operator's typo."""
        with caplog.at_level("WARNING", logger="deerflow.community.browserless.tools"):
            assert self._client_with_config({"timeout_s": 0}).timeout_s == 30.0
        assert "invalid timeout 0" in caplog.text

    async def test_env_token_is_stripped(self):
        """A token read from a file keeps its trailing newline.

        ``resolve_api_key`` is the shared credential rule for search and fetch
        providers; without it the raw value becomes the auth query parameter and
        every Browserless request fails authentication.
        """
        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {"base_url": "https://production-sfo.browserless.io"}
            with patch.dict("os.environ", {"BROWSERLESS_TOKEN": "  env-token\r\n"}, clear=True):
                client = tools._get_browserless_client("web_capture")

        assert client.token == "env-token"

    async def test_config_token_is_stripped(self):
        assert self._client_with_config({"token": " cfg-token\n"}).token == "cfg-token"

    async def test_blank_config_token_does_not_fall_back_to_env(self):
        """An explicit blank token opts the tool out of the environment token.

        A self-hosted capture endpoint sets ``token: ""`` so it receives no
        authentication; falling back to BROWSERLESS_TOKEN would send the cloud
        credential to it.
        """
        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {"token": ""}
            with patch.dict("os.environ", {"BROWSERLESS_TOKEN": "env-token"}, clear=True):
                client = tools._get_browserless_client("web_capture")

        assert client.token == ""

    async def test_null_config_token_does_not_fall_back_to_env(self):
        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {"token": None}
            with patch.dict("os.environ", {"BROWSERLESS_TOKEN": "env-token"}, clear=True):
                client = tools._get_browserless_client("web_capture")

        assert client.token == ""

    async def test_whitespace_only_token_sends_no_auth_parameter(self):
        assert self._client_with_config({"token": "\r\n"}).token == ""

    async def test_capture_query_omits_token_when_config_opts_out(self):
        """The outgoing capture request must not carry the environment token."""
        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {"token": ""}
            with patch.dict("os.environ", {"BROWSERLESS_TOKEN": "cloud-token"}, clear=True):
                client = tools._get_browserless_client("web_capture")

        with patch("deerflow.community.browserless.browserless_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.content = b"\x89PNG\r\n\x1a\nimage"
            mock_resp.text = "<binary>"
            mock_resp.headers = {"Content-Type": "image/png"}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            await client.capture_screenshot("https://example.com")

        assert mock_ctx.post.call_args.kwargs["params"] is None

    async def _fetch_kwargs_with_config(self, cfg: dict) -> dict:
        """Invoke web_fetch_tool against ``cfg`` and return the kwargs it sent."""
        with (
            patch("deerflow.community.browserless.tools._get_browserless_client") as mock_get_client,
            patch("deerflow.community.browserless.tools._get_tool_config", return_value=cfg),
        ):
            mock_client = MagicMock()
            mock_client.fetch_html_with_status = AsyncMock(
                return_value=BrowserlessFetchResult(
                    html="<html><body><p>ok</p></body></html>",
                    target_status_code="200",
                    target_status="OK",
                )
            )
            mock_get_client.return_value = mock_client
            await tools.web_fetch_tool.ainvoke("https://example.com")
            return mock_client.fetch_html_with_status.call_args.kwargs

    async def test_web_fetch_tool_reads_reject_lists_from_config(self):
        """`reject_resource_types` / `reject_request_pattern` reach the client.

        web_fetch_tool declared both and passed them to the client, but only ever
        assigned ``None``: the client supports them (and is tested for it) while
        nothing in the tool ever read them from config, so the provider's
        resource blocking was unreachable.
        """
        kwargs = await self._fetch_kwargs_with_config(
            {
                "reject_resource_types": ["image", "media"],
                "reject_request_pattern": [r"\.css$"],
            }
        )

        assert kwargs["reject_resource_types"] == ["image", "media"]
        assert kwargs["reject_request_pattern"] == [r"\.css$"]

    async def test_web_fetch_tool_accepts_comma_separated_reject_lists(self):
        """A comma-separated string is accepted too, since YAML makes it natural."""
        kwargs = await self._fetch_kwargs_with_config({"reject_resource_types": "image, media"})

        assert kwargs["reject_resource_types"] == ["image", "media"]

    async def test_web_fetch_tool_omits_reject_params_when_unset(self):
        """An unset key stays ``None`` so the parameter is left out of the payload."""
        kwargs = await self._fetch_kwargs_with_config({})

        assert kwargs["reject_resource_types"] is None
        assert kwargs["reject_request_pattern"] is None

    async def test_web_fetch_tool_ignores_unusable_reject_values(self):
        """A scalar or empty value yields ``None`` instead of an unusable payload."""
        kwargs = await self._fetch_kwargs_with_config({"reject_resource_types": 5, "reject_request_pattern": []})

        assert kwargs["reject_resource_types"] is None
        assert kwargs["reject_request_pattern"] is None

    async def test_web_fetch_tool_ignores_non_string_reject_list_items(self):
        """Non-string list items stay out of the Browserless payload."""
        kwargs = await self._fetch_kwargs_with_config(
            {
                "reject_resource_types": ["image", 5, "", " media "],
                "reject_request_pattern": [False],
            }
        )

        assert kwargs["reject_resource_types"] == ["image", "media"]
        assert kwargs["reject_request_pattern"] is None

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_error(self, mock_get_client):
        """A plain error string carries no HTTP evidence, even if it quotes a status."""
        mock_client = MagicMock()
        error = "Error: Browserless HTTP 429: quoted text"
        mock_client.fetch_html_with_status = AsyncMock(return_value=error)
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke({"name": "web_fetch", "args": {"url": "https://example.com"}, "id": "tc-1", "type": "tool_call"})

        assert result.content == error
        assert result.artifact is None

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_exception(self, mock_get_client):
        """web_fetch_tool returns error when client raises exception."""
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(side_effect=Exception("Unexpected error"))
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert result.startswith("Error:")

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_rejects_metadata_ip(self, mock_get_client):
        """web_fetch_tool blocks the cloud-metadata link-local endpoint."""
        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("http://169.254.169.254/latest/meta-data/")

        assert "private, loopback, or metadata" in result
        mock_get_client.assert_not_called()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_rejects_dns_resolving_to_private(self, mock_get_client):
        """web_fetch_tool blocks hostnames that resolve to internal IPs."""
        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("10.0.0.5")],
            ):
                result = await tools.web_fetch_tool.ainvoke("https://internal.example.com/")

        assert "private, loopback, or metadata" in result
        mock_get_client.assert_not_called()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_allows_private_when_opted_in(self, mock_get_client):
        """web_fetch_tool allows internal targets only when explicitly configured."""
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><article><p>internal</p></article></body></html>",
                target_status_code="200",
                target_status="OK",
            )
        )
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value={"allow_private_addresses": True}):
            result = await tools.web_fetch_tool.ainvoke("http://10.0.0.5/dashboard")

        assert "Error:" not in result
        mock_client.fetch_html_with_status.assert_called_once()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_warns_on_target_error_status(self, mock_get_client):
        """web_fetch_tool surfaces a warning when the fetched page itself errored.

        Mirrors test_web_capture_tool_warns_on_target_error_status below:
        Browserless returns HTTP 200 for the render request even when the target
        page is a 404 or an anti-bot block page, so fetch_html_with_status's
        target-status headers must produce the same visible warning
        web_capture_tool already gives via _target_status_warning.
        """
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><article><h1>Not Found</h1><p>The page does not exist.</p></article></body></html>",
                target_status_code="404",
                target_status="Not Found",
            )
        )
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com/missing")

        assert "Error:" not in result
        assert "warning: target page responded 404 Not Found" in result

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_no_warning_for_normal_target_status(self, mock_get_client):
        """web_fetch_tool does not warn when the target page responded normally.

        Regression guard: a legitimate 200-target-page fetch must be unaffected
        by the target-status warning added for error/blocked pages.
        """
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><article><h1>Title</h1><p>Content</p></article></body></html>",
                target_status_code="200",
                target_status="OK",
            )
        )
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com/article")

        assert "Content" in result
        assert "Error:" not in result
        assert "warning:" not in result

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_reads_wait_timeouts_like_web_capture(self, mock_get_client):
        """web_fetch_tool resolves both wait timeouts with the tolerant int coercion.

        web_capture_tool reads ``wait_for_timeout_ms`` and
        ``wait_for_selector_timeout_ms`` through ``_as_int``, so a loosely typed
        value falls back to the default instead of raising. web_fetch_tool used a
        bare ``int()`` for the first key and never read the second, so a typo'd
        value made every fetch return "invalid literal for int()" and a slow
        selector could not be given more than the hardcoded 5000 ms.
        """
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><article><h1>Title</h1></article></body></html>",
                target_status_code="200",
                target_status="OK",
            )
        )
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {
                "wait_for_timeout_ms": "2500",  # quoted number: parsed, not rejected
                "wait_for_selector": "article",
                "wait_for_selector_timeout_ms": 9000,
            }
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                result = await tools.web_fetch_tool.ainvoke("https://example.com/article")

        assert "Error:" not in result
        kwargs = mock_client.fetch_html_with_status.call_args.kwargs
        assert kwargs["wait_for_timeout_ms"] == 2500
        assert kwargs["wait_for_selector_timeout_ms"] == 9000

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_bad_wait_timeout_falls_back_to_default(self, mock_get_client):
        """A non-numeric wait timeout must not fail the whole fetch."""
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><article><h1>Title</h1></article></body></html>",
                target_status_code="200",
                target_status="OK",
            )
        )
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.return_value = {"wait_for_timeout_ms": "2s"}
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                result = await tools.web_fetch_tool.ainvoke("https://example.com/article")

        assert "Error:" not in result
        kwargs = mock_client.fetch_html_with_status.call_args.kwargs
        assert kwargs["wait_for_timeout_ms"] == 0
        assert kwargs["wait_for_selector_timeout_ms"] == 5000

    async def test_web_fetch_and_web_capture_tools_agree_on_target_error_warning(self, tmp_path):
        """web_fetch_tool and web_capture_tool surface the identical warning for identical target-error headers.

        Both tools sit on top of the same Browserless target-status headers
        (X-Response-Code / X-Response-Status). Before this fix, only
        web_capture_tool (via capture_screenshot + _target_status_warning)
        surfaced them; web_fetch_tool (via fetch_html_with_status) silently
        returned the blocked page's raw content with no indication anything was
        wrong. This drives both real tool functions with the same headers and
        asserts they now agree.
        """
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        fetch_client = MagicMock()
        fetch_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><article><h1>Blocked</h1><p>Access denied.</p></article></body></html>",
                target_status_code="404",
                target_status="Not Found",
            )
        )

        capture_client = MagicMock()
        capture_client.capture_screenshot = AsyncMock(
            return_value=BrowserlessScreenshotResult(
                content=b"\x89PNG\r\n\x1a\nimage",
                content_type="image/png",
                target_status_code="404",
                target_status="Not Found",
                final_url="https://example.com/missing",
            )
        )

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch("deerflow.community.browserless.tools._get_browserless_client", return_value=fetch_client):
                fetch_result = await tools.web_fetch_tool.ainvoke("https://example.com/missing")

            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                with patch("deerflow.community.browserless.tools._get_browserless_client", return_value=capture_client):
                    capture_command = await tools.web_capture_tool.coroutine(
                        runtime=runtime,
                        url="https://example.com/missing",
                        tool_call_id="tool-1",
                    )

        capture_message = capture_command.update["messages"][0].content

        assert "warning: target page responded 404 Not Found" in fetch_result
        assert "warning: target page responded 404 Not Found" in capture_message

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_capture_tool_writes_artifact(self, mock_get_client, tmp_path):
        """web_capture_tool writes screenshots into thread outputs and presents the artifact."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        mock_client = MagicMock()
        mock_client.capture_screenshot = AsyncMock(
            return_value=BrowserlessScreenshotResult(
                content=b"\x89PNG\r\n\x1a\nimage",
                content_type="image/png",
                target_status_code="200",
                target_status="OK",
                final_url="https://example.com/final",
            )
        )
        mock_get_client.return_value = mock_client

        with patch("deerflow.community.browserless.tools._get_tool_config") as mock_cfg:
            mock_cfg.side_effect = lambda name: {
                "web_capture": {
                    "full_page": False,
                    "output_format": "png",
                    "viewport_width": 1024,
                    "viewport_height": 768,
                    "wait_for_selector": "main",
                    "wait_for_selector_timeout_ms": 4000,
                    "wait_for_timeout_ms": 250,
                    "best_attempt": True,
                }
            }.get(name)

            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                result = await tools.web_capture_tool.coroutine(
                    runtime=runtime,
                    url="https://example.com/dashboard",
                    tool_call_id="tool-1",
                    filename="Dashboard Capture.png",
                )

        artifact_path = result.update["artifacts"][0]
        assert artifact_path == "/mnt/user-data/outputs/Dashboard_Capture.png"
        written = outputs_dir / "Dashboard_Capture.png"
        assert written.read_bytes() == b"\x89PNG\r\n\x1a\nimage"
        assert result.update["messages"][0].content == "Captured screenshot: /mnt/user-data/outputs/Dashboard_Capture.png"
        mock_cfg.assert_any_call("web_capture")
        mock_client.capture_screenshot.assert_called_once_with(
            url="https://example.com/dashboard",
            full_page=False,
            output_format="png",
            quality=None,
            viewport={"width": 1024, "height": 768},
            wait_for_selector="main",
            wait_for_selector_timeout_ms=4000,
            wait_for_timeout_ms=250,
            best_attempt=True,
        )

    async def test_web_capture_tool_rejects_non_http_url(self, tmp_path):
        """web_capture_tool only accepts explicit http(s) URLs."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch("deerflow.community.browserless.tools._get_browserless_client") as mock_get_client:
                result = await tools.web_capture_tool.coroutine(
                    runtime=runtime,
                    url="file:///etc/passwd",
                    tool_call_id="tool-1",
                )

        assert "Only http:// and https:// URLs are supported" in result.update["messages"][0].content
        assert "artifacts" not in result.update
        mock_get_client.assert_not_called()
        assert list(outputs_dir.iterdir()) == []

    async def test_web_capture_tool_rejects_loopback_url(self, tmp_path):
        """web_capture_tool blocks loopback/localhost targets to prevent SSRF."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch("deerflow.community.browserless.tools._get_browserless_client") as mock_get_client:
                result = await tools.web_capture_tool.coroutine(
                    runtime=runtime,
                    url="http://localhost:8080/admin",
                    tool_call_id="tool-1",
                )

        assert "private or loopback" in result.update["messages"][0].content
        assert "artifacts" not in result.update
        mock_get_client.assert_not_called()
        assert list(outputs_dir.iterdir()) == []

    async def test_web_capture_tool_rejects_metadata_ip(self, tmp_path):
        """web_capture_tool blocks the cloud-metadata link-local endpoint."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch("deerflow.community.browserless.tools._get_browserless_client") as mock_get_client:
                result = await tools.web_capture_tool.coroutine(
                    runtime=runtime,
                    url="http://169.254.169.254/latest/meta-data/",
                    tool_call_id="tool-1",
                )

        assert "private, loopback, or metadata" in result.update["messages"][0].content
        assert "artifacts" not in result.update
        mock_get_client.assert_not_called()

    async def test_web_capture_tool_rejects_dns_resolving_to_private(self, tmp_path):
        """web_capture_tool blocks a public hostname that resolves to an internal IP."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("10.0.0.5")],
            ):
                with patch("deerflow.community.browserless.tools._get_browserless_client") as mock_get_client:
                    result = await tools.web_capture_tool.coroutine(
                        runtime=runtime,
                        url="https://internal.example.com/",
                        tool_call_id="tool-1",
                    )

        assert "private, loopback, or metadata" in result.update["messages"][0].content
        assert "artifacts" not in result.update
        mock_get_client.assert_not_called()

    async def test_web_capture_tool_allows_private_when_opted_in(self, tmp_path):
        """web_capture_tool honors allow_private_addresses for internal targets."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        mock_client = MagicMock()
        mock_client.capture_screenshot = AsyncMock(
            return_value=BrowserlessScreenshotResult(
                content=b"\x89PNG\r\n\x1a\nimage",
                content_type="image/png",
                target_status_code="200",
                target_status="OK",
                final_url="http://10.0.0.5/final",
            )
        )

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value={"allow_private_addresses": True}):
            with patch("deerflow.community.browserless.tools._get_browserless_client", return_value=mock_client):
                result = await tools.web_capture_tool.coroutine(
                    runtime=runtime,
                    url="http://10.0.0.5/dashboard",
                    tool_call_id="tool-1",
                )

        assert result.update["artifacts"][0].startswith("/mnt/user-data/outputs/")
        assert (outputs_dir / result.update["artifacts"][0].split("/")[-1]).read_bytes() == b"\x89PNG\r\n\x1a\nimage"
        mock_client.capture_screenshot.assert_called_once()

    async def test_web_capture_tool_warns_on_target_error_status(self, tmp_path):
        """web_capture_tool surfaces a warning when the captured page itself errored."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        mock_client = MagicMock()
        mock_client.capture_screenshot = AsyncMock(
            return_value=BrowserlessScreenshotResult(
                content=b"\x89PNG\r\n\x1a\nimage",
                content_type="image/png",
                target_status_code="404",
                target_status="Not Found",
                final_url="https://example.com/missing",
            )
        )

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                with patch("deerflow.community.browserless.tools._get_browserless_client", return_value=mock_client):
                    result = await tools.web_capture_tool.coroutine(
                        runtime=runtime,
                        url="https://example.com/missing",
                        tool_call_id="tool-1",
                    )

        message = result.update["messages"][0].content
        assert "warning: target page responded 404 Not Found" in message
        assert result.update["artifacts"]

    async def test_web_capture_tool_dedupes_existing_filename(self, tmp_path):
        """web_capture_tool appends a suffix instead of overwriting an existing capture."""
        outputs_dir = tmp_path / "outputs"
        outputs_dir.mkdir()
        (outputs_dir / "report.png").write_bytes(b"existing")
        runtime = SimpleNamespace(state={"thread_data": {"outputs_path": str(outputs_dir)}})

        mock_client = MagicMock()
        mock_client.capture_screenshot = AsyncMock(
            return_value=BrowserlessScreenshotResult(
                content=b"\x89PNG\r\n\x1a\nnew",
                content_type="image/png",
                target_status_code="200",
                target_status="OK",
                final_url="https://example.com/",
            )
        )

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                with patch("deerflow.community.browserless.tools._get_browserless_client", return_value=mock_client):
                    result = await tools.web_capture_tool.coroutine(
                        runtime=runtime,
                        url="https://example.com/",
                        tool_call_id="tool-1",
                        filename="report.png",
                    )

        assert result.update["artifacts"] == ["/mnt/user-data/outputs/report-1.png"]
        assert (outputs_dir / "report.png").read_bytes() == b"existing"
        assert (outputs_dir / "report-1.png").read_bytes() == b"\x89PNG\r\n\x1a\nnew"

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_capture_tool_missing_outputs_path_returns_error(self, mock_get_client):
        """web_capture_tool requires ThreadDataMiddleware outputs_path."""
        runtime = SimpleNamespace(state={"thread_data": {}})

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            with patch(
                "deerflow.community.browserless.tools._resolve_host_addresses",
                return_value=[ipaddress.ip_address("93.184.216.34")],
            ):
                result = await tools.web_capture_tool.coroutine(
                    runtime=runtime,
                    url="https://example.com",
                    tool_call_id="tool-1",
                )

        assert "Thread outputs path is not available" in result.update["messages"][0].content
        assert "artifacts" not in result.update
        mock_get_client.assert_not_called()


@pytest.mark.asyncio
class TestBrowserlessBackendIsolation:
    """Fail-closed delegated-backend SSRF guard (issue #5970)."""

    @pytest.fixture(autouse=True)
    def _resolve_host_addresses(self):
        """Resolve hostnames to a public address to keep target validation offline."""
        with patch(
            "deerflow.community.browserless.tools._resolve_host_addresses",
            return_value=[ipaddress.ip_address("93.184.216.34")],
        ):
            yield

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_fails_closed_on_default_backend(self, mock_get_client):
        """A default (localhost) backend fails closed without isolation confirmation."""
        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert "network_isolation_confirmed" in result
        mock_get_client.assert_not_called()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_fails_closed_even_with_allow_private(self, mock_get_client):
        """allow_private_addresses governs the target, not the backend's egress."""
        with patch(
            "deerflow.community.browserless.tools._get_tool_config",
            return_value={"allow_private_addresses": True},
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert "network_isolation_confirmed" in result
        mock_get_client.assert_not_called()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_allows_self_hosted_backend_when_confirmed(self, mock_get_client):
        """network_isolation_confirmed opts into a self-hosted backend."""
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><p>ok</p></body></html>",
                target_status_code="200",
                target_status="OK",
            )
        )
        mock_get_client.return_value = mock_client

        with patch(
            "deerflow.community.browserless.tools._get_tool_config",
            return_value={"network_isolation_confirmed": True},
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert "Error:" not in result
        mock_client.fetch_html_with_status.assert_called_once()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_fetch_tool_allows_public_backend(self, mock_get_client):
        """A public backend (Browserless Cloud) needs no isolation confirmation."""
        mock_client = MagicMock()
        mock_client.fetch_html_with_status = AsyncMock(
            return_value=BrowserlessFetchResult(
                html="<html><body><p>ok</p></body></html>",
                target_status_code="200",
                target_status="OK",
            )
        )
        mock_get_client.return_value = mock_client

        with patch(
            "deerflow.community.browserless.tools._get_tool_config",
            return_value={"base_url": "https://production-sfo.browserless.io"},
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert "Error:" not in result
        mock_client.fetch_html_with_status.assert_called_once()

    @patch("deerflow.community.browserless.tools._get_browserless_client")
    async def test_web_capture_tool_fails_closed_on_default_backend(self, mock_get_client):
        """web_capture_tool applies the same fail-closed backend guard."""
        runtime = SimpleNamespace(state={"thread_data": {}})

        with patch("deerflow.community.browserless.tools._get_tool_config", return_value=None):
            result = await tools.web_capture_tool.coroutine(
                runtime=runtime,
                url="https://example.com",
                tool_call_id="tool-1",
            )

        assert "network_isolation_confirmed" in result.update["messages"][0].content
        assert "artifacts" not in result.update
        mock_get_client.assert_not_called()
