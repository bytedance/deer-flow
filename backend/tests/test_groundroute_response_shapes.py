"""GroundRoute web_search/web_fetch response shapes and HTTP failure metadata."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

_LOGGER_NAME = "deerflow.community.groundroute.tools"
_FORMAT_ERROR = "GroundRoute returned an unexpected response format"
_SEARCH_QUERY = "文档 search"
_FETCH_URL = "https://example.com/文档"
pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def reset_api_key_warned():
    import deerflow.community.groundroute.tools as gr_mod

    gr_mod._api_key_warned = set()
    yield
    gr_mod._api_key_warned = set()


def _invoker(monkeypatch, tool_name):
    """Patch the provider's httpx reference with a local MockTransport client factory."""
    from deerflow.community.groundroute import tools

    tool = tools.web_search_tool if tool_name == "web_search" else tools.web_fetch_tool
    monkeypatch.delenv("GROUNDROUTE_API_KEY", raising=False)

    async def invoke(payload, *, status_code=200, url=_FETCH_URL, expected_requests=1, tool_call=False, configured=True):
        settings = {"api_key": "synthetic-test-key"} if configured else {}
        config = Mock(return_value=SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra=settings)))
        monkeypatch.setattr(tools, "get_app_config", config)
        requests = []
        clients = []

        def respond(request):
            requests.append(request)
            if isinstance(payload, Exception):
                raise payload
            return httpx.Response(status_code, content=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})

        def async_client(**kwargs):
            client = httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)
            clients.append(client)
            return client

        monkeypatch.setattr(tools, "httpx", SimpleNamespace(AsyncClient=async_client, HTTPStatusError=httpx.HTTPStatusError))
        args = {"query": _SEARCH_QUERY} if tool_name == "web_search" else {"url": url}
        if tool_call:
            call = {"type": "tool_call", "name": tool_name, "args": args, "id": "gr-call"}
            request = ToolCallRequest(tool_call=call, tool=tool, state={}, runtime=None)
            result = await ToolErrorHandlingMiddleware().awrap_tool_call(request, lambda req: tool.ainvoke(req.tool_call))
            assert isinstance(result, ToolMessage)
            assert (result.tool_call_id, result.name, result.status) == ("gr-call", tool_name, "success")
        else:
            result = await tool.ainvoke(args)
            assert isinstance(result, str)
        assert len(requests) == len(clients) == expected_requests
        assert all(client.is_closed for client in clients)
        assert config.call_count == (1 if expected_requests or not configured else 0)
        for request in requests:
            assert json.loads(request.content)["query"] == (_SEARCH_QUERY if tool_name == "web_search" else url)
        return result

    return invoke


@pytest.fixture
def invoke_search(monkeypatch):
    return _invoker(monkeypatch, "web_search")


@pytest.fixture
def invoke_fetch(monkeypatch):
    return _invoker(monkeypatch, "web_fetch")


async def _search(invoke_search, payload, *, status_code=200):
    return json.loads(await invoke_search(payload, status_code=status_code))


def _error_logs(caplog):
    return [record.getMessage() for record in caplog.records if record.name == _LOGGER_NAME and record.levelno == logging.ERROR]


def _assert_no_payload_values_leaked(caplog):
    assert "文档 search" not in caplog.text
    assert "example.com" not in caplog.text
    assert "synthetic-test-key" not in caplog.text
    assert "provider-private-payload" not in caplog.text


@pytest.mark.parametrize("payload", [None, False, 0, "invalid", [], ["provider-private-payload"]])
async def test_malformed_top_level_payload_returns_format_error(invoke_search, payload, caplog):
    assert await _search(invoke_search, payload) == {"error": _FORMAT_ERROR, "query": "文档 search"}
    assert _error_logs(caplog) == [f"GroundRoute returned unexpected payload type: {type(payload).__name__}"]
    _assert_no_payload_values_leaked(caplog)


