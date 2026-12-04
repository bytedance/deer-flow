"""Tests for the Apify community tools.

Every test drives the real tool through an offline HTTPX transport: a fake Apify
answers the requests the tool actually builds, so the request shape, the response
validation and the normalization are all under test. The provider's own ``httpx``
reference is replaced; the shared ``httpx.AsyncClient`` stays untouched.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from deerflow.community.apify import tools as apify_tools

pytestmark = pytest.mark.asyncio

TOKEN = "test-apify-token"
REPO_ROOT = Path(__file__).resolve().parents[2]

Handler = Callable[[httpx.Request], httpx.Response]


class FakeApify:
    """Routes requests by (method, host, path) and records every request it saw."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str, str], Handler | list[Handler]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, url: str, *responses: httpx.Response | Handler) -> None:
        parsed = urlparse(url if "://" in url else f"https://api.apify.com{url}")
        # A fresh copy per request: a scripted response can be served more than once.
        handlers = [r if callable(r) else (lambda _req, r=r: httpx.Response(r.status_code, headers=r.headers, content=r.content)) for r in responses]
        self.routes[(method, parsed.hostname or "", parsed.path)] = handlers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handlers = self.routes.get((request.method, request.url.host, request.url.path))
        if not handlers:
            return httpx.Response(404, json={"error": {"type": "record-not-found", "message": "Not found"}})
        # Repeat the last response once the scripted sequence is used up.
        handler = handlers.pop(0) if len(handlers) > 1 else handlers[0]
        return handler(request)

    def only(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


@pytest.fixture
def apify(monkeypatch: pytest.MonkeyPatch) -> FakeApify:
    fake = FakeApify()
    transport = httpx.MockTransport(fake)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(apify_tools, "httpx", SimpleNamespace(AsyncClient=lambda **kwargs: real_async_client(transport=transport, **kwargs)))
    return fake


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def configure(tool_config: dict[str, Any] | None = None, **extra: Any) -> None:
        values = {"api_key": TOKEN, **extra} if tool_config is None else tool_config
        monkeypatch.setattr(apify_tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: SimpleNamespace(model_extra=dict(values))))

    configure()
    return configure


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(apify_tools, "get_stream_writer", lambda: seen.append)
    return seen


def _data(payload: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"data": payload})


def _error(status: int, message: str, error_type: str = "invalid-input") -> httpx.Response:
    return httpx.Response(status, json={"error": {"type": error_type, "message": message}})


