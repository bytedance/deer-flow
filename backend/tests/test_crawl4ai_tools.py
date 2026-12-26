"""Tests for Crawl4AI community tools."""

import ipaddress
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from deerflow.community.crawl4ai.crawl4ai_client import Crawl4AiClient


@pytest.fixture
def public_dns():
    """Keep mocked tool calls offline while exercising the real URL safety check."""
    with patch(
        "deerflow.community.url_safety.resolve_host_addresses",
        return_value=[ipaddress.ip_address("93.184.216.34")],
    ):
        yield


class AsyncMock(MagicMock):
    """Mock that supports async call."""

    async def __call__(self, *args, **kwargs):
        return super().__call__(*args, **kwargs)


@pytest.mark.asyncio
class TestCrawl4AiClient:
    """Tests for the Crawl4AiClient class."""

    async def test_fetch_markdown_success(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"markdown": "# Title\n\nHello", "success": True}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")

            assert result == "# Title\n\nHello"
            call = mock_ctx.post.call_args
            assert call.args[0].endswith("/md")
            assert call.kwargs["json"]["url"] == "https://example.com"
            assert call.kwargs["json"]["f"] == "fit"

    async def test_fetch_markdown_strips_trailing_slash_in_base_url(self):
        client = Crawl4AiClient(base_url="http://crawl4ai:11235/")
        assert client.base_url == "http://crawl4ai:11235"

    async def test_fetch_markdown_http_error(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 502
            mock_resp.text = "Bad Gateway"
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")
            assert "Error: Crawl4AI HTTP 502" in result

    async def test_fetch_markdown_success_false(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"markdown": "", "success": False}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")
            assert result.startswith("Error:")

    async def test_fetch_markdown_empty(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"markdown": "   ", "success": True}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")
            assert result == "Error: Crawl4AI returned empty markdown"

    async def test_fetch_markdown_timeout(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx
            import httpx

            mock_ctx.post = AsyncMock(side_effect=httpx.TimeoutException("Timed out"))

            client = Crawl4AiClient(base_url="http://crawl4ai:11235", timeout_s=10)
            result = await client.fetch_markdown("https://example.com")
            assert "timed out" in result.lower() or "timeout" in result.lower()

    async def test_fetch_markdown_with_token(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"markdown": "ok", "success": True}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235", token="secret")
            await client.fetch_markdown("https://example.com")

            headers = mock_ctx.post.call_args.kwargs["headers"]
            assert headers["Authorization"] == "Bearer secret"

    async def test_fetch_markdown_no_token_header_when_unset(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"markdown": "ok", "success": True}
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            await client.fetch_markdown("https://example.com")

            headers = mock_ctx.post.call_args.kwargs["headers"]
            assert "Authorization" not in headers

    async def test_fetch_markdown_request_error(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx
            import httpx

            mock_ctx.post = AsyncMock(side_effect=httpx.ConnectError("connection refused"))

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")
            assert result.startswith("Error: Crawl4AI request failed")

    async def test_fetch_markdown_non_json_200(self):
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.side_effect = json.JSONDecodeError("Expecting value", "doc", 0)
            mock_resp.headers = {"content-type": "text/html"}
            mock_resp.text = "<html>login wall</html>"
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")
            assert result.startswith("Error: Crawl4AI returned a non-JSON 200 response")
            assert "text/html" in result

    @pytest.mark.parametrize(
        "payload",
        [[{"markdown": "# ok"}], "maintenance window", 42, None, True],
        ids=["payload-is-a-list", "payload-is-a-string", "payload-is-an-int", "payload-is-null", "payload-is-a-bool"],
    )
    async def test_fetch_markdown_non_object_200_reports_a_format_error(self, payload):
        """A JSON 200 that is not an object is a format error, not a Python traceback.

        Crawl4AI answers with a JSON object on success. A reverse proxy, a
        version-skewed server or an error document delivered with HTTP 200 can
        return a list or a bare scalar instead; indexing it directly raised
        ``'list' object has no attribute 'get'`` and the generic handler echoed
        that Python text to the agent. Sibling providers (tavily's
        ``_response_objects``) report a format error instead.
        """
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = payload
            mock_resp.headers = {"content-type": "application/json"}
            mock_resp.text = json.dumps(payload)[:200]
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")

        assert result.startswith("Error: Crawl4AI returned an unexpected response format"), result
        assert "object has no attribute" not in result

    @pytest.mark.parametrize(
        "markdown",
        [["# heading"], 123, {"text": "# heading"}],
        ids=["markdown-is-a-list", "markdown-is-an-int", "markdown-is-an-object"],
    )
    async def test_fetch_markdown_non_string_payload_reports_a_format_error(self, markdown):
        """A non-string ``markdown`` field is the same format error, one level in.

        ``data.get("markdown") or ""`` passes a list/dict/int straight through to
        ``.strip()``, which raised ``'list' object has no attribute 'strip'`` --
        the container guard above does not cover this field.
        """
        with patch("deerflow.community.crawl4ai.crawl4ai_client.httpx.AsyncClient") as mock_cls:
            mock_ctx = MagicMock()
            mock_cls.return_value.__aenter__.return_value = mock_ctx

            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"success": True, "markdown": markdown}
            mock_resp.headers = {"content-type": "application/json"}
            mock_resp.text = "{}"
            mock_ctx.post = AsyncMock(return_value=mock_resp)

            client = Crawl4AiClient(base_url="http://crawl4ai:11235")
            result = await client.fetch_markdown("https://example.com")

        assert result.startswith("Error: Crawl4AI returned an unexpected response format"), result
        assert "object has no attribute" not in result


@pytest.mark.asyncio
class TestCrawl4AiTools:
    """Tests for the Crawl4AI tool functions."""

    @pytest.fixture(autouse=True)
    def _backend_isolation_confirmed(self):
        """Assume the delegated backend's egress is isolated for these tests.

        These tests exercise fetch behavior, not backend isolation; the
        fail-closed backend guard is covered in TestCrawl4AiBackendIsolation.
        """
        with patch("deerflow.community.crawl4ai.tools._validate_backend_base_url", return_value=None):
            yield

    @pytest.mark.parametrize(
        ("http_status", "payload", "expected_text", "expected_meta"),
        [
            (200, {"success": True, "markdown": "# HTTP 401 in page text"}, "# HTTP 401 in page text", ("success", None)),
            (401, None, "Error: Crawl4AI HTTP 401: unavailable", ("error", "auth")),
            (429, None, "Error: Crawl4AI HTTP 429: unavailable", ("error", "rate_limited")),
            (503, None, "Error: Crawl4AI HTTP 503: unavailable", ("error", "transient")),
            (200, {"success": False}, "Error: Crawl4AI reported failure for https://example.com/article", ("error", "unknown")),
        ],
        ids=["success", "auth", "rate-limited", "transient", "business-failure"],
    )
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_preserves_http_failure_status(self, http_status, payload, expected_text, expected_meta):
        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message
        from deerflow.community.crawl4ai import tools

        url = "https://example.com/article"
        requests = []

        def respond(request):
            requests.append((request.method, request.url.path, json.loads(request.content)))
            if payload is not None:
                return httpx.Response(http_status, json=payload)
            return httpx.Response(http_status, text="unavailable")

        transport = httpx.MockTransport(respond)
        local_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
            TimeoutException=httpx.TimeoutException,
            RequestError=httpx.RequestError,
        )
        expected_request = ("POST", "/md", {"url": url, "f": "fit"})
        with (
            patch("deerflow.community.crawl4ai.crawl4ai_client.httpx", local_httpx),
            patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=None),
        ):
            assert set(tools.web_fetch_tool.args) == {"url"}
            direct = await tools.web_fetch_tool.ainvoke(url)
            assert type(direct) is str
            assert direct == expected_text
            assert requests == [expected_request]
            requests.clear()
            message = await tools.web_fetch_tool.ainvoke({"type": "tool_call", "name": "web_fetch", "id": "fetch-1", "args": {"url": url}})

        assert requests == [expected_request]
        assert message.content == direct
        meta = normalize_tool_message(message).additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == expected_meta
        assert message.artifact == ({"deerflow_http_response": {"status_code": http_status}} if http_status != 200 else None)

    @pytest.mark.parametrize(
        ("cfg", "length", "kept"),
        [
            (None, 5000, 4096),  # default cap
            ({"max_chars": 8000}, 9000, 8000),
            ({"max_chars": "8000"}, 9000, 8000),
            pytest.param({"max_chars": "８０００"}, 9000, 8000, id="fullwidth-decimal"),
            ({"max_chars": 0}, 5000, 4096),  # invalid values keep the default
            ({"max_chars": True}, 5000, 4096),
            ({"max_chars": "lots"}, 5000, 4096),
            pytest.param({"max_chars": "²"}, 5000, 4096, id="nondecimal-digit"),
            ({"max_chars": 8000}, 8000, None),  # fits: unchanged, no note
        ],
    )
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_truncates_to_max_chars(self, cfg, length, kept):
        from deerflow.community.crawl4ai import tools

        def respond(request):
            assert request.url.path == "/md"
            return httpx.Response(200, json={"success": True, "markdown": "x" * length})

        transport = httpx.MockTransport(respond)
        mock_httpx = SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs),
            TimeoutException=httpx.TimeoutException,
            RequestError=httpx.RequestError,
        )
        with (
            patch("deerflow.community.crawl4ai.crawl4ai_client.httpx", mock_httpx),
            patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=cfg),
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        if kept is None:
            assert result == "x" * length
        else:
            assert result == "x" * kept + f"\n\n[web_fetch: truncated to the first {kept} of {length} characters]"

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_error_passthrough(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="Error: Crawl4AI returned empty markdown")
        mock_build.return_value = mock_client

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert result.startswith("Error:")
        mock_client.fetch_markdown.assert_called_once()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_exception(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(side_effect=Exception("boom"))
        mock_build.return_value = mock_client

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert result.startswith("Error:")
        mock_client.fetch_markdown.assert_called_once()

    @pytest.mark.parametrize(
        "metadata_url",
        ["http://169.254.169.254/latest/meta-data/", "http://100.100.100.200/latest/meta-data/", "http://[::ffff:100.100.100.200]/latest/meta-data/"],
    )
    @patch("deerflow.community.crawl4ai.tools._build_client")
    async def test_web_fetch_tool_rejects_metadata_ip(self, mock_build, metadata_url):
        from deerflow.community.crawl4ai import tools

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke(metadata_url)

        assert "private, loopback, or metadata" in result
        mock_build.assert_not_called()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    async def test_web_fetch_tool_rejects_dns_resolving_to_private(self, mock_build):
        from deerflow.community.crawl4ai import tools

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=None):
            with patch(
                "deerflow.community.url_safety.resolve_host_addresses",
                return_value=[ipaddress.ip_address("10.0.0.5")],
            ):
                result = await tools.web_fetch_tool.ainvoke("https://internal.example.com/")

        assert "private, loopback, or metadata" in result
        mock_build.assert_not_called()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    async def test_web_fetch_tool_allows_private_when_opted_in(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="# internal")
        mock_build.return_value = mock_client

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value={"allow_private_addresses": True}):
            result = await tools.web_fetch_tool.ainvoke("http://10.0.0.5/dashboard")

        assert result == "# internal"
        mock_client.fetch_markdown.assert_called_once()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_reads_config_once(self, mock_build):
        """Config is read exactly once per invocation (no split read on hot-reload)."""
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="# ok")
        mock_build.return_value = mock_client

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value={}) as mock_cfg:
            await tools.web_fetch_tool.ainvoke("https://example.com")

        mock_cfg.assert_called_once_with("web_fetch")

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_passes_configured_filter(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="# ok")
        mock_build.return_value = mock_client

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value={"filter": "raw"}):
            await tools.web_fetch_tool.ainvoke("https://example.com")

        mock_client.fetch_markdown.assert_called_once()
        assert mock_client.fetch_markdown.call_args.kwargs.get("filter_mode") == "raw"

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_invalid_filter_falls_back_to_fit(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="# ok")
        mock_build.return_value = mock_client

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value={"filter": "BOGUS"}):
            await tools.web_fetch_tool.ainvoke("https://example.com")

        assert mock_client.fetch_markdown.call_args.kwargs.get("filter_mode") == "fit"

    async def test_build_client_reads_config(self):
        from deerflow.community.crawl4ai import tools

        client = tools._build_client({"base_url": "http://host.docker.internal:11235", "timeout": 45})
        assert client.base_url == "http://host.docker.internal:11235"
        assert client.timeout_s == 45.0

    async def test_build_client_defaults_when_unconfigured(self):
        from deerflow.community.crawl4ai import tools

        client = tools._build_client(None)
        assert client.base_url == "http://localhost:11235"
        assert client.timeout_s == 30.0
        assert client.token == ""

    async def test_build_client_reads_token(self):
        from deerflow.community.crawl4ai import tools

        client = tools._build_client({"token": "secret-token"})
        assert client.token == "secret-token"

    async def test_coerce_timeout_handles_bool_and_bad_values(self):
        from deerflow.community.crawl4ai import tools

        assert tools._coerce_timeout(True, 30) == 30.0
        assert tools._coerce_timeout(False, 30) == 30.0
        assert tools._coerce_timeout("thirty", 30) == 30.0
        assert tools._coerce_timeout("45", 30) == 45.0
        assert tools._coerce_timeout(20, 30) == 20.0
        assert tools._coerce_timeout(12.5, 30) == 12.5

    async def test_coerce_filter_validates_and_normalizes(self):
        from deerflow.community.crawl4ai import tools

        assert tools._coerce_filter("raw") == "raw"
        assert tools._coerce_filter("  FIt ") == "fit"
        assert tools._coerce_filter("bogus") == "fit"
        assert tools._coerce_filter(None) == "fit"


