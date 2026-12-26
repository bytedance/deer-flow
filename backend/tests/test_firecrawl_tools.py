"""Unit tests for the Firecrawl community tools."""

import asyncio
import ipaddress
import json
import logging
import ssl
import threading
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest


@pytest.fixture
def public_dns():
    """Keep mocked tool calls offline while exercising the real URL safety check."""
    with patch(
        "deerflow.community.url_safety.resolve_host_addresses",
        return_value=[ipaddress.ip_address("93.184.216.34")],
    ):
        yield


class TestWebSearchTool:
    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    async def test_search_uses_web_search_config(self, mock_get_app_config, mock_firecrawl_cls):
        search_config = MagicMock()
        search_config.model_extra = {"api_key": "firecrawl-search-key", "max_results": 7}
        mock_get_app_config.return_value.get_tool_config.return_value = search_config

        mock_result = MagicMock()
        mock_result.web = [
            MagicMock(title="Result", url="https://example.com", description="Snippet"),
        ]
        mock_firecrawl_cls.return_value.search = AsyncMock(return_value=mock_result)

        from deerflow.community.firecrawl.tools import web_search_tool

        result = await web_search_tool.ainvoke({"query": "test query"})

        assert json.loads(result) == [
            {
                "title": "Result",
                "url": "https://example.com",
                "snippet": "Snippet",
            }
        ]
        mock_get_app_config.return_value.get_tool_config.assert_called_with("web_search")
        mock_firecrawl_cls.assert_called_once_with(api_key="firecrawl-search-key")
        mock_firecrawl_cls.return_value.search.assert_called_once_with("test query", limit=7)


async def _search_offline(
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, object],
    web: list[dict[str, str]],
    *,
    status: int = 200,
) -> tuple[str, list[httpx.Request]]:
    """Run the real tool and SDK, replacing only the SDK's HTTP transport."""
    from firecrawl.v2.utils import http_client_async

    from deerflow.community.firecrawl import tools
    from deerflow.config.tool_config import ToolConfig

    config = ToolConfig(name="web_search", group="web", use="deerflow.community.firecrawl.tools:web_search_tool", api_key="test-key", **settings)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"success": status == 200, "data": {"web": web}})

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(http_client_async, "httpx", SimpleNamespace(AsyncClient=client, Limits=httpx.Limits, HTTPError=httpx.HTTPError))
    return await tools.web_search_tool.ainvoke({"query": "search terms"}), requests


class TestWebSearchDomainFilters:
    @pytest.mark.parametrize(
        ("settings", "expected"),
        [
            ({}, ["ads", "docs", "lookalike", "local", "malformed"]),
            ({"include_domains": [], "exclude_domains": []}, ["ads", "docs", "lookalike", "local", "malformed"]),
            ({"include_domains": ["EXAMPLE.COM."]}, ["ads", "docs"]),
            ({"exclude_domains": ["example.com"]}, ["lookalike", "local"]),
            ({"include_domains": ["example.com"], "exclude_domains": ["ads.example.com"]}, ["docs"]),
            ({"include_domains": ["search.localhost"]}, ["local"]),
            ({"include_domains": ["unrelated.example"]}, []),
        ],
    )
    @pytest.mark.anyio
    async def test_filters_match_original_hosts_without_changing_the_request(self, monkeypatch, settings, expected):
        urls = {
            "ads": "https://ads.example.com/",
            "docs": "https://docs.example.com/",
            "lookalike": "https://example.com.evil.test/",
            "local": "https://search.localhost/",
            "malformed": "not-a-url",
        }

        result, requests = await _search_offline(monkeypatch, settings, [{"title": title, "url": url} for title, url in urls.items()])

        assert json.loads(result) == [{"title": title, "url": "" if title in {"local", "malformed"} else urls[title], "snippet": ""} for title in expected]
        (request,) = requests
        body = json.loads(request.content)
        assert (body["query"], body["limit"]) == ("search terms", 5)
        assert not {"includeDomains", "excludeDomains"} & body.keys()

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    @pytest.mark.parametrize("value", [None, ["https://private.example/path"]], ids=["null", "url"])
    @pytest.mark.anyio
    async def test_invalid_filters_stop_before_http(self, monkeypatch, caplog, field, value):
        result, requests = await _search_offline(monkeypatch, {field: value}, [])

        assert not requests
        assert result.startswith("Error: ") and field in result
        (record,) = [record for record in caplog.records if record.levelno == logging.ERROR]
        assert field in record.getMessage()
        for text in ("private.example", "search terms"):
            assert text not in result and text not in record.getMessage()

    @pytest.mark.anyio
    async def test_active_filter_with_empty_upstream_returns_empty_list(self, monkeypatch):
        result, requests = await _search_offline(monkeypatch, {"include_domains": ["example.com"]}, [])

        assert result == "[]"
        assert len(requests) == 1

    @pytest.mark.anyio
    async def test_active_filter_preserves_provider_errors(self, monkeypatch):
        result, requests = await _search_offline(monkeypatch, {"include_domains": ["example.com"]}, [], status=500)

        assert result.startswith("Error: Internal Server Error")
        assert len(requests) == 1

    @pytest.mark.anyio
    async def test_domain_parsing_and_matching_run_off_the_event_loop(self, monkeypatch):
        """The first internationalized domain or host can load codec tables from disk."""
        from deerflow.community.firecrawl import tools

        threads: dict[str, list[int]] = {"domain_list": [], "matches_domain_scope": []}
        for name, calls in threads.items():

            def track(*args, original=getattr(tools, name), calls=calls):
                calls.append(threading.get_ident())
                return original(*args)

            monkeypatch.setattr(tools, name, track)

        web = [{"url": "https://xn--bcher-kva.de/"}, {"url": "https://example.com/"}]
        result, _ = await _search_offline(monkeypatch, {"include_domains": ["bücher.de"]}, web)

        assert [row["url"] for row in json.loads(result)] == ["https://xn--bcher-kva.de/"]
        for calls in threads.values():
            assert calls and threading.get_ident() not in calls


