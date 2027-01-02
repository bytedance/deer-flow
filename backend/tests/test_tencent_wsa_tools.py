"""Unit tests for the Tencent Cloud Web Search API community provider."""

import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    import deerflow.community.tencent_wsa.tools as wsa

    wsa._api_key_warned = set()
    yield
    wsa._api_key_warned = set()


def _tool_config(extras: dict | None) -> MagicMock:
    config = MagicMock()
    config.model_extra = extras
    return config


def _response(pages: list[object] | None = None, **extra: object) -> dict:
    response: dict[str, object] = {"RequestId": "request-123"}
    if pages is not None:
        response["Pages"] = pages
    response.update(extra)
    return {"Response": response}


def _mock_http_client(response: MagicMock):
    client = MagicMock()
    client.post.return_value = response
    context_manager = MagicMock()
    context_manager.__enter__.return_value = client
    context_manager.__exit__.return_value = False
    return client, context_manager


def _search_offline(monkeypatch: pytest.MonkeyPatch, payload: dict, *, status_code: int = 200, **settings: object) -> tuple[dict, list[httpx.Request]]:
    from deerflow.community.tencent_wsa import tools
    from deerflow.config.tool_config import ToolConfig

    config = ToolConfig(name="web_search", group="web", use="deerflow.community.tencent_wsa.tools:web_search_tool", api_key="test-wsa-key", **settings)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, json=payload)

    client = partial(httpx.Client, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(tools, "httpx", SimpleNamespace(Client=client, HTTPStatusError=httpx.HTTPStatusError, HTTPError=httpx.HTTPError))
    return json.loads(tools.web_search_tool.invoke({"query": "  腾讯云  "})), requests


class TestTencentWsaApiKey:
    def test_config_key_takes_precedence_over_environment(self, monkeypatch):
        monkeypatch.setenv("TENCENTCLOUD_WSA_APIKEY", "environment-key")
        with patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config:
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "config-key"})

            from deerflow.community.tencent_wsa.tools import _get_api_key

            assert _get_api_key() == "config-key"

    def test_environment_key_is_used_as_fallback(self, monkeypatch):
        monkeypatch.setenv("TENCENTCLOUD_WSA_APIKEY", "environment-key")
        with patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config:
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": " "})

            from deerflow.community.tencent_wsa.tools import _get_api_key

            assert _get_api_key() == "environment-key"

    def test_missing_key_returns_a_structured_error(self, monkeypatch):
        monkeypatch.delenv("TENCENTCLOUD_WSA_APIKEY", raising=False)
        with patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config:
            get_config.return_value.get_tool_config.return_value = _tool_config({})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result == {
            "error": "TENCENTCLOUD_WSA_APIKEY is not configured",
            "query": "腾讯云",
        }


