"""Exercise the AnySearch provider through the tool boundary without network calls."""

import asyncio
import inspect
import json
from types import SimpleNamespace

import httpx
import pytest

from deerflow.community.anysearch import advanced
from deerflow.community.anysearch import tools as anysearch

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.delenv("ANYSEARCH_API_KEY", raising=False)
    tool_config = {
        "web_search": {"max_results": 3},
        "web_fetch": {},
        "anysearch_capabilities": {},
        "anysearch_batch_search": {},
    }

    def get_tool_config(name):
        return SimpleNamespace(
            use=f"deerflow.community.anysearch.tools:{name}_tool",
            model_extra=tool_config[name],
        )

    monkeypatch.setattr(
        anysearch,
        "get_app_config",
        lambda: SimpleNamespace(get_tool_config=get_tool_config),
    )
    return tool_config


@pytest.fixture
def transport(monkeypatch):
    def install(answer):
        calls = []

        async def handler(req):
            calls.append(req)
            response = answer(req)
            return await response if inspect.isawaitable(response) else response

        httpx_shim = SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
            HTTPStatusError=httpx.HTTPStatusError,
            TimeoutException=httpx.TimeoutException,
            RequestError=httpx.RequestError,
        )
        monkeypatch.setattr(anysearch, "httpx", httpx_shim)
        return calls

    return install


async def test_anysearch_keyless_search_uses_config_and_returns_public_results(
    transport,
):
    calls = transport(
        lambda req: httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "results": [
                        {
                            "title": "Example",
                            "url": "https://example.com",
                            "content": "Result text",
                        },
                        None,
                        {"title": "Missing URL"},
                        {
                            "title": "Other",
                            "url": "https://example.org",
                            "snippet": "Snippet text",
                            "content": "Full text",
                        },
                    ]
                },
            },
        )
    )

    result = await anysearch.web_search_tool.ainvoke({"query": "public example"})
    assert json.loads(result) == [
        {"title": "Example", "url": "https://example.com", "snippet": "Result text"},
        {"title": "Other", "url": "https://example.org", "snippet": "Snippet text"},
    ]
    (request,) = calls
    assert str(request.url) == "https://api.anysearch.com/v1/search"
    assert request.method == "POST"
    assert request.extensions["timeout"] == {"connect": 15.0, "read": 15.0, "write": 15.0, "pool": 15.0}
    assert "Authorization" not in request.headers
    assert request.headers["X-Anysearch-Client"].startswith("deerflow/")
    assert json.loads(request.content) == {"query": "public example", "max_results": 3}


async def test_anysearch_search_prefers_config_key_and_caps_result_count(transport, settings, monkeypatch):
    settings["web_search"]["api_key"] = "  synthetic-search-token  "
    monkeypatch.setenv("ANYSEARCH_API_KEY", "synthetic-env-token")
    rows = [{"title": f"Page {index}", "url": f"https://example.com/{index}"} for index in range(12)]
    calls = transport(lambda req: httpx.Response(200, json={"code": 0, "data": {"results": rows}}))
    result = await anysearch.web_search_tool.ainvoke({"query": "example", "max_results": 20})
    assert [item["url"] for item in json.loads(result)] == [f"https://example.com/{index}" for index in range(10)]
    (request,) = calls
    assert request.headers["Authorization"] == "Bearer synthetic-search-token"
    assert json.loads(request.content)["max_results"] == 10


async def test_anysearch_fetch_uses_extract_and_environment_key(transport, settings, monkeypatch):
    settings["web_fetch"]["api_key"] = " "
    monkeypatch.setenv("ANYSEARCH_API_KEY", " synthetic-env-token ")
    calls = transport(
        lambda req: httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "url": "https://example.com/guides",
                    "title": "Guide",
                    "content": "Text from the page.",
                },
            },
        )
    )

    result = await anysearch.web_fetch_tool.ainvoke({"url": "https://example.com/guides"})
    assert result == "# Guide\n\nText from the page."
    (request,) = calls
    assert str(request.url) == "https://api.anysearch.com/v1/extract"
    assert request.extensions["timeout"] == {"connect": 15.0, "read": 60.0, "write": 15.0, "pool": 15.0}
    assert request.headers["Authorization"] == "Bearer synthetic-env-token"
    assert json.loads(request.content) == {"url": "https://example.com/guides"}


@pytest.mark.parametrize("url", ["not-a-url", "http://127.0.0.1/private"])
async def test_anysearch_fetch_rejects_invalid_url_before_contact(transport, url):
    calls = transport(lambda req: pytest.fail("invalid input must not reach the transport"))
    result = await anysearch.web_fetch_tool.ainvoke({"url": url})
    assert result.startswith("Error:")
    assert not calls


