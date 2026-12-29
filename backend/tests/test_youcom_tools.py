"""Unit tests for the You.com community web search tool."""

import json
import logging
from collections.abc import Callable, Mapping
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langchain_core.messages import ToolCall, ToolMessage

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message

KEYED_ENDPOINT = "https://api.you.com/v1/search"
KEYLESS_ENDPOINT = "https://api.you.com/v1/agents/search"

pytestmark = pytest.mark.anyio


@pytest.fixture
def mock_config_with_key():
    with patch("deerflow.community.youcom.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {"api_key": "test-ydc-key", "max_results": 5}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


@pytest.fixture
def mock_config_no_key():
    with patch("deerflow.community.youcom.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {}
        mock.return_value.get_tool_config.return_value = tool_config
        yield mock


def _make_response(payload: object) -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.json.return_value = payload
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


def _patch_get(mock_resp: MagicMock):
    """Patch httpx.AsyncClient so the context-managed .get returns mock_resp."""
    patcher = patch("deerflow.community.youcom.tools.httpx.AsyncClient")
    mock_client_cls = patcher.start()
    mock_client_cls.return_value.__aenter__.return_value.get = AsyncMock(return_value=mock_resp)
    return patcher, mock_client_cls


def _install_offline_httpx(monkeypatch: pytest.MonkeyPatch, handler):
    """Replace the You.com module's httpx reference with a MockTransport facade.

    Leaves the shared ``httpx.AsyncClient`` class intact while routing requests
    through the real HTTPX client and response decoder.
    """
    import deerflow.community.youcom.tools as youcom_tools

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        youcom_tools,
        "httpx",
        SimpleNamespace(AsyncClient=client, HTTPStatusError=httpx.HTTPStatusError),
    )
    return youcom_tools


def _get_call(mock_client_cls):
    return mock_client_cls.return_value.__aenter__.return_value.get.call_args


def _web(**overrides) -> dict:
    result = {"url": "https://ex.com/a", "title": "A", "description": "d1", "snippets": ["s1", "s2"]}
    result.update(overrides)
    return result


class TestResolveToolSettings:
    def test_returns_config_key_when_present(self):
        with patch("deerflow.community.youcom.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "from-config"}
            mock.return_value.get_tool_config.return_value = tool_config

            from deerflow.community.youcom.tools import _resolve_tool_settings

            assert _resolve_tool_settings("web_search")[0] == "from-config"

    def test_falls_back_to_env_when_config_key_blank(self):
        with patch("deerflow.community.youcom.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "   "}
            mock.return_value.get_tool_config.return_value = tool_config
            with patch.dict("os.environ", {"YDC_API_KEY": "env-key"}, clear=True):
                from deerflow.community.youcom.tools import _resolve_tool_settings

                assert _resolve_tool_settings("web_search")[0] == "env-key"

    def test_returns_none_when_no_key_anywhere(self):
        """No key is not an error: it selects the keyless endpoint."""
        with patch("deerflow.community.youcom.tools.get_app_config") as mock:
            mock.return_value.get_tool_config.return_value = None
            with patch.dict("os.environ", {}, clear=True):
                from deerflow.community.youcom.tools import _resolve_tool_settings

                assert _resolve_tool_settings("web_search")[0] is None


class TestEndpointSelection:
    async def test_configured_key_uses_keyed_endpoint_with_header(self, mock_config_with_key):
        patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            await web_search_tool.ainvoke({"query": "test"})
            call = _get_call(mock_client_cls)
        finally:
            patcher.stop()

        assert call.args[0] == KEYED_ENDPOINT
        assert call.kwargs["headers"]["X-API-Key"] == "test-ydc-key"
        assert call.kwargs["params"] == {"query": "test", "count": 5}

    async def test_no_key_uses_keyless_endpoint_without_auth_header(self, mock_config_no_key):
        """The keyless endpoint rejects an auth header, so none may be sent."""
        with patch.dict("os.environ", {}, clear=True):
            patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
            try:
                from deerflow.community.youcom.tools import web_search_tool

                await web_search_tool.ainvoke({"query": "test"})
                call = _get_call(mock_client_cls)
            finally:
                patcher.stop()

        assert call.args[0] == KEYLESS_ENDPOINT
        assert "X-API-Key" not in call.kwargs["headers"]

    async def test_env_key_uses_keyed_endpoint(self, mock_config_no_key):
        with patch.dict("os.environ", {"YDC_API_KEY": "env-key"}, clear=True):
            patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
            try:
                from deerflow.community.youcom.tools import web_search_tool

                await web_search_tool.ainvoke({"query": "test"})
                call = _get_call(mock_client_cls)
            finally:
                patcher.stop()

        assert call.args[0] == KEYED_ENDPOINT
        assert call.kwargs["headers"]["X-API-Key"] == "env-key"

    @pytest.mark.parametrize("with_key", [True, False])
    async def test_identifies_deerflow_in_user_agent(self, with_key, mock_config_no_key):
        """Both endpoints identify DeerFlow so You.com can attribute the traffic."""
        env = {"YDC_API_KEY": "k"} if with_key else {}
        with patch.dict("os.environ", env, clear=True):
            patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
            try:
                from deerflow.community.youcom.tools import web_search_tool

                await web_search_tool.ainvoke({"query": "test"})
                call = _get_call(mock_client_cls)
            finally:
                patcher.stop()

        user_agent = call.kwargs["headers"]["User-Agent"]
        assert user_agent.startswith("deerflow-harness/")
        assert "youdotcom-integration/bytedance-deer-flow" in user_agent


def _patch_transport(monkeypatch: pytest.MonkeyPatch, respond: Callable[[httpx.Request], httpx.Response]) -> None:
    from deerflow.community.youcom import tools

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(tools, "httpx", SimpleNamespace(AsyncClient=client, HTTPStatusError=httpx.HTTPStatusError))


async def _search_as_tool_call(monkeypatch: pytest.MonkeyPatch, query: str, respond: Callable[[httpx.Request], httpx.Response]) -> ToolMessage:
    from deerflow.community.youcom.tools import web_search_tool

    _patch_transport(monkeypatch, respond)
    call = ToolCall(type="tool_call", name="web_search", id="search-1", args={"query": query})
    direct = await web_search_tool.ainvoke(call["args"])
    message = await web_search_tool.ainvoke(call)
    assert isinstance(direct, str)
    assert isinstance(message, ToolMessage)
    assert message.content == direct
    return normalize_tool_message(message)


async def _search_offline(
    monkeypatch: pytest.MonkeyPatch,
    settings: Mapping[str, object],
    payload: Mapping[str, object],
    **arguments: object,
) -> tuple[list[dict[str, str]] | dict[str, str], list[httpx.Request]]:
    from deerflow.community.youcom import tools
    from deerflow.config.tool_config import ToolConfig

    config = ToolConfig(name="web_search", group="web", use="deerflow.community.youcom.tools:web_search_tool", **settings)
    monkeypatch.delenv("YDC_API_KEY", raising=False)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: config))
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=payload)

    _patch_transport(monkeypatch, respond)
    result = await tools.web_search_tool.ainvoke({"query": "search terms", **arguments})
    return json.loads(result), requests