class TestTencentWsaSearch:
    def test_domain_filters_are_deployment_settings_only(self) -> None:
        from deerflow.community.tencent_wsa.tools import web_search_tool

        assert set(web_search_tool.args_schema.model_json_schema()["properties"]) == {"query", "max_results"}

    def test_domain_filters_apply_before_limit_without_changing_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pages = [
            json.dumps({"url": "https://cdn.ads.example.com/"}),
            {"url": "https://other.org/"},
            json.dumps({"url": "https://docs.example.com/guide", "passage": "Guide"}),
            {"url": "https://example.com/", "content": "Home"},
            {"url": "https://news.example.com/"},
        ]
        result, requests = _search_offline(monkeypatch, _response(pages), max_results=2, mode=2, include_domains=["example.com"], exclude_domains=["ads.example.com"])

        (request,) = requests
        assert request.method == "POST"
        assert str(request.url) == "https://api.wsa.cloud.tencent.com/SearchPro"
        assert json.loads(request.content) == {"Query": "腾讯云", "Mode": 2}
        assert result["total_results"] == 2
        assert [(row["url"], row["snippet"]) for row in result["results"]] == [("https://docs.example.com/guide", "Guide"), ("https://example.com/", "Home")]

    @pytest.mark.parametrize("broken_page", ['{"score":' + "9" * 5000 + "}", "[" * 10_000 + "]" * 10_000], ids=["overlong-integer", "excessive-nesting"])
    def test_filtering_skips_undecodable_pages_before_a_match(self, monkeypatch, broken_page):
        pages = [{"url": "https://other.org/"}, broken_page, {"url": "https://docs.example.com/"}]
        result, requests = _search_offline(monkeypatch, _response(pages), max_results=1, include_domains=["example.com"])

        assert len(requests) == 1
        assert [row["url"] for row in result["results"]] == ["https://docs.example.com/"]

    @pytest.mark.parametrize(
        ("settings", "response"),
        [
            ({"include_domains": ["example.com"]}, _response([{"url": "https://example.com.evil.test/"}, {"url": " https://example.com/"}])),
            ({"exclude_domains": ["example.com"]}, _response(["bad-json", json.dumps({"url": "https://docs.example.com/"})])),
            ({"include_domains": ["example.com"]}, _response([])),
            ({"include_domains": ["example.com"]}, _response(Pages=None)),
            ({"include_domains": ["example.com"]}, _response()),
        ],
        ids=["outside-include", "excluded-subdomain", "empty", "null", "missing"],
    )
    def test_active_filters_allow_empty_results(self, monkeypatch: pytest.MonkeyPatch, settings: dict, response: dict) -> None:
        result, requests = _search_offline(monkeypatch, response, **settings)

        assert len(requests) == 1
        assert result == {"query": "腾讯云", "results": [], "total_results": 0, "request_id": "request-123"}

    @pytest.mark.parametrize(
        ("settings", "expected"),
        [
            ({}, ["https://example.com/", ""]),
            ({"include_domains": [], "exclude_domains": []}, ["https://example.com/", ""]),
            ({"include_domains": ["example.com", "docs.localhost"]}, [""]),
        ],
        ids=["omitted", "empty", "active"],
    )
    def test_domain_filters_run_before_url_screening(self, monkeypatch: pytest.MonkeyPatch, settings: dict, expected: list[str]) -> None:
        pages = [{"url": " https://example.com/"}, {"url": "https://docs.localhost/"}]
        result, requests = _search_offline(monkeypatch, _response(pages), max_results=11, **settings)

        (request,) = requests
        assert json.loads(request.content) == {"Query": "腾讯云", "Cnt": 20}
        assert [row["url"] for row in result["results"]] == expected

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    def test_invalid_domains_stop_before_http(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, field: str) -> None:
        invalid = "https://private.example/path"
        result, requests = _search_offline(monkeypatch, {}, **{field: [invalid]})

        assert not requests
        assert result["query"] == "腾讯云"
        assert field in result["error"] and field in caplog.text
        for value in (invalid, "腾讯云"):
            assert value not in result["error"] and value not in caplog.text

    def test_search_normalizes_documented_pages_and_honors_config(self):
        page_one = json.dumps(
            {
                "title": "第一条",
                "url": "https://example.com/one",
                "passage": "摘要一",
                "date": "2026-08-27",
                "site": "示例站点",
                "score": 0.9,
            }
        )
        page_two = json.dumps(
            {
                "title": "第二条",
                "url": "https://example.com/two",
                "content": "动态摘要二",
            }
        )
        http_response = MagicMock()
        http_response.json.return_value = _response([page_one, page_two])
        client, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key", "max_results": 1, "mode": 2})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "  腾讯云搜索  ", "max_results": 99}))

        client.post.assert_called_once_with(
            "https://api.wsa.cloud.tencent.com/SearchPro",
            headers={
                "Authorization": "Bearer test-key",
                "Content-Type": "application/json; charset=utf-8",
            },
            json={"Query": "腾讯云搜索", "Mode": 2},
        )
        assert get_config.call_count == 1
        assert result == {
            "query": "腾讯云搜索",
            "total_results": 1,
            "request_id": "request-123",
            "results": [
                {
                    "title": "第一条",
                    "url": "https://example.com/one",
                    "snippet": "摘要一",
                    "date": "2026-08-27",
                    "site": "示例站点",
                    "score": 0.9,
                }
            ],
        }

    def test_search_omits_mode_when_not_configured(self):
        http_response = MagicMock()
        http_response.json.return_value = _response([json.dumps({"title": "结果", "passage": "摘要"})])
        client, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            web_search_tool.run({"query": "腾讯云"})

        assert client.post.call_args.kwargs["json"] == {"Query": "腾讯云"}

    def test_search_requests_supported_cnt_for_more_than_default_results(self):
        pages = [json.dumps({"title": f"结果 {index}", "passage": "摘要"}) for index in range(20)]
        http_response = MagicMock()
        http_response.json.return_value = _response(pages)
        client, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云", "max_results": 20}))

        assert client.post.call_args.kwargs["json"] == {"Query": "腾讯云", "Cnt": 20}
        assert result["total_results"] == 20

    def test_empty_query_does_not_call_paid_api(self):
        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client") as client,
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "  "}))

        assert result == {"error": "Search query must not be empty", "query": ""}
        client.assert_not_called()

    def test_search_skips_malformed_pages_without_losing_valid_results(self):
        http_response = MagicMock()
        http_response.json.return_value = _response(["not-json", 42, json.dumps({"title": "有效结果", "url": "https://example.com", "passage": "摘要"})])
        _, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result["total_results"] == 1
        assert result["results"][0]["title"] == "有效结果"

    @pytest.mark.parametrize("settings", [{}, {"include_domains": ["example.com"]}], ids=["unfiltered", "filtered"])
    def test_response_error_is_reported_even_with_http_200(self, monkeypatch, settings):
        payload = _response(Error={"Code": "RequestLimitExceeded", "Message": "do not expose this"})
        result, _ = _search_offline(monkeypatch, payload, **settings)

        assert result == {
            "error": "Tencent Cloud WSA API error: RequestLimitExceeded",
            "query": "腾讯云",
            "request_id": "request-123",
        }

    def test_malformed_provider_error_is_not_a_filtered_empty_search(self, monkeypatch, caplog):
        result, _ = _search_offline(monkeypatch, _response(Error="sensitive upstream diagnostic"), exclude_domains=["example.com"])

        assert result == {"error": "Tencent Cloud WSA returned an unexpected response format", "query": "腾讯云", "request_id": "request-123"}
        assert "sensitive" not in caplog.text

    @pytest.mark.parametrize("settings", [{}, {"exclude_domains": ["example.com"]}], ids=["unfiltered", "filtered"])
    def test_http_error_does_not_expose_upstream_body(self, monkeypatch, settings, caplog):
        result, requests = _search_offline(monkeypatch, {"detail": "sensitive upstream diagnostic"}, status_code=503, **settings)

        assert result == {"error": "Tencent Cloud WSA API error: HTTP 503", "query": "腾讯云"}
        assert "sensitive" not in caplog.text
        assert len(requests) == 1

    @pytest.mark.parametrize("settings", [{}, {"include_domains": ["example.com"]}], ids=["unfiltered", "filtered"])
    def test_non_list_pages_returns_unexpected_format_error(self, monkeypatch, settings):
        result, _ = _search_offline(monkeypatch, _response(Pages="not-a-list"), **settings)

        assert result == {
            "error": "Tencent Cloud WSA returned an unexpected response format",
            "query": "腾讯云",
            "request_id": "request-123",
        }

    @pytest.mark.parametrize("pages", [["junk", 3, None], [12345], [[]], [False], ["not-json"]])
    @pytest.mark.parametrize("settings", [{}, {"include_domains": ["example.com"]}], ids=["unfiltered", "filtered"])
    def test_pages_without_any_usable_objects_return_format_error(self, monkeypatch, pages, settings, caplog):
        with caplog.at_level(logging.ERROR):
            result, _ = _search_offline(monkeypatch, _response(pages), **settings)

        assert result == {"error": "Tencent Cloud WSA returned an unexpected response format", "query": "腾讯云", "request_id": "request-123"}
        assert any("no usable page objects" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)

    def test_pages_with_some_usable_objects_keep_them(self):
        """One usable page among malformed entries keeps the existing skip-and-keep behavior."""
        http_response = MagicMock()
        http_response.json.return_value = _response(["not-json", 42, {"title": "Kept", "url": "https://example.com", "content": "Body"}])
        _, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result["total_results"] == 1
        assert result["results"][0]["title"] == "Kept"

    @pytest.mark.parametrize("settings", [{}, {"include_domains": [], "exclude_domains": []}], ids=["omitted", "empty"])
    @pytest.mark.parametrize("response", [_response([]), _response(Pages=None), _response()], ids=["empty", "null", "missing"])
    def test_empty_and_missing_pages_keep_no_results(self, monkeypatch, settings, response):
        result, _ = _search_offline(monkeypatch, response, **settings)

        assert result == {"error": "No results found", "query": "腾讯云", "request_id": "request-123"}