class TestCredentials:
    async def test_configured_key_is_stripped(self, config):
        config({"api_key": "  configured-key\n"})
        assert apify_tools._tool_settings("apify_actor_start")[0] == "configured-key"

    async def test_blank_configured_key_falls_back_to_stripped_environment_key(self, config, monkeypatch):
        config({"api_key": "   "})
        monkeypatch.setenv("APIFY_API_TOKEN", "  env-apify-key\n")
        assert apify_tools._tool_settings("apify_actor_start")[0] == "env-apify-key"

    async def test_unconfigured_tool_reads_the_environment(self, monkeypatch):
        monkeypatch.setattr(apify_tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _name: None))
        monkeypatch.setenv("APIFY_API_TOKEN", "env-only")
        assert apify_tools._tool_settings("apify_actor_start") == ("env-only", {})

    async def test_missing_key_points_to_the_create_token_form(self, config, apify, monkeypatch):
        config({})
        monkeypatch.delenv("APIFY_API_TOKEN", raising=False)

        message = await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"})

        assert "tools[apify_actor_start].api_key" in message and "APIFY_API_TOKEN" in message and "shown only once" in message
        link = urlparse(re.search(r"https://console\.apify\.com\S+?(?=\))", message).group(0))
        assert link.path == "/settings/integrations"
        assert parse_qs(link.query) == {"createApiToken": ["true"], "for": ["DeerFlow"], "utm_source": ["deerflow"], "utm_medium": ["integrations"]}
        assert apify.requests == []

    async def test_rejected_token_points_to_the_create_token_form_without_echoing_it(self, config, apify):
        apify.on("POST", "/v2/acts/o~a/runs", _error(401, f"Token {TOKEN} is not valid", "user-or-token-not-found"))

        message = await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"})

        assert "HTTP 401" in message and apify_tools.APIFY_CREATE_TOKEN_URL in message
        assert TOKEN not in message and "[REDACTED]" in message

    async def test_requests_carry_the_token_and_the_integration_header(self, config, apify):
        apify.on("POST", "/v2/acts/o~a/runs", _data({"id": "r", "defaultDatasetId": "d", "status": "READY"}, 201))

        await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"})

        (request,) = apify.requests
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["x-apify-integration-platform"] == "deerflow"

    async def test_a_transport_error_without_a_message_is_still_named(self, config, apify):
        def time_out(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("", request=request)

        apify.on("POST", "/v2/acts/o~a/runs", time_out)
        message = await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"})
        assert message == "Error: Apify Actor start failed: ReadTimeout"


class TestDiscover:
    async def test_store_search_normalizes_and_screens_entries(self, config, apify):
        items = [
            {
                "username": "trudax",
                "name": "reddit-scraper",
                "title": "Reddit Scraper",
                "description": "d" * 300,
                "stats": {"totalUsers30Days": 1200},
                "currentPricingInfo": {"pricingModel": "PAY_PER_EVENT"},
                "url": "https://apify.com/trudax/reddit-scraper",
            },
            {"name": "no-owner"},
            "not an object",
        ]
        apify.on("GET", "/v2/store", _data({"items": items, "total": 3}))

        payload = json.loads(await apify_tools.apify_actor_discover_tool.ainvoke({"query": "reddit"}))

        params = apify.requests[0].url.params
        assert (params["search"], params["limit"], params["sortBy"]) == ("reddit", "10", "relevance")
        assert payload["count"] == 1
        assert payload["actors"] == [
            {
                "actorId": "trudax/reddit-scraper",
                "title": "Reddit Scraper",
                "description": "d" * 200,
                "monthlyUsers": 1200,
                "pricingModel": "PAY_PER_EVENT",
                "url": "https://apify.com/trudax/reddit-scraper",
            }
        ]

    async def test_store_search_honors_configured_max_results(self, config, apify):
        config(max_results="3")
        apify.on("GET", "/v2/store", _data({"items": []}))
        await apify_tools.apify_actor_discover_tool.ainvoke({"query": "maps"})
        assert apify.requests[0].url.params["limit"] == "3"

    async def test_actor_id_returns_the_input_schema_from_the_default_build(self, config, apify):
        schema = {
            "title": "Input",
            "type": "object",
            "required": ["username"],
            "properties": {
                "username": {"title": "Usernames", "type": "array", "editor": "stringList", "prefill": ["apify"], "description": "u" * 400, "sectionCaption": "Basics"},
                "resultsLimit": {"type": "integer", "default": 10, "minimum": 1},
            },
        }
        apify.on("GET", "/v2/acts/apify~instagram-profile-scraper", _data({"username": "apify", "name": "instagram-profile-scraper", "title": "Instagram Profile Scraper", "description": "Profiles"}))
        apify.on("GET", "/v2/acts/apify~instagram-profile-scraper/builds/default", _data({"actorDefinition": {"input": schema}}))

        payload = json.loads(await apify_tools.apify_actor_discover_tool.ainvoke({"actor_id": "apify/instagram-profile-scraper"}))

        assert payload["actorId"] == "apify/instagram-profile-scraper"
        assert payload["url"] == "https://apify.com/apify/instagram-profile-scraper"
        assert payload["inputSchema"] == {
            "required": ["username"],
            "properties": {
                "username": {"title": "Usernames", "type": "array", "editor": "stringList", "prefill": ["apify"], "description": f"{'u' * 300}..."},
                "resultsLimit": {"type": "integer", "default": 10, "minimum": 1},
            },
        }
        assert "note" not in payload

    async def test_actor_id_falls_back_to_the_build_input_schema_string(self, config, apify):
        apify.on("GET", "/v2/acts/h7sDV53CddomktSi5", _data({"username": "o", "name": "a"}))
        apify.on("GET", "/v2/acts/h7sDV53CddomktSi5/builds/default", _data({"inputSchema": json.dumps({"properties": {"q": {"type": "string"}}})}))
        payload = json.loads(await apify_tools.apify_actor_discover_tool.ainvoke({"actor_id": "h7sDV53CddomktSi5"}))
        assert payload["inputSchema"] == {"properties": {"q": {"type": "string"}}}

    async def test_missing_schema_says_so(self, config, apify):
        apify.on("GET", "/v2/acts/o~a", _data({"username": "o", "name": "a"}))
        apify.on("GET", "/v2/acts/o~a/builds/default", _error(404, "Build not found", "record-not-found"))
        payload = json.loads(await apify_tools.apify_actor_discover_tool.ainvoke({"actor_id": "o/a"}))
        assert payload["inputSchema"] is None and "README" in payload["note"]

    async def test_unknown_actor_is_not_found(self, config, apify):
        apify.on("GET", "/v2/acts/o~missing", _error(404, "Actor was not found", "record-not-found"))
        result = await apify_tools.apify_actor_discover_tool.ainvoke({"actor_id": "o/missing"})
        assert result.startswith("Error: Actor 'o/missing' not found")

    @pytest.mark.parametrize("args", [{}, {"query": " ", "actor_id": ""}, {"query": "q", "actor_id": "o/a"}])
    async def test_exactly_one_of_query_and_actor_id(self, config, apify, args):
        assert (await apify_tools.apify_actor_discover_tool.ainvoke(args)).startswith("Error: provide either query or actor_id")
        assert apify.requests == []


class TestStart:
    async def test_starts_the_run_with_the_input_and_configured_limits(self, config, apify):
        config(timeout_secs="120", memory_mbytes=1024, max_total_charge_usd="0.5", max_paid_items="200")
        apify.on("POST", "/v2/acts/apify~instagram-scraper/runs", _data({"id": "run-1", "defaultDatasetId": "ds-1", "status": "READY"}, 201))

        payload = json.loads(await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "apify/instagram-scraper", "run_input": '{"username": ["nasa"]}', "description": "NASA"}))

        (request,) = apify.requests
        assert json.loads(request.content) == {"username": ["nasa"]}
        assert dict(request.url.params) == {"timeout": "120", "memory": "1024", "maxTotalChargeUsd": "0.5", "maxItems": "200"}
        assert payload == {"action": "start", "runs": [{"runId": "run-1", "actorId": "apify/instagram-scraper", "datasetId": "ds-1", "status": "READY", "description": "NASA"}]}

    async def test_invalid_run_limits_are_dropped_with_a_warning(self, config, apify, caplog):
        config(timeout_secs=True, memory_mbytes="lots")
        apify.on("POST", "/v2/acts/o~a/runs", _data({"id": "r", "defaultDatasetId": "d", "status": "READY"}))
        with caplog.at_level(logging.WARNING, logger=apify_tools.__name__):
            await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"})
        assert dict(apify.requests[0].url.params) == {}
        assert caplog.text.count("Invalid Apify") == 2

    # Apify reads a limit of 0 as no limit, so 0 must not reach it either.
    @pytest.mark.parametrize(
        ("key", "value"),
        [("max_total_charge_usd", value) for value in (0, "0", -1, "lots", "", None, True, "inf", "nan")] + [("max_paid_items", value) for value in (0, "0", -5, 2.5, "many", None, True)],
    )
    async def test_an_invalid_cost_limit_refuses_to_start_the_run(self, config, apify, key, value):
        config(**{key: value})
        apify.on("POST", "/v2/acts/o~a/runs", _data({"id": "r", "defaultDatasetId": "d", "status": "READY"}))
        result = await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"})
        assert result.startswith(f"Error: tools[apify_actor_start].{key}")
        assert "The run was not started" in result
        assert apify.requests == []

    @pytest.mark.parametrize(("run_input", "error"), [("not json", "not valid JSON"), ('["a"]', "must be a JSON object"), ('"text"', "must be a JSON object")])
    async def test_run_input_must_be_a_json_object(self, config, apify, run_input, error):
        assert error in await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": run_input})
        assert apify.requests == []

    async def test_input_validation_errors_reach_the_model(self, config, apify):
        apify.on("POST", "/v2/acts/o~a/runs", _error(400, "Input is not valid: Field input.queries must be string"))
        result = await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": '{"queries": ["x"]}'})
        assert result == "Error: Starting the Actor failed with HTTP 400: Input is not valid: Field input.queries must be string"

    async def test_a_run_without_ids_is_a_format_error(self, config, apify):
        apify.on("POST", "/v2/acts/o~a/runs", _data({"status": "READY"}))
        assert await apify_tools.apify_actor_start_tool.ainvoke({"actor_id": "o/a", "run_input": "{}"}) == "Error: Starting the Actor returned an unexpected response format"


