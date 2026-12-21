"""Unit tests for the Exa community tools."""

import json
import logging
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def mock_app_config():
    """Mock the app config to return tool configurations."""
    with patch("deerflow.community.exa.tools.get_app_config") as mock_config:
        tool_config = MagicMock()
        tool_config.model_extra = {
            "max_results": 5,
            "search_type": "auto",
            "contents_max_characters": 1000,
            "api_key": "test-api-key",
        }
        mock_config.return_value.get_tool_config.return_value = tool_config
        yield mock_config


@pytest.fixture
def mock_exa_client():
    """Mock the Exa client."""
    with patch("deerflow.community.exa.tools.Exa") as mock_exa_cls:
        mock_client = MagicMock()
        mock_exa_cls.return_value = mock_client
        yield mock_client


class TestWebSearchTool:
    def test_basic_search(self, mock_app_config, mock_exa_client):
        """Test basic web search returns normalized results."""
        mock_result_1 = MagicMock()
        mock_result_1.title = "Test Title 1"
        mock_result_1.url = "https://example.com/1"
        mock_result_1.highlights = ["This is a highlight about the topic."]

        mock_result_2 = MagicMock()
        mock_result_2.title = "Test Title 2"
        mock_result_2.url = "https://example.com/2"
        mock_result_2.highlights = ["First highlight.", "Second highlight."]

        mock_response = MagicMock()
        mock_response.results = [mock_result_1, mock_result_2]
        mock_exa_client.search.return_value = mock_response

        from deerflow.community.exa.tools import web_search_tool

        result = web_search_tool.invoke({"query": "test query"})
        parsed = json.loads(result)

        assert len(parsed) == 2
        assert parsed[0]["title"] == "Test Title 1"
        assert parsed[0]["url"] == "https://example.com/1"
        assert parsed[0]["snippet"] == "This is a highlight about the topic."
        assert parsed[1]["snippet"] == "First highlight.\nSecond highlight."

        mock_exa_client.search.assert_called_once_with(
            "test query",
            type="auto",
            num_results=5,
            contents={"highlights": {"max_characters": 1000}},
        )

    def test_search_with_custom_config(self, mock_exa_client):
        """Test search respects custom configuration values."""
        with patch("deerflow.community.exa.tools.get_app_config") as mock_config:
            tool_config = MagicMock()
            tool_config.model_extra = {
                "max_results": 10,
                "search_type": "neural",
                "contents_max_characters": 2000,
                "api_key": "test-key",
            }
            mock_config.return_value.get_tool_config.return_value = tool_config

            mock_response = MagicMock()
            mock_response.results = []
            mock_exa_client.search.return_value = mock_response

            from deerflow.community.exa.tools import web_search_tool

            web_search_tool.invoke({"query": "neural search"})

            mock_exa_client.search.assert_called_once_with(
                "neural search",
                type="neural",
                num_results=10,
                contents={"highlights": {"max_characters": 2000}},
            )

    def test_search_with_no_highlights(self, mock_app_config, mock_exa_client):
        """Test search handles results with no highlights."""
        mock_result = MagicMock()
        mock_result.title = "No Highlights"
        mock_result.url = "https://example.com/empty"
        mock_result.highlights = None

        mock_response = MagicMock()
        mock_response.results = [mock_result]
        mock_exa_client.search.return_value = mock_response

        from deerflow.community.exa.tools import web_search_tool

        result = web_search_tool.invoke({"query": "test"})
        parsed = json.loads(result)

        assert parsed[0]["snippet"] == ""

    def test_search_empty_results(self, mock_app_config, mock_exa_client):
        """Test search with no results returns empty list."""
        mock_response = MagicMock()
        mock_response.results = []
        mock_exa_client.search.return_value = mock_response

        from deerflow.community.exa.tools import web_search_tool

        result = web_search_tool.invoke({"query": "nothing"})
        parsed = json.loads(result)

        assert parsed == []

    def test_search_error_handling(self, mock_app_config, mock_exa_client):
        """Test search returns error string on exception."""
        mock_exa_client.search.side_effect = Exception("API rate limit exceeded")

        from deerflow.community.exa.tools import web_search_tool

        result = web_search_tool.invoke({"query": "error"})

        assert result == "Error: API rate limit exceeded"

    def test_search_accepts_env_var_string_limits(self):
        """``$VAR`` config references resolve to strings; exa-py rejects a string num_results."""
        from exa_py import Exa

        with patch("deerflow.community.exa.tools.get_app_config") as mock_config:
            tool_config = MagicMock()
            tool_config.model_extra = {"max_results": "10", "contents_max_characters": "2000", "api_key": "test-key"}
            mock_config.return_value.get_tool_config.return_value = tool_config

            sent = {}

            def fake_request(self, endpoint, data=None, *args, **kwargs):
                sent.update(data or {})
                return {"results": [], "requestId": "req"}

            # The real SDK does the type check, so only its HTTP layer is replaced.
            with patch.object(Exa, "request", fake_request):
                from deerflow.community.exa.tools import web_search_tool

                result = web_search_tool.invoke({"query": "test query"})

        assert json.loads(result) == []
        assert sent["numResults"] == 10
        assert sent["contents"] == {"highlights": {"maxCharacters": 2000}}

    @pytest.mark.parametrize("raw", [None, "", "many", "3.5", 3.5, 10.0, True, False, 0, -2, "-2"])
    def test_search_invalid_limits_fall_back_to_defaults(self, mock_exa_client, raw):
        """An unusable value warns and keeps the default instead of failing the search."""
        with patch("deerflow.community.exa.tools.get_app_config") as mock_config:
            tool_config = MagicMock()
            tool_config.model_extra = {"max_results": raw, "contents_max_characters": raw, "api_key": "test-key"}
            mock_config.return_value.get_tool_config.return_value = tool_config
            mock_exa_client.search.return_value = MagicMock(results=[])

            from deerflow.community.exa.tools import web_search_tool

            result = web_search_tool.invoke({"query": "test query"})

        assert json.loads(result) == []
        mock_exa_client.search.assert_called_once_with(
            "test query",
            type="auto",
            num_results=5,
            contents={"highlights": {"max_characters": 1000}},
        )


