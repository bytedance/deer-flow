"""Unit tests for the NestDaddy community web search tool.

HTTP is served by an offline ``httpx.MockTransport`` injected through the
provider module's own ``httpx`` reference, so the real client builds the URL,
encodes the query and headers, and decodes the response.
"""

import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import httpx
import pytest

_MODULE = "deerflow.community.nestdaddy.tools"


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the module-level warning flag before each test."""
    import deerflow.community.nestdaddy.tools as nestdaddy_mod

    nestdaddy_mod._api_key_warned = set()
    yield
    nestdaddy_mod._api_key_warned = set()


@pytest.fixture
def mock_config_with_key():
    with patch(f"{_MODULE}.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {"api_key": "test-nestdaddy-key", "max_results": 5}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


@pytest.fixture
def mock_config_no_key():
    with patch(f"{_MODULE}.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


def _result(n: int, **extra) -> dict:
    return {"title": f"Result {n}", "url": f"https://example.com/{n}", "snippet": f"Snippet {n}", "domain": "example.com", "type": "web", **extra}


def _body(results: object, **extra) -> dict:
    return {"success": True, "api": "search", "query": "q", "results": results, **extra}


def _serve(monkeypatch, handler) -> list[httpx.Request]:
    """Route the provider's HTTP calls to ``handler`` through an offline transport.

    Only the provider module's ``httpx`` reference is replaced; the shared
    ``httpx`` module stays intact. Returns the requests the real client sent.
    """
    import deerflow.community.nestdaddy.tools as tools

    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    client = partial(httpx.Client, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(tools, "httpx", SimpleNamespace(Client=client, HTTPStatusError=httpx.HTTPStatusError))
    return sent


def _json(body: object):
    return lambda request: httpx.Response(200, json=body)


def _params(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.url.query.decode())


class TestGetApiKey:
    def test_returns_config_key_when_present(self):
        with patch(f"{_MODULE}.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "from-config"}
            mock.return_value.get_tool_config.return_value = tool_config
            from deerflow.community.nestdaddy.tools import _get_api_key

            assert _get_api_key("web_search") == "from-config"

    def test_falls_back_to_env(self, monkeypatch):
        monkeypatch.setenv("NESTDADDY_API_KEY", "from-env")
        with patch(f"{_MODULE}.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            from deerflow.community.nestdaddy.tools import _get_api_key

            assert _get_api_key("web_search") == "from-env"

    def test_returns_none_without_any_key(self, monkeypatch):
        monkeypatch.delenv("NESTDADDY_API_KEY", raising=False)
        with patch(f"{_MODULE}.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            from deerflow.community.nestdaddy.tools import _get_api_key

            assert _get_api_key("web_search") is None


class TestWebSearchTool:
    def test_missing_key_returns_error_and_warns_once(self, mock_config_no_key, monkeypatch, caplog):
        monkeypatch.delenv("NESTDADDY_API_KEY", raising=False)
        sent = _serve(monkeypatch, _json(_body([_result(1)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        with caplog.at_level(logging.WARNING):
            first = json.loads(web_search_tool.invoke({"query": "test"}))
            web_search_tool.invoke({"query": "test"})
        assert first["error"] == "NESTDADDY_API_KEY is not configured"
        assert sum("NestDaddy API key is not set" in r.message for r in caplog.records) == 1
        assert sent == []

    def test_sends_key_query_and_limit(self, mock_config_with_key, monkeypatch):
        sent = _serve(monkeypatch, _json(_body([_result(1)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        web_search_tool.invoke({"query": "  ai agents  ", "max_results": 3})
        assert len(sent) == 1
        request = sent[0]
        assert request.method == "GET"
        assert str(request.url.copy_with(query=None)) == "https://nestdaddy.com/api/v1/search"
        assert request.headers["X-API-Key"] == "test-nestdaddy-key"
        assert _params(request) == {"q": ["ai agents"], "limit": ["3"]}

    def test_uses_configured_max_results_when_omitted(self, mock_config_with_key, monkeypatch):
        sent = _serve(monkeypatch, _json(_body([_result(i) for i in range(8)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert _params(sent[0])["limit"] == ["5"]
        assert output["total_results"] == 5

    def test_clamps_max_results_to_api_cap(self, mock_config_with_key, monkeypatch):
        sent = _serve(monkeypatch, _json(_body([_result(1)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        web_search_tool.invoke({"query": "ai agents", "max_results": 500})
        assert int(_params(sent[0])["limit"][0]) <= 50

    def test_truncates_long_query(self, mock_config_with_key, monkeypatch):
        sent = _serve(monkeypatch, _json(_body([_result(1)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        web_search_tool.invoke({"query": "x" * 900})
        assert len(_params(sent[0])["q"][0]) == 500

    @pytest.mark.parametrize("query", ["", "   ", "a", " 字 "])
    def test_short_query_is_rejected_without_http_call(self, mock_config_with_key, monkeypatch, query):
        sent = _serve(monkeypatch, _json(_body([_result(1)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": query}))
        assert sent == []
        assert output == {"error": "Query must contain at least 2 characters after trimming whitespace", "query": query}

    def test_two_character_unicode_query_is_sent_trimmed_and_encoded(self, mock_config_with_key, monkeypatch):
        sent = _serve(monkeypatch, _json(_body([_result(1)])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": " 字节 "}))
        assert b"q=%E5%AD%97%E8%8A%82" in sent[0].url.query
        assert _params(sent[0])["q"] == ["字节"]
        assert output["total_results"] == 1

    def test_normalizes_results(self, mock_config_with_key, monkeypatch):
        news = {"title": "News", "url": "https://news.example.com/a", "description": "From description", "published_timestamp": "2026-11-26T13:00:00+08:00"}
        _serve(monkeypatch, _json(_body([_result(1, published_date=""), news])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["query"] == "ai agents"
        assert output["total_results"] == 2
        assert output["results"][0] == {"title": "Result 1", "url": "https://example.com/1", "snippet": "Snippet 1"}
        assert output["results"][1]["snippet"] == "From description"
        assert output["results"][1]["published"] == "2026-11-26T13:00:00+08:00"

    def test_unsafe_result_url_is_dropped(self, mock_config_with_key, monkeypatch):
        _serve(monkeypatch, _json(_body([_result(1, url="http://127.0.0.1/admin")])))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["results"][0]["url"] != "http://127.0.0.1/admin"

    @pytest.mark.parametrize("results", [[], None])
    def test_empty_results_report_no_results(self, mock_config_with_key, monkeypatch, results):
        _serve(monkeypatch, _json(_body(results)))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"] == "No results found"

    @pytest.mark.parametrize("results", ["oops", {"a": 1}, ["x", 1]])
    def test_malformed_results_report_format_error(self, mock_config_with_key, monkeypatch, results):
        _serve(monkeypatch, _json(_body(results)))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"] == "NestDaddy returned an unexpected response format"

    def test_non_object_body_reports_format_error(self, mock_config_with_key, monkeypatch):
        _serve(monkeypatch, _json(["not", "an", "object"]))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"] == "NestDaddy returned an unexpected response format"

    def test_invalid_json_reports_request_failure(self, mock_config_with_key, monkeypatch):
        _serve(monkeypatch, lambda request: httpx.Response(200, text="<html>not json</html>"))
        from deerflow.community.nestdaddy.tools import web_search_tool

        output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"].startswith("NestDaddy request failed: ")

    def test_success_false_reports_stable_error_without_upstream_detail(self, mock_config_with_key, monkeypatch, caplog):
        _serve(monkeypatch, _json({"success": False, "error": "secret-detail-from-upstream"}))
        from deerflow.community.nestdaddy.tools import web_search_tool

        with caplog.at_level(logging.ERROR):
            output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"] == "NestDaddy API error: the request was not successful"
        assert "secret-detail-from-upstream" not in caplog.text

    def test_http_error_reports_status_and_keeps_body_out_of_logs(self, mock_config_with_key, monkeypatch, caplog):
        _serve(monkeypatch, lambda request: httpx.Response(503, text="upstream body with the query q=private"))
        from deerflow.community.nestdaddy.tools import web_search_tool

        with caplog.at_level(logging.ERROR):
            output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"] == "NestDaddy API error: HTTP 503"
        assert "HTTP 503" in caplog.text
        assert "upstream body" not in caplog.text

    def test_network_error_returns_exception_class_only(self, mock_config_with_key, monkeypatch, caplog):
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connect to 10.0.0.5 failed: private detail", request=request)

        _serve(monkeypatch, fail)
        from deerflow.community.nestdaddy.tools import web_search_tool

        with caplog.at_level(logging.ERROR):
            output = json.loads(web_search_tool.invoke({"query": "ai agents"}))
        assert output["error"] == "NestDaddy request failed: ConnectError"
        assert output["query"] == "ai agents"
        assert "private detail" not in caplog.text