@pytest.mark.parametrize("results", [False, 0, "", "provider-private-payload", {}, {"title": "provider-private-payload"}])
async def test_malformed_results_container_returns_format_error(invoke_search, results, caplog):
    assert await _search(invoke_search, {"results": results}) == {"error": _FORMAT_ERROR, "query": "文档 search"}
    assert _error_logs(caplog) == [f"GroundRoute returned unexpected 'results' payload type: {type(results).__name__}"]
    _assert_no_payload_values_leaked(caplog)


@pytest.mark.parametrize("results", [[None], [False, 0, "provider-private-payload", []]])
async def test_all_malformed_entries_return_format_error(invoke_search, results, caplog):
    assert await _search(invoke_search, {"results": results}) == {"error": _FORMAT_ERROR, "query": "文档 search"}
    assert _error_logs(caplog) == ["GroundRoute returned 'results' with no usable result objects"]
    _assert_no_payload_values_leaked(caplog)


async def test_mixed_entries_preserve_valid_results_in_order(invoke_search, caplog):
    payload = {"results": [None, {"title": "文档", "url": "https://other.example/one", "snippet": "概述", "source_engine": "serper"}, "invalid", {}, [], {"title": "Second"}]}
    assert await _search(invoke_search, payload) == [
        {"title": "文档", "url": "https://other.example/one", "snippet": "概述", "source_engine": "serper"},
        {"title": "", "url": "", "snippet": "", "source_engine": ""},
        {"title": "Second", "url": "", "snippet": "", "source_engine": ""},
    ]
    assert _error_logs(caplog) == []


@pytest.mark.parametrize("payload", [{}, {"results": None}, {"request_id": "r1"}, {"results": []}])
async def test_missing_or_empty_results_keep_no_results_response(invoke_search, payload, caplog):
    assert await _search(invoke_search, payload) == {"error": "No results found", "query": "文档 search"}
    assert _error_logs(caplog) == []


async def test_valid_results_keep_existing_normalization(invoke_search, caplog):
    payload = {"results": [{"title": "T", "url": "https://other.example", "snippet": "s", "source_engine": "exa"}, {}]}
    assert await _search(invoke_search, payload) == [
        {"title": "T", "url": "https://other.example", "snippet": "s", "source_engine": "exa"},
        {"title": "", "url": "", "snippet": "", "source_engine": ""},
    ]
    assert _error_logs(caplog) == []


@pytest.mark.parametrize("payload", [None, False, [], "provider-private-payload", {"results": {"0": "provider-private-payload"}}, {"results": [None]}])
async def test_fetch_malformed_payload_returns_format_error(invoke_fetch, payload, caplog):
    assert await invoke_fetch(payload) == "Error: GroundRoute returned an unexpected response format"
    assert len(_error_logs(caplog)) == 1
    _assert_no_payload_values_leaked(caplog)


async def test_fetch_missing_or_empty_results_keep_no_results_error(invoke_fetch, caplog):
    assert await invoke_fetch({"results": []}) == "Error: No results found"
    assert await invoke_fetch({}) == "Error: No results found"
    assert _error_logs(caplog) == []


async def test_fetch_skips_malformed_entries_and_returns_the_first_usable_result(invoke_fetch):
    assert await invoke_fetch({"results": [None, {"title": "Page", "content": "Body text", "url": "https://other.example"}]}) == "# Page\n\nBody text"


async def test_valid_fetch_keeps_existing_response(invoke_fetch, caplog):
    target = "https://docs.example/pages%2Fsummary?ref=one&ref=two"
    assert await invoke_fetch({"results": [{"title": "Page", "content": "Body text"}]}, url=target) == "# Page\n\nBody text"
    assert _error_logs(caplog) == []