@pytest.mark.parametrize(
    ("max_chars", "content", "expected"),
    [
        (5, "12345", "12345"),
        (5, "123456", "12345\n\n[web_fetch: truncated to the first 5 of 6 characters]"),
        ("5", "123456", "12345\n\n[web_fetch: truncated to the first 5 of 6 characters]"),
        (None, "x" * 4097, "x" * 4096 + "\n\n[web_fetch: truncated to the first 4096 of 4097 characters]"),
    ],
    ids=["exact-boundary", "configured-limit", "string-limit", "default-limit"],
)
async def test_anysearch_fetch_respects_configured_content_limit(transport, settings, max_chars, content, expected):
    settings["web_fetch"]["max_chars"] = max_chars
    calls = transport(lambda req: httpx.Response(200, json={"code": 0, "data": {"title": "Guide", "content": content}}))
    result = await anysearch.web_fetch_tool.ainvoke({"url": "https://example.com/guide"})
    assert result == f"# Guide\n\n{expected}"
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"status_code": 200, "json": {"code": 0, "data": {"content": " \n"}}}, "Error: AnySearch found no readable content at that URL"),
        ({"status_code": 200, "json": {"code": 0, "data": {"content": {"private": "upstream details"}}}}, "Error: AnySearch returned an unexpected response format"),
        ({"status_code": 401, "text": "upstream private details"}, "Error: AnySearch API error: HTTP 401"),
    ],
    ids=["empty-content", "malformed-content", "authentication-error"],
)
async def test_anysearch_fetch_reports_empty_content_and_errors(transport, response, expected):
    calls = transport(lambda req: httpx.Response(**response))
    assert await anysearch.web_fetch_tool.ainvoke({"url": "https://example.com/guide"}) == expected
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("response", "error"),
    [
        pytest.param(
            {"json": {"data": {"results": []}}, "status_code": 200},
            "AnySearch returned an unexpected response format",
            id="missing-code",
        ),
        (
            {"json": {"code": 77, "message": "internal details"}, "status_code": 200},
            "AnySearch API error: code 77",
        ),
        (
            {"text": "internal details", "status_code": 429},
            "AnySearch API error: HTTP 429",
        ),
        ({"text": "not JSON", "status_code": 200}, "AnySearch returned invalid JSON"),
        (
            {"json": {"code": 0, "data": {"results": ["invalid"]}}, "status_code": 200},
            "AnySearch returned an unexpected response format",
        ),
    ],
)
async def test_anysearch_errors_are_not_empty_results_or_raw_payload(transport, response, error):
    calls = transport(lambda req: httpx.Response(**response))
    result = await anysearch.web_search_tool.ainvoke({"query": "test"})
    assert json.loads(result) == {"error": error}
    assert len(calls) == 1


@pytest.mark.parametrize("data", [{}, {"results": None}, {"results": []}], ids=["missing", "null", "empty"])
async def test_anysearch_success_with_absent_results_is_empty(transport, data):
    calls = transport(lambda req: httpx.Response(200, json={"code": 0, "data": data}))
    assert json.loads(await anysearch.web_search_tool.ainvoke({"query": "example"})) == []
    assert len(calls) == 1


async def test_anysearch_times_out_with_a_tool_error(transport):
    def timeout(request):
        raise httpx.ReadTimeout("simulated timeout", request=request)

    calls = transport(timeout)
    result = await anysearch.web_search_tool.ainvoke({"query": "example"})
    assert json.loads(result) == {"error": "AnySearch request timed out"}
    assert len(calls) == 1


async def test_anysearch_does_not_use_credentials_from_another_provider(monkeypatch, transport):
    other_config = SimpleNamespace(use="deerflow.community.tavily.tools:web_search_tool", model_extra={"api_key": "synthetic-other-provider-token"})
    monkeypatch.setattr(anysearch, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: other_config))
    calls = transport(lambda req: httpx.Response(200, json={"code": 0, "data": {"results": []}}))
    await anysearch.web_search_tool.ainvoke({"query": "example"})
    (request,) = calls
    assert "Authorization" not in request.headers


def _domain_response():
    # Deliberately synthetic: a new service catalog entry must not require code.
    return httpx.Response(
        200,
        json={
            "code": 0,
            "data": {
                "domains": [
                    {
                        "domain": "synthetic",
                        "description": "Synthetic domain",
                        "sub_domains": [
                            {
                                "sub_domain": "synthetic.notes",
                                "description": "Find notes",
                                "params": {
                                    "topic": {"description": "Notes topic", "required": True},
                                    "region": {"description": "Region when applicable", "required": True, "sort_order": 3},
                                    "page": {"description": "Optional page", "required": False},
                                },
                            },
                            {"sub_domain": "synthetic.overview", "description": "Find overviews"},
                        ],
                    }
                ]
            },
        },
    )


