"""Unit tests for the Tencent Cloud Web Search API community provider."""

import copy
import json
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_result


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

    def test_response_error_is_reported_even_with_http_200(self):
        http_response = MagicMock()
        http_response.json.return_value = _response(Error={"Code": "RequestLimitExceeded", "Message": "do not expose this"})
        _, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result == {
            "error": "Tencent Cloud WSA API error: RequestLimitExceeded",
            "query": "腾讯云",
            "request_id": "request-123",
        }

    def test_http_error_does_not_expose_upstream_body(self):
        response = MagicMock()
        response.status_code = 503
        response.text = "sensitive upstream diagnostic"
        http_response = MagicMock()
        http_response.raise_for_status.side_effect = httpx.HTTPStatusError("unavailable", request=MagicMock(), response=response)
        client, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result == {"error": "Tencent Cloud WSA API error: HTTP 503", "query": "腾讯云"}
        assert "sensitive" not in json.dumps(result)
        client.post.assert_called_once()

    def test_non_list_pages_returns_unexpected_format_error(self):
        http_response = MagicMock()
        http_response.json.return_value = _response("not-a-list")
        _, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result == {
            "error": "Tencent Cloud WSA returned an unexpected response format",
            "query": "腾讯云",
            "request_id": "request-123",
        }

    @pytest.mark.parametrize("pages", [["junk", 3, None], [12345], [[]], [False], ["not-json"]])
    def test_pages_without_any_usable_objects_return_format_error(self, pages, caplog):
        """A non-empty Pages container holding no usable page is malformed, not an empty search.

        Reporting "No results found" for it would tell the agent the query
        legitimately matched nothing, hiding a broken upstream payload.
        """
        http_response = MagicMock()
        http_response.json.return_value = _response(pages)
        _, context_manager = _mock_http_client(http_response)

        with (
            patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
            patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
            caplog.at_level(logging.ERROR),
        ):
            get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

            from deerflow.community.tencent_wsa.tools import web_search_tool

            result = json.loads(web_search_tool.run({"query": "腾讯云"}))

        assert result["error"] == "Tencent Cloud WSA returned an unexpected response format"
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

    def test_empty_and_missing_pages_keep_no_results(self):
        """A missing or empty Pages container stays a legitimate empty search."""
        for pages in ([], None):
            http_response = MagicMock()
            http_response.json.return_value = _response(pages)
            _, context_manager = _mock_http_client(http_response)

            with (
                patch("deerflow.community.tencent_wsa.tools.get_app_config") as get_config,
                patch("deerflow.community.tencent_wsa.tools.httpx.Client", return_value=context_manager),
            ):
                get_config.return_value.get_tool_config.return_value = _tool_config({"api_key": "test-key"})

                from deerflow.community.tencent_wsa.tools import web_search_tool

                result = json.loads(web_search_tool.run({"query": "腾讯云"}))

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


def _patch_wsa_httpx(monkeypatch, tools_module, respond):
    real_client = httpx.Client
    transport = httpx.MockTransport(respond)
    provider_httpx = SimpleNamespace(
        Client=partial(real_client, transport=transport),
        HTTPStatusError=httpx.HTTPStatusError,
        HTTPError=httpx.HTTPError,
    )
    monkeypatch.setattr(tools_module, "httpx", provider_httpx)