class TestWebFetchTool:
    @pytest.mark.parametrize("base_url", [None, "https://api.exa.ai", "https://API.EXA.AI:443/", "https://api.exa.ai/v1"])
    def test_hosted_fetch_refuses_private_target_before_delegation(self, mock_app_config, caplog, monkeypatch, base_url):
        from deerflow.community.exa.tools import web_fetch_tool

        mock_app_config.return_value.get_tool_config.return_value.model_extra["base_url"] = base_url
        monkeypatch.delenv("EXA_BASE_URL", raising=False)
        caplog.set_level(logging.DEBUG, logger="deerflow.community.exa")
        marker = "private-fetch-marker"
        with patch("exa_py.api.requests.post") as post, patch("socket.getaddrinfo") as lookup:
            output = web_fetch_tool.invoke({"url": f"https://127.0.0.1/{marker}"})

        post.assert_not_called()
        lookup.assert_not_called()
        assert output.startswith("Error:")
        assert marker not in output and marker not in caplog.text

    def test_hosted_fetch_delegates_public_target_unchanged_without_dns(self, mock_app_config, monkeypatch):
        from deerflow.community.exa.tools import web_fetch_tool

        target = "https://docs.example/articles%2Freport?lang=en&a=1&a=2"
        monkeypatch.delenv("EXA_BASE_URL", raising=False)
        with patch("exa_py.api.requests.post") as post, patch("socket.getaddrinfo") as lookup:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"results": [], "requestId": "example"}
            output = web_fetch_tool.invoke({"url": target})

        assert output == "Error: No results found"
        post.assert_called_once()
        assert json.loads(post.call_args.kwargs["data"])["urls"] == [target]
        lookup.assert_not_called()

    def test_basic_fetch(self, mock_app_config, mock_exa_client):
        """Test basic web fetch returns formatted content."""
        mock_result = MagicMock()
        mock_result.title = "Fetched Page"
        mock_result.text = "This is the page content."

        mock_response = MagicMock()
        mock_response.results = [mock_result]
        mock_exa_client.get_contents.return_value = mock_response

        from deerflow.community.exa.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# Fetched Page\n\nThis is the page content."
        mock_exa_client.get_contents.assert_called_once_with(
            ["https://example.com"],
            text={"max_characters": 4096},
        )

    def test_fetch_no_title(self, mock_app_config, mock_exa_client):
        """Test fetch with missing title uses 'Untitled'."""
        mock_result = MagicMock()
        mock_result.title = None
        mock_result.text = "Content without title."

        mock_response = MagicMock()
        mock_response.results = [mock_result]
        mock_exa_client.get_contents.return_value = mock_response

        from deerflow.community.exa.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result.startswith("# Untitled\n\n")

    def test_fetch_no_results(self, mock_app_config, mock_exa_client):
        """Test fetch with no results returns error."""
        mock_response = MagicMock()
        mock_response.results = []
        mock_exa_client.get_contents.return_value = mock_response

        from deerflow.community.exa.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com/404"})

        assert result == "Error: No results found"

    def test_fetch_error_handling(self, mock_app_config, mock_exa_client):
        """Test fetch returns error string on exception."""
        mock_exa_client.get_contents.side_effect = Exception("Connection timeout")

        from deerflow.community.exa.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: Connection timeout"

    def test_fetch_reads_web_fetch_config(self, mock_exa_client):
        """Test that web_fetch_tool reads 'web_fetch' config, not 'web_search'."""
        with patch("deerflow.community.exa.tools.get_app_config") as mock_config:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "exa-fetch-key"}
            mock_config.return_value.get_tool_config.return_value = tool_config

            mock_result = MagicMock()
            mock_result.title = "Page"
            mock_result.text = "Content."
            mock_response = MagicMock()
            mock_response.results = [mock_result]
            mock_exa_client.get_contents.return_value = mock_response

            from deerflow.community.exa.tools import web_fetch_tool

            web_fetch_tool.invoke({"url": "https://example.com"})

            mock_config.return_value.get_tool_config.assert_any_call("web_fetch")

    def test_fetch_uses_independent_api_key(self, mock_exa_client):
        """Test mixed-provider config: web_fetch uses its own api_key, not web_search's."""
        with patch("deerflow.community.exa.tools.get_app_config") as mock_config:
            with patch("deerflow.community.exa.tools.Exa") as mock_exa_cls:
                mock_exa_cls.return_value = mock_exa_client
                fetch_config = MagicMock()
                fetch_config.model_extra = {"api_key": "exa-fetch-key"}

                def get_tool_config(name):
                    if name == "web_fetch":
                        return fetch_config
                    return None

                mock_config.return_value.get_tool_config.side_effect = get_tool_config

                mock_result = MagicMock()
                mock_result.title = "Page"
                mock_result.text = "Content."
                mock_response = MagicMock()
                mock_response.results = [mock_result]
                mock_exa_client.get_contents.return_value = mock_response

                from deerflow.community.exa.tools import web_fetch_tool

                web_fetch_tool.invoke({"url": "https://example.com"})

                mock_exa_cls.assert_called_once_with(api_key="exa-fetch-key")

    def test_fetch_truncates_long_content(self, mock_app_config, mock_exa_client):
        """Test fetch truncates content to 4096 characters."""
        mock_result = MagicMock()
        mock_result.title = "Long Page"
        mock_result.text = "x" * 5000

        mock_response = MagicMock()
        mock_response.results = [mock_result]
        mock_exa_client.get_contents.return_value = mock_response

        from deerflow.community.exa.tools import web_fetch_tool

        result = web_fetch_tool.invoke({"url": "https://example.com"})

        # "# Long Page\n\n" is 14 chars, content truncated to 4096
        content_after_header = result.split("\n\n", 1)[1]
        assert len(content_after_header) == 4096


