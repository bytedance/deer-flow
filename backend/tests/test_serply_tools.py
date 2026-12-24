"""Unit tests for the Serply community web search tool."""

import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from langchain_core.messages import ToolCall, ToolMessage

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the module-level warning flag before each test."""
    import deerflow.community.serply.tools as serply_mod

    serply_mod._api_key_warned = set()
    yield
    serply_mod._api_key_warned = set()


def _patch_config(extra: dict | None):
    """Patch get_app_config so web_search resolves to a tool config with ``extra``."""
    patcher = patch("deerflow.community.serply.tools.get_app_config")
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
    patcher, mock = _patch_config({"api_key": "test-serply-key", "max_results": 5})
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
    return [{"title": f"Result {i}", "link": f"https://example.com/{i}", "description": f"Snippet {i}", "position": i} for i in range(1, n + 1)]


def _run(query: str = "test query", max_results: int = 5) -> dict:
    from deerflow.community.serply.tools import web_search_tool

    return json.loads(web_search_tool.invoke({"query": query, "max_results": max_results}))


def _run_tool_call(query: str = "test query") -> ToolMessage:
    """Invoke the tool as an agent does, then classify the message as the harness does."""
    from deerflow.community.serply.tools import web_search_tool

    message = web_search_tool.invoke(ToolCall(type="tool_call", name="web_search", id="search-1", args={"query": query}))
    assert isinstance(message, ToolMessage)
    return normalize_tool_message(message)


def _serve_offline(monkeypatch: pytest.MonkeyPatch, payload: object, *, status: int = 200, api_key: str | None = "test-serply-key", **settings: object) -> list[httpx.Request]:
    from deerflow.community.serply import tools
    from deerflow.config.tool_config import ToolConfig

    config = ToolConfig(name="web_search", group="web", use="deerflow.community.serply.tools:web_search_tool", api_key=api_key, **settings)
    monkeypatch.delenv("SERPLY_API_KEY", raising=False)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=payload)

    client = partial(httpx.Client, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(tools, "httpx", SimpleNamespace(Client=client, HTTPStatusError=httpx.HTTPStatusError))
    return requests


def _search_offline(monkeypatch: pytest.MonkeyPatch, payload: dict, **options: object) -> tuple[dict, list[httpx.Request]]:
    requests = _serve_offline(monkeypatch, payload, **options)
    return _run("  test query  "), requests


class TestGetApiKey:
    def test_returns_config_key_when_present(self):
        patcher, _ = _patch_config({"api_key": "from-config"})
        try:
            from deerflow.community.serply.tools import _get_api_key

            assert _get_api_key("web_search") == "from-config"
        finally:
            patcher.stop()

    def test_falls_back_to_env_when_config_key_blank(self):
        patcher, _ = _patch_config({"api_key": "   "})
        try:
            with patch.dict("os.environ", {"SERPLY_API_KEY": "env-key"}):
                from deerflow.community.serply.tools import _get_api_key

                assert _get_api_key("web_search") == "env-key"
        finally:
            patcher.stop()

    def test_falls_back_to_env_when_no_config(self):
        patcher, _ = _patch_config(None)
        try:
            with patch.dict("os.environ", {"SERPLY_API_KEY": "env-only"}):
                from deerflow.community.serply.tools import _get_api_key

                assert _get_api_key("web_search") == "env-only"
        finally:
            patcher.stop()

    def test_returns_none_when_no_key_anywhere(self):
        patcher, _ = _patch_config(None)
        try:
            with patch.dict("os.environ", {}, clear=True):
                from deerflow.community.serply.tools import _get_api_key

                assert _get_api_key("web_search") is None
        finally:
            patcher.stop()


class TestCountForRequest:
    def test_returns_value_when_valid(self):
        from deerflow.community.serply.tools import _count_for_request

        assert _count_for_request(3) == 3
        assert _count_for_request("7") == 7

    def test_caps_at_serply_maximum(self):
        from deerflow.community.serply.tools import _count_for_request

        assert _count_for_request(999) == 100

    @pytest.mark.parametrize(
        "raw",
        ["oops", None, 0, -3, True, False, 3.5, float("inf")],
        ids=["invalid-string", "none", "zero", "negative", "true", "false", "non-integral-float", "yaml-inf"],
    )
    def test_invalid_values_fall_back_to_default(self, raw):
        from deerflow.community.serply.tools import _count_for_request

        assert _count_for_request(raw) == 5


class TestCoerceVertical:
    def test_accepts_known_verticals(self):
        from deerflow.community.serply.tools import _coerce_vertical

        assert _coerce_vertical(None) == "search"
        assert _coerce_vertical("news") == "news"
        assert _coerce_vertical(" Scholar ") == "scholar"

    def test_unknown_vertical_falls_back_to_search(self, caplog):
        from deerflow.community.serply.tools import _coerce_vertical

        with caplog.at_level(logging.WARNING):
            assert _coerce_vertical("images") == "search"
        assert "Invalid Serply vertical" in caplog.text


class TestWebSearchTool:
    @pytest.mark.parametrize(("vertical", "rows_key"), [("search", "results"), ("news", "entries"), ("scholar", "articles")])
    def test_filters_before_trimming_without_changing_request(self, monkeypatch: pytest.MonkeyPatch, vertical: str, rows_key: str) -> None:
        rows = [{"link": f"https://{host}/"} for host in ("ads.example.com", "docs.example.com", "news.example.com", "example.com")]
        result, requests = _search_offline(
            monkeypatch,
            {rows_key: rows},
            vertical=vertical,
            max_results=2,
            gl="fr",
            hl="en",
            include_domains=["example.com"],
            exclude_domains=["ads.example.com"],
        )

        (request,) = requests
        assert request.method == "GET"
        assert str(request.url.copy_with(query=None)) == f"https://api.serply.io/v1/{vertical}/"
        assert dict(request.url.params) == {"q": "test query", "num": "2", "gl": "fr", "hl": "en"}
        assert request.headers["X-Api-Key"] == "test-serply-key"
        assert result["total_results"] == 2
        assert [row["url"] for row in result["results"]] == ["https://docs.example.com/", "https://news.example.com/"]

    def test_scholar_filters_article_and_pdf_links_independently(self, monkeypatch: pytest.MonkeyPatch) -> None:
        paper, pdf = "https://example.com/paper", "https://docs.example.com/paper.pdf"
        blocked, unsafe = "https://ads.example.com/", "https://paper.localhost/"
        links = [(blocked, pdf), (paper, blocked), (paper, "https://other.org/"), (paper, " " + pdf), (paper, unsafe), (unsafe, pdf)]
        articles = [{"link": link, "doc": {"link": doc}} for link, doc in links]
        result, _ = _search_offline(monkeypatch, {"articles": articles}, vertical="scholar", include_domains=["example.com", "paper.localhost"], exclude_domains=["ads.example.com"])

        assert [(row["url"], row["pdf_url"]) for row in result["results"]] == [(paper, "")] * 4 + [("", pdf)]

    @pytest.mark.parametrize("settings", [{}, {"include_domains": [], "exclude_domains": []}], ids=["omitted", "empty"])
    def test_disabled_filters_keep_url_normalization(self, monkeypatch: pytest.MonkeyPatch, settings: dict) -> None:
        article = {"link": " https://example.com/", "doc": {"link": " https://other.org/paper.pdf"}}
        result, _ = _search_offline(monkeypatch, {"articles": [article]}, vertical="scholar", **settings)
        (row,) = result["results"]
        assert (row["url"], row["pdf_url"]) == ("https://example.com/", "https://other.org/paper.pdf")

    @pytest.mark.parametrize(
        ("settings", "rows"),
        [
            ({"include_domains": ["example.com"]}, [{"link": "https://example.com.evil.test/"}, {"link": " https://example.com/"}]),
            ({"exclude_domains": ["example.com"]}, [{"link": "https://docs.example.com/"}]),
            ({"exclude_domains": ["example.com"]}, []),
        ],
        ids=["outside-include", "excluded-subdomain", "empty-upstream"],
    )
    def test_active_filters_allow_empty_results(self, monkeypatch: pytest.MonkeyPatch, settings: dict, rows: list[dict]) -> None:
        result, requests = _search_offline(monkeypatch, {"results": rows}, **settings)
        assert len(requests) == 1
        assert result == {"query": "test query", "results": [], "total_results": 0}

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    def test_invalid_domains_stop_before_http(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, field: str) -> None:
        invalid = "https://private.example/path"
        result, requests = _search_offline(monkeypatch, {}, **{field: [invalid]})
        assert not requests
        assert result["query"] == "test query"
        assert field in result["error"] and field in caplog.text
        for value in (invalid, "test query"):
            assert value not in result["error"] and value not in caplog.text

    def test_invalid_filter_precedes_missing_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, requests = _search_offline(monkeypatch, {}, api_key=None, include_domains=None)
        assert not requests
        assert "include_domains" in result["error"]

    def test_filters_preserve_malformed_response_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, requests = _search_offline(monkeypatch, {"results": ["junk"]}, include_domains=["example.com"])
        assert len(requests) == 1
        assert "unexpected response format" in result["error"]

    def test_basic_search_returns_normalized_results(self, mock_config_with_key):
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"results": _search_rows(2)})
            result = _run("test query")

        assert result["query"] == "test query"
        assert result["total_results"] == 2
        assert result["results"][0] == {"title": "Result 1", "url": "https://example.com/1", "content": "Snippet 1"}

    def test_sends_correct_headers_and_params(self, mock_config_with_key):
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"results": _search_rows(1)})
            _run("  padded query  ")

        args, kwargs = mock_get.call_args
        assert args[0] == "https://api.serply.io/v1/search/"
        assert kwargs["headers"]["X-Api-Key"] == "test-serply-key"
        assert kwargs["headers"]["Accept"] == "application/json"
        assert kwargs["params"] == {"q": "padded query", "num": 5}

    def test_config_max_results_overrides_parameter(self):
        patcher, _ = _patch_config({"api_key": "k", "max_results": 2})
        try:
            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"results": _search_rows(5)})
                result = _run("q", max_results=5)
        finally:
            patcher.stop()

        assert mock_get.call_args.kwargs["params"]["num"] == 2
        assert result["total_results"] == 2

    def test_passes_through_locale_params_from_config(self):
        patcher, _ = _patch_config({"api_key": "k", "gl": "fr", "hl": "fr", "ignored": "x"})
        try:
            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"results": _search_rows(1)})
                _run("q")
        finally:
            patcher.stop()

        params = mock_get.call_args.kwargs["params"]
        assert params["gl"] == "fr"
        assert params["hl"] == "fr"
        assert "ignored" not in params

    def test_news_vertical_uses_news_endpoint_and_trims_client_side(self):
        entries = [
            {
                "title": f"Story {i}",
                "link": f"https://news.example.com/{i}",
                "summary": "<a href='x'>Genuine&nbsp;attention</a> &amp; chatbots",
                "published": "Mon, 01 Jun 2026 08:00:00 GMT",
                "source": {"title": "Example Times"},
            }
            for i in range(10)
        ]
        patcher, _ = _patch_config({"api_key": "k", "max_results": 3, "vertical": "news"})
        try:
            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"entries": entries})
                result = _run("q")
        finally:
            patcher.stop()

        assert mock_get.call_args.args[0] == "https://api.serply.io/v1/news/"
        assert result["total_results"] == 3
        first = result["results"][0]
        assert first["content"] == "Genuine\xa0attention & chatbots"
        assert first["published"] == "Mon, 01 Jun 2026 08:00:00 GMT"
        assert first["source"] == "Example Times"

    def test_scholar_vertical_maps_authors_and_citations(self):
        articles = [
            {
                "title": "Attention Is All You Need",
                "link": "https://arxiv.org/abs/1706.03762",
                "description": "The dominant sequence transduction models...",
                "author": {
                    "names": "A Vaswani, N Shazeer - NeurIPS, 2017",
                    "authors": [{"name": "A Vaswani", "link": "https://openalex.org/A1"}, {"name": "N Shazeer", "link": "https://openalex.org/A2"}],
                },
                "extras": {"citations": {"count": 120000}},
                "doc": {"link": "https://arxiv.org/pdf/1706.03762", "type": "PDF"},
            },
            {"title": "No metadata", "link": "https://example.org/paper"},
        ]
        patcher, _ = _patch_config({"api_key": "k", "vertical": "scholar"})
        try:
            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_get = mock_client.return_value.__enter__.return_value.get
                mock_get.return_value = _make_response({"articles": articles})
                result = _run("transformers")
        finally:
            patcher.stop()

        assert mock_get.call_args.args[0] == "https://api.serply.io/v1/scholar/"
        assert result["results"][0]["authors"] == ["A Vaswani", "N Shazeer"]
        assert result["results"][0]["cited_by"] == 120000
        assert result["results"][0]["pdf_url"] == "https://arxiv.org/pdf/1706.03762"
        assert result["results"][1] == {"title": "No metadata", "url": "https://example.org/paper", "content": "", "authors": [], "cited_by": 0, "pdf_url": ""}

    @pytest.mark.parametrize("settings", [{}, {"include_domains": [], "exclude_domains": []}], ids=["omitted", "empty"])
    def test_empty_results_returns_error_json(self, monkeypatch: pytest.MonkeyPatch, settings: dict) -> None:
        result, _ = _search_offline(monkeypatch, {"results": []}, **settings)
        assert result == {"error": "No results found", "query": "test query"}

    def test_missing_results_key_is_treated_as_no_results(self, mock_config_with_key):
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"results": None})
            assert _run("nothing")["error"] == "No results found"

    def test_unexpected_payload_shape_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"results": "not-a-list"})
            assert "unexpected response format" in _run("q")["error"]

        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response(["not", "a", "dict"])
            assert "unexpected response format" in _run("q")["error"]

    @pytest.mark.parametrize("rows", [["junk", "more junk"], [None, None], [1, 2], [[]], [False]])
    def test_rows_without_any_objects_return_format_error(self, mock_config_with_key, rows, caplog):
        """A non-empty rows container holding no objects is malformed, not an empty search.

        Reporting "No results found" for it would tell the agent the query
        legitimately matched nothing, hiding a broken upstream payload.
        """
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"results": rows})

            with caplog.at_level(logging.ERROR):
                result = _run("q")

        assert "unexpected response format" in result["error"]
        assert any("no usable result objects" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)

    def test_mixed_rows_keep_the_object_entries(self, mock_config_with_key):
        rows = ["junk", {"title": "Kept", "link": "https://example.com/kept", "description": "Body"}, 7]

        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.return_value = _make_response({"results": rows})
            result = _run("q")

        assert result["total_results"] == 1
        assert result["results"][0] == {"title": "Kept", "url": "https://example.com/kept", "content": "Body"}

    @pytest.mark.parametrize(
        ("vertical", "rows_key"),
        [("news", "entries"), ("scholar", "articles")],
    )
    def test_vertical_rows_without_any_objects_return_format_error(self, vertical, rows_key):
        """The news and scholar verticals share the helper, so they contain malformed rows too."""
        patcher, _ = _patch_config({"api_key": "test-serply-key", "max_results": 5, "vertical": vertical})
        try:
            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_client.return_value.__enter__.return_value.get.return_value = _make_response({rows_key: ["junk", 3]})
                result = _run("q")
        finally:
            patcher.stop()

        assert "unexpected response format" in result["error"]

    @pytest.mark.parametrize(
        ("vertical", "rows_key"),
        [("news", "entries"), ("scholar", "articles")],
    )
    def test_vertical_missing_and_empty_rows_keep_no_results(self, vertical, rows_key):
        """A missing or empty vertical container stays a legitimate empty search."""
        patcher, _ = _patch_config({"api_key": "test-serply-key", "max_results": 5, "vertical": vertical})
        try:
            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_client.return_value.__enter__.return_value.get.return_value = _make_response({rows_key: []})
                assert _run("nothing")["error"] == "No results found"

            with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                mock_client.return_value.__enter__.return_value.get.return_value = _make_response({})
                assert _run("nothing")["error"] == "No results found"
        finally:
            patcher.stop()

    def test_missing_api_key_returns_error_json_and_warns_once(self, mock_config_no_key, caplog):
        with patch.dict("os.environ", {}, clear=True), caplog.at_level(logging.WARNING):
            first = _run("q")
            second = _run("q")

        assert first == {"error": "SERPLY_API_KEY is not configured", "query": "q"}
        assert second == first
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "SERPLY_API_KEY" in warnings[0].getMessage()

    @pytest.mark.parametrize(
        ("status", "category", "settings"),
        [
            (302, "unknown", {}),
            (401, "auth", {}),
            (403, "auth", {"exclude_domains": ["example.com"]}),
            (404, "not_found", {}),
            (408, "transient", {}),
            (429, "rate_limited", {}),
            (500, "internal", {}),
            (503, "transient", {}),
        ],
    )
    def test_http_error_reports_only_provider_status(self, monkeypatch: pytest.MonkeyPatch, status: int, category: str, settings: dict) -> None:
        requests = _serve_offline(monkeypatch, {"detail": "provider-private-detail"}, status=status, **settings)
        message = _run_tool_call()

        assert len(requests) == 1
        assert json.loads(message.content) == {"error": f"Serply API error: HTTP {status}", "query": "test query"}
        assert message.artifact == {"deerflow_http_response": {"status_code": status}}
        meta = message.additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == ("error", category)
        assert "provider-private-detail" not in repr(message)
        assert _run() == json.loads(message.content)

    @pytest.mark.parametrize(
        ("payload", "settings"),
        [
            ({"results": []}, {}),
            ({"results": ["HTTP 429"]}, {}),
            (["HTTP 429"], {}),
            ({}, {"api_key": None}),
            ({}, {"include_domains": None}),
        ],
        ids=["no-results", "malformed-rows", "malformed-payload", "missing-key", "invalid-filter"],
    )
    def test_errors_without_a_failed_response_carry_no_http_status(self, monkeypatch: pytest.MonkeyPatch, payload: object, settings: dict) -> None:
        _serve_offline(monkeypatch, payload, **settings)
        message = _run_tool_call()

        assert "error" in json.loads(message.content)
        assert message.artifact is None
        meta = message.additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")

    def test_result_quoting_an_http_error_is_successful(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _serve_offline(monkeypatch, {"results": [{"title": "HTTP 429", "link": "https://example.com/"}]})
        message = _run_tool_call()

        assert json.loads(message.content)["results"][0]["title"] == "HTTP 429"
        assert message.artifact is None
        assert message.additional_kwargs[TOOL_META_KEY]["status"] == "success"

    def test_network_exception_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.side_effect = httpx.ConnectError("boom")
            message = _run_tool_call("q")

        assert json.loads(message.content) == {"error": "boom", "query": "q"}
        assert message.artifact is None

    def test_long_query_is_truncated(self, mock_config_with_key):
        with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
            mock_get = mock_client.return_value.__enter__.return_value.get
            mock_get.return_value = _make_response({"results": _search_rows(1)})
            _run("x" * 600)

        assert len(mock_get.call_args.kwargs["params"]["q"]) == 500

    def test_uses_env_key_when_config_absent(self):
        patcher, _ = _patch_config(None)
        try:
            with patch.dict("os.environ", {"SERPLY_API_KEY": "env-key"}):
                with patch("deerflow.community.serply.tools.httpx.Client") as mock_client:
                    mock_get = mock_client.return_value.__enter__.return_value.get
                    mock_get.return_value = _make_response({"results": _search_rows(1)})
                    result = _run("q")
        finally:
            patcher.stop()

        assert result["total_results"] == 1
        assert mock_get.call_args.kwargs["headers"]["X-Api-Key"] == "env-key"