async def test_anysearch_capabilities_discovers_domains_and_repeated_query_params(transport):
    def respond(request):
        if request.url.path == "/v1/domains":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"domains": [{"domain": "synthetic", "sub_domain_count": 2}]}},
            )
        return _domain_response()

    calls = transport(respond)
    root = json.loads(await advanced.anysearch_capabilities_tool.ainvoke({}))
    nested = json.loads(await advanced.anysearch_capabilities_tool.ainvoke({"domains": ["synthetic", "other"]}))
    assert root == {"domains": [{"domain": "synthetic", "sub_domain_count": 2}]}
    assert nested["domains"][0]["sub_domains"][0]["params"]["region"] == {
        "description": "Region when applicable",
        "required": True,
        "sort_order": 3,
    }
    assert [(req.method, req.url.path) for req in calls] == [("GET", "/v1/domains"), ("GET", "/v1/sub-domains")]
    assert calls[1].url.params.get_list("domain") == ["synthetic", "other"]
    assert all("Authorization" not in req.headers for req in calls)


@pytest.mark.parametrize("encoded", [False, True], ids=["legacy-object", "model-json-string"])
async def test_anysearch_tagged_search_uses_discovered_params_and_preserves_explicit_empty_required(transport, encoded):
    def respond(request):
        if request.method == "GET":
            return _domain_response()
        return httpx.Response(200, json={"code": 0, "data": {"results": []}})

    calls = transport(respond)
    params = {"topic": "maths", "region": "", "page": None}
    result = await anysearch.web_search_tool.ainvoke({"query": "Example", "tag": "synthetic.notes", "params": json.dumps(params) if encoded else params, "max_results": 2})
    assert json.loads(result) == []
    assert [(req.method, req.url.path) for req in calls] == [("GET", "/v1/sub-domains"), ("POST", "/v1/search")]
    assert calls[0].url.params.get_list("domain") == ["synthetic"]
    assert json.loads(calls[1].content) == {
        "query": "Example",
        "max_results": 2,
        "tag": "synthetic.notes",
        "params": {"topic": "maths", "region": ""},
    }


@pytest.mark.parametrize("params", ["{bad json", "[]", "null", '"plain text"', '{"topic": NaN}'])
async def test_anysearch_rejects_invalid_encoded_params_before_http(transport, params):
    from pydantic import ValidationError

    calls = transport(lambda request: pytest.fail("invalid params must not reach the transport"))
    with pytest.raises(ValidationError):
        await anysearch.web_search_tool.ainvoke({"query": "Example", "tag": "synthetic.notes", "params": params})
    assert calls == []


async def test_anysearch_batch_decodes_params_and_isolates_invalid_items(transport):
    def respond(request):
        if request.method == "GET":
            return _domain_response()
        return httpx.Response(200, json={"code": 0, "data": {"results": []}})

    calls = transport(respond)
    result = json.loads(
        await advanced.anysearch_batch_search_tool.ainvoke(
            {
                "queries": [
                    {"query": "valid", "tag": "synthetic.notes", "params": '{"topic":"maths","region":"","page":{"numbers":[1,true,null]}}'},
                    {"query": "invalid params", "tag": "synthetic.notes", "params": "[]"},
                    {"tag": "synthetic.overview"},
                    {"query": "unexpected field", "extra": "unsupported"},
                    {"query": "general", "max_results": None, "tag": None, "params": None},
                ]
            }
        )
    )
    assert result == [
        {"index": 0, "query": "valid", "results": []},
        {"index": 1, "error": "Invalid AnySearch query object"},
        {"index": 2, "error": "Invalid AnySearch query object"},
        {"index": 3, "error": "Invalid AnySearch query object"},
        {"index": 4, "query": "general", "results": []},
    ]
    searches = {json.loads(request.content)["query"]: json.loads(request.content) for request in calls if request.method == "POST"}
    assert searches == {
        "valid": {"query": "valid", "max_results": 3, "tag": "synthetic.notes", "params": {"topic": "maths", "region": "", "page": {"numbers": [1, True, None]}}},
        "general": {"query": "general", "max_results": 3},
    }