@pytest.fixture(autouse=True)
def _no_exa_base_url_env(monkeypatch):
    monkeypatch.delenv("EXA_BASE_URL", raising=False)


def _patch_tool_config(extra):
    patcher = patch("deerflow.community.exa.tools.get_app_config")
    mock_config = patcher.start()
    tool_config = MagicMock()
    tool_config.model_extra = extra
    mock_config.return_value.get_tool_config.return_value = tool_config
    return patcher


class TestBaseUrl:
    def _search(self, extra):
        patcher = _patch_tool_config(extra)
        try:
            with patch("deerflow.community.exa.tools.Exa") as mock_exa_cls:
                mock_exa_cls.return_value.search.return_value = MagicMock(results=[])
                from deerflow.community.exa.tools import web_search_tool

                result = web_search_tool.invoke({"query": "q"})
                return result, mock_exa_cls
        finally:
            patcher.stop()

    def test_default_endpoint_when_unset(self):
        result, mock_exa_cls = self._search({"api_key": "k"})
        assert result == "[]"
        mock_exa_cls.assert_called_once_with(api_key="k")

    def test_tool_base_url_is_passed_to_sdk_without_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("EXA_BASE_URL", "https://env.example")
        result, mock_exa_cls = self._search({"api_key": "k", "base_url": "  https://exa-compatible.example/api/  "})
        assert result == "[]"
        mock_exa_cls.assert_called_once_with(api_key="k", base_url="https://exa-compatible.example/api")

    @pytest.mark.parametrize("raw", [None, "", "   ", 123])
    def test_env_base_url_is_used_when_tool_value_missing(self, monkeypatch, raw):
        monkeypatch.setenv("EXA_BASE_URL", "https://env.example/")
        extra = {"api_key": "k"} if raw is None else {"api_key": "k", "base_url": raw}
        result, mock_exa_cls = self._search(extra)
        assert result == "[]"
        mock_exa_cls.assert_called_once_with(api_key="k", base_url="https://env.example")

    @pytest.mark.parametrize(
        "raw",
        ["api.example.com", "ftp://api.example.com", "https://", "https://api.example.com?x=1", "https://api.example.com/#", "https://api.example.com:99999"],
    )
    def test_invalid_base_url_returns_error_without_value(self, raw):
        result, mock_exa_cls = self._search({"api_key": "k", "base_url": raw})
        assert result.startswith("Error: Invalid Exa base_url/EXA_BASE_URL")
        assert raw not in result
        mock_exa_cls.assert_not_called()

    def _fetch(self, extra, *, target="https://example.com"):
        patcher = _patch_tool_config(extra)
        try:
            with patch("deerflow.community.exa.tools.Exa") as mock_exa_cls:
                mock_exa_cls.return_value.get_contents.return_value = MagicMock(results=[MagicMock(title="Page", text="Body")])
                from deerflow.community.exa.tools import web_fetch_tool

                result = web_fetch_tool.invoke({"url": target})
                return result, mock_exa_cls
        finally:
            patcher.stop()

    def test_fetch_refuses_private_backend_without_isolation_confirmation(self):
        result, mock_exa_cls = self._fetch({"api_key": "k", "base_url": "http://127.0.0.1:8080"})
        assert result.startswith("Error:")
        assert "network_isolation_confirmed" in result
        mock_exa_cls.assert_not_called()

    def test_fetch_allows_private_backend_with_isolation_confirmed(self):
        target = "https://192.0.2.7/manual"
        result, mock_exa_cls = self._fetch({"api_key": "k", "base_url": "http://127.0.0.1:8080", "network_isolation_confirmed": "true"}, target=target)
        assert result == "# Page\n\nBody"
        mock_exa_cls.assert_called_once_with(api_key="k", base_url="http://127.0.0.1:8080")
        mock_exa_cls.return_value.get_contents.assert_called_once_with([target], text={"max_characters": 4096})

    def test_fetch_allows_public_backend(self):
        result, mock_exa_cls = self._fetch({"api_key": "k", "base_url": "https://93.184.216.34"})
        assert result == "# Page\n\nBody"
        mock_exa_cls.assert_called_once_with(api_key="k", base_url="https://93.184.216.34")