class TestAwait:
    async def test_polls_until_succeeded_and_returns_the_items(self, config, apify, events):
        config(poll_interval_secs="0.01", max_items="2")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING"}), _data({"status": "SUCCEEDED", "defaultDatasetId": "ds-run"}))
        apify.on("GET", "/v2/datasets/ds-run/items", httpx.Response(200, json=[{"username": "nasa"}, {"username": "apify"}]))

        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "ds-passed", "description": "Profiles"}))

        assert payload == {"runId": "run-1", "status": "SUCCEEDED", "resultCount": 2, "results": [{"username": "nasa"}, {"username": "apify"}], "description": "Profiles"}
        (items_request,) = apify.only("GET", "/v2/datasets/ds-run/items")
        assert (items_request.url.params["limit"], items_request.url.params["clean"]) == ("2", "true")
        assert [(e["type"], e["status"]) for e in events] == [("apify_run_polling", "WAITING"), ("apify_run_polling", "RUNNING"), ("apify_run_completed", "SUCCEEDED")]
        assert events[-1]["resultCount"] == 2

    async def test_a_failed_run_reports_its_status_message(self, config, apify, events):
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "FAILED", "statusMessage": "Input is not valid"}))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload == {"runId": "run-1", "status": "FAILED", "error": "Run failed", "statusMessage": "Input is not valid"}
        assert events[-1]["type"] == "apify_run_failed"
        assert apify.only("GET", "/v2/datasets/d/items") == []

    async def test_an_unknown_run_is_not_found(self, config, apify, events):
        apify.on("GET", "/v2/actor-runs/nope", _error(404, "Actor run was not found", "record-not-found"))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "nope", "dataset_id": "d"}))
        assert payload["status"] == "NOT_FOUND"

    async def test_the_local_timeout_reports_progress_and_tells_the_agent_to_wait_again(self, config, apify, events):
        config(poll_interval_secs=0.01, timeout_secs="1")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING", "statusMessage": "Crawled 40 of 100 pages", "defaultDatasetId": "ds-run"}))
        apify.on("GET", "/v2/datasets/ds-run", _data({"itemCount": 40}))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert {key: payload[key] for key in ("status", "runStatus", "statusMessage", "itemCount")} == {"status": "TIMED_OUT", "runStatus": "RUNNING", "statusMessage": "Crawled 40 of 100 pages", "itemCount": 40}
        assert "Call apify_actor_await again" in payload["note"]
        # A healthy run is not an error; an `error` key would mark every wait as a failure.
        assert "error" not in payload

    async def test_a_failed_item_count_lookup_still_times_out(self, config, apify, events):
        config(timeout_secs="1")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING"}))
        apify.on("GET", "/v2/datasets/d", _error(500, "Internal error", "internal-error"))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == "TIMED_OUT" and "itemCount" not in payload

    @pytest.mark.parametrize("progressing", [True, False])
    async def test_repeated_waits_through_the_loop_guard(self, config, apify, events, progressing):
        # A long run takes several waits. One that makes progress must never trip the
        # loop guard; one that is stalled still does, after the usual warning.
        from langchain.agents import create_agent
        from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
        from langchain_core.messages import AIMessage, HumanMessage

        from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware

        class ScriptedModel(FakeMessagesListChatModel):
            # The loop warning is added to the model request, not to the saved state.
            seen: list = []

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.seen.extend(messages)
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        waits = 6
        config(timeout_secs="0.4")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING", "statusMessage": "Crawling"}))
        # Each wait reads the item count once, however many status checks fit in it.
        apify.on("GET", "/v2/datasets/d", *[_data({"itemCount": step if progressing else 0}) for step in range(waits)])
        call = {"name": "apify_actor_await", "args": {"run_id": "run-1", "dataset_id": "d"}, "id": "call_0"}
        model = ScriptedModel(responses=[AIMessage(content="", tool_calls=[call]) for _ in range(waits)] + [AIMessage(content="Done.")])
        loop = LoopDetectionMiddleware()
        graph = create_agent(model=model, tools=[apify_tools.apify_actor_await_tool], middleware=[ToolErrorHandlingMiddleware(), loop])
        context = {"thread_id": "apify", "run_id": "apify"}

        result = await graph.ainvoke({"messages": [("user", "Wait for the run.")]}, context=context, config={"recursion_limit": 100})

        warnings = [m for m in model.seen if isinstance(m, HumanMessage) and m.name == "loop_warning"]
        waited = len(apify.only("GET", "/v2/datasets/d"))
        if progressing:
            assert waited == waits
            assert result["messages"][-1].content == "Done."
            assert not warnings and loop.consume_stop_reason("apify") is None
        else:
            assert waited == 4
            assert warnings
            assert context["stop_reason"] == "loop_capped"

    async def test_a_short_wait_keeps_polling(self, config, apify, events):
        # A wait of a few seconds keeps checking while a poll fits, so a run that ends
        # during the wait is returned rather than reported as still going.
        config(poll_interval_secs="0.05", timeout_secs="0.7")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING"}), _data({"status": "SUCCEEDED", "defaultDatasetId": "d"}))
        apify.on("GET", "/v2/datasets/d/items", httpx.Response(200, json=[{"username": "nasa"}]))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == "SUCCEEDED" and payload["resultCount"] == 1
        assert len(apify.only("GET", "/v2/actor-runs/run-1")) == 2

    async def test_status_checks_stay_inside_the_wait(self, config, apify, events):
        config(poll_interval_secs=0.02, timeout_secs="0.4")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING"}))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == "TIMED_OUT"
        checks = apify.only("GET", "/v2/actor-runs/run-1")
        assert len(checks) > 1
        # Every check is bounded by the time left, and the last one keeps its reserve,
        # a quarter of this short wait (less timer jitter).
        assert all(0 < check.extensions["timeout"]["read"] <= 0.4 for check in checks)
        assert checks[-1].extensions["timeout"]["read"] >= 0.05

    @pytest.mark.parametrize(("timeout_secs", "status"), [("1", "TIMED_OUT"), ("300", "ERROR")])
    async def test_a_status_check_that_times_out(self, config, apify, events, timeout_secs, status):
        # When the wait's own time bounds the check, a timeout ends the wait and the run
        # goes on. A check that had Apify's full request timeout is an Apify failure.
        def time_out(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("", request=request)

        config(timeout_secs=timeout_secs)
        apify.on("GET", "/v2/actor-runs/run-1", time_out)
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == status
        assert apify.only("POST", "/v2/actor-runs/run-1/abort") == []

    @pytest.mark.parametrize("slow_path", ["/v2/actor-runs/run-1", "/v2/datasets/d"], ids=["status check", "item count"])
    async def test_a_slow_request_cannot_outlast_the_wait(self, config, apify, events, slow_path):
        # httpx bounds each read, not the whole response; a server that keeps a status
        # check or the optional item count open must still not hold the wait past its
        # timeout. The wait then reports the status it already has.
        async def stall(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(30)
            return httpx.Response(200, json={"data": {"status": "RUNNING", "itemCount": 1}})

        config(timeout_secs="0.3")
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "RUNNING"}))
        apify.on("GET", "/v2/datasets/d", _data({"itemCount": 1}))
        apify.on("GET", slow_path, stall)
        started = time.monotonic()
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == "TIMED_OUT" and "itemCount" not in payload
        assert time.monotonic() - started < 5
        assert apify.only("GET", slow_path)

    async def test_invalid_config_numbers_fall_back_to_defaults(self, config, apify, events):
        # `$VAR` references resolve to strings; a bad one must not raise outside the error boundary.
        config(poll_interval_secs="soon", timeout_secs=False, max_items=2.5)
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "SUCCEEDED", "defaultDatasetId": "d"}))
        apify.on("GET", "/v2/datasets/d/items", httpx.Response(200, json=[]))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == "SUCCEEDED"
        assert apify.only("GET", "/v2/datasets/d/items")[0].url.params["limit"] == "50"

    async def test_malformed_dataset_items_are_an_error_result(self, config, apify, events):
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "SUCCEEDED", "defaultDatasetId": "d"}))
        apify.on("GET", "/v2/datasets/d/items", httpx.Response(200, json={"items": []}))
        payload = json.loads(await apify_tools.apify_actor_await_tool.ainvoke({"run_id": "run-1", "dataset_id": "d"}))
        assert payload["status"] == "ERROR" and "unexpected response format" in payload["error"]
        assert events[-1]["type"] == "apify_run_failed"

    async def test_works_outside_a_graph_run_without_a_stream_writer(self, config, apify):
        apify.on("GET", "/v2/actor-runs/run-1", _data({"status": "ABORTED"}))
        payload = json.loads(await apify_tools.apify_actor_await_tool.coroutine(run_id="run-1", dataset_id="d"))
        assert payload["status"] == "ABORTED"

    async def test_empty_run_id_is_rejected(self, config, apify):
        assert await apify_tools.apify_actor_await_tool.ainvoke({"run_id": " ", "dataset_id": "d"}) == "Error: run_id must not be empty"


