"""Offline Webz request/response contract using the real httpx serializer."""

import asyncio
import json
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace

import httpx
import pytest
import yaml
from langchain_core.messages import ToolCall, ToolMessage

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY, normalize_tool_message


@pytest.fixture
def webz(monkeypatch):
    import deerflow.community.webz.tools as module

    options = {"api_key": "synthetic-key"}
    monkeypatch.setattr(module, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra=options)))
    monkeypatch.delenv("WEBZ_API_KEY", raising=False)
    requests = []
    response = {"results": []}
    reply = SimpleNamespace(status_code=200, exception=None, text=None)

    async def handler(request):
        requests.append(request)
        if reply.exception is not None:
            raise reply.exception
        if reply.text is not None:
            return httpx.Response(reply.status_code, text=reply.text)
        return httpx.Response(reply.status_code, json=response)

    monkeypatch.setattr(
        module,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
            HTTPStatusError=httpx.HTTPStatusError,
            TimeoutException=httpx.TimeoutException,
            RequestError=httpx.RequestError,
        ),
    )
    return module, options, requests, response, reply


async def _invoke_tool_call(module: ModuleType, **args: object) -> ToolMessage:
    call = ToolCall(type="tool_call", name="web_search", id="webz-1", args=args)
    message = await module.web_search_tool.ainvoke(call)
    assert isinstance(message, ToolMessage)
    assert message.tool_call_id == call["id"]
    return normalize_tool_message(message)