class TestWebFetchTool:
    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_uses_web_fetch_config(self, mock_get_app_config, mock_firecrawl_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"api_key": "firecrawl-fetch-key"}

        def get_tool_config(name):
            if name == "web_fetch":
                return fetch_config
            return None

        mock_get_app_config.return_value.get_tool_config.side_effect = get_tool_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Fetched markdown"
        mock_scrape_result.metadata = MagicMock(title="Fetched Page")
        mock_firecrawl_cls.return_value.scrape = AsyncMock(return_value=mock_scrape_result)

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "# Fetched Page\n\nFetched markdown"
        mock_get_app_config.return_value.get_tool_config.assert_any_call("web_fetch")
        mock_firecrawl_cls.assert_called_once_with(api_key="firecrawl-fetch-key")
        mock_firecrawl_cls.return_value.scrape.assert_called_once_with(
            "https://example.com",
            formats=["markdown"],
        )

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_builds_client_from_the_validated_config_snapshot(self, mock_get_app_config, mock_firecrawl_cls):
        # The endpoint screen reads the config once; a later read returning a
        # different revision must not leak its key into the screened client.
        config_a = MagicMock()
        config_a.model_extra = {
            "base_url": "http://192.168.0.47:3002",
            "network_isolation_confirmed": True,
            "api_key": "key-a",
        }
        config_b = MagicMock()
        config_b.model_extra = {
            "base_url": "http://192.168.0.99:3002",
            "network_isolation_confirmed": True,
            "api_key": "key-b",
        }
        mock_get_app_config.return_value.get_tool_config.side_effect = [config_a, config_b]

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Fetched markdown"
        mock_scrape_result.metadata = MagicMock(title="Fetched Page")
        mock_firecrawl_cls.return_value.scrape = AsyncMock(return_value=mock_scrape_result)

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "# Fetched Page\n\nFetched markdown"
        mock_firecrawl_cls.assert_called_once_with(api_key="key-a", api_url="http://192.168.0.47:3002")


class TestFirecrawlBaseUrl:
    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_passes_base_url_as_api_url(self, mock_get_app_config, mock_firecrawl_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"base_url": "http://192.168.0.47:3002", "network_isolation_confirmed": True}

        def get_tool_config(name):
            if name == "web_fetch":
                return fetch_config
            return None

        mock_get_app_config.return_value.get_tool_config.side_effect = get_tool_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Fetched markdown"
        mock_scrape_result.metadata = MagicMock(title="Fetched Page")
        mock_firecrawl_cls.return_value.scrape = AsyncMock(return_value=mock_scrape_result)

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "# Fetched Page\n\nFetched markdown"
        mock_firecrawl_cls.assert_called_once_with(api_key="", api_url="http://192.168.0.47:3002")

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    async def test_search_passes_base_url_and_api_key(self, mock_get_app_config, mock_firecrawl_cls):
        search_config = MagicMock()
        search_config.model_extra = {
            "api_key": "firecrawl-key",
            "base_url": "http://192.168.0.47:3002",
            "max_results": 5,
        }
        mock_get_app_config.return_value.get_tool_config.return_value = search_config

        mock_result = MagicMock()
        mock_result.web = []
        mock_firecrawl_cls.return_value.search = AsyncMock(return_value=mock_result)

        from deerflow.community.firecrawl.tools import web_search_tool

        await web_search_tool.ainvoke({"query": "test query"})

        mock_firecrawl_cls.assert_called_once_with(api_key="firecrawl-key", api_url="http://192.168.0.47:3002")


