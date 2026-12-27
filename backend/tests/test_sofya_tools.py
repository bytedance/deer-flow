"""Unit tests for the Sofya community web search and fetch tools."""

import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    """Reset the module-level warning flag before each test."""
    import deerflow.community.sofya.tools as sofya_mod

    sofya_mod._api_key_warned = set()
    yield
    sofya_mod._api_key_warned = set()


@pytest.fixture
def mock_config_with_key():
    with patch("deerflow.community.sofya.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {"api_key": "test-sofya-key", "max_results": 5}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


@pytest.fixture
def mock_config_no_key():
    with patch("deerflow.community.sofya.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


def _make_response(payload: object) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.json.return_value = payload
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _make_search_response(results: list) -> MagicMock:
    return _make_response({"query": "test", "results": results})


def _make_fetch_response(results: list) -> MagicMock:
    return _make_response({"results": results})


def _search_offline(monkeypatch: pytest.MonkeyPatch, rows: list, **settings: object) -> tuple[dict, list[dict]]:
    from deerflow.community.sofya import tools
    from deerflow.config.tool_config import ToolConfig

    config = ToolConfig(name="web_search", group="web", use="deerflow.community.sofya.tools:web_search_tool", api_key="test-key", **settings)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"results": rows})

    client = partial(httpx.Client, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(tools, "httpx", SimpleNamespace(Client=client, HTTPStatusError=httpx.HTTPStatusError))
    return json.loads(tools.web_search_tool.invoke({"query": "test query", "time_range": "week"})), requests


class TestGetApiKey:
    def test_returns_config_key_when_present(self):
        with patch("deerflow.community.sofya.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "from-config"}
            mock.return_value.get_tool_config.return_value = tool_config

            from deerflow.community.sofya.tools import _get_api_key

            assert _get_api_key("web_search") == "from-config"

    def test_falls_back_to_env_when_config_key_whitespace(self):
        with patch("deerflow.community.sofya.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "   "}
            mock.return_value.get_tool_config.return_value = tool_config
            with patch.dict("os.environ", {"SOFYA_API_KEY": "env-key"}):
                from deerflow.community.sofya.tools import _get_api_key

                assert _get_api_key("web_search") == "env-key"

    def test_uses_env_when_tool_is_not_configured(self):
        with patch("deerflow.community.sofya.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {"SOFYA_API_KEY": "env-only"}):
                from deerflow.community.sofya.tools import _get_api_key

                assert _get_api_key("web_fetch") == "env-only"

    def test_returns_none_when_no_key_anywhere(self):
        with patch("deerflow.community.sofya.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {}, clear=True):
                from deerflow.community.sofya.tools import _get_api_key

                assert _get_api_key("web_search") is None

    def test_returns_none_when_env_key_whitespace(self):
        with patch("deerflow.community.sofya.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {"SOFYA_API_KEY": "   "}):
                from deerflow.community.sofya.tools import _get_api_key

                assert _get_api_key("web_search") is None

    def test_reads_config_for_requested_tool_name(self):
        with patch("deerflow.community.sofya.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "fetch-key"}
            mock.return_value.get_tool_config.return_value = tool_config

            from deerflow.community.sofya.tools import _get_api_key

            assert _get_api_key("web_fetch") == "fetch-key"
            mock.return_value.get_tool_config.assert_called_with("web_fetch")


class TestCoerceMaxResults:
    def test_returns_value_when_valid_positive_int(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results(3) == 3

    def test_returns_value_for_numeric_string(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results("7") == 7

    def test_caps_value_at_default_maximum(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results(999) == 20

    def test_returns_default_for_non_numeric_string(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results("oops") == 5

    def test_returns_default_for_none(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results(None) == 5

    def test_returns_default_for_zero_or_negative(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results(0) == 5
        assert _coerce_max_results(-3) == 5


class TestMissingKeyMessage:
    def test_warns_once_per_tool_name(self, caplog):
        import deerflow.community.sofya.tools as sofya_mod

        with caplog.at_level(logging.WARNING):
            sofya_mod._missing_key_message("web_search")
            sofya_mod._missing_key_message("web_search")

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "web_search" in warnings[0].getMessage()

    def test_warns_separately_for_each_tool(self, caplog):
        import deerflow.community.sofya.tools as sofya_mod

        with caplog.at_level(logging.WARNING):
            sofya_mod._missing_key_message("web_search")
            sofya_mod._missing_key_message("web_fetch")

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2


class TestWebSearchTool:
    def test_basic_search_returns_normalized_results(self, mock_config_with_key):
        results = [
            {"title": "Result 1", "url": "https://example.com/1", "content": "Page content 1", "description": "Snippet 1"},
            {"title": "Result 2", "url": "https://example.com/2", "content": "Page content 2", "description": "Snippet 2"},
        ]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "python tutorial"}))

        assert parsed["query"] == "python tutorial"
        assert parsed["total_results"] == 2
        assert parsed["results"][0] == {"title": "Result 1", "url": "https://example.com/1", "content": "Page content 1"}
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer test-sofya-key"
        assert mock_post.call_args.kwargs["json"]["query"] == "python tutorial"
        assert mock_post.call_args.kwargs["json"]["search_depth"] == "basic"
        assert "freshness" not in mock_post.call_args.kwargs["json"]

    def test_falls_back_to_description_when_content_is_empty(self, mock_config_with_key):
        results = [{"title": "Result", "url": "https://example.com", "content": "", "description": "Snippet"}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["results"][0]["content"] == "Snippet"

    def test_time_range_is_sent_as_freshness(self, mock_config_with_key):
        results = [{"title": "Result", "url": "https://example.com", "content": "Body"}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            web_search_tool.invoke({"query": "test", "time_range": "week"})

        assert mock_post.call_args.kwargs["json"]["freshness"] == "week"

    def test_search_depth_can_be_set_from_config(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "search_depth": "snippets",
        }
        results = [{"title": "Result", "url": "https://example.com", "description": "Snippet"}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            web_search_tool.invoke({"query": "test"})

        assert mock_post.call_args.kwargs["json"]["search_depth"] == "snippets"

    def test_non_string_content_does_not_raise(self, mock_config_with_key):
        results = [
            {"title": "Numeric", "url": "https://example.com/1", "content": 12345},
            {"title": "Listy", "url": "https://example.com/2", "content": None, "description": ["a", "b"]},
        ]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["results"][0]["content"] == "12345"
        assert parsed["results"][1]["content"] == "['a', 'b']"

    def test_result_content_is_capped_by_default(self, mock_config_with_key):
        results = [{"title": "Result", "url": "https://example.com", "content": "x" * 9000}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert len(parsed["results"][0]["content"]) == 2000

    def test_contents_max_characters_from_config(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "contents_max_characters": 100,
        }
        results = [{"title": "Result", "url": "https://example.com", "content": "x" * 9000}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert len(parsed["results"][0]["content"]) == 100

    def test_contents_max_characters_zero_disables_the_cap(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "contents_max_characters": 0,
        }
        results = [{"title": "Result", "url": "https://example.com", "content": "x" * 9000}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert len(parsed["results"][0]["content"]) == 9000

    def test_invalid_contents_max_characters_falls_back_to_default(self):
        from deerflow.community.sofya.tools import _coerce_content_limit

        assert _coerce_content_limit("oops") == 2000
        assert _coerce_content_limit(None) == 2000
        assert _coerce_content_limit(-5) == 2000
        assert _coerce_content_limit(0) == 0
        assert _coerce_content_limit("150") == 150

    def test_default_search_stays_under_the_externalize_threshold(self, mock_config_with_key):
        """Five capped results must stay inline rather than being persisted to disk."""
        results = [{"title": f"R{i}", "url": f"https://example.com/{i}", "content": "x" * 20000} for i in range(5)]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            output = web_search_tool.invoke({"query": "test"})

        assert len(output) < 12000

    def test_caller_max_results_wins_over_config(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "max_results": 5,
        }
        results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "content": f"C{i}"} for i in range(10)]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test", "max_results": 8}))

        assert parsed["total_results"] == 8
        assert mock_post.call_args.kwargs["json"]["max_results"] == 8

    def test_unsupported_search_depth_falls_back_with_warning(self, mock_config_with_key, caplog):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "search_depth": "advanced",
        }
        results = [{"title": "Result", "url": "https://example.com", "content": "Body"}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            with caplog.at_level(logging.WARNING):
                web_search_tool.invoke({"query": "test"})

        assert mock_post.call_args.kwargs["json"]["search_depth"] == "basic"
        assert any("search_depth" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)

    def test_search_depth_is_normalized(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "search_depth": " Snippets ",
        }
        results = [{"title": "Result", "url": "https://example.com", "description": "Snippet"}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            web_search_tool.invoke({"query": "test"})

        assert mock_post.call_args.kwargs["json"]["search_depth"] == "snippets"

    def test_respects_max_results_from_config(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "max_results": 3,
        }
        results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "content": f"C{i}"} for i in range(10)]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["total_results"] == 3
        assert mock_post.call_args.kwargs["json"]["max_results"] == 3

    def test_config_max_results_is_capped(self, mock_config_with_key):
        mock_config_with_key.return_value.get_tool_config.return_value.model_extra = {
            "api_key": "test-key",
            "max_results": 999,
        }
        results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "content": f"C{i}"} for i in range(30)]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["total_results"] == 20
        assert mock_post.call_args.kwargs["json"]["max_results"] == 20

    def test_max_results_parameter_accepted(self, mock_config_no_key):
        """Tool accepts max_results as a call parameter when config does not override it."""
        results = [{"title": f"R{i}", "url": f"https://x.com/{i}", "content": f"C{i}"} for i in range(10)]

        with patch.dict("os.environ", {"SOFYA_API_KEY": "env-key"}):
            with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
                mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

                from deerflow.community.sofya.tools import web_search_tool

                parsed = json.loads(web_search_tool.invoke({"query": "test", "max_results": 2}))

        assert parsed["total_results"] == 2

    def test_domain_filters_apply_before_limit_and_preserve_request(self, monkeypatch):
        dropped = ["https://ads.example.com/", "https://example.com.evil.test/", " https://example.com/"]
        kept = ["https://docs.example.com/", "https://example.com/"]
        rows = [{"url": url, "content": url} for url in [*dropped, *kept, "https://example.com/last"]]
        result, requests = _search_offline(monkeypatch, rows, include_domains=["EXAMPLE.COM."], exclude_domains=["ads.example.com"], max_results=2)
        assert requests == [{"query": "test query", "max_results": 2, "search_depth": "basic", "freshness": "week"}]
        assert result["total_results"] == 2
        assert result["results"] == [{"title": "", "url": url, "content": url} for url in kept]

    @pytest.mark.parametrize("rows", [[], [{"url": "https://docs.example.com/"}]], ids=["empty-upstream", "all-excluded"])
    def test_active_filter_allows_empty_results(self, monkeypatch, rows):
        result, requests = _search_offline(monkeypatch, rows, exclude_domains=["example.com"])
        assert len(requests) == 1
        assert result == {"query": "test query", "total_results": 0, "results": []}

    @pytest.mark.parametrize("settings", [{}, {"include_domains": [], "exclude_domains": []}], ids=["omitted", "empty"])
    def test_empty_results_return_error_json(self, monkeypatch, settings):
        result, _ = _search_offline(monkeypatch, [], **settings)
        assert result == {"error": "No results found", "query": "test query"}

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    def test_invalid_domain_filters_stop_before_http(self, monkeypatch, caplog, field):
        invalid = "https://private.example/path"
        result, requests = _search_offline(monkeypatch, [], **{field: [invalid]})
        assert not requests
        assert field in result["error"] and field in caplog.text
        for value in (invalid, "test query"):
            assert value not in result["error"] and value not in caplog.text

    def test_unexpected_results_type_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_response({"results": "nope"})

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "Sofya returned an unexpected response format"

    @pytest.mark.parametrize("results", [["a", "b"], [None, None], [1, 2], [[]], [False]])
    def test_results_without_any_objects_returns_format_error(self, mock_config_with_key, results, caplog):
        """A non-empty `results` holding no objects is malformed, not an empty search."""
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            with caplog.at_level(logging.ERROR):
                parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "Sofya returned an unexpected response format"
        assert any("no usable result objects" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)

    def test_mixed_results_keep_the_object_entries(self, mock_config_with_key):
        results = ["junk", {"title": "Kept", "url": "https://example.com/1", "content": "Body"}, 7]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response(results)

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["total_results"] == 1
        assert parsed["results"][0] == {"title": "Kept", "url": "https://example.com/1", "content": "Body"}

    def test_http_error_returns_error_json(self, mock_config_with_key):
        request = httpx.Request("POST", "https://sofya.co/v1/search")
        response = httpx.Response(402, text="Insufficient credits", request=request)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=response)

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "Sofya API error: HTTP 402"

    @pytest.mark.parametrize(
        ("status_code", "category"),
        [(401, "auth"), (403, "auth"), (429, "rate_limited"), (500, "internal"), (503, "transient")],
    )
    def test_http_errors_report_status_in_artifact_and_classify(self, mock_config_with_key, status_code, category):
        from langchain_core.messages import ToolCall, ToolMessage

        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message
        from deerflow.community.sofya.tools import web_search_tool

        request = httpx.Request("POST", "https://sofya.co/v1/search")
        response = httpx.Response(status_code, text="private provider body", request=request)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=response)
        call = ToolCall(type="tool_call", name="web_search", id="sofya-search-1", args={"query": "test"})

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp
            message = web_search_tool.invoke(call)

        assert isinstance(message, ToolMessage)
        assert message.tool_call_id == "sofya-search-1"
        assert message.content == json.dumps({"error": f"Sofya API error: HTTP {status_code}", "query": "test"})
        assert message.artifact == {"deerflow_http_response": {"status_code": status_code}}
        assert "private provider body" not in message.content
        meta = normalize_tool_message(message).additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == ("error", category)

    def test_successful_search_has_no_status_artifact(self, mock_config_with_key):
        from langchain_core.messages import ToolCall

        from deerflow.community.sofya.tools import web_search_tool

        call = ToolCall(type="tool_call", name="web_search", id="sofya-search-ok", args={"query": "test"})
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response([{"title": "Result", "url": "https://example.com", "content": "Body"}])
            message = web_search_tool.invoke(call)

        assert message.artifact is None
        assert json.loads(message.content)["total_results"] == 1

    def test_non_http_search_failures_have_no_status_artifact(self, mock_config_with_key):
        from langchain_core.messages import ToolCall

        from deerflow.community.sofya.tools import web_search_tool

        call = ToolCall(type="tool_call", name="web_search", id="sofya-search-fail", args={"query": "test"})
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_search_response("nope")
            malformed = web_search_tool.invoke(call)
        assert malformed.artifact is None
        assert json.loads(malformed.content)["error"] == "Sofya returned an unexpected response format"

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.side_effect = httpx.ConnectError("boom")
            network = web_search_tool.invoke(call)
        assert network.artifact is None
        assert json.loads(network.content)["error"] == "boom"

    def test_missing_key_has_no_status_artifact(self, mock_config_no_key):
        from langchain_core.messages import ToolCall

        from deerflow.community.sofya.tools import web_search_tool

        call = ToolCall(type="tool_call", name="web_search", id="sofya-search-key", args={"query": "test"})
        with patch.dict("os.environ", {}, clear=True):
            missing_key = web_search_tool.invoke(call)
        assert missing_key.artifact is None
        assert "SOFYA_API_KEY" in json.loads(missing_key.content)["error"]

    def test_network_error_returns_error_json(self, mock_config_with_key):
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.side_effect = httpx.ConnectError("boom")

            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "boom"

    def test_missing_key_returns_error_json(self, mock_config_no_key):
        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.sofya.tools import web_search_tool

            parsed = json.loads(web_search_tool.invoke({"query": "test"}))

        assert parsed["error"] == "SOFYA_API_KEY is not configured"
        assert parsed["query"] == "test"


class TestWebFetchTool:
    def test_screens_url_before_provider_call(self, mock_config_with_key, monkeypatch, caplog):
        from deerflow.community.sofya import tools

        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"content": "Article."}]})

        client = partial(httpx.Client, transport=httpx.MockTransport(respond))
        monkeypatch.setattr(tools, "httpx", SimpleNamespace(Client=client, HTTPStatusError=httpx.HTTPStatusError))
        monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: pytest.fail("Hosted fetch must leave DNS to the provider"))
        caplog.set_level(logging.DEBUG, logger=tools.__name__)

        result = tools.web_fetch_tool.invoke({"url": "https://sofya-test-marker.localhost/article"})
        assert requests == []
        assert result.startswith("Error:")
        assert "sofya-test-marker" not in result
        assert "sofya-test-marker" not in caplog.text

        public_url = "https://reader.example.com:443/articles/a%2Fb?tag=a%20b"
        assert "Article." in tools.web_fetch_tool.invoke({"url": public_url})
        [payload] = requests
        assert payload["urls"] == [public_url]

    def test_returns_title_and_content(self, mock_config_with_key):
        results = [{"title": "Example Page", "url": "https://example.com", "content": "# Markdown body", "success": True}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_post = mock_client_cls.return_value.__enter__.return_value.post
            mock_post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# Example Page\n\n# Markdown body"
        assert mock_post.call_args.kwargs["json"] == {"urls": ["https://example.com"]}

    def test_truncates_long_content(self, mock_config_with_key):
        results = [{"title": "Long", "url": "https://example.com", "content": "x" * 9000, "success": True}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert len(result) == len("# Long\n\n") + 4096

    def test_non_string_content_does_not_raise(self, mock_config_with_key):
        results = [{"title": "Numeric", "url": "https://example.com", "content": 12345, "success": True}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# Numeric\n\n12345"

    def test_missing_content_still_reports_no_content(self, mock_config_with_key):
        results = [{"title": "Empty", "url": "https://example.com", "content": None, "success": True}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: No content found"

    def test_falls_back_to_untitled(self, mock_config_with_key):
        results = [{"title": "", "url": "https://example.com", "content": "Body", "success": True}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# Untitled\n\nBody"

    def test_failed_result_returns_its_error(self, mock_config_with_key):
        results = [{"url": "https://example.com", "success": False, "error": "404 Not Found"}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: 404 Not Found"

    def test_empty_content_returns_error(self, mock_config_with_key):
        results = [{"title": "Empty", "url": "https://example.com", "content": "", "success": True}]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: No content found"

    def test_no_results_returns_error(self, mock_config_with_key):
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response([])

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: No results found"

    def test_results_without_any_objects_returns_format_error(self, mock_config_with_key):
        """A non-empty `results` holding no objects is malformed, not an empty fetch."""
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(["a", 3])

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: Sofya returned an unexpected response format"

    def test_mixed_results_returns_first_object_content(self, mock_config_with_key):
        results = [
            "junk",
            None,
            {"title": "First page", "content": "First body", "success": True},
            7,
            {"title": "Second page", "content": "Second body", "success": True},
            False,
        ]

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(results)

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "# First page\n\nFirst body"

    def test_http_error_returns_error_string(self, mock_config_with_key):
        request = httpx.Request("POST", "https://sofya.co/v1/fetch")
        response = httpx.Response(401, text="Invalid API key", request=request)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=response)

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp

            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: Sofya API error: HTTP 401"

    @pytest.mark.parametrize(
        ("status_code", "category"),
        [(401, "auth"), (403, "auth"), (429, "rate_limited"), (500, "internal"), (503, "transient")],
    )
    def test_http_errors_report_status_in_artifact_and_classify(self, mock_config_with_key, status_code, category):
        from langchain_core.messages import ToolCall, ToolMessage

        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message
        from deerflow.community.sofya.tools import web_fetch_tool

        request = httpx.Request("POST", "https://sofya.co/v1/fetch")
        response = httpx.Response(status_code, text="private provider body", request=request)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=response)
        call = ToolCall(type="tool_call", name="web_fetch", id="sofya-fetch-1", args={"url": "https://example.com"})

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = mock_resp
            message = web_fetch_tool.invoke(call)

        assert isinstance(message, ToolMessage)
        assert message.tool_call_id == "sofya-fetch-1"
        assert message.content == f"Error: Sofya API error: HTTP {status_code}"
        assert message.artifact == {"deerflow_http_response": {"status_code": status_code}}
        assert "private provider body" not in message.content
        meta = normalize_tool_message(message).additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == ("error", category)

    def test_non_http_fetch_failures_have_no_status_artifact(self, mock_config_with_key):
        from langchain_core.messages import ToolCall

        from deerflow.community.sofya.tools import web_fetch_tool

        call = ToolCall(type="tool_call", name="web_fetch", id="sofya-fetch-fail", args={"url": "https://example.com"})
        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response([{"title": "Page", "content": "Body", "success": True}])
            fetched = web_fetch_tool.invoke(call)
        assert fetched.artifact is None
        assert fetched.content == "# Page\n\nBody"

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response(["junk"])
            malformed = web_fetch_tool.invoke(call)
        assert malformed.artifact is None
        assert malformed.content == "Error: Sofya returned an unexpected response format"

        with patch("deerflow.community.sofya.tools.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _make_fetch_response([{"url": "https://example.com", "success": False, "error": "404 Not Found"}])
            failed = web_fetch_tool.invoke(call)
        assert failed.artifact is None
        assert failed.content == "Error: 404 Not Found"

    def test_missing_key_returns_error_string(self, mock_config_no_key):
        with patch.dict("os.environ", {}, clear=True):
            from deerflow.community.sofya.tools import web_fetch_tool

            result = web_fetch_tool.invoke({"url": "https://example.com"})

        assert result == "Error: SOFYA_API_KEY is not configured"


class TestCoerceInfFallsBackToDefault:
    def test_coerce_max_results_inf_returns_default(self):
        from deerflow.community.sofya.tools import _coerce_max_results

        assert _coerce_max_results(float("inf")) == 5

    def test_coerce_content_limit_inf_returns_default(self):
        from deerflow.community.sofya.tools import _coerce_content_limit

        assert _coerce_content_limit(float("inf")) == 2000