@pytest.mark.parametrize("adapter", ["openai-chat", "openai-responses", "claude", "codex", "gemini"])
async def test_anysearch_schemas_survive_configured_model_adapters(monkeypatch, transport, adapter):
    from deerflow_extension_api import ExtensionData
    from jsonschema import Draft202012Validator
    from langchain_core.messages import HumanMessage

    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.tool_config import ToolConfig
    from deerflow.extensions.registry import LoadedExtensions
    from deerflow.models.factory import create_chat_model
    from deerflow.models.openai_codex_provider import CodexChatModel
    from deerflow.tools.tools import get_available_tools

    def assert_strict_objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert set(node.get("required", [])) == set(node.get("properties", {}))
                assert node.get("additionalProperties") is False
            for value in node.values():
                assert_strict_objects(value)
        elif isinstance(node, list):
            for value in node:
                assert_strict_objects(value)

    # Build the actual configured adapters with synthetic credentials. Codex
    # must never consult a developer's CLI credential file during this test.
    monkeypatch.setattr(CodexChatModel, "_load_codex_auth", lambda self: SimpleNamespace(access_token="unused-offline", account_id="offline-account"))
    profiles = {
        "openai-chat": ("langchain_openai:ChatOpenAI", {"model": "offline-model", "api_key": "unused-offline", "use_responses_api": False}),
        "openai-responses": ("langchain_openai:ChatOpenAI", {"model": "gpt-6", "api_key": "unused-offline", "use_responses_api": True}),
        "claude": ("deerflow.models.claude_provider:ClaudeChatModel", {"model": "claude-sonnet-4-6", "api_key": "sk-ant-api03-unused-offline", "allow_cli_credentials": False}),
        "codex": ("deerflow.models.openai_codex_provider:CodexChatModel", {"model": "offline-model"}),
        "gemini": ("langchain_google_genai:ChatGoogleGenerativeAI", {"model": "gemini-2.5-flash", "google_api_key": "unused-offline", "vertexai": False}),
    }
    use, fields = profiles[adapter]
    tool_uses = {
        "web_search": "deerflow.community.anysearch.tools:web_search_tool",
        "anysearch_batch_search": "deerflow.community.anysearch.advanced:anysearch_batch_search_tool",
    }
    config = AppConfig(
        models=[ModelConfig(name="offline", use=use, **fields)],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        tools=[ToolConfig(name=name, group="web", use=tool_use) for name, tool_use in tool_uses.items()],
    )
    model = create_chat_model(app_config=config, attach_tracing=False)
    available = get_available_tools(groups=["web"], include_mcp=False, app_config=config, extensions=LoadedExtensions(ExtensionData("test")))
    selected = [tool for tool in available if tool.name in tool_uses]
    assert {tool.name for tool in selected} == set(tool_uses)
    # Exercise strict conversion as well as the ordinary native Gemini/Codex
    # bindings; a free-form object silently becomes an empty object in strict mode.
    binding = model.bind_tools(selected, **({"strict": True} if adapter in {"openai-chat", "openai-responses", "claude"} else {}))
    messages = [HumanMessage(content="Offline schema review")]
    if adapter == "gemini":
        for options in (binding.kwargs, {"tools": selected}):
            request = model._prepare_request(messages, **options)
            declarations = [entry for group in request["config"].model_dump(mode="json", exclude_none=True)["tools"] for entry in group["function_declarations"]]
            schemas = {entry["name"]: entry.get("parameters_json_schema", entry.get("parameters")) for entry in declarations}
            search = schemas["web_search"]
            item = schemas["anysearch_batch_search"]["properties"]["queries"]["items"]
            assert search["properties"]["params"]["type"] == "STRING"

            assert set(item["required"]) == {"query", "max_results", "tag", "params"}
            for field, kind in (("max_results", "integer"), ("tag", "string"), ("params", "string")):
                assert item["properties"][field]["anyOf"] == [{"type": kind}, {"type": "null"}]
            Draft202012Validator(schemas["anysearch_batch_search"]).validate({"queries": [{"query": "general", "max_results": None, "tag": None, "params": None}]})
    else:
        if adapter.startswith("openai"):
            declarations = model._get_request_payload(messages, **binding.kwargs)["tools"]
        else:
            declarations = binding.kwargs["tools"]
        functions = [entry.get("function", entry) for entry in declarations]
        schemas = {entry["name"]: entry.get("parameters", entry.get("input_schema")) for entry in functions}
        if adapter.startswith("openai"):
            assert all(function["strict"] is True for function in functions)
            for schema in schemas.values():
                # Generic JSON Schema validation does not enforce the model
                # API's recursive strict-mode object constraints.
                assert_strict_objects(schema)
        search = schemas["web_search"]
        item = schemas["anysearch_batch_search"]["properties"]["queries"]["items"]
        for schema in (search, item):
            assert schema["properties"]["params"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
        valid = {"query": "Example", "max_results": None, "tag": "synthetic.notes", "params": '{"topic":"maths","region":""}'}
        Draft202012Validator(search).validate(valid)
        Draft202012Validator(schemas["anysearch_batch_search"]).validate({"queries": [valid]})
        nullable = {"query": "Example", "max_results": None, "tag": None, "params": None}
        Draft202012Validator(search).validate(nullable)
        Draft202012Validator(schemas["anysearch_batch_search"]).validate({"queries": [nullable]})
        assert list(Draft202012Validator(schemas["anysearch_batch_search"]).iter_errors({"queries": [{}]}))
    assert set(item["properties"]) == {"query", "max_results", "tag", "params"}
    assert "query" in item["required"]

    # Requiring nullable fields in the model schema must not remove runtime
    # defaults or move item validation ahead of the batch's error boundary.
    calls = transport(lambda request: httpx.Response(200, json={"code": 0, "data": {"results": []}}))
    batch = next(tool for tool in selected if tool.name == "anysearch_batch_search")
    result = json.loads(await batch.ainvoke({"queries": [{"query": "defaults"}, {"query": None}]}))
    assert result == [{"index": 0, "query": "defaults", "results": []}, {"index": 1, "error": "Invalid AnySearch query object"}]
    assert len(calls) == 1
    assert json.loads(calls[0].content) == {"query": "defaults", "max_results": 3}


@pytest.mark.parametrize(
    ("tag", "params", "message"),
    [
        ("synthetic.notes", {"topic": "maths"}, "Missing required"),
        ("synthetic.notes", {"topic": "maths", "region": None}, "Missing required"),
        ("synthetic.notes", {"topic": "maths", "region": "", "not_defined": "other"}, "Unknown parameters"),
        ("synthetic.does_not_exist", {}, "Unknown AnySearch tag"),
    ],
)
async def test_anysearch_rejects_unvalidated_vertical_request(transport, tag, params, message):
    calls = transport(lambda request: _domain_response())
    response = await anysearch.web_search_tool.ainvoke({"query": "Example", "tag": tag, "params": params})
    assert message in json.loads(response)["error"]
    assert [(req.method, req.url.path) for req in calls] == [("GET", "/v1/sub-domains")]


async def test_anysearch_parallel_batch_preserves_order_and_partial_errors(transport):
    first_started = asyncio.Event()
    second_finished = asyncio.Event()
    completion_order = []

    async def respond(request):
        query = json.loads(request.content)["query"]
        if query == "first":
            first_started.set()
            await asyncio.wait_for(second_finished.wait(), timeout=1)
            completion_order.append("first")
            return httpx.Response(200, json={"code": 0, "data": {"results": [{"url": "https://example.com", "title": "One"}]}})
        await asyncio.wait_for(first_started.wait(), timeout=1)
        completion_order.append("second")
        second_finished.set()
        return httpx.Response(429, json={"code": 90, "message": "provider details"})

    calls = transport(respond)
    result = await advanced.anysearch_batch_search_tool.ainvoke({"queries": [{"query": "first"}, {"query": "second"}, {"missing": "search query"}]})
    assert json.loads(result) == [
        {"index": 0, "query": "first", "results": [{"url": "https://example.com", "title": "One", "snippet": ""}]},
        {"index": 1, "query": "second", "error": "AnySearch API error: HTTP 429"},
        {"index": 2, "error": "Invalid AnySearch query object"},
    ]
    assert completion_order == ["second", "first"]
    assert len(calls) == 2
    assert all("Authorization" not in request.headers for request in calls)


async def test_anysearch_batch_shares_live_domain_discovery(transport):
    def respond(request):
        if request.method == "GET":
            return _domain_response()
        return httpx.Response(200, json={"code": 0, "data": {"results": []}})

    calls = transport(respond)
    result = await advanced.anysearch_batch_search_tool.ainvoke(
        {
            "queries": [
                {"query": "one", "tag": "synthetic.overview"},
                {"query": "two", "tag": "synthetic.notes", "params": {"topic": "history", "region": ""}},
            ]
        }
    )
    assert json.loads(result) == [{"index": 0, "query": "one", "results": []}, {"index": 1, "query": "two", "results": []}]
    assert sum(req.method == "GET" for req in calls) == 1
    assert sum(req.method == "POST" for req in calls) == 2


async def test_anysearch_shared_catalog_failure_preserves_general_batch_result(transport):
    def respond(request):
        if request.url.path == "/v1/sub-domains":
            return httpx.Response(503, text="private provider diagnostics")
        assert request.url.path == "/v1/search"
        assert json.loads(request.content)["query"] == "public query"
        return httpx.Response(200, json={"code": 0, "data": {"results": [{"url": "https://example.com", "title": "Public"}]}})

    calls = transport(respond)
    result = await advanced.anysearch_batch_search_tool.ainvoke(
        {
            "queries": [
                {"query": "first tagged", "tag": "synthetic.overview"},
                {"query": "public query"},
                {"query": "second tagged", "tag": "synthetic.notes", "params": {"topic": "history", "region": ""}},
            ]
        }
    )
    assert json.loads(result) == [
        {"index": 0, "query": "first tagged", "error": "AnySearch API error: HTTP 503"},
        {"index": 1, "query": "public query", "results": [{"url": "https://example.com", "title": "Public", "snippet": ""}]},
        {"index": 2, "query": "second tagged", "error": "AnySearch API error: HTTP 503"},
    ]
    assert sum(req.url.path == "/v1/sub-domains" for req in calls) == 1
    assert sum(req.url.path == "/v1/search" for req in calls) == 1


@pytest.mark.parametrize("size", [0, 6])
async def test_anysearch_batch_bounds_make_no_requests(transport, size):
    calls = transport(lambda req: pytest.fail("out of bounds batch must not reach the transport"))
    response = await advanced.anysearch_batch_search_tool.ainvoke({"queries": [{"query": "Example"}] * size})
    assert json.loads(response) == {"error": "AnySearch batch needs one to five queries"}
    assert not calls


async def test_anysearch_preserves_url_less_tagged_data_without_treating_it_as_a_citation(transport):
    def respond(request):
        if request.method == "GET":
            return _domain_response()
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "results": [
                        {"title": "Structured notes", "url": "", "snippet": "Summary", "content": '{"entries":["A","B"]}'},
                        {"title": "Invalid URL", "url": "not-a-url", "content": "Do not return"},
                        {"title": "Public notes", "url": "https://example.com", "snippet": "A source"},
                    ]
                },
            },
        )

    transport(respond)
    tagged = json.loads(await anysearch.web_search_tool.ainvoke({"query": "notes", "tag": "synthetic.overview"}))
    general = json.loads(await anysearch.web_search_tool.ainvoke({"query": "notes"}))
    assert general == [{"title": "Public notes", "url": "https://example.com", "snippet": "A source"}]
    assert tagged == [
        {"title": "Structured notes", "snippet": "Summary", "content": '{"entries":["A","B"]}', "source_type": "provider_data"},
        *general,
    ]


