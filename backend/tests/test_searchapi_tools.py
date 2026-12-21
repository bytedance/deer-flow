"""Unit tests for the SearchApi community web search tool."""

import json
import logging
from unittest.mock import MagicMock, patch

import httpx
import pytest


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the module-level warning flag before each test."""
    import deerflow.community.searchapi.tools as searchapi_mod

    searchapi_mod._api_key_warned = set()
    yield
    searchapi_mod._api_key_warned = set()


def _patch_config(extra: dict | None):
    """Patch get_app_config so web_search resolves to a tool config with ``extra``."""
    patcher = patch("deerflow.community.searchapi.tools.get_app_config")
    mock = patcher.start()
    if extra is None:
        mock.return_value.get_tool_config.return_value = None
    else:
        tool_config = MagicMock()
        tool_config.model_extra = extra
        mock.return_value.get_tool_config.return_value = tool_config
    return patcher, mock


@pytest.fixture
def mock_config_with_key():
    patcher, mock = _patch_config({"api_key": "test-searchapi-key", "max_results": 5})
    yield mock
    patcher.stop()


@pytest.fixture
def mock_config_no_key():
    patcher, mock = _patch_config({})
    yield mock
    patcher.stop()


def _make_response(payload: object) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.json.return_value = payload
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _search_rows(n: int) -> list[dict]:
    return [{"position": i, "title": f"Result {i}", "link": f"https://example.com/{i}", "snippet": f"Snippet {i}"} for i in range(1, n + 1)]


def _run(query: str = "test query", max_results: int = 5, time_range: str | None = None) -> dict:
    from deerflow.community.searchapi.tools import web_search_tool

    args: dict = {"query": query, "max_results": max_results}
    if time_range is not None:
        args["time_range"] = time_range
    return json.loads(web_search_tool.invoke(args))


ENDPOINT = "https://www.searchapi.io/api/v1/search"


class TestGetApiKey:
    def test_returns_config_key_when_present(self):
        patcher, _ = _patch_config({"api_key": "from-config"})
        try:
            from deerflow.community.searchapi.tools import _get_api_key

            assert _get_api_key("web_search") == "from-config"
        finally:
            patcher.stop()

    def test_falls_back_to_env_when_config_key_blank(self):
        patcher, _ = _patch_config({"api_key": "   "})
        try:
            with patch.dict("os.environ", {"SEARCHAPI_API_KEY": "env-key"}):
                from deerflow.community.searchapi.tools import _get_api_key

                assert _get_api_key("web_search") == "env-key"
        finally:
            patcher.stop()

    def test_falls_back_to_env_when_no_config(self):
        patcher, _ = _patch_config(None)
        try:
            with patch.dict("os.environ", {"SEARCHAPI_API_KEY": "env-key"}):
                from deerflow.community.searchapi.tools import _get_api_key

                assert _get_api_key("web_search") == "env-key"
        finally:
            patcher.stop()

    def test_returns_none_when_no_key_anywhere(self):
        patcher, _ = _patch_config({})
        try:
            with patch.dict("os.environ", {}, clear=True):
                from deerflow.community.searchapi.tools import _get_api_key

                assert _get_api_key("web_search") is None
        finally:
            patcher.stop()


class TestCountForRequest:
    def test_returns_value_when_valid(self):
        from deerflow.community.searchapi.tools import _count_for_request

        assert _count_for_request(7) == 7
        assert _count_for_request("3") == 3

    def test_caps_at_the_engine_page_size(self):
        from deerflow.community.searchapi.tools import _count_for_request

        assert _count_for_request(500) == 10
        assert _count_for_request(500, "news") == 10
        assert _count_for_request(500, "scholar") == 20
        assert _count_for_request(15, "scholar") == 15

    def test_invalid_values_fall_back_to_default(self, caplog):
        from deerflow.community.searchapi.tools import _count_for_request

        with caplog.at_level(logging.WARNING):
            assert _count_for_request("abc") == 5
            assert _count_for_request(0) == 5
            assert _count_for_request(True) == 5
        assert "Invalid SearchApi max_results" in caplog.text


class TestCoerceVertical:
    def test_accepts_known_verticals(self):
        from deerflow.community.searchapi.tools import _coerce_vertical

        assert _coerce_vertical(None) == "search"
        assert _coerce_vertical(" News ") == "news"
        assert _coerce_vertical("scholar") == "scholar"

    def test_unknown_vertical_falls_back_to_search(self, caplog):
        from deerflow.community.searchapi.tools import _coerce_vertical

        with caplog.at_level(logging.WARNING):
            assert _coerce_vertical("images") == "search"
        assert "Invalid SearchApi vertical" in caplog.text


class TestWebSearchTool:
    def test_basic_search_returns_normalized_results(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"organic_results": _search_rows(3)})
            result = _run("python")

        assert result["query"] == "python"
        assert result["total_results"] == 3
        assert result["results"][0] == {"title": "Result 1", "url": "https://example.com/1", "content": "Snippet 1"}

    def test_sends_bearer_header_and_google_engine(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"organic_results": _search_rows(1)})
            _run("python", max_results=5)

        assert mock_get.call_args.args[0] == ENDPOINT
        headers = mock_get.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Bearer test-searchapi-key"
        assert headers["User-Agent"] == "deerflow"
        params = mock_get.call_args.kwargs["params"]
        assert params == {"engine": "google", "q": "python"}

    def test_search_and_news_send_no_num_and_keep_a_page_of_ten(self):
        for vertical, engine in (("search", "google"), ("news", "google_news")):
            patcher, _ = _patch_config({"api_key": "k", "vertical": vertical, "max_results": 100})
            try:
                with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                    mock_get = mock_client.return_value.__enter__.return_value.get
                    mock_get.return_value = _make_response({"organic_results": _search_rows(12)})
                    result = _run("q", max_results=100)
            finally:
                patcher.stop()

            params = mock_get.call_args.kwargs["params"]
            assert params["engine"] == engine
            assert "num" not in params
            assert result["total_results"] == 10

    def test_scholar_sends_num_clamped_to_twenty(self):
        patcher, _ = _patch_config({"api_key": "k", "vertical": "scholar", "max_results": 50})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"organic_results": _search_rows(20)})
                result = _run("q", max_results=50)
        finally:
            patcher.stop()

        assert mock_get.call_args.kwargs["params"]["num"] == 20
        assert result["total_results"] == 20

    def test_config_max_results_overrides_parameter(self):
        patcher, _ = _patch_config({"api_key": "k", "max_results": 2})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"organic_results": _search_rows(5)})
                result = _run("q", max_results=5)
        finally:
            patcher.stop()

        assert "num" not in mock_get.call_args.kwargs["params"]
        assert result["total_results"] == 2

    def test_passes_through_locale_params_from_config(self):
        patcher, _ = _patch_config({"api_key": "k", "gl": "br", "hl": "pt"})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"organic_results": _search_rows(1)})
                _run("q")
        finally:
            patcher.stop()

        params = mock_get.call_args.kwargs["params"]
        assert params["gl"] == "br"
        assert params["hl"] == "pt"

    def test_time_range_maps_to_time_period(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"organic_results": _search_rows(1)})
            result = _run("q", time_range="week")

        assert mock_get.call_args.kwargs["params"]["time_period"] == "last_week"
        # The result says the window was applied, with no note.
        assert result["time_range"] == {"requested": "week", "applied": True}

    def test_time_range_is_omitted_without_a_window(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"organic_results": _search_rows(1)})
            result = _run("q")

        assert "time_period" not in mock_get.call_args.kwargs["params"]
        assert "time_range" not in result

    def test_news_vertical_uses_news_engine_and_trims_client_side(self):
        rows = [
            {
                "position": i,
                "title": f"Story {i}",
                "link": f"https://news.example.com/{i}",
                "snippet": f"Summary {i}",
                "source": "Example Times",
                "date": "2 days ago",
                "iso_date": "2026-10-21T07:00:00Z",
            }
            for i in range(10)
        ]
        patcher, _ = _patch_config({"api_key": "k", "max_results": 3, "vertical": "news"})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"organic_results": rows})
                result = _run("q", time_range="day")
        finally:
            patcher.stop()

        params = mock_get.call_args.kwargs["params"]
        assert params["engine"] == "google_news"
        assert params["time_period"] == "last_day"
        assert result["total_results"] == 3
        first = result["results"][0]
        assert first["content"] == "Summary 0"
        assert first["published"] == "2026-10-21T07:00:00Z"
        assert first["source"] == "Example Times"

    def test_scholar_vertical_maps_authors_and_citations(self):
        rows = [
            {
                "title": "Attention Is All You Need",
                "link": "https://arxiv.org/abs/1706.03762",
                "snippet": "The dominant sequence transduction models...",
                "publication": "A Vaswani, N Shazeer - NeurIPS, 2017 - proceedings.neurips.cc",
                "authors": [{"name": "A Vaswani", "id": "a1"}, {"name": "N Shazeer", "id": "a2"}],
                "inline_links": {"cited_by": {"total": 120000, "link": "https://scholar.google.com/scholar?cites=1"}},
                "resource": {"name": "[PDF]", "format": "PDF", "link": "https://arxiv.org/pdf/1706.03762"},
            },
            {"title": "No metadata", "link": "https://example.org/paper", "resource": {"name": "[PDF]", "format": "PDF", "link": "javascript:void(0)"}},
            {"title": "Glued stub", "link": "https://example.org/other", "resource": {"name": "[PDF]", "format": "PDF", "link": "https://scholar.google.comjavascript:void(0)"}},
            {"title": "HTML landing page", "link": "https://example.org/html", "resource": {"name": "[HTML]", "format": "HTML", "link": "https://publisher.example/landing"}},
        ]
        patcher, _ = _patch_config({"api_key": "k", "vertical": "scholar"})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"organic_results": rows})
                result = _run("transformers", time_range="year")
        finally:
            patcher.stop()

        params = mock_get.call_args.kwargs["params"]
        assert params["engine"] == "google_scholar"
        assert "time_period" not in params
        # The window was asked for and not applied, and the result says so.
        assert result["time_range"]["requested"] == "year"
        assert result["time_range"]["applied"] is False
        assert "no relative time window" in result["time_range"]["note"]
        assert result["results"][0]["authors"] == ["A Vaswani", "N Shazeer"]
        assert result["results"][0]["cited_by"] == 120000
        assert result["results"][0]["pdf_url"] == "https://arxiv.org/pdf/1706.03762"
        assert result["results"][0]["publication"].startswith("A Vaswani")
        assert result["results"][1] == {
            "title": "No metadata",
            "url": "https://example.org/paper",
            "content": "",
            "authors": [],
            "publication": "",
            "cited_by": 0,
            "pdf_url": "",
        }
        assert result["results"][2]["pdf_url"] == ""
        # An HTML resource is a landing page, not a PDF.
        assert result["results"][3]["pdf_url"] == ""

    def test_empty_results_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"organic_results": []})
            result = _run("q")

        assert result == {"error": "No results found", "query": "q"}

    def test_missing_results_key_is_treated_as_no_results(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"search_metadata": {"status": "Success"}})
            result = _run("q")

        assert result == {"error": "No results found", "query": "q"}

    def test_unexpected_payload_shape_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response(["not", "a", "dict"])
            result = _run("q")

        assert result == {"error": "SearchApi returned an unexpected response format", "query": "q"}

    def test_rows_without_any_objects_return_format_error(self, mock_config_with_key, caplog):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client, caplog.at_level(logging.ERROR):
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"organic_results": ["x", 1]})
            result = _run("q")

        assert result == {"error": "SearchApi returned an unexpected response format", "query": "q"}
        assert "no usable result objects" in caplog.text

    def test_mixed_rows_keep_the_object_entries(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"organic_results": ["junk", *_search_rows(2), None]})
            result = _run("q")

        assert [r["title"] for r in result["results"]] == ["Result 1", "Result 2"]

    def test_non_list_results_return_format_error(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"organic_results": {"title": "x"}})
            result = _run("q")

        assert result == {"error": "SearchApi returned an unexpected response format", "query": "q"}

    def test_unsafe_result_url_is_dropped(self, mock_config_with_key):
        rows = [{"title": "Local", "link": "http://127.0.0.1/admin", "snippet": "s"}]
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"organic_results": rows})
            result = _run("q")

        assert result["results"][0]["url"] == ""

    def test_missing_api_key_returns_error_json_and_warns_once(self, mock_config_no_key, caplog):
        with patch.dict("os.environ", {}, clear=True), caplog.at_level(logging.WARNING):
            first = _run("q")
            second = _run("q")

        assert first == {"error": "SEARCHAPI_API_KEY is not configured", "query": "q"}
        assert second == first
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "SEARCHAPI_API_KEY" in warnings[0].getMessage()

    def test_http_error_returns_structured_error_and_keeps_the_body_out_of_logs(self, mock_config_with_key, caplog):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = '{"error": "Invalid API key.", "echo": "secret-query-text"}'
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("401", request=MagicMock(), response=mock_resp)
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client, caplog.at_level(logging.ERROR):
            mock_client.return_value.__enter__.return_value.get.return_value = mock_resp
            result = _run("q")

        assert result == {"error": "SearchApi error: HTTP 401", "query": "q"}
        assert "HTTP 401" in caplog.text
        assert "secret-query-text" not in caplog.text

    def test_network_exception_returns_error_json_and_logs_only_the_class(self, mock_config_with_key, caplog):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client, caplog.at_level(logging.ERROR):
            mock_client.return_value.__enter__.return_value.get.side_effect = httpx.ConnectError("boom")
            result = _run("q")

        assert result == {"error": "boom", "query": "q"}
        assert "ConnectError" in caplog.text
        assert "boom" not in caplog.text

    def test_long_query_is_truncated(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"organic_results": _search_rows(1)})
            _run("x" * 600)

        assert len(mock_get.call_args.kwargs["params"]["q"]) == 500

    def test_uses_env_key_when_config_absent(self):
        patcher, _ = _patch_config(None)
        try:
            with patch.dict("os.environ", {"SEARCHAPI_API_KEY": "env-key"}):
                with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                    mock_get = mock_client.return_value.__enter__.return_value.get
                    mock_get.return_value = _make_response({"organic_results": _search_rows(1)})
                    result = _run("q")
        finally:
            patcher.stop()

        assert result["total_results"] == 1
        assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer env-key"


def _redirect_rows(n: int) -> list[dict]:
    return [
        {
            "position": i,
            "title": f"Story {i}",
            "link": f"https://www.google.com/goto?url=CAESredirect{i}",
            "link_token": f"token-{i}",
            "snippet": f"Summary {i}",
        }
        for i in range(1, n + 1)
    ]


class TestRedirectResolution:
    def test_redirects_are_resolved_in_one_batch_for_the_selected_rows(self):
        patcher, _ = _patch_config({"api_key": "k", "vertical": "news", "max_results": 3})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                client = mock_client.return_value.__enter__.return_value
                client.get.return_value = _make_response({"organic_results": _redirect_rows(10)})
                client.post.return_value = _make_response({"results": [{"id": str(i), "link": f"https://publisher.example.com/{i + 1}"} for i in range(3)]})
                result = _run("q", max_results=3)
        finally:
            patcher.stop()

        assert client.post.call_count == 1
        call = client.post.call_args
        assert call.args[0] == ENDPOINT
        assert call.kwargs["params"] == {"engine": "google_resolve"}
        assert call.kwargs["headers"]["Authorization"] == "Bearer k"
        # Only the three rows selected for output are sent.
        assert call.kwargs["json"] == {"results": [{"link_token": f"token-{i}", "id": str(i - 1)} for i in range(1, 4)]}
        assert [r["url"] for r in result["results"]] == [f"https://publisher.example.com/{i}" for i in range(1, 4)]
        assert all("url_is_redirect" not in r for r in result["results"])

    def test_rows_without_a_token_are_left_alone(self, mock_config_with_key):
        rows = _search_rows(2) + _redirect_rows(1)
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            client = mock_client.return_value.__enter__.return_value
            client.get.return_value = _make_response({"organic_results": rows})
            client.post.return_value = _make_response({"results": [{"id": "2", "link": "https://publisher.example.com/1"}]})
            result = _run("q")

        assert client.post.call_args.kwargs["json"] == {"results": [{"link_token": "token-1", "id": "2"}]}
        assert [r["url"] for r in result["results"]] == ["https://example.com/1", "https://example.com/2", "https://publisher.example.com/1"]

    def test_no_resolver_call_when_no_row_has_a_token(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            client = mock_client.return_value.__enter__.return_value
            client.get.return_value = _make_response({"organic_results": _search_rows(3)})
            _run("q")

        client.post.assert_not_called()

    def test_unresolved_rows_keep_the_redirect_and_say_so(self, mock_config_with_key):
        resolver_answer = {
            "results": [
                {"id": "0", "link": "https://publisher.example.com/1"},
                # Not ready yet: the resolver hands the token back.
                {"id": "1", "link_token": "token-2"},
            ],
            "retry_after": 17,
        }
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            client = mock_client.return_value.__enter__.return_value
            client.get.return_value = _make_response({"organic_results": _redirect_rows(2)})
            client.post.return_value = _make_response(resolver_answer)
            result = _run("q")

        first, second = result["results"]
        assert first["url"] == "https://publisher.example.com/1"
        assert "url_is_redirect" not in first
        assert second["url"] == "https://www.google.com/goto?url=CAESredirect2"
        assert second["url_is_redirect"] is True

    def test_resolved_destination_goes_through_url_screening(self, mock_config_with_key):
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
            client = mock_client.return_value.__enter__.return_value
            client.get.return_value = _make_response({"organic_results": _redirect_rows(1)})
            client.post.return_value = _make_response({"results": [{"id": "0", "link": "http://169.254.169.254/latest/meta-data"}]})
            result = _run("q")

        assert result["results"][0]["url"] == ""
        assert "url_is_redirect" not in result["results"][0]

    def test_resolver_http_error_keeps_the_search_results(self, mock_config_with_key, caplog):
        failing = MagicMock()
        failing.status_code = 503
        failing.text = '{"error": "echo secret-query-text"}'
        failing.raise_for_status.side_effect = httpx.HTTPStatusError("503", request=MagicMock(), response=failing)
        with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client, caplog.at_level(logging.WARNING):
            client = mock_client.return_value.__enter__.return_value
            client.get.return_value = _make_response({"organic_results": _redirect_rows(2)})
            client.post.return_value = failing
            result = _run("q")

        assert result["total_results"] == 2
        assert all(r["url_is_redirect"] is True for r in result["results"])
        assert "HTTP 503" in caplog.text
        assert "secret-query-text" not in caplog.text

    def test_resolver_network_error_or_bad_payload_keeps_the_search_results(self, mock_config_with_key):
        for side_effect, payload in ((httpx.ReadTimeout("slow"), None), (None, {"results": "nope"}), (None, ["not", "a", "dict"])):
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                client = mock_client.return_value.__enter__.return_value
                client.get.return_value = _make_response({"organic_results": _redirect_rows(1)})
                if side_effect is not None:
                    client.post.side_effect = side_effect
                else:
                    client.post.return_value = _make_response(payload)
                result = _run("q")

            assert result["results"][0]["url"] == "https://www.google.com/goto?url=CAESredirect1"
            assert result["results"][0]["url_is_redirect"] is True

    def test_resolve_links_false_skips_the_request(self):
        patcher, _ = _patch_config({"api_key": "k", "resolve_links": False})
        try:
            with patch("deerflow.community.searchapi.tools.httpx.Client") as mock_client:
                client = mock_client.return_value.__enter__.return_value
                client.get.return_value = _make_response({"organic_results": _redirect_rows(1)})
                result = _run("q")
        finally:
            patcher.stop()

        client.post.assert_not_called()
        assert result["results"][0]["url_is_redirect"] is True