async def test_fetch_rejects_private_url_before_any_request(invoke_fetch, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER_NAME)
    marker = "private-fetch-marker"
    result = await invoke_fetch({"results": []}, url=f"https://127.0.0.1/{marker}", expected_requests=0)
    assert result.startswith("Error:")
    message = await invoke_fetch(None, url=f"https://127.0.0.1/{marker}", expected_requests=0, tool_call=True)
    assert message.content == result and message.artifact is None
    assert message.additional_kwargs["deerflow_tool_meta"]["error_type"] == "unknown"
    assert marker not in result and marker not in caplog.text


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"results": [{"title": "Page", "content": 12345}]}, "# Page\n\n12345"),
        ({"results": [{"title": "Page", "content": True}]}, "# Page\n\nTrue"),
        ({"results": [{"title": "Page", "content": {"a": 1}}]}, "# Page\n\n{'a': 1}"),
        ({"results": [{"title": "Page", "snippet": 6789}]}, "# Page\n\n6789"),
        ({"results": [{"title": None, "content": "Body text"}]}, "# \n\nBody text"),
    ],
)
async def test_fetch_coerces_non_string_fields(invoke_fetch, payload, expected, caplog):
    assert await invoke_fetch(payload) == expected
    assert _error_logs(caplog) == []


async def test_http_transport_patch_does_not_replace_global_client(invoke_search):
    real_client = httpx.AsyncClient
    await invoke_search({"results": []})
    assert httpx.AsyncClient is real_client
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(204))) as client:
        assert (await client.get("https://unrelated.invalid/probe")).status_code == 204


@pytest.mark.parametrize("status_code", [402, 503])
async def test_search_http_error_keeps_existing_structured_response(invoke_search, status_code):
    assert await _search(invoke_search, {"error": "synthetic-denial"}, status_code=status_code) == {"error": f"GroundRoute API error: HTTP {status_code}", "query": "文档 search"}


async def test_fetch_http_error_keeps_existing_error_string(invoke_fetch):
    assert await invoke_fetch({"error": "synthetic-denial"}, status_code=402) == "Error: GroundRoute API error: HTTP 402"


@pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
@pytest.mark.parametrize(("code", "category"), [(401, "auth"), (403, "auth"), (404, "not_found"), (429, "rate_limited"), (503, "transient"), (500, "internal"), (402, "unknown"), (302, "unknown")])
async def test_http_failure_metadata(monkeypatch, tool_name, code, category, caplog):
    invoke = _invoker(monkeypatch, tool_name)
    payload = {"error": "provider-private-payload"}
    direct = await invoke(payload, status_code=code)
    error = f"GroundRoute API error: HTTP {code}"
    if tool_name == "web_search":
        assert json.loads(direct) == {"error": error, "query": _SEARCH_QUERY}
    else:
        assert direct == f"Error: {error}"

    message = await invoke(payload, status_code=code, tool_call=True)
    assert message.content == direct
    meta = message.additional_kwargs["deerflow_tool_meta"]
    assert (meta["status"], meta["source"], meta["error_type"]) == ("error", "tool_return", category)
    assert message.artifact == ({"deerflow_http_response": {"status_code": code}} if code >= 400 else None)
    _assert_no_payload_values_leaked(caplog)


@pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
@pytest.mark.parametrize("payload", [{"results": []}, {"results": False}, httpx.ReadTimeout("HTTP 429"), {"results": [{"snippet": "HTTP 429"}]}])
async def test_no_http_failure_from_text_or_missing_status(monkeypatch, tool_name, payload):
    invoke = _invoker(monkeypatch, tool_name)
    message = await invoke(payload, tool_call=True)
    assert message.artifact is None
    assert message.content == await invoke(payload)
    meta = message.additional_kwargs["deerflow_tool_meta"]
    if isinstance(payload, dict) and payload["results"]:
        assert "HTTP 429" in message.content
        assert (meta["status"], meta["error_type"]) == ("success", None)
    else:
        assert (meta["status"], meta["error_type"]) == ("error", "unknown")


@pytest.mark.parametrize("tool_name", ["web_search", "web_fetch"])
async def test_missing_key_has_no_http_status(monkeypatch, tool_name):
    message = await _invoker(monkeypatch, tool_name)(None, configured=False, tool_call=True, expected_requests=0)
    assert message.artifact is None
    assert message.additional_kwargs["deerflow_tool_meta"]["error_type"] == "unknown"