async def test_anysearch_advanced_tools_inherit_only_anysearch_search_settings(transport, settings):
    settings["web_search"]["api_key"] = "synthetic-search-key"
    settings["anysearch_batch_search"]["api_key"] = "synthetic-batch-key"
    calls = transport(
        lambda req: httpx.Response(
            200,
            json={"code": 0, "data": {"domains": [], "results": []}},
        )
    )

    await advanced.anysearch_capabilities_tool.ainvoke({})
    await advanced.anysearch_batch_search_tool.ainvoke({"queries": [{"query": "Example"}]})

    discovery, batch = calls
    assert discovery.headers["Authorization"] == "Bearer synthetic-search-key"
    assert batch.headers["Authorization"] == "Bearer synthetic-batch-key"
    assert json.loads(batch.content)["max_results"] == 3


async def test_anysearch_generated_config_invokes_all_full_tools(transport, monkeypatch):
    import yaml
    from deerflow_extension_api import ExtensionData
    from wizard.providers import SEARCH_PROVIDERS, WEB_FETCH_PROVIDERS
    from wizard.writer import build_minimal_config

    from deerflow.config.app_config import AppConfig, get_app_config, pop_current_app_config, push_current_app_config
    from deerflow.extensions.registry import LoadedExtensions
    from deerflow.tools.tools import get_available_tools

    search = next(provider for provider in SEARCH_PROVIDERS if provider.name == "anysearch")
    fetch = next(provider for provider in WEB_FETCH_PROVIDERS if provider.name == "anysearch")
    monkeypatch.setenv("ANYSEARCH_TEST_KEY", "synthetic-config-token")
    document = build_minimal_config(
        provider_use="langchain_openai:ChatOpenAI",
        model_name="offline",
        display_name="Offline",
        api_key_field="api_key",
        env_var=None,
        search_use=search.use,
        search_extra_config={**search.extra_config, "api_key": "$ANYSEARCH_TEST_KEY", "max_results": 2},
        web_fetch_use=fetch.use,
        web_fetch_extra_config={**(fetch.extra_config or {}), "api_key": "$ANYSEARCH_TEST_KEY", "max_chars": 20},
        include_anysearch_advanced=True,
    )
    config = AppConfig.model_validate(AppConfig.resolve_env_variables(yaml.safe_load(document)))
    # Undo the lightweight unit-test configuration double and exercise the real
    # runtime-scoped getter, including context propagation into worker threads.
    monkeypatch.setattr(anysearch, "get_app_config", get_app_config)

    def respond(request):
        if request.url.path == "/v1/domains":
            return httpx.Response(200, json={"code": 0, "data": {"domains": [{"domain": "synthetic", "sub_domain_count": 2}]}})
        if request.url.path == "/v1/sub-domains":
            return _domain_response()
        if request.url.path == "/v1/extract":
            return httpx.Response(200, json={"code": 0, "data": {"title": "Guide", "content": "Public page text."}})
        assert request.url.path == "/v1/search"
        query = json.loads(request.content)["query"]
        return httpx.Response(200, json={"code": 0, "data": {"results": [{"url": f"https://example.com/{index}", "title": query} for index in range(3)]}})

    calls = transport(respond)
    push_current_app_config(config)
    try:
        available = get_available_tools(groups=["web"], include_mcp=False, app_config=config, extensions=LoadedExtensions(ExtensionData("test")))
        full_names = {"web_search", "web_fetch", "anysearch_capabilities", "anysearch_batch_search"}
        tools = {tool.name: tool for tool in available if tool.name in full_names}
        assert set(tools) == full_names
        discovery = json.loads(await tools["anysearch_capabilities"].ainvoke({"domains": ["synthetic"]}))
        tag = discovery["domains"][0]["sub_domains"][1]["sub_domain"]
        search_result = json.loads(await tools["web_search"].ainvoke({"query": "single", "tag": tag}))
        fetch_result = await tools["web_fetch"].ainvoke({"url": search_result[0]["url"]})
        batch_result = json.loads(await tools["anysearch_batch_search"].ainvoke({"queries": [{"query": "batch"}]}))
    finally:
        pop_current_app_config()

    assert [row["url"] for row in search_result] == ["https://example.com/0", "https://example.com/1"]
    assert fetch_result == "# Guide\n\nPublic page text."
    assert batch_result == [{"index": 0, "query": "batch", "results": [{"title": "batch", "url": f"https://example.com/{index}", "snippet": ""} for index in range(2)]}]
    search_requests = [request for request in calls if request.url.path == "/v1/search"]
    assert [json.loads(request.content)["max_results"] for request in search_requests] == [2, 2]
    assert json.loads(search_requests[0].content)["tag"] == tag
    assert len(calls) == 5
    assert all(request.headers["Authorization"] == "Bearer synthetic-config-token" for request in calls)