class TestPerCallClientTeardown:
    """Every tool call builds a fresh client; its pooled async HTTP client must be closed."""

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    async def test_search_closes_the_per_call_client(self, mock_get_app_config, mock_firecrawl_cls):
        search_config = MagicMock()
        search_config.model_extra = {"api_key": "firecrawl-search-key"}
        mock_get_app_config.return_value.get_tool_config.return_value = search_config

        mock_result = MagicMock()
        mock_result.web = []
        mock_firecrawl_cls.return_value.search = AsyncMock(return_value=mock_result)
        mock_firecrawl_cls.return_value._v2_client.async_http_client.close = AsyncMock()

        from deerflow.community.firecrawl.tools import web_search_tool

        await web_search_tool.ainvoke({"query": "test query"})

        mock_firecrawl_cls.return_value._v2_client.async_http_client.close.assert_awaited_once()

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_closes_the_per_call_client(self, mock_get_app_config, mock_firecrawl_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"api_key": "firecrawl-fetch-key"}
        mock_get_app_config.return_value.get_tool_config.return_value = fetch_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Fetched markdown"
        mock_scrape_result.metadata = MagicMock(title="Fetched Page")
        mock_firecrawl_cls.return_value.scrape = AsyncMock(return_value=mock_scrape_result)
        mock_firecrawl_cls.return_value._v2_client.async_http_client.close = AsyncMock()

        from deerflow.community.firecrawl.tools import web_fetch_tool

        await web_fetch_tool.ainvoke({"url": "https://example.com"})

        mock_firecrawl_cls.return_value._v2_client.async_http_client.close.assert_awaited_once()

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    async def test_search_closes_the_per_call_client_when_search_raises(self, mock_get_app_config, mock_firecrawl_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None
        client = mock_firecrawl_cls.return_value
        client.search = AsyncMock(side_effect=RuntimeError("search failed"))
        client._v2_client.async_http_client.close = AsyncMock()

        from deerflow.community.firecrawl.tools import web_search_tool

        result = await web_search_tool.ainvoke({"query": "test query"})

        assert result == "Error: search failed"
        client._v2_client.async_http_client.close.assert_awaited_once()

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_closes_the_per_call_client_when_scrape_raises(self, mock_get_app_config, mock_firecrawl_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None
        client = mock_firecrawl_cls.return_value
        client.scrape = AsyncMock(side_effect=RuntimeError("scrape failed"))
        client._v2_client.async_http_client.close = AsyncMock()

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "Error: scrape failed"
        client._v2_client.async_http_client.close.assert_awaited_once()

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_close_failure_does_not_hide_scrape_error(self, mock_get_app_config, mock_firecrawl_cls, caplog):
        mock_get_app_config.return_value.get_tool_config.return_value = None
        client = mock_firecrawl_cls.return_value
        client.scrape = AsyncMock(side_effect=RuntimeError("scrape failed"))
        client._v2_client.async_http_client.close = AsyncMock(side_effect=RuntimeError("close failed"))

        from deerflow.community.firecrawl.tools import web_fetch_tool

        with caplog.at_level(logging.WARNING, logger="deerflow.community.firecrawl.tools"):
            result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "Error: scrape failed"
        client._v2_client.async_http_client.close.assert_awaited_once()
        assert "Failed to close the Firecrawl async HTTP pool" in caplog.text

    @pytest.mark.anyio
    async def test_teardown_reports_a_pool_without_close(self, caplog):
        from deerflow.community.firecrawl.tools import _aclose_firecrawl_client

        client = SimpleNamespace(_v2_client=SimpleNamespace(async_http_client=SimpleNamespace()))

        with caplog.at_level(logging.WARNING, logger="deerflow.community.firecrawl.tools"):
            await _aclose_firecrawl_client(client)

        assert "Firecrawl async HTTP pool has no close method" in caplog.text

    @pytest.mark.anyio
    async def test_teardown_accepts_a_synchronous_close(self, caplog):
        from deerflow.community.firecrawl.tools import _aclose_firecrawl_client

        close = Mock()
        client = SimpleNamespace(_v2_client=SimpleNamespace(async_http_client=SimpleNamespace(close=close)))

        with caplog.at_level(logging.DEBUG, logger="deerflow.community.firecrawl.tools"):
            await _aclose_firecrawl_client(client)

        close.assert_called_once_with()
        assert "Failed to close the Firecrawl async HTTP pool" not in caplog.text

    @pytest.mark.anyio
    async def test_teardown_closes_the_real_sdk_pool(self):
        from firecrawl import AsyncFirecrawlApp as RealApp

        from deerflow.community.firecrawl.tools import _aclose_firecrawl_client

        client = RealApp(api_key="test-key")
        pooled = getattr(getattr(client, "_v2_client", None), "async_http_client", None)
        inner = getattr(pooled, "_client", None)
        if inner is None:
            # The helper deliberately treats a missing or reshaped private
            # layout as a no-op (the declared >=1.15.0 range includes such
            # versions); skip instead of hard-asserting one locked version's
            # internals.
            pytest.skip("locked firecrawl-py private pool layout not present")

        assert inner.is_closed is False

        await _aclose_firecrawl_client(client)

        assert inner.is_closed is True

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    async def test_teardown_survives_a_client_without_v2_attributes(self, mock_get_app_config, mock_firecrawl_cls):
        """Older SDKs in the declared range have no _v2_client; teardown must be a no-op."""
        search_config = MagicMock()
        search_config.model_extra = {"api_key": "firecrawl-search-key"}
        mock_get_app_config.return_value.get_tool_config.return_value = search_config

        mock_result = MagicMock()
        mock_result.web = []
        mock_firecrawl_cls.return_value.search = AsyncMock(return_value=mock_result)
        del mock_firecrawl_cls.return_value._v2_client

        from deerflow.community.firecrawl.tools import web_search_tool

        result = await web_search_tool.ainvoke({"query": "test query"})

        assert result == "[]"


class TestFirecrawlClientConstruction:
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    @pytest.mark.parametrize("anyio_backend", ["asyncio"], indirect=True)
    async def test_search_constructs_client_off_event_loop(self, mock_get_app_config, anyio_backend, monkeypatch):
        mock_get_app_config.return_value.get_tool_config.return_value = None
        monkeypatch.setenv("FIRECRAWL_API_KEY", "offline-test-key")
        from firecrawl.v2.client_async import AsyncFirecrawlClient

        original_load = ssl.SSLContext.load_verify_locations
        tls_load_threads = []
        loop_thread = threading.get_ident()

        def record_tls_load(self, *args, **kwargs):
            tls_load_threads.append(threading.get_ident())
            return original_load(self, *args, **kwargs)

        async def fake_search(self, *args, **kwargs):
            return SimpleNamespace(web=[])

        from deerflow.community.firecrawl.tools import web_search_tool

        with (
            patch.object(ssl.SSLContext, "load_verify_locations", record_tls_load),
            patch.object(AsyncFirecrawlClient, "search", fake_search),
        ):
            result = await web_search_tool.ainvoke({"query": "test query"})

        assert result == "[]"
        assert tls_load_threads
        assert all(thread_id != loop_thread for thread_id in tls_load_threads)

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.anyio
    @pytest.mark.parametrize("anyio_backend", ["asyncio"], indirect=True)
    @pytest.mark.parametrize("cancel_again_during", ["construction", "close"])
    async def test_repeated_cancellation_waits_for_client_creation_and_close(self, mock_get_app_config, mock_firecrawl_cls, anyio_backend, cancel_again_during, monkeypatch):
        from firecrawl import AsyncFirecrawlApp

        from deerflow.community.firecrawl.tools import web_search_tool

        mock_get_app_config.return_value.get_tool_config.return_value = None
        constructor_started = threading.Event()
        release_constructor = threading.Event()
        close_started = asyncio.Event()
        release_close = asyncio.Event()
        client = await asyncio.to_thread(AsyncFirecrawlApp, api_key="offline-test-key")
        pool = client._v2_client.async_http_client
        close_pool = pool.close
        constructor_threads = []

        def construct_client(**kwargs):
            constructor_threads.append(threading.get_ident())
            constructor_started.set()
            if not release_constructor.wait(timeout=10):
                raise TimeoutError("test did not release the client constructor")
            return client

        async def close_client():
            close_started.set()
            await release_close.wait()
            await close_pool()

        mock_firecrawl_cls.side_effect = construct_client
        monkeypatch.setattr(client, "search", AsyncMock(side_effect=AssertionError("cancelled construction must not reach the network")))
        close = AsyncMock(side_effect=close_client)
        monkeypatch.setattr(pool, "close", close)

        task = asyncio.create_task(web_search_tool.ainvoke({"query": "test query"}))
        try:
            assert await asyncio.to_thread(constructor_started.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            if cancel_again_during == "close":
                release_constructor.set()
                await asyncio.wait_for(close_started.wait(), timeout=5)
            assert task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), "repeated cancellation escaped before cleanup finished"
        finally:
            release_constructor.set()
            release_close.set()
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
            closed = pool._client.is_closed
            if not closed:
                await close_pool()

        assert isinstance(outcome, asyncio.CancelledError)
        assert closed, "the tool returned before closing the HTTPX pool"
        assert constructor_threads
        assert all(thread_id != threading.get_ident() for thread_id in constructor_threads)
        close.assert_awaited_once()


class TestFirecrawlBackendIsolation:
    """Fail-closed delegated-backend SSRF guard (issue #5970)."""

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_fails_closed_on_self_hosted_backend(self, mock_get_app_config, mock_firecrawl_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"base_url": "http://localhost:3000"}
        mock_get_app_config.return_value.get_tool_config.return_value = fetch_config

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert "network_isolation_confirmed" in result
        mock_firecrawl_cls.assert_not_called()

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_allows_self_hosted_backend_when_confirmed(self, mock_get_app_config, mock_firecrawl_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"base_url": "http://localhost:3000", "network_isolation_confirmed": True}
        mock_get_app_config.return_value.get_tool_config.return_value = fetch_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "ok"
        mock_scrape_result.metadata = MagicMock(title="T")
        mock_firecrawl_cls.return_value.scrape = AsyncMock(return_value=mock_scrape_result)

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "# T\n\nok"
        mock_firecrawl_cls.return_value.scrape.assert_called_once_with("https://example.com", formats=["markdown"])

    @patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
    @patch("deerflow.community.firecrawl.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    @pytest.mark.anyio
    async def test_fetch_allows_public_backend(self, mock_get_app_config, mock_firecrawl_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "ok"
        mock_scrape_result.metadata = MagicMock(title="T")
        mock_firecrawl_cls.return_value.scrape = AsyncMock(return_value=mock_scrape_result)

        from deerflow.community.firecrawl.tools import web_fetch_tool

        result = await web_fetch_tool.ainvoke({"url": "https://example.com"})

        assert result == "# T\n\nok"


# `None` is itself a configured value (`max_results:` with nothing after it in YAML), so an absent key
# needs its own sentinel — otherwise the key-present case is never built and never tested.
_OMITTED = object()


@pytest.mark.parametrize(
    ("configured", "expected_limit", "warns"),
    [
        pytest.param(True, 5, True, id="bool"),
        pytest.param(0, 5, True, id="zero"),
        pytest.param(-3, 5, True, id="negative"),
        pytest.param(3.5, 5, True, id="fractional"),
        pytest.param("many", 5, True, id="non-numeric-string"),
        pytest.param("8", 8, False, id="integer-string"),
        pytest.param(7, 7, False, id="plain-int"),
        pytest.param(None, 5, True, id="explicit-null"),
        pytest.param(_OMITTED, 5, False, id="omitted"),
    ],
)
@patch("deerflow.community.firecrawl.tools.AsyncFirecrawlApp")
@patch("deerflow.community.firecrawl.tools.get_app_config")
@pytest.mark.anyio
async def test_search_normalizes_max_results_before_calling_the_client(mock_get_app_config, mock_firecrawl_cls, caplog, configured, expected_limit, warns):
    search_config = MagicMock()
    extra: dict[str, object] = {"api_key": "firecrawl-search-key"}
    if configured is not _OMITTED:
        extra["max_results"] = configured
    search_config.model_extra = extra
    mock_get_app_config.return_value.get_tool_config.return_value = search_config

    mock_result = MagicMock()
    mock_result.web = []
    mock_firecrawl_cls.return_value.search = AsyncMock(return_value=mock_result)

    from deerflow.community.firecrawl.tools import web_search_tool

    with caplog.at_level(logging.WARNING, logger="deerflow.community.firecrawl.tools"):
        result = await web_search_tool.ainvoke({"query": "q"})

    assert result == "[]"
    mock_firecrawl_cls.return_value.search.assert_called_once_with("q", limit=expected_limit)
    assert ("Invalid Firecrawl max_results" in caplog.text) is warns