class TestTencentWsaConfiguration:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (3, 3),
            ("7", 7),
            (True, 5),
            (2.9, 5),
            (0, 5),
            (-1, 5),
            (500, 50),
            ("bad", 5),
            # str.isdigit() is true for these, but int() raises ValueError (#6921).
            ("²", 5),
            ("1²", 5),
            # Valid non-ASCII decimal digits must still parse.
            ("٣", 3),
        ],
    )
    def test_coerce_max_results(self, value, expected):
        from deerflow.community.tencent_wsa.tools import _coerce_max_results

        assert _coerce_max_results(value) == expected

    def test_configured_unparseable_digit_max_results_falls_back(self):
        """Config max_results that passes isdigit but fails int must not crash invoke."""
        page = json.dumps(
            {
                "title": "ok",
                "url": "https://example.com",
                "content": "snippet",
            },
            ensure_ascii=False,
        )
        http_response = MagicMock()
        http_response.json.return_value = _response([page])
        _client, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key", "max_results": "²"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert "error" not in result
        assert result["query"] == "腾讯云"
        assert result["total_results"] == 1
        assert result["results"][0]["title"] == "ok"

    @pytest.mark.parametrize("value", (None, "2", True, 2.0, "bad", -1, 3))
    def test_invalid_mode_is_omitted(self, value):
        with patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config:
            extras = {} if value is None else {"mode": value}
            get_config.return_value.get_tool_config.return_value = _tool_config(extras)

            from deerflow.community.tencent_wsa.tools import _get_mode

            assert _get_mode() is None