@pytest.mark.asyncio
async def test_request_filters_and_normalized_results(webz, monkeypatch):
    module, _, requests, response, _ = webz
    monkeypatch.setenv("WEBZ_API_KEY", "unused-environment-key")
    response["results"] = [
        {
            "score": 8.5,
            "article": {"title": "News", "url": "https://example.com/news", "published_at": "2026-09-20T12:00:00Z", "summary": "Summary"},
            "chunk": {"text": "Matching passage"},
            "metadata": {"domain": "example.com", "language": "english", "country": "US"},
        }
    ]
    result = json.loads(
        await module.web_search_tool.ainvoke(
            {
                "query": "renewable energy",
                "max_results": 3,
                "published_from": "2026-09-01",
                "published_to": "2026-09-20",
                "language": ["english"],
                "country": ["US"],
                "source": ["example.com"],
                "sentiment": ["positive"],
                "category": ["Environment"],
            }
        )
    )
    request = requests[0]
    assert str(request.url) == "https://api.webz.io/api/news/context"
    assert request.headers["authorization"] == "Bearer synthetic-key"
    assert json.loads(request.content) == {
        "query": "renewable energy",
        "k": 3,
        "filters": {"published_from": "2026-09-01", "published_to": "2026-09-20", "language": ["english"], "country": ["US"], "domain": ["example.com"], "sentiment": ["positive"], "category": ["Environment"]},
    }
    assert result == {
        "query": "renewable energy",
        "returned_results": 1,
        "results": [{"title": "News", "url": "https://example.com/news", "content": "Matching passage", "published_at": "2026-09-20T12:00:00Z", "source": {"domain": "example.com", "language": "english", "country": "US"}}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hosts", "expected"),
    [
        (["ads.example.com", "docs.example.com", "news.example.com"], ["docs.example.com", "news.example.com"]),
        (["ads.example.com", "docs.example.com"], ["docs.example.com"]),
        (["example.com", "docs.example.com", "news.example.com"], ["example.com", "docs.example.com"]),
        (["notexample.com", "sub.ads.example.com", "example.com "], []),
        ([], []),
    ],
    ids=["filter-before-limit", "no-refill", "cap-matches", "all-filtered", "empty-page"],
)
async def test_domain_filters_select_articles_before_limit(webz, hosts, expected):
    module, options, requests, response, _ = webz
    options.update(include_domains=["example.com"], exclude_domains=["ads.example.com"], max_results=2)
    response["results"] = [{"article": {"url": f"https://{host}"}, "metadata": {"domain": "example.com"}} for host in hosts]

    message = await _invoke_tool_call(module, query="news", source=["example.com", "other.org"])
    assert [json.loads(request.content) for request in requests] == [{"query": "news", "k": 2, "filters": {"domain": ["example.com", "other.org"]}}]
    assert message.additional_kwargs[TOOL_META_KEY]["status"] == "success"
    assert message.artifact is None
    result = json.loads(message.content)
    assert result["returned_results"] == len(expected)
    assert [(row["url"], row["source"]) for row in result["results"]] == [(f"https://{host}", {"domain": "example.com"}) for host in expected]


@pytest.mark.asyncio
async def test_exclude_only_keeps_url_screening_and_skips_malformed_articles(webz):
    module, options, requests, response, _ = webz
    options["exclude_domains"] = ["ads.example.com"]
    response["results"] = [None, {"article": {"url": "https://ads.example.com"}}, {"article": {"title": "Blocked URL", "url": "https://metadata.google.internal"}}]
    result = json.loads(await module.web_search_tool.ainvoke({"query": "news"}))
    assert [json.loads(request.content) for request in requests] == [{"query": "news", "k": 5}]
    assert [(row["title"], row["url"]) for row in result["results"]] == [("Blocked URL", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize("filters", [{}, {"include_domains": [], "exclude_domains": []}])
async def test_disabled_domain_filters_keep_original_page_boundary(webz, filters):
    module, options, _, response, _ = webz
    options.update(filters)
    response["results"] = [None, {"article": {"title": "No URL"}}, {"article": {"url": "https://example.com"}}]
    result = json.loads(await module.web_search_tool.ainvoke({"query": "news", "max_results": 2}))
    assert [row["title"] for row in result["results"]] == ["No URL"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), [("include_domains", None), ("exclude_domains", ["https://private.example"]), ("include_domains", ["private.example"] * 11)])
async def test_invalid_domain_filters_fail_before_request(webz, field, value, caplog):
    module, options, requests, _, _ = webz
    options[field] = value
    message = await _invoke_tool_call(module, query="private query")
    assert not requests
    assert field in json.loads(message.content)["error"]
    assert message.additional_kwargs[TOOL_META_KEY]["status"] == "error"
    assert message.artifact is None
    assert "private.example" not in repr(message) + caplog.text
    assert "private query" not in message.content + caplog.text


@pytest.mark.asyncio
async def test_invalid_domain_filter_precedes_missing_key(webz):
    module, options, requests, _, _ = webz
    options.clear()
    options["include_domains"] = None
    result = json.loads(await module.web_search_tool.ainvoke({"query": "news"}))
    assert "include_domains" in result["error"]
    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize(("window", "start"), [("day", "2026-09-23"), ("week", "2026-09-17"), ("month", "2026-08-25"), ("year", "2025-09-24")])
async def test_relative_window_uses_utc_and_explicit_lower_bound_wins(webz, monkeypatch, window, start):
    module, _, requests, _, _ = webz

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 24, 12, tzinfo=UTC)

    monkeypatch.setattr(module, "datetime", Clock)
    await module.web_search_tool.ainvoke({"query": "news", "time_range": window})
    assert json.loads(requests[-1].content)["filters"] == {"published_from": start}
    await module.web_search_tool.ainvoke({"query": "news", "time_range": window, "published_from": "2026-09-22"})
    assert json.loads(requests[-1].content)["filters"] == {"published_from": "2026-09-22"}


@pytest.mark.asyncio
async def test_environment_key_configured_count_and_no_implicit_filters(webz, monkeypatch):
    module, options, requests, _, _ = webz
    options.update(api_key=" ", max_results="1000")
    monkeypatch.setenv("WEBZ_API_KEY", " env-key ")
    result = await module.web_search_tool.ainvoke({"query": " news "})
    assert isinstance(result, str)
    assert json.loads(result) == {"query": "news", "returned_results": 0, "results": []}
    assert requests[0].headers["authorization"] == "Bearer env-key"
    assert json.loads(requests[0].content) == {"query": "news", "k": 100}


@pytest.mark.asyncio
async def test_missing_key_never_makes_request(webz):
    module, options, requests, _, _ = webz
    options.clear()
    message = await _invoke_tool_call(module, query="news")
    assert message.content == await module.web_search_tool.ainvoke({"query": "news"})
    assert "WEBZ_API_KEY" in json.loads(message.content)["error"]
    assert message.artifact is None
    assert not requests


@pytest.mark.asyncio
async def test_env_template_placeholder_is_not_sent_as_a_key(webz, monkeypatch):
    """An ``.env`` made from the old template still holds ``WEBZ_API_KEY=your-webz-api-key``."""
    module, options, requests, _, _ = webz
    options.update(api_key="your-webz-api-key")
    monkeypatch.setenv("WEBZ_API_KEY", "your-webz-api-key")
    assert "WEBZ_API_KEY" in json.loads(await module.web_search_tool.ainvoke({"query": "news"}))["error"]
    assert not requests

    monkeypatch.setenv("WEBZ_API_KEY", "env-key")
    await module.web_search_tool.ainvoke({"query": "news"})
    assert requests[0].headers["authorization"] == "Bearer env-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"query": " "}, {"query": "x" * 751}, {"query": "word " * 101}, {"query": "news", "published_from": "yesterday"}, {"query": "news", "published_from": "2026-09-20", "published_to": "2026-09-01"}])
async def test_invalid_input_never_makes_request(webz, arguments):
    module, _, requests, _, _ = webz
    message = await _invoke_tool_call(module, **arguments)
    assert message.content == await module.web_search_tool.ainvoke(arguments)
    assert "error" in json.loads(message.content)
    assert message.artifact is None
    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "category"), [(302, "unknown"), (401, "auth"), (429, "rate_limited"), (500, "internal"), (503, "transient")])
