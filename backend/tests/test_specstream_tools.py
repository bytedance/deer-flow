"""Unit tests for the SpecStream community web search and fetch tools."""

import copy
import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_result

_MODULE = "deerflow.community.specstream.tools"


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the module-level warning flag before each test."""
    import deerflow.community.specstream.tools as specstream_mod

    specstream_mod._api_key_warned = set()
    yield
    specstream_mod._api_key_warned = set()


@pytest.fixture
def mock_config_with_key():
    with patch(f"{_MODULE}.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {"api_key": "test-specstream-key", "max_results": 5}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


@pytest.fixture
def mock_config_no_key():
    with patch(f"{_MODULE}.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


def _make_response(data: object) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"data": data}
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _source(n: int, **extra) -> dict:
    return {"url": f"https://example.com/{n}", "title": f"Result {n}", "site": "example.com", "snippet": f"Snippet {n}", "cited": False, **extra}


def _patch_specstream_httpx(monkeypatch, tools_mod, respond):
    client = partial(httpx.Client, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(tools_mod, "httpx", SimpleNamespace(Client=client, HTTPStatusError=httpx.HTTPStatusError))


class TestGetApiKey:
    def test_returns_config_key_when_present(self):
        with patch(f"{_MODULE}.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "from-config"}
            mock.return_value.get_tool_config.return_value = tool_config

            from deerflow.community.specstream.tools import _get_api_key

            assert _get_api_key("web_search") == "from-config"

    def test_falls_back_to_env_when_config_key_whitespace(self):
        with patch(f"{_MODULE}.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "   "}
            mock.return_value.get_tool_config.return_value = tool_config
            with patch.dict("os.environ", {"SPECSTREAM_API_KEY": "env-key"}):
                from deerflow.community.specstream.tools import _get_api_key

                assert _get_api_key("web_search") == "env-key"

    def test_uses_env_when_tool_is_not_configured(self):
        with patch(f"{_MODULE}.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {"SPECSTREAM_API_KEY": "env-only"}):
                from deerflow.community.specstream.tools import _get_api_key

                assert _get_api_key("web_fetch") == "env-only"

    def test_returns_none_when_no_key_anywhere(self):
        with patch(f"{_MODULE}.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {}, clear=True):
                from deerflow.community.specstream.tools import _get_api_key

                assert _get_api_key("web_search") is None


class TestMissingKeyMessage:
    def test_warns_once_per_tool_name(self, caplog):
        from deerflow.community.specstream.tools import _missing_key_message

        with caplog.at_level(logging.WARNING, logger=_MODULE):
            assert _missing_key_message("web_search") == "SPECSTREAM_API_KEY is not configured"
            _missing_key_message("web_search")
        assert len([r for r in caplog.records if "SPECSTREAM_API_KEY" in r.getMessage()]) == 1


class TestWebSearchTool:
    def test_basic_search_returns_normalized_results(self, mock_config_with_key):
        data = {"sources": [_source(1), _source(2)], "answer": None}

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_request = mock_client_cls.return_value.__enter__.return_value.request
            mock_request.return_value = _make_response(data)

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "python tutorial"}))

        assert parsed["query"] == "python tutorial"
        assert parsed["total_results"] == 2
        assert parsed["results"][0] == {"title": "Result 1", "url": "https://example.com/1", "snippet": "Snippet 1"}
        assert "answer" not in parsed
        assert mock_request.call_args.args == ("GET", "https://api.specstream.ai/v1/web-search")
        assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer test-specstream-key"
        assert mock_request.call_args.kwargs["params"] == {"q": "python tutorial"}

    def test_direct_answer_is_returned_with_its_page(self, mock_config_with_key):
        data = {"sources": [_source(1)], "answer": {"value": "1889", "page": "https://example.com/1", "seen_at": "2026-11-01T00:00:00Z"}}

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response(data)

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "when was it built"}))

        assert parsed["answer"] == {"value": "1889", "url": "https://example.com/1"}

    def test_answer_page_is_screened(self, mock_config_with_key):
        data = {"sources": [_source(1)], "answer": {"value": "x", "page": "http://169.254.169.254/latest/meta-data/"}}

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response(data)

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "q"}))

        assert parsed["answer"]["url"] == ""

    def test_long_query_is_cut_to_the_api_limit(self, mock_config_with_key):
        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_request = mock_client_cls.return_value.__enter__.return_value.request
            mock_request.return_value = _make_response({"sources": [_source(1)]})

            from deerflow.community.specstream.tools import web_search_tool

            web_search_tool.invoke({"query": "a" * 2500})

        assert len(mock_request.call_args.kwargs["params"]["q"]) == 2000

    def test_respects_max_results_from_config(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra["max_results"] = 2

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response({"sources": [_source(n) for n in range(5)]})

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["total_results"] == 2

    def test_caller_max_results_wins_over_config(self, mock_config_with_key):
        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response({"sources": [_source(n) for n in range(8)]})

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test", "max_results": 3}))

        assert parsed["total_results"] == 3

    def test_empty_sources_return_error_json(self, mock_config_with_key):
        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response({"sources": []})

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "No results found"

    @pytest.mark.parametrize("sources", [[], None])
    def test_answer_without_sources_is_still_returned(self, mock_config_with_key, sources):
        data = {"sources": sources, "answer": {"value": "1889", "page": "https://example.com/1"}}
        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response(data)

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "when was it built"}))

        assert "error" not in parsed
        assert parsed["answer"] == {"value": "1889", "url": "https://example.com/1"}
        assert parsed["total_results"] == 0
        assert parsed["results"] == []

    @pytest.mark.parametrize("sources", ["oops", [1, "a"]])
    def test_malformed_sources_return_format_error(self, mock_config_with_key, sources, caplog):
        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = _make_response({"sources": sources})

            from deerflow.community.specstream.tools import web_search_tool

            with caplog.at_level(logging.ERROR, logger=_MODULE):
                parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "SpecStream returned an unexpected response format"

    def test_reply_without_data_envelope_returns_format_error(self, mock_config_with_key):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"sources": []}

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = mock_resp

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "SpecStream returned an unexpected response format"

    def test_http_error_returns_error_json(self, mock_config_with_key):
        request = httpx.Request("GET", "https://api.specstream.ai/v1/web-search")
        response = httpx.Response(402, text="balance is empty", request=request)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=response)

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = mock_resp

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "SpecStream API error: HTTP 402"

    def test_network_error_returns_error_json(self, mock_config_with_key):
        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.side_effect = httpx.ConnectError("boom")

            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "boom"

    def test_missing_key_returns_error_json(self, mock_config_no_key):
        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.specstream.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "SPECSTREAM_API_KEY is not configured"
        assert parsed["query"] == "test"


class TestWebFetchTool:
    def _fetch(self, data, *, url="https://example.com/post"):
        from deerflow.community.specstream.tools import web_fetch_tool

        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={"data": data})

        transport = httpx.MockTransport(respond)
        provider_httpx = SimpleNamespace(Client=lambda **kwargs: httpx.Client(transport=transport, **kwargs), HTTPStatusError=httpx.HTTPStatusError)
        with patch(f"{_MODULE}.httpx", provider_httpx):
            return web_fetch_tool.invoke({"url": url}), requests

    def test_returns_title_and_content(self, mock_config_with_key):
        target = "https://docs.example/pages%2Fsummary?ref=one&ref=two"
        result, requests = self._fetch({"results": [{"url": target, "status": "ok", "title": "Example", "text": "Hello world"}]}, url=target)

        assert result == "# Example\n\nHello world"
        [request] = requests
        assert request.method == "POST"
        assert str(request.url) == "https://api.specstream.ai/v1/extract"
        assert request.headers["Authorization"] == "Bearer test-specstream-key"
        assert json.loads(request.content) == {"urls": [target], "format": "markdown"}

    def test_fetch_rejects_private_url_before_any_request(self, mock_config_with_key, caplog):
        caplog.set_level(logging.DEBUG, logger=_MODULE)
        marker = "private-fetch-marker"
        result, requests = self._fetch({"results": []}, url=f"https://127.0.0.1/{marker}")

        assert requests == []
        assert result.startswith("Error:")
        assert marker not in result and marker not in caplog.text

    def test_truncates_long_content(self, mock_config_with_key):
        result, _ = self._fetch({"results": [{"status": "ok", "title": "T", "text": "x" * 10000}]})

        assert len(result) == len("# T\n\n") + 4096

    def test_falls_back_to_untitled(self, mock_config_with_key):
        result, _ = self._fetch({"results": [{"status": "ok", "text": "body"}]})

        assert result.startswith("# Untitled\n\n")

    @pytest.mark.parametrize("status", ["blocked", "not_found", "empty", "unsupported", "invalid_url", "failed"])
    def test_page_that_was_not_read_returns_its_status(self, mock_config_with_key, status):
        result, _ = self._fetch({"results": [{"status": status, "text": ""}]})

        assert result == f"Error: SpecStream could not read the page ({status})"

    def test_ok_page_without_text_returns_error(self, mock_config_with_key):
        result, _ = self._fetch({"results": [{"status": "ok", "text": None}]})

        assert result == "Error: No content found"

    def test_no_results_returns_error(self, mock_config_with_key):
        result, _ = self._fetch({"results": []})

        assert result == "Error: No results found"

    def test_results_without_any_objects_returns_format_error(self, mock_config_with_key):
        result, _ = self._fetch({"results": ["oops"]})

        assert result == "Error: SpecStream returned an unexpected response format"

    def test_http_error_returns_error_string(self, mock_config_with_key):
        request = httpx.Request("POST", "https://api.specstream.ai/v1/extract")
        response = httpx.Response(402, text="balance is empty", request=request)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=response)

        with patch(f"{_MODULE}.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.request.return_value = mock_resp

            from deerflow.community.specstream.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: SpecStream API error: HTTP 402"

    def test_missing_key_returns_error_string(self, mock_config_no_key):
        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.specstream.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: SPECSTREAM_API_KEY is not configured"


class TestStructuredHTTPStatusArtifacts:
    def test_specstream_http_failure_requires_status_and_survives_deepcopy(self):
        from deerflow.community.specstream.tools import SpecStreamHTTPFailure

        with pytest.raises(TypeError):
            SpecStreamHTTPFailure("SpecStream API error: missing status")  # type: ignore[call-arg]

        failure = SpecStreamHTTPFailure("SpecStream API error: HTTP 429", 429)
        copied = copy.deepcopy(failure)
        assert isinstance(failure, str)
        assert failure.status_code == 429
        assert str(copied) == str(failure)
        assert copied.status_code == 429

    def test_tools_use_content_and_artifact_response_format(self):
        from deerflow.community.specstream.tools import web_fetch_tool, web_search_tool

        assert web_search_tool.response_format == "content_and_artifact"
        assert web_fetch_tool.response_format == "content_and_artifact"

    @pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
    @pytest.mark.parametrize(
        ("status", "category"),
        [(401, "auth"), (403, "auth"), (429, "rate_limited"), (500, "internal"), (503, "transient")],
    )
    def test_provider_http_failure_preserves_status_and_classification(self, mock_config_with_key, monkeypatch, tool_name, status, category):
        from deerflow.community.specstream import tools

        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(status, text="upstream error", request=request)

        _patch_specstream_httpx(monkeypatch, tools, respond)
        target = tools.web_search_tool if tool_name == "web_search" else tools.web_fetch_tool
        args = {"query": "test"} if tool_name == "web_search" else {"url": "https://example.com"}

        msg = target.invoke({"name": tool_name, "args": args, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == 1
        if tool_name == "web_search":
            assert json.loads(msg.content) == {"error": f"SpecStream API error: HTTP {status}", "query": "test"}
        else:
            assert msg.content == f"Error: SpecStream API error: HTTP {status}"
        assert msg.artifact == {"deerflow_http_response": {"status_code": status}}
        assert (meta["status"], meta["error_type"]) == ("error", category)

    @pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
    def test_provider_redirect_carries_no_http_artifact(self, mock_config_with_key, monkeypatch, tool_name):
        from deerflow.community.specstream import tools

        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://example.invalid/login"}, request=request)

        _patch_specstream_httpx(monkeypatch, tools, respond)
        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as unrelated:
            assert unrelated.get("https://unrelated.invalid").status_code == 200

        target = tools.web_search_tool if tool_name == "web_search" else tools.web_fetch_tool
        args = {"query": "test"} if tool_name == "web_search" else {"url": "https://example.com"}
        msg = target.invoke({"name": tool_name, "args": args, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == 1
        if tool_name == "web_search":
            assert json.loads(msg.content) == {"error": "SpecStream API error: HTTP 302", "query": "test"}
        else:
            assert msg.content == "Error: SpecStream API error: HTTP 302"
        assert msg.artifact is None
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")

    @pytest.mark.parametrize(
        ("tool_name", "scenario", "args", "expected_requests", "expected_error"),
        [
            ("web_search", "connect-error", {"query": "test"}, 1, "HTTP 503"),
            ("web_fetch", "connect-error", {"url": "https://example.com"}, 1, "Error: HTTP 503"),
            ("web_search", "malformed-payload", {"query": "test"}, 1, "SpecStream returned an unexpected response format"),
            ("web_fetch", "malformed-payload", {"url": "https://example.com"}, 1, "Error: SpecStream returned an unexpected response format"),
            ("web_fetch", "page-not-read", {"url": "https://example.com"}, 1, "Error: SpecStream could not read the page (not_found)"),
            ("web_search", "missing-key", {"query": "test"}, 0, "SPECSTREAM_API_KEY is not configured"),
            ("web_fetch", "missing-key", {"url": "https://example.com"}, 0, "Error: SPECSTREAM_API_KEY is not configured"),
            ("web_fetch", "blocked-url", {"url": "https://specstream-test-marker.localhost/page"}, 0, None),
        ],
    )
    def test_non_http_errors_carry_no_http_artifact(self, monkeypatch, tool_name, scenario, args, expected_requests, expected_error):
        from deerflow.community.specstream import tools

        if scenario == "missing-key":
            monkeypatch.delenv("SPECSTREAM_API_KEY", raising=False)
            monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra={})))
        else:
            monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra={"api_key": "k"})))

        requests = []

        def respond(request):
            requests.append(request)
            if scenario == "connect-error":
                raise httpx.ConnectError("HTTP 503", request=request)
            if scenario == "malformed-payload":
                return httpx.Response(200, json=["not", "a", "dict"])
            return httpx.Response(200, json={"data": {"results": [{"status": "not_found", "text": ""}]}})

        _patch_specstream_httpx(monkeypatch, tools, respond)
        target = tools.web_search_tool if tool_name == "web_search" else tools.web_fetch_tool
        msg = target.invoke({"name": tool_name, "args": args, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == expected_requests
        if tool_name == "web_search":
            assert json.loads(msg.content)["error"] == expected_error
        elif expected_error is not None:
            assert msg.content == expected_error
        else:
            assert msg.content.startswith("Error:")
            assert "specstream-test-marker" not in msg.content
        assert msg.artifact is None
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")

    @pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
    def test_success_tool_call_carries_no_http_artifact(self, mock_config_with_key, monkeypatch, tool_name):
        from deerflow.community.specstream import tools

        requests = []

        def respond(request):
            requests.append(request)
            if tool_name == "web_search":
                return httpx.Response(200, json={"data": {"sources": [_source(1)], "answer": None}})
            return httpx.Response(200, json={"data": {"results": [{"status": "ok", "title": "Page", "text": "Hello"}]}})

        _patch_specstream_httpx(monkeypatch, tools, respond)
        target = tools.web_search_tool if tool_name == "web_search" else tools.web_fetch_tool
        args = {"query": "test"} if tool_name == "web_search" else {"url": "https://example.com"}
        msg = target.invoke({"name": tool_name, "args": args, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == 1
        assert msg.artifact is None
        assert (meta["status"], meta["error_type"]) == ("success", None)