@pytest.mark.parametrize("operation", ["search", "fetch", "capabilities", "batch", "batch-pending"])
async def test_anysearch_drains_client_teardown_before_delivering_cancellation(operation, monkeypatch):
    loop = asyncio.get_running_loop()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_finished = asyncio.Event()
    close_cancelled = asyncio.Event()
    requests_started = asyncio.Event()
    responses_finished = asyncio.Event()
    release_request = asyncio.Event()
    request_cancelled = asyncio.Event()
    requests = []
    responses = []
    clients = []
    completion_after_close = []
    batch = operation.startswith("batch")
    expected_requests = 3 if batch else 1
    expected_responses = 2 if operation == "batch-pending" else expected_requests

    async def respond(request):
        query = json.loads(request.content).get("query") if request.method == "POST" else None
        requests.append(request)
        if len(requests) == expected_requests:
            requests_started.set()
        await requests_started.wait()
        if query == "pending":
            try:
                await release_request.wait()
            except asyncio.CancelledError:
                request_cancelled.set()
                raise
        responses.append(request)
        if len(responses) == expected_responses:
            responses_finished.set()
        data = {"results": [], "domains": [], "content": "Public text"}
        return httpx.Response(200, json={"code": 0, "data": data})

    class GatedTransport(httpx.MockTransport):
        async def aclose(self):
            assert asyncio.get_running_loop() is loop, "client teardown must stay on the event loop"
            close_started.set()
            try:
                await release_close.wait()
            except asyncio.CancelledError:
                close_cancelled.set()
                raise
            await super().aclose()
            close_finished.set()

    network = GatedTransport(respond)

    def construct(**kwargs):
        client = httpx.AsyncClient(transport=network, trust_env=False, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(
        anysearch,
        "httpx",
        SimpleNamespace(AsyncClient=construct, HTTPStatusError=httpx.HTTPStatusError, TimeoutException=httpx.TimeoutException, RequestError=httpx.RequestError),
    )
    if batch:
        queries = ["first", "second", "pending" if operation == "batch-pending" else "third"]
        tool, args = advanced.anysearch_batch_search_tool, {"queries": [{"query": query} for query in queries]}
    elif operation == "fetch":
        tool, args = anysearch.web_fetch_tool, {"url": "https://example.com"}
    elif operation == "capabilities":
        tool, args = advanced.anysearch_capabilities_tool, {}
    else:
        tool, args = anysearch.web_search_tool, {"query": "first"}
    pending = asyncio.create_task(tool.ainvoke(args))
    pending.add_done_callback(lambda _: completion_after_close.append(close_finished.is_set()))
    try:
        await asyncio.wait_for(responses_finished.wait(), timeout=10)
        if operation == "batch-pending":
            assert pending.cancel(), "the pending request must receive cancellation"
        await asyncio.wait_for(close_started.wait(), timeout=10)
        if operation == "batch-pending":
            assert request_cancelled.is_set(), "request cancellation must reach the transport"
        for _ in range(2):
            assert pending.cancel(), "teardown must still own the unfinished transport"
            delivered = asyncio.Event()
            loop.call_soon(delivered.set)
            await delivered.wait()  # Let the cancellation reach its current await.
            assert not close_cancelled.is_set(), "cancellation interrupted transport cleanup"
            assert not pending.done(), "the tool finished before its transport closed"
        release_close.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, timeout=10)
        assert close_finished.is_set()
        assert completion_after_close == [True]
        assert len(requests) == expected_requests
        assert len(responses) == expected_responses
        assert len(clients) == 1
        assert clients[0].is_closed
    finally:
        release_request.set()
        release_close.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await network.aclose()
        for client in clients:
            await client.aclose()


