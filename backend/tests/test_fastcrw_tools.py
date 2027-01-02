"""Unit tests for the fastCRW community tools."""

import ipaddress
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests


@pytest.fixture
def public_dns():
    """Keep mocked tool calls offline while exercising the real URL safety check."""
    with patch(
        "deerflow.community.url_safety.resolve_host_addresses",
        return_value=[ipaddress.ip_address("93.184.216.34")],
    ):
        yield


class TestWebSearchTool:
    @pytest.mark.parametrize(
        ("filters", "kept"),
        [
            pytest.param({}, [0, 1, 2, 3, 4], id="omitted"),
            pytest.param({"include_domains": [], "exclude_domains": []}, [0, 1, 2, 3, 4], id="empty"),
            pytest.param({"include_domains": ["example.com"], "exclude_domains": ["ads.example.com"]}, [0, 3], id="exclude-wins"),
            pytest.param({"exclude_domains": ["example.com", "example.org"]}, [], id="all-filtered"),
        ],
    )
    @patch.dict("os.environ", {}, clear=True)
    @patch("requests.Session.send")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_search_uses_web_search_config(self, mock_get_app_config, mock_send, filters, kept):
        search_config = MagicMock()
        search_config.model_extra = {"api_key": "fastcrw-search-key", "max_results": 7, **filters}
        mock_get_app_config.return_value.get_tool_config.return_value = search_config

        # The final URL is trimmed for display but must fail an active filter on the raw URL.
        urls = ["https://docs.example.com", "https://cdn.ads.example.com", "https://example.org", "https://example.com", " https://example.com/page"]
        rows = [{"title": "Result", "url": url, "description": "Snippet"} for url in urls]
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"success": True, "data": {"web": rows}}).encode()
        mock_send.return_value = response

        from deerflow.community.fastcrw.tools import web_search_tool

        result = web_search_tool.invoke({"query": "test query"})

        assert json.loads(result) == [{"title": "Result", "url": urls[i].strip(), "snippet": "Snippet"} for i in kept]
        mock_get_app_config.return_value.get_tool_config.assert_called_once_with("web_search")
        mock_send.assert_called_once()
        request = mock_send.call_args.args[0]
        assert request.method == "POST"
        assert request.url == "https://fastcrw.com/v2/search"
        assert request.headers["Authorization"] == "Bearer fastcrw-search-key"
        payload = json.loads(request.body)
        assert payload["query"] == "test query"
        assert payload["limit"] == 7

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_invalid_filter_stops_before_client_creation(self, mock_get_app_config, mock_fastcrw_cls, field):
        from deerflow.community.fastcrw.tools import web_search_tool

        mock_get_app_config.return_value.get_tool_config.return_value.model_extra = {field: ["https://example.com"]}
        result = web_search_tool.invoke({"query": "test query"})

        assert result.startswith(f"Error: Invalid {field}")
        assert "example.com" not in result
        mock_fastcrw_cls.assert_not_called()

    @patch.dict("os.environ", {"CRW_API_KEY": "env-key", "CRW_API_URL": "http://self-hosted:3000"}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_search_falls_back_to_env_and_default_max_results(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        mock_result = MagicMock()
        mock_result.web = []
        mock_fastcrw_cls.return_value.search.return_value = mock_result

        from deerflow.community.fastcrw.tools import web_search_tool

        result = web_search_tool.invoke({"query": "q"})

        assert result == "[]"
        mock_fastcrw_cls.assert_called_once_with(api_key="env-key", api_url="http://self-hosted:3000")
        mock_fastcrw_cls.return_value.search.assert_called_once_with("q", limit=5)

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_search_returns_error_string_on_exception(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None
        mock_fastcrw_cls.return_value.search.side_effect = RuntimeError("boom")

        from deerflow.community.fastcrw.tools import web_search_tool

        assert web_search_tool.invoke({"query": "q"}) == "Error: boom"


class TestWebFetchTool:
    @pytest.fixture(autouse=True)
    def _backend_isolation_confirmed(self):
        """Assume the delegated backend's egress is isolated for these tests.

        These tests exercise fetch behavior, not backend isolation; the
        fail-closed backend guard is covered in TestFastcrwBackendIsolation.
        """
        with patch("deerflow.community.fastcrw.tools._validate_backend_base_url", return_value=None):
            yield

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_uses_web_fetch_config(self, mock_get_app_config, mock_fastcrw_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"api_key": "fastcrw-fetch-key", "base_url": "http://localhost:3000"}

        def get_tool_config(name):
            if name == "web_fetch":
                return fetch_config
            return None

        mock_get_app_config.return_value.get_tool_config.side_effect = get_tool_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Fetched markdown"
        mock_scrape_result.metadata = MagicMock(title="Fetched Page")
        mock_fastcrw_cls.return_value.scrape.return_value = mock_scrape_result

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# Fetched Page\n\nFetched markdown"
        mock_get_app_config.return_value.get_tool_config.assert_any_call("web_fetch")
        mock_fastcrw_cls.assert_called_once_with(api_key="fastcrw-fetch-key", api_url="http://localhost:3000")
        mock_fastcrw_cls.return_value.scrape.assert_called_once_with(
            "https://example.com",
            formats=["markdown"],
        )

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_returns_error_when_no_content(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = ""
        mock_scrape_result.metadata = MagicMock(title="Empty")
        mock_fastcrw_cls.return_value.scrape.return_value = mock_scrape_result

        from deerflow.community.fastcrw.tools import web_fetch_tool

        assert web_fetch_tool.invoke({"url": "https://example.com"}) == "Error: No content found"

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_returns_error_string_on_exception(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None
        mock_fastcrw_cls.return_value.scrape.side_effect = RuntimeError("scrape failed")

        from deerflow.community.fastcrw.tools import web_fetch_tool

        assert web_fetch_tool.invoke({"url": "https://example.com"}) == "Error: scrape failed"

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_fetch_rejects_metadata_ip(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "http://169.254.169.254/latest/meta-data/"})

        assert "private, loopback, or metadata" in result
        mock_fastcrw_cls.assert_not_called()

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_fetch_rejects_dns_resolving_to_private(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        from deerflow.community.fastcrw.tools import web_fetch_tool

        with patch(
            "deerflow.community.url_safety.resolve_host_addresses",
            return_value=[ipaddress.ip_address("10.0.0.5")],
        ):
            result = web_fetch_tool.invoke({"url": "https://internal.example.com/"})

        assert "private, loopback, or metadata" in result
        mock_fastcrw_cls.assert_not_called()

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    def test_fetch_allows_private_when_opted_in(self, mock_get_app_config, mock_fastcrw_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"allow_private_addresses": True, "base_url": "http://localhost:3000"}
        mock_get_app_config.return_value.get_tool_config.return_value = fetch_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Private markdown"
        mock_scrape_result.metadata = MagicMock(title="Private Page")
        mock_fastcrw_cls.return_value.scrape.return_value = mock_scrape_result

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "http://10.0.0.5/dashboard"})

        assert result == "# Private Page\n\nPrivate markdown"
        mock_fastcrw_cls.return_value.scrape.assert_called_once_with(
            "http://10.0.0.5/dashboard",
            formats=["markdown"],
        )

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_builds_client_from_the_validated_config_snapshot(self, mock_get_app_config, mock_fastcrw_cls):
        # The endpoint screen reads the config once; a later read returning a
        # different revision must not leak its key into the screened client.
        config_a = MagicMock()
        config_a.model_extra = {
            "base_url": "http://192.168.0.47:3002",
            "api_key": "key-a",
        }
        config_b = MagicMock()
        config_b.model_extra = {
            "base_url": "http://192.168.0.99:3002",
            "api_key": "key-b",
        }
        mock_get_app_config.return_value.get_tool_config.side_effect = [config_a, config_b]

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "Fetched markdown"
        mock_scrape_result.metadata = MagicMock(title="Fetched Page")
        mock_fastcrw_cls.return_value.scrape.return_value = mock_scrape_result

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# Fetched Page\n\nFetched markdown"
        mock_fastcrw_cls.assert_called_once_with(api_key="key-a", api_url="http://192.168.0.47:3002")


class TestFastcrwBackendIsolation:
    """Fail-closed delegated-backend SSRF guard (issue #5970)."""

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_fails_closed_on_self_hosted_backend(self, mock_get_app_config, mock_fastcrw_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"base_url": "http://localhost:3000"}
        mock_get_app_config.return_value.get_tool_config.return_value = fetch_config

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert "network_isolation_confirmed" in result
        mock_fastcrw_cls.assert_not_called()

    @patch.dict("os.environ", {"CRW_API_URL": "http://localhost:3000"}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_fails_closed_on_env_backend(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert "network_isolation_confirmed" in result
        mock_fastcrw_cls.assert_not_called()

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_allows_self_hosted_backend_when_confirmed(self, mock_get_app_config, mock_fastcrw_cls):
        fetch_config = MagicMock()
        fetch_config.model_extra = {"base_url": "http://localhost:3000", "network_isolation_confirmed": True}
        mock_get_app_config.return_value.get_tool_config.return_value = fetch_config

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "ok"
        mock_scrape_result.metadata = MagicMock(title="T")
        mock_fastcrw_cls.return_value.scrape.return_value = mock_scrape_result

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# T\n\nok"
        mock_fastcrw_cls.return_value.scrape.assert_called_once_with("https://example.com", formats=["markdown"])

    @patch.dict("os.environ", {}, clear=True)
    @patch("deerflow.community.fastcrw.tools.FirecrawlApp")
    @patch("deerflow.community.fastcrw.tools.get_app_config")
    @pytest.mark.usefixtures("public_dns")
    def test_fetch_allows_public_backend(self, mock_get_app_config, mock_fastcrw_cls):
        mock_get_app_config.return_value.get_tool_config.return_value = None

        mock_scrape_result = MagicMock()
        mock_scrape_result.markdown = "ok"
        mock_scrape_result.metadata = MagicMock(title="T")
        mock_fastcrw_cls.return_value.scrape.return_value = mock_scrape_result

        from deerflow.community.fastcrw.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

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
@patch.dict("os.environ", {}, clear=True)
@patch("deerflow.community.fastcrw.tools.FirecrawlApp")
@patch("deerflow.community.fastcrw.tools.get_app_config")
def test_search_normalizes_max_results_before_calling_the_client(mock_get_app_config, mock_fastcrw_cls, caplog, configured, expected_limit, warns):
    search_config = MagicMock()
    extra: dict[str, object] = {"api_key": "fastcrw-search-key"}
    if configured is not _OMITTED:
        extra["max_results"] = configured
    search_config.model_extra = extra
    mock_get_app_config.return_value.get_tool_config.return_value = search_config

    mock_result = MagicMock()
    mock_result.web = []
    mock_fastcrw_cls.return_value.search.return_value = mock_result

    from deerflow.community.fastcrw.tools import web_search_tool

    with caplog.at_level(logging.WARNING, logger="deerflow.community.fastcrw.tools"):
        result = web_search_tool.invoke({"query": "q"})

    assert result == "[]"
    mock_fastcrw_cls.return_value.search.assert_called_once_with("q", limit=expected_limit)
    assert ("Invalid fastCRW max_results" in caplog.text) is warns