class TestInstallWithoutApify:
    """A default install has the apify-scraper skill but not the Actor tools.

    The skill must not stop requests that web_search and web_fetch can handle. A
    model's choices cannot be tested offline, so this pins the two halves the
    agent sees: the tools a default install loads, and what the skill tells it.
    """

    @pytest.fixture
    def default_install(self, tmp_path, monkeypatch):
        extensions = tmp_path / "extensions_config.json"
        extensions.write_text(json.dumps({"mcpServers": {}, "skills": {}}), encoding="utf-8")
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
        monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))

    async def test_the_template_loads_web_search_and_fetch_but_no_actor_tools(self, default_install):
        from deerflow.config.app_config import AppConfig
        from deerflow.tools.tools import get_available_tools

        config = AppConfig.from_file(str(REPO_ROOT / "config.example.yaml"))
        names = {tool.name for tool in get_available_tools(include_mcp=False, app_config=config)}

        assert {"web_search", "web_fetch"} <= names
        assert not {name for name in names if name.startswith("apify_actor_")}

    async def test_the_skill_is_enabled_and_falls_back_to_the_web_tools(self, default_install):
        from deerflow.config.extensions_config import ExtensionsConfig
        from deerflow.skills.parser import parse_skill_file

        skill_file = REPO_ROOT / "skills" / "public" / "apify-scraper" / "SKILL.md"
        skill = parse_skill_file(skill_file, category="public", relative_path=Path("apify-scraper"))
        assert ExtensionsConfig.from_file().is_skill_enabled(skill.name, "public")

        # The model reads the description in its skill list before it opens the skill.
        assert "apify_actor_start" in skill.description
        assert "use your other tools, such as web_search and web_fetch, instead" in skill.description
        text = skill_file.read_text(encoding="utf-8-sig")
        rule = text[text.index("## Core Rule") : text.index("## Actor Routing Table")]
        assert "Check your tool list first" in rule
        assert "Do the task with the other tools you have, such as `web_search`, `web_fetch`" in rule
        # Users who did not ask for Apify must not be told about it or how to set it up.
        assert "Do not mention Apify or this skill in your answer, unless the user asked for Apify" in rule
        assert "APIFY_API_TOKEN" not in rule
        # The rule that stopped requests on installs without Apify must not return.
        assert "then stop" not in rule and "do not try other tools" not in rule