@pytest.mark.parametrize("filters", [{}, {"include_domains": ["example.com"]}])
async def test_http_errors_report_only_provider_status(webz, status_code, category, caplog, filters):
    module, options, requests, response, reply = webz
    options.update(filters)
    response.update(error="private provider body")
    reply.status_code = status_code
    message = await _invoke_tool_call(module, query="news")
    meta = message.additional_kwargs[TOOL_META_KEY]
    assert (meta["status"], meta["error_type"]) == ("error", category)
    assert message.artifact == {"deerflow_http_response": {"status_code": status_code}}
    assert message.content == json.dumps({"error": f"Webz request failed (HTTP {status_code})"})
    assert len(requests) == 1

    result = await module.web_search_tool.ainvoke({"query": "news"})
    assert isinstance(result, str) and result == message.content
    assert len(requests) == 2
    assert "synthetic-key" not in repr(message) + caplog.text
    assert "private provider body" not in repr(message) + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("titles", [[], ["Webz request failed (HTTP 429)"]])
async def test_search_results_do_not_signal_http_errors(webz, titles):
    module, _, requests, response, _ = webz
    response["results"] = [{"article": {"title": title}} for title in titles]
    message = await _invoke_tool_call(module, query="news")
    meta = message.additional_kwargs[TOOL_META_KEY]
    assert (meta["status"], meta["error_type"]) == ("success", None)
    assert message.artifact is None
    assert [item["title"] for item in json.loads(message.content)["results"]] == titles
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"results": None}, {"results": [None]}, {"results": [{"article": []}]}])
@pytest.mark.parametrize("filters", [{}, {"exclude_domains": ["example.com"]}])
async def test_malformed_payload_is_an_error(webz, payload, caplog, filters):
    module, options, requests, response, _ = webz
    options.update(filters)
    response.clear()
    response.update(payload)
    message = await _invoke_tool_call(module, query="news")
    assert "error" in json.loads(message.content)
    assert message.additional_kwargs[TOOL_META_KEY]["status"] == "error"
    assert message.artifact is None
    assert len(requests) == 1
    assert "Webz returned an unexpected response" in caplog.text


@pytest.mark.asyncio
async def test_cancellation_propagates(webz):
    module, _, _, _, reply = webz
    reply.exception = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await module.web_search_tool.ainvoke({"query": "news"})


def test_setup_wizard_offers_webz_with_env_key():
    from wizard.providers import SEARCH_PROVIDERS
    from wizard.writer import build_minimal_config

    provider = next(p for p in SEARCH_PROVIDERS if p.name == "webz")
    assert provider.env_var == "WEBZ_API_KEY"
    config = build_minimal_config(provider_use="langchain_openai:ChatOpenAI", model_name="dummy", display_name="Dummy", api_key_field="api_key", env_var="OPENAI_API_KEY", search_use=provider.use, search_extra_config=provider.extra_config)
    assert next(t for t in yaml.safe_load(config)["tools"] if t["name"] == "web_search")["use"] == "deerflow.community.webz.tools:web_search_tool"