async def test_anysearch_batch_isolates_unparseable_nested_response(transport):
    def answer(request):
        if json.loads(request.content)["query"] == "nested":
            return httpx.Response(200, content=b"[" * 10000 + b"]" * 10000)
        return httpx.Response(200, json={"code": 0, "data": {"results": []}})

    transport(answer)
    output = await advanced.anysearch_batch_search_tool.ainvoke({"queries": [{"query": "nested"}, {"query": "ok"}]})
    assert json.loads(output) == [
        {"index": 0, "query": "nested", "error": "AnySearch returned invalid JSON"},
        {"index": 1, "query": "ok", "results": []},
    ]


async def test_anysearch_invalid_utf8_params_preserve_batch_sibling(transport):
    def respond(request):
        if request.method == "GET":
            return _domain_response()
        return httpx.Response(200, json={"code": 0, "data": {"results": []}})

    calls = transport(respond)
    invalid = {"query": "tagged", "tag": "synthetic.notes", "params": r'{"topic":"bad\ud800","region":""}'}
    output = await advanced.anysearch_batch_search_tool.ainvoke({"queries": [invalid, {"query": "general"}]})
    error = "AnySearch request contains invalid Unicode"
    assert json.loads(output) == [
        {"index": 0, "query": "tagged", "error": error},
        {"index": 1, "query": "general", "results": []},
    ]
    assert json.loads(await anysearch.web_search_tool.ainvoke(invalid)) == {"error": error}
    assert [json.loads(call.content)["query"] for call in calls if call.method == "POST"] == ["general"]