class TestStructuredHTTPStatusArtifacts:
    def test_tencent_wsa_http_failure_requires_status_and_survives_deepcopy(self):
        from deerflow.community.tencent_wsa.tools import TencentWsaHTTPFailure

        with pytest.raises(TypeError):
            TencentWsaHTTPFailure("Tencent Cloud WSA API error: missing status")  # type: ignore[call-arg]

        failure = TencentWsaHTTPFailure("Tencent Cloud WSA API error: HTTP 429", 429)
        copied = copy.deepcopy(failure)
        assert isinstance(failure, str)
        assert failure.status_code == 429
        assert str(copied) == str(failure)
        assert copied.status_code == 429

    def test_web_search_tool_uses_content_and_artifact_response_format(self):
        from deerflow.community.tencent_wsa.tools import web_search_tool

        assert web_search_tool.response_format == "content_and_artifact"

    @pytest.mark.parametrize(
        ("status", "category"),
        [
            (401, "auth"),
            (403, "auth"),
            (404, "not_found"),
            (408, "transient"),
            (429, "rate_limited"),
            (500, "internal"),
            (502, "transient"),
            (503, "transient"),
            (504, "transient"),
        ],
    )
    def test_provider_http_failure_preserves_status_and_classification(self, monkeypatch, status, category):
        from deerflow.community.tencent_wsa import tools

        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(status, text="sensitive upstream diagnostic", request=request)

        monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: _tool_config({"api_key": "test-key"})))
        _patch_wsa_httpx(monkeypatch, tools, respond)

        msg = tools.web_search_tool.invoke({"name": "web_search", "args": {"query": "腾讯云"}, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == 1
        assert json.loads(msg.content) == {"error": f"Tencent Cloud WSA API error: HTTP {status}", "query": "腾讯云"}
        assert "sensitive" not in msg.content
        assert msg.artifact == {"deerflow_http_response": {"status_code": status}}
        assert (meta["status"], meta["error_type"]) == ("error", category)

    def test_provider_redirect_carries_no_http_artifact(self, monkeypatch):
        from deerflow.community.tencent_wsa import tools

        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://example.invalid/login"}, request=request)

        monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: _tool_config({"api_key": "test-key"})))
        _patch_wsa_httpx(monkeypatch, tools, respond)
        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as unrelated:
            assert unrelated.get("https://unrelated.invalid").status_code == 200

        msg = tools.web_search_tool.invoke({"name": "web_search", "args": {"query": "腾讯云"}, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == 1
        assert json.loads(msg.content) == {"error": "Tencent Cloud WSA API error: HTTP 302", "query": "腾讯云"}
        assert msg.artifact is None
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")

    @pytest.mark.parametrize(
        ("scenario", "query", "expected_requests", "expected_error"),
        [
            ("connect-error", "腾讯云", 1, "Tencent Cloud WSA request failed"),
            ("invalid-json", "腾讯云", 1, "Tencent Cloud WSA returned an invalid JSON response"),
            ("malformed-payload", "腾讯云", 1, "Tencent Cloud WSA returned an unexpected response format"),
            ("response-api-error", "腾讯云", 1, "Tencent Cloud WSA API error: RequestLimitExceeded"),
            ("no-results", "腾讯云", 1, "No results found"),
            ("missing-key", "腾讯云", 0, "TENCENTCLOUD_WSA_APIKEY is not configured"),
            ("empty-query", "   ", 0, "Search query must not be empty"),
        ],
    )
    def test_non_http_errors_carry_no_http_artifact(self, monkeypatch, scenario, query, expected_requests, expected_error):
        from deerflow.community.tencent_wsa import tools

        requests = []

        def respond(request):
            requests.append(request)
            if scenario == "connect-error":
                raise httpx.ConnectError("HTTP 503 upstream", request=request)
            if scenario == "invalid-json":
                return httpx.Response(200, text="not json HTTP 503", request=request)
            if scenario == "malformed-payload":
                return httpx.Response(200, json=["HTTP 429"], request=request)
            if scenario == "response-api-error":
                return httpx.Response(200, json=_response(Error={"Code": "RequestLimitExceeded", "Message": "HTTP 429"}), request=request)
            if scenario == "no-results":
                return httpx.Response(200, json=_response([]), request=request)
            raise AssertionError(f"Unexpected scenario: {scenario}")

        if scenario == "missing-key":
            monkeypatch.delenv("TENCENTCLOUD_WSA_APIKEY", raising=False)
            extras = {}
        else:
            extras = {"api_key": "test-key"}
        monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: _tool_config(extras)))
        _patch_wsa_httpx(monkeypatch, tools, respond)

        msg = tools.web_search_tool.invoke({"name": "web_search", "args": {"query": query}, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == expected_requests
        assert json.loads(msg.content)["error"] == expected_error
        assert msg.artifact is None
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")

    def test_successful_search_carries_no_http_artifact(self, monkeypatch):
        from deerflow.community.tencent_wsa import tools

        requests = []
        page = json.dumps({"title": "有效结果", "url": "https://example.com", "content": "摘要"}, ensure_ascii=False)

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=_response([page]), request=request)

        monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: _tool_config({"api_key": "test-key"})))
        _patch_wsa_httpx(monkeypatch, tools, respond)

        msg = tools.web_search_tool.invoke({"name": "web_search", "args": {"query": "腾讯云"}, "id": "tc-1", "type": "tool_call"})
        normalize_tool_result(msg, tool_call_id="tc-1")
        meta = msg.additional_kwargs[TOOL_META_KEY]

        assert len(requests) == 1
        assert json.loads(msg.content)["total_results"] == 1
        assert msg.artifact is None
        assert (meta["status"], meta["error_type"]) == ("success", None)