class TestWebSearchDomainFilters:
    def _search_via_http(self, extra, results=(), query="search terms"):
        from deerflow.community.exa.tools import web_search_tool

        sent: list[dict] = []

        def fake_post(url, *, data=None, headers=None, **kwargs):
            assert isinstance(data, str)
            sent.append({"url": url, "data": json.loads(data), "headers": dict(headers or {})})
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = {"results": list(results), "requestId": "req"}
            return response

        patcher = _patch_tool_config({"api_key": "test-key", **extra})
        try:
            with patch("exa_py.api.requests.post", side_effect=fake_post):
                raw = web_search_tool.invoke({"query": query})
        finally:
            patcher.stop()
        return raw, sent

    @pytest.mark.parametrize("extra", [{}, {"include_domains": [], "exclude_domains": []}])
    def test_empty_domain_filters_preserve_request_and_results(self, extra):
        raw, sent = self._search_via_http(extra, results=[{"title": "Raw", "url": "not a URL", "highlights": ["note"]}])
        parsed = json.loads(raw)
        assert parsed == [{"title": "Raw", "url": "", "snippet": "note"}]
        assert len(sent) == 1
        assert sent[0]["url"] == "https://api.exa.ai/search"
        assert "includeDomains" not in sent[0]["data"]
        assert "excludeDomains" not in sent[0]["data"]

    def test_forwards_normalized_domains_and_post_filters_results(self):
        upstream = [
            {"title": "Upper", "url": "https://EXAMPLE.com./a", "highlights": ["h1"]},
            {"title": "Guide", "url": "https://docs.example.com/guide", "highlights": ["h2"]},
            {"title": "Ad", "url": "https://ads.example.com/ad", "highlights": ["h3"]},
            {"title": "DeepAd", "url": "https://deep.ads.example.com/x", "highlights": ["h4"]},
            {"title": "Lookalike", "url": "https://example.com.evil.test/", "highlights": ["h5"]},
            {"title": "IdnaUni", "url": "https://bücher.de/book", "highlights": ["h6"]},
            {"title": "IdnaAscii", "url": "https://xn--bcher-kva.de/item", "highlights": ["h7"]},
            {"title": "Outside", "url": "https://other.org/", "highlights": ["h8"]},
        ]
        raw, sent = self._search_via_http(
            {"include_domains": ["EXAMPLE.COM.", "bücher.de", "example.com"], "exclude_domains": ["ads.example.com"]},
            results=upstream,
        )
        parsed = json.loads(raw)
        assert [row["title"] for row in parsed] == ["Upper", "Guide", "IdnaUni", "IdnaAscii"]
        assert len(sent) == 1
        assert sent[0]["url"] == "https://api.exa.ai/search"
        assert sent[0]["data"]["includeDomains"] == ["example.com", "xn--bcher-kva.de"]
        assert sent[0]["data"]["excludeDomains"] == ["ads.example.com"]

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            ({"include_domains": ["example.com"]}, ["example.com"]),
            ({"exclude_domains": ["example.com"]}, ["example.com.evil.test", "search.localhost"]),
            ({"include_domains": ["search.localhost"]}, ["search.localhost"]),
            ({"include_domains": ["unrelated.example"]}, []),
        ],
    )
    def test_domain_filters_match_original_hosts_before_url_screening(self, extra, expected):
        upstream = [{"title": host, "url": f"https://{host}/", "highlights": [host]} for host in ("example.com", "example.com.evil.test", "search.localhost")]
        raw, sent = self._search_via_http(extra, results=upstream)
        parsed = json.loads(raw)
        assert [row["title"] for row in parsed] == expected
        assert [row["url"] for row in parsed] == ["" if host == "search.localhost" else f"https://{host}/" for host in expected]
        assert len(sent) == 1

    def test_prunes_shadowed_included_domain_before_request(self):
        upstream = [
            {"title": "Blocked", "url": "https://example.com/a", "highlights": ["a"]},
            {"title": "Allowed", "url": "https://docs.org/b", "highlights": ["b"]},
        ]
        raw, sent = self._search_via_http(
            {"include_domains": ["example.com", "docs.org"], "exclude_domains": ["example.com"]},
            results=upstream,
        )
        assert [row["title"] for row in json.loads(raw)] == ["Allowed"]
        assert len(sent) == 1
        assert sent[0]["data"]["includeDomains"] == ["docs.org"]
        assert sent[0]["data"]["excludeDomains"] == ["example.com"]

    @pytest.mark.parametrize(
        "extra",
        [
            {"include_domains": ["example.com"], "exclude_domains": ["example.com"]},
            {"include_domains": ["ads.example.com"], "exclude_domains": ["example.com"]},
        ],
    )
    def test_fully_shadowed_inclusion_returns_empty_without_request(self, extra):
        raw, sent = self._search_via_http(extra, results=[{"title": "Blocked", "url": "https://example.com/", "highlights": ["x"]}])
        assert json.loads(raw) == []
        assert sent == []

    def test_fully_shadowed_inclusion_still_validates_endpoint_config(self):
        raw, sent = self._search_via_http(
            {"include_domains": ["example.com"], "exclude_domains": ["example.com"], "base_url": "ftp://invalid.example"},
        )
        assert raw.startswith("Error: Invalid Exa base_url/EXA_BASE_URL")
        assert sent == []

    @pytest.mark.parametrize(
        "url",
        [None, "", "ftp://example.com", "https://user@example.com", "https://example.com:99999", "https://example.com\\@evil.com"],
    )
    def test_malformed_result_urls_filtered_when_filter_active(self, url):
        raw, sent = self._search_via_http({"exclude_domains": ["blocked.com"]}, results=[{"title": "Bad", "url": url, "highlights": ["x"]}])
        assert json.loads(raw) == []
        assert len(sent) == 1

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    @pytest.mark.parametrize(
        "value",
        [
            None,
            "private.example",
            ["https://private.example/secret"],
            ["*.private.example"],
            ["127.0.0.1"],
            ["a.com"] * 11,
        ],
    )
    def test_invalid_domain_filters_fail_before_client_without_echoing_values(self, caplog, field, value):
        from exa_py import Exa

        from deerflow.community.exa import tools

        patcher = _patch_tool_config({"api_key": "test-key", field: value})
        try:
            with (
                caplog.at_level(logging.ERROR, logger=tools.__name__),
                patch("exa_py.api.requests.post") as mock_post,
                patch("deerflow.community.exa.tools.Exa", wraps=Exa) as mock_exa_cls,
            ):
                raw = tools.web_search_tool.invoke({"query": "private-search-query"})
        finally:
            patcher.stop()

        mock_exa_cls.assert_not_called()
        mock_post.assert_not_called()
        assert raw.startswith("Error:")
        assert field in raw
        assert "private.example" not in raw
        assert "private-search-query" not in raw
        errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1
        assert field in errors[0]
        assert "private.example" not in errors[0]
        assert "private-search-query" not in errors[0]

    def test_tool_schema_and_web_fetch_ignore_domain_settings(self):
        from deerflow.community.exa import tools

        assert set(tools.web_search_tool.args_schema.model_json_schema()["properties"]) == {"query"}
        patcher = _patch_tool_config({"api_key": "test-key", "include_domains": "invalid"})
        try:
            with patch("exa_py.api.requests.post") as mock_post:
                mock_post.return_value.status_code = 200
                mock_post.return_value.json.return_value = {"results": [{"title": "Page", "url": "https://example.com", "text": "Body"}], "requestId": "req"}
                result = tools.web_fetch_tool.invoke({"url": "https://example.com"})
        finally:
            patcher.stop()
        assert result == "# Page\n\nBody"
        mock_post.assert_called_once()
        assert mock_post.call_args.args[0] == "https://api.exa.ai/contents"
        assert json.loads(mock_post.call_args.kwargs["data"])["urls"] == ["https://example.com"]