@pytest.mark.asyncio
@pytest.mark.parametrize(("exception", "error"), [(httpx.ReadTimeout("synthetic-key"), "Webz request timed out"), (httpx.ConnectError("synthetic-key"), "Webz request failed")])
async def test_transport_failures_are_sanitized(webz, exception, error):
    module, _, requests, _, reply = webz
    reply.exception = exception
    message = await _invoke_tool_call(module, query="news")
    meta = message.additional_kwargs[TOOL_META_KEY]
    assert (meta["status"], meta["error_type"]) == ("error", "unknown")
    assert message.artifact is None
    assert json.loads(message.content) == {"error": error}
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_summary_fallback_and_output_limit(webz):
    module, _, _, response, _ = webz
    response["results"] = [{"article": {"title": "News", "url": "https://example.com", "summary": "Summary"}}] * 3
    response["total_results"] = 3
    result = json.loads(await module.web_search_tool.ainvoke({"query": "news", "max_results": 1}))
    assert result["returned_results"] == len(result["results"]) == 1
    assert "total_results" not in result
    assert result["results"][0]["content"] == "Summary"


@pytest.mark.asyncio
@pytest.mark.parametrize("value, expected", [(None, 5), (True, 5), (False, 5), ("invalid", 5), (3.5, 5), (-3.5, 5), (float("inf"), 5), (float("nan"), 5), (3.0, 3), (-1, 1), ("12", 12), (200, 100)])
async def test_configured_result_count(webz, value, expected):
    module, options, requests, _, _ = webz
    options["max_results"] = value
    await module.web_search_tool.ainvoke({"query": "news"})
    assert json.loads(requests[0].content)["k"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("configured, arguments, expected", [(5, {"max_results": 20}, 20), (20, {"max_results": 5}, 5), ("invalid", {"max_results": 3}, 3), (20, {}, 20), (20, {"max_results": None}, 20)])
async def test_call_count_overrides_configuration_unless_omitted(webz, configured, arguments, expected):
    module, options, requests, _, _ = webz
    options["max_results"] = configured
    await module.web_search_tool.ainvoke({"query": "news", **arguments})
    assert json.loads(requests[0].content)["k"] == expected


@pytest.mark.asyncio
async def test_missing_configured_count_defaults_to_five(webz):
    module, _, requests, _, _ = webz
    await module.web_search_tool.ainvoke({"query": "news"})
    assert json.loads(requests[0].content)["k"] == 5


def test_doctor_recognizes_webz_credentials(tmp_path, monkeypatch):
    import doctor

    config = tmp_path / "config.yaml"
    config.write_text("tools:\n  - name: web_search\n    use: deerflow.community.webz.tools:web_search_tool\n", encoding="utf-8")
    monkeypatch.delenv("WEBZ_API_KEY", raising=False)
    missing = doctor.check_web_search(config)
    assert missing.status == "warn"
    assert "WEBZ_API_KEY" in missing.detail
    monkeypatch.setenv("WEBZ_API_KEY", "synthetic-key")
    present = doctor.check_web_search(config)
    assert present.status == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_item", [None, {"article": []}, {"article": {}, "chunk": None}, {"article": {}, "metadata": "synthetic-key"}, {"article": {"title": ["synthetic-key"]}}])
async def test_malformed_item_preserves_valid_neighbors(webz, bad_item, caplog):
    module, _, _, response, _ = webz
    response["results"] = [
        {"article": {"title": "First", "summary": "First summary"}},
        bad_item,
        {"article": {"title": "Last", "summary": "Last summary"}},
    ]
    result = json.loads(await module.web_search_tool.ainvoke({"query": "news", "max_results": 3}))
    assert result["returned_results"] == 2
    assert [item["title"] for item in result["results"]] == ["First", "Last"]
    assert "Skipping malformed Webz result at index 1" in caplog.text
    assert "synthetic-key" not in caplog.text


@pytest.mark.asyncio
async def test_invalid_json_is_logged_without_response_body(webz, caplog):
    module, _, _, _, reply = webz
    reply.text = "synthetic-key"
    result = await module.web_search_tool.ainvoke({"query": "news"})
    assert "unexpected response" in json.loads(result)["error"]
    assert "Webz returned an unexpected response" in caplog.text
    assert "synthetic-key" not in result + caplog.text


@pytest.mark.asyncio
async def test_invalid_configured_count_logs_value(webz, caplog):
    module, options, requests, _, _ = webz
    options["max_results"] = 3.5
    await module.web_search_tool.ainvoke({"query": "news"})
    assert json.loads(requests[0].content)["k"] == 5
    assert "max_results=3.5" in caplog.text