@pytest.mark.parametrize("model_name", ["gemini-2.5-flash", "gemini-3.8-flash"])
async def test_anysearch_gemini_mixed_native_binding(monkeypatch, model_name):
    from google.genai.types import FunctionDeclaration, Tool

    from deerflow.models.gemini import Gemini38FlashChatModel, GeminiChatModel
    from deerflow.sandbox.tools import str_replace_tool

    payloads = []

    def respond(self, request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    cls = Gemini38FlashChatModel if model_name == "gemini-3.8-flash" else GeminiChatModel
    model = cls(model=model_name, google_api_key="unused-offline", vertexai=False)
    native = Tool(function_declarations=[FunctionDeclaration(name="ordinary", parameters={"type": "OBJECT", "properties": {"value": {"type": "STRING"}}})])
    tools = [advanced.anysearch_batch_search_tool, native, str_replace_tool]
    model.bind_tools(tools, tool_choice="any").invoke("test")
    model.invoke("test", tools=tools)
    model.bind_tools(tools[:2]).invoke("test")
    assert len(payloads) == 3
    assert payloads[0]["toolConfig"]["functionCallingConfig"]["mode"] == "ANY"
    for index, payload in enumerate(payloads):
        functions = {f["name"]: f for group in payload["tools"] for f in group["functionDeclarations"]}
        assert functions["ordinary"]["parameters"]["properties"]["value"]["type"] == "STRING"
        schemas = {name: f.get("parametersJsonSchema", f.get("parameters_json_schema")) for name, f in functions.items()}
        if index < 2:
            assert schemas["str_replace"]
        item = schemas["anysearch_batch_search"]["properties"]["queries"]["items"]
        assert set(item["required"]) == set(item["properties"]) == {"query", "max_results", "tag", "params"}
        for field in ("max_results", "tag", "params"):
            assert {"type": "null"} in item["properties"][field]["anyOf"]


@pytest.mark.parametrize("batch", [False, True])
async def test_anysearch_unknown_parameter_error_reaches_next_model(transport, batch):
    from langchain_core.messages import ToolMessage
    from langchain_openai import ChatOpenAI

    from deerflow.agents.middlewares.tool_result_sanitization_middleware import ToolResultSanitizationMiddleware

    transport(lambda request: _domain_response() if request.method == "GET" else httpx.Response(200, json={"code": 0, "data": {"results": []}}))
    invalid = {"query": "tagged", "tag": "synthetic.notes", "params": r'{"topic":"ok","bad\ud800":"value"}'}
    tool = advanced.anysearch_batch_search_tool if batch else anysearch.web_search_tool
    output = await tool.ainvoke({"queries": [invalid, {"query": "Hà Nội"}]} if batch else invalid)
    result = json.loads(output)
    if batch:
        assert result[1] == {"index": 1, "query": "Hà Nội", "results": []}
    assert "Unknown parameters" in (result[0] if batch else result)["error"]
    request = SimpleNamespace(tool_call={"name": tool.name, "id": "tc"})
    message = ToolResultSanitizationMiddleware().wrap_tool_call(request, lambda _: ToolMessage(content=output, name=tool.name, tool_call_id="tc"))
    received = []

    def respond(request):
        received.append(json.loads(request.content)["messages"][-1]["content"])
        return httpx.Response(200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        ChatOpenAI(model="offline", api_key="unused-offline", http_client=client, use_responses_api=False).invoke([message])
    assert received == [message.content]