@pytest.mark.asyncio
class TestCrawl4AiBackendIsolation:
    """Fail-closed delegated-backend SSRF guard (issue #5970)."""

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_fails_closed_on_default_backend(self, mock_build):
        from deerflow.community.crawl4ai import tools

        with patch("deerflow.community.crawl4ai.tools._get_tool_config", return_value=None):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert "network_isolation_confirmed" in result
        mock_build.assert_not_called()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_fails_closed_even_with_allow_private(self, mock_build):
        from deerflow.community.crawl4ai import tools

        with patch(
            "deerflow.community.crawl4ai.tools._get_tool_config",
            return_value={"allow_private_addresses": True},
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert "network_isolation_confirmed" in result
        mock_build.assert_not_called()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_allows_self_hosted_backend_when_confirmed(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="# ok")
        mock_build.return_value = mock_client

        with patch(
            "deerflow.community.crawl4ai.tools._get_tool_config",
            return_value={"network_isolation_confirmed": True},
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert result == "# ok"
        mock_client.fetch_markdown.assert_called_once()

    @patch("deerflow.community.crawl4ai.tools._build_client")
    @pytest.mark.usefixtures("public_dns")
    async def test_web_fetch_tool_allows_public_backend(self, mock_build):
        from deerflow.community.crawl4ai import tools

        mock_client = MagicMock()
        mock_client.fetch_markdown = AsyncMock(return_value="# ok")
        mock_build.return_value = mock_client

        with patch(
            "deerflow.community.crawl4ai.tools._get_tool_config",
            return_value={"base_url": "https://crawl4ai.example.com"},
        ):
            result = await tools.web_fetch_tool.ainvoke("https://example.com")

        assert result == "# ok"
        mock_client.fetch_markdown.assert_called_once()