class TestWebSearchTool:
    @pytest.mark.parametrize(("key", "endpoint"), [(None, KEYLESS_ENDPOINT), ("test-key", KEYED_ENDPOINT)], ids=["keyless", "keyed"])
    async def test_filters_web_and_news_before_trimming_to_count(self, monkeypatch, key, endpoint):
        settings = {"api_key": key, "include_domains": ["EXAMPLE.COM.", "bücher.de"], "exclude_domains": ["ads.example.com"]}
        payload = {
            "results": {
                "web": [_web(url="https://ads.example.com/ad"), _web(url="https://docs.example.com/guide")],
                "news": [{"title": "News", "url": "https://xn--bcher-kva.de/", "description": "story"}, _web(url="https://example.com/extra")],
            }
        }

        result, requests = await _search_offline(monkeypatch, settings, payload, max_results=2)

        assert result == [
            {"title": "A", "url": "https://docs.example.com/guide", "snippet": "s1\ns2"},
            {"title": "News", "url": "https://xn--bcher-kva.de/", "snippet": "story"},
        ]
        (request,) = requests
        assert str(request.url.copy_with(query=None)) == endpoint
        assert dict(request.url.params) == {"query": "search terms", "count": "2"}
        assert request.headers.get("X-API-Key") == key

    @pytest.mark.parametrize(
        ("settings", "expected"),
        [
            ({}, ["example.com", "example.com.evil.test", "search.localhost"]),
            ({"include_domains": [], "exclude_domains": []}, ["example.com", "example.com.evil.test", "search.localhost"]),
            ({"include_domains": ["example.com"]}, ["example.com"]),
            ({"exclude_domains": ["example.com"]}, ["example.com.evil.test", "search.localhost"]),
            ({"include_domains": ["search.localhost"]}, ["search.localhost"]),
            ({"include_domains": ["unrelated.example"]}, []),
        ],
    )
    async def test_domain_filters_match_original_hosts_before_url_screening(self, monkeypatch, settings, expected):
        web = [_web(title="example.com", url="https://example.com/")]
        news = [{"title": host, "url": f"https://{host}/"} for host in ("example.com.evil.test", "search.localhost")]
        result, requests = await _search_offline(monkeypatch, settings, {"results": {"web": web, "news": news}})

        assert isinstance(result, list)
        assert [row["title"] for row in result] == expected
        assert [row["url"] for row in result] == ["" if host == "search.localhost" else f"https://{host}/" for host in expected]
        assert len(requests) == 1

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    async def test_empty_upstream_with_active_filter_returns_empty_list(self, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
        result, requests = await _search_offline(monkeypatch, {field: ["example.com"]}, {"results": {"web": [], "news": []}})
        assert result == []
        assert len(requests) == 1

    async def test_empty_domain_lists_preserve_empty_upstream_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, _ = await _search_offline(monkeypatch, {"include_domains": [], "exclude_domains": []}, {"results": {"web": []}})
        assert result == {"error": "No results found", "query": "search terms"}

    @pytest.mark.parametrize("field", ["include_domains", "exclude_domains"])
    async def test_invalid_domain_filters_stop_before_http(self, monkeypatch, caplog, field):
        invalid = "https://private.example/path"
        result, requests = await _search_offline(monkeypatch, {field: [invalid]}, {"results": {"web": [_web()]}})

        assert not requests
        assert isinstance(result, dict)
        assert field in result["error"]
        assert invalid not in result["error"]
        assert "search terms" not in result["error"]
        errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert len(errors) == 1 and field in errors[0]
        assert invalid not in errors[0] and "search terms" not in errors[0]

    async def test_returns_normalized_list_with_joined_snippets(self, mock_config_with_key, monkeypatch):
        payload = {
            "results": {
                "web": [
                    _web(url="https://ex.com/a", title="A", snippets=["s1", "s2"]),
                    _web(url="https://ex.com/b", title="B", snippets=["s3"]),
                ]
            }
        }
        message = await _search_as_tool_call(monkeypatch, "vector databases", lambda _: httpx.Response(200, json=payload))
        assert message.artifact is None
        assert message.additional_kwargs[TOOL_META_KEY]["status"] == "success"
        assert json.loads(message.content) == [
            {"title": "A", "url": "https://ex.com/a", "snippet": "s1\ns2"},
            {"title": "B", "url": "https://ex.com/b", "snippet": "s3"},
        ]

    async def test_falls_back_to_description_when_no_snippets(self, mock_config_with_key):
        """News hits carry only a description; web hits with empty snippets do too."""
        payload = {
            "results": {
                "web": [_web(snippets=[], description="web-desc")],
                "news": [{"url": "https://n.com", "title": "N", "description": "news-desc"}],
            }
        }
        patcher, _ = _patch_get(_make_response(payload))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            parsed = json.loads(await web_search_tool.ainvoke({"query": "news"}))
        finally:
            patcher.stop()

        assert [r["snippet"] for r in parsed] == ["web-desc", "news-desc"]

    async def test_web_and_news_merged_and_trimmed_to_count(self, mock_config_with_key):
        """`count` applies per section, so the merged list can overshoot it."""
        payload = {
            "results": {
                "web": [_web(url=f"https://w{i}.com", title=f"W{i}") for i in range(5)],
                "news": [{"url": f"https://n{i}.com", "title": f"N{i}", "description": "d"} for i in range(5)],
            }
        }
        patcher, _ = _patch_get(_make_response(payload))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            parsed = json.loads(await web_search_tool.ainvoke({"query": "test"}))
        finally:
            patcher.stop()

        assert len(parsed) == 5
        assert [r["title"] for r in parsed] == ["W0", "W1", "W2", "W3", "W4"]

    async def test_agent_max_results_is_honored_over_config(self, mock_config_with_key):
        patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            await web_search_tool.ainvoke({"query": "test", "max_results": 20})
            params = _get_call(mock_client_cls).kwargs["params"]
        finally:
            patcher.stop()

        assert params["count"] == 20

    async def test_config_max_results_used_when_caller_omits(self, mock_config_with_key):
        patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            await web_search_tool.ainvoke({"query": "test"})
            params = _get_call(mock_client_cls).kwargs["params"]
        finally:
            patcher.stop()

        assert params["count"] == 5

    @pytest.mark.parametrize(("max_results", "expected"), [(0, 5), (-2, 5), (1, 1), (100, 100), ("500", 100)])
    async def test_max_results_clamped_to_provider_bounds(self, max_results, expected):
        with patch("deerflow.community.youcom.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "k", "max_results": max_results}
            mock.return_value.get_tool_config.return_value = tool_config
            patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
            try:
                from deerflow.community.youcom.tools import web_search_tool

                await web_search_tool.ainvoke({"query": "test"})
                params = _get_call(mock_client_cls).kwargs["params"]
            finally:
                patcher.stop()

        assert params["count"] == expected

    async def test_invalid_max_results_falls_back_to_default_with_warning(self, caplog):
        with patch("deerflow.community.youcom.tools.get_app_config") as mock:
            tool_config = MagicMock()
            tool_config.model_extra = {"api_key": "k", "max_results": "not-a-number"}
            mock.return_value.get_tool_config.return_value = tool_config
            patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
            try:
                from deerflow.community.youcom.tools import web_search_tool

                with caplog.at_level(logging.WARNING, logger="deerflow.community.youcom.tools"):
                    await web_search_tool.ainvoke({"query": "test"})
                params = _get_call(mock_client_cls).kwargs["params"]
            finally:
                patcher.stop()

        assert params["count"] == 5
        assert any("Invalid You.com max_results" in record.message for record in caplog.records)

    async def test_empty_results_returns_error_json(self, mock_config_with_key):
        patcher, _ = _patch_get(_make_response({"results": {"web": []}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            parsed = json.loads(await web_search_tool.ainvoke({"query": "no results"}))
        finally:
            patcher.stop()

        assert parsed["error"] == "No results found"
        assert parsed["query"] == "no results"

    async def test_missing_results_section_returns_error_json(self, mock_config_with_key):
        patcher, _ = _patch_get(_make_response({"metadata": {"latency": 0.1}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            parsed = json.loads(await web_search_tool.ainvoke({"query": "test"}))
        finally:
            patcher.stop()

        assert parsed["error"] == "No results found"

    async def test_non_dict_payload_returns_format_error(self, mock_config_with_key):
        patcher, _ = _patch_get(_make_response(["not", "a", "dict"]))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            parsed = json.loads(await web_search_tool.ainvoke({"query": "test"}))
        finally:
            patcher.stop()

        assert parsed == {"error": "You.com returned an unexpected response format", "query": "test"}

    @pytest.mark.parametrize(
        ("payload", "leaked_value"),
        [
            ({"results": "upstream maintenance secret-marker"}, "secret-marker"),
            ({"results": ["secret-list-item"]}, "secret-list-item"),
            ({"results": 42}, None),
            ({"results": {"web": 123}}, None),
            ({"results": {"news": True}}, None),
            ({"results": {"web": "upstream error page secret-web"}}, "secret-web"),
            ({"results": {"news": {"error": "secret-quota"}}}, "secret-quota"),
            ({"results": {"web": ["secret-junk", 123]}}, "secret-junk"),
            ({"results": {"web": [], "news": ["secret-news-junk"]}}, "secret-news-junk"),
            ({"results": [_web()]}, None),
            ({"results": {"web": [_web()], "news": "secret-news-err"}}, "secret-news-err"),
            ({"results": {"web": [_web()], "news": ["secret-news-bad"]}}, "secret-news-bad"),
            ({"detail": "secret-quota-exceeded"}, "secret-quota-exceeded"),
            ({"error": {"code": "rate_limit", "message": "secret-rate-err"}}, "secret-rate-err"),
            ({"errors": ["secret-upstream-err"]}, "secret-upstream-err"),
            ({"error_code": "secret-bad-gateway"}, "secret-bad-gateway"),
            ({"message": "secret-service-err"}, "secret-service-err"),
            ({"detail": "secret-null-results-err", "results": None}, "secret-null-results-err"),
            ({"detail": "secret-empty-dict-err", "results": {}}, "secret-empty-dict-err"),
            ({"detail": "secret-empty-web-err", "results": {"web": []}}, "secret-empty-web-err"),
            ({"error": "secret-empty-both-err", "results": {"web": [], "news": []}}, "secret-empty-both-err"),
            ({"message": "secret-null-sections-err", "results": {"web": None, "news": None}}, "secret-null-sections-err"),
        ],
        ids=[
            "results-str",
            "results-list",
            "results-int",
            "web-int-non-iterable",
            "news-bool-non-iterable",
            "web-str",
            "news-dict",
            "web-no-objects",
            "news-no-objects-with-empty-web",
            "results-list-of-objects",
            "valid-web-malformed-news-str",
            "valid-web-news-no-objects",
            "error-envelope-detail",
            "error-envelope-error",
            "error-envelope-errors",
            "error-envelope-error-code",
            "error-envelope-message",
            "error-envelope-detail-with-null-results",
            "error-envelope-detail-with-empty-results-dict",
            "error-envelope-detail-with-empty-web",
            "error-envelope-error-with-empty-sections",
            "error-envelope-message-with-null-sections",
        ],
    )
    async def test_malformed_containers_return_format_error_without_leaking_payload(
        self,
        payload,
        leaked_value,
        mock_config_with_key,
        monkeypatch,
        caplog,
    ):
        youcom_tools = _install_offline_httpx(
            monkeypatch,
            lambda _request: httpx.Response(200, json=payload),
        )
        with caplog.at_level(logging.ERROR, logger="deerflow.community.youcom.tools"):
            raw = await youcom_tools.web_search_tool.ainvoke({"query": "test"})

        parsed = json.loads(raw)
        assert parsed == {"error": "You.com returned an unexpected response format", "query": "test"}
        assert any(record.levelno >= logging.ERROR for record in caplog.records)
        if leaked_value is not None:
            assert leaked_value not in caplog.text
            assert leaked_value not in raw

    @pytest.mark.parametrize(
        "payload",
        [
            {"metadata": {"latency": 0.1}},
            {"results": None},
            {"error": None, "results": None},
            {"detail": "", "results": {"web": []}},
            {"error": None, "results": {}},
            {"results": {}},
            {"results": {"web": None, "news": None}},
        ],
        ids=[
            "metadata-only",
            "results-null",
            "falsy-error-and-results-null",
            "falsy-detail-and-empty-web",
            "falsy-error-and-empty-results-dict",
            "results-empty-dict",
            "sections-null",
        ],
    )
    async def test_null_or_empty_containers_remain_empty_search(self, payload, mock_config_with_key, monkeypatch):
        youcom_tools = _install_offline_httpx(
            monkeypatch,
            lambda _request: httpx.Response(200, json=payload),
        )
        parsed = json.loads(await youcom_tools.web_search_tool.ainvoke({"query": "test"}))

        assert parsed == {"error": "No results found", "query": "test"}

    async def test_valid_results_with_top_level_message_still_return_results(self, mock_config_with_key, monkeypatch):
        payload = {"message": "ok", "results": {"web": [_web(url="https://ex.com/w1", title="W1")]}}
        youcom_tools = _install_offline_httpx(
            monkeypatch,
            lambda _request: httpx.Response(200, json=payload),
        )
        parsed = json.loads(await youcom_tools.web_search_tool.ainvoke({"query": "test"}))

        assert [r["title"] for r in parsed] == ["W1"]

    async def test_mixed_section_entries_preserve_valid_objects_and_warn(self, mock_config_with_key, monkeypatch, caplog):
        payload = {
            "results": {
                "web": [_web(url="https://ex.com/w1", title="W1"), "secret-skipped-web"],
                "news": [123, {"url": "https://ex.com/n1", "title": "N1", "description": "news-d"}],
            }
        }
        youcom_tools = _install_offline_httpx(
            monkeypatch,
            lambda _request: httpx.Response(200, json=payload),
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.community.youcom.tools"):
            raw = await youcom_tools.web_search_tool.ainvoke({"query": "test"})

        parsed = json.loads(raw)
        assert [r["title"] for r in parsed] == ["W1", "N1"]
        assert "results.web[1]" in caplog.text
        assert "results.news[0]" in caplog.text
        assert "secret-skipped-web" not in caplog.text
        assert "secret-skipped-web" not in raw

    @pytest.mark.parametrize(
        ("body_bytes", "content_type"),
        [
            (b"<html>secret-proxy-body</html>", "text/html; charset=utf-8"),
            ("<html>café secret-proxy-body</html>".encode("iso-8859-1"), "text/html; charset=iso-8859-1"),
            (b'{"results":{"web":[]},"count":' + b"9" * 5000 + b"}", "application/json"),
        ],
        ids=["utf-8-html", "iso-8859-1-html", "int-digit-limit-json"],
    )
    async def test_non_json_200_response_returns_format_error_without_leaking_body(
        self,
        body_bytes,
        content_type,
        mock_config_with_key,
        monkeypatch,
        caplog,
    ):
        youcom_tools = _install_offline_httpx(
            monkeypatch,
            lambda _request: httpx.Response(
                200,
                content=body_bytes,
                headers={"content-type": content_type},
            ),
        )
        with caplog.at_level(logging.ERROR, logger="deerflow.community.youcom.tools"):
            raw = await youcom_tools.web_search_tool.ainvoke({"query": "test"})

        parsed = json.loads(raw)
        assert parsed == {"error": "You.com returned an unexpected response format", "query": "test"}
        assert any(record.levelno >= logging.ERROR for record in caplog.records)
        assert "secret-proxy-body" not in caplog.text
        assert "secret-proxy-body" not in raw
        assert "Expecting value" not in raw
        assert "codec" not in raw
        assert "codec" not in caplog.text
        assert "Exceeds the limit" not in raw
        assert "Exceeds the limit" not in caplog.text

    async def test_request_value_error_stays_on_generic_error_path(self, mock_config_with_key, monkeypatch):
        def _raise_value_error(_request: httpx.Request) -> httpx.Response:
            raise ValueError("invalid proxy URL")

        youcom_tools = _install_offline_httpx(monkeypatch, _raise_value_error)
        parsed = json.loads(await youcom_tools.web_search_tool.ainvoke({"query": "test"}))

        assert parsed == {"error": "invalid proxy URL", "query": "test"}

    async def test_partial_fields_default_to_empty_string(self, mock_config_with_key):
        patcher, _ = _patch_get(_make_response({"results": {"web": [{}]}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            parsed = json.loads(await web_search_tool.ainvoke({"query": "test"}))
        finally:
            patcher.stop()

        assert parsed[0] == {"title": "", "url": "", "snippet": ""}

    @pytest.mark.parametrize(
        ("status", "hint"),
        [
            (401, "invalid or expired YDC_API_KEY"),
            (402, "You.com credit balance depleted"),
            (429, "rate limit reached — set YDC_API_KEY for higher limits"),
            (500, None),
            (503, None),
        ],
    )
    async def test_http_error_returns_structured_error(self, status, hint, mock_config_with_key, monkeypatch, caplog):
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text="private body", headers={"X-Debug": "private header"})

        message = await _search_as_tool_call(monkeypatch, "test", respond)
        error = f"You.com API error: HTTP {status}" + (f" ({hint})" if hint else "")
        assert json.loads(message.content) == {"error": error, "query": "test"}
        meta = message.additional_kwargs[TOOL_META_KEY]
        assert meta["status"] == "error"
        assert meta["error_type"] == {401: "auth", 402: "unknown", 429: "rate_limited", 500: "internal", 503: "transient"}[status]
        assert message.artifact == {"deerflow_http_response": {"status_code": status}}
        assert "private body" not in caplog.text

    async def test_network_exception_returns_error_json(self, mock_config_with_key, monkeypatch):
        def respond(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("timeout mentioning HTTP 429", request=request)

        message = await _search_as_tool_call(monkeypatch, "test", respond)
        assert json.loads(message.content) == {"error": "timeout mentioning HTTP 429", "query": "test"}
        assert message.artifact is None
        meta = message.additional_kwargs[TOOL_META_KEY]
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")


@pytest.mark.parametrize(
    "raw",
    [float("inf"), True, 3.5],
    ids=["yaml-inf", "bool", "non-integral-float"],
)
async def test_invalid_max_results_shapes_fall_back_to_default(raw):
    """Invalid max_results shapes fall back to the default, never crash or truncate.

    These pin the shared-owner bar for this provider: a YAML ``.inf`` makes
    ``int()`` raise ``OverflowError``, a YAML ``true`` is a bool (never 1),
    and ``3.5`` must not silently truncate to 3. The shared
    ``coerce_max_results`` owns the rejection profile; this provider only
    adds the 1-100 cap on top.
    """
    with patch("deerflow.community.youcom.tools.get_app_config") as mock:
        tool_config = MagicMock()
        tool_config.model_extra = {"api_key": "***", "max_results": raw}
        mock.return_value.get_tool_config.return_value = tool_config
        patcher, mock_client_cls = _patch_get(_make_response({"results": {"web": [_web()]}}))
        try:
            from deerflow.community.youcom.tools import web_search_tool

            await web_search_tool.ainvoke({"query": "test"})
            params = _get_call(mock_client_cls).kwargs["params"]
        finally:
            patcher.stop()

    assert params["count"] == 5


def test_package_exports_web_search_tool():
    from deerflow.community.youcom import web_search_tool
    from deerflow.community.youcom.tools import web_search_tool as direct_web_search_tool

    assert web_search_tool is direct_web_search_tool
