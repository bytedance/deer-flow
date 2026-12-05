"""Tenant-role chat retrieval using a synthetic snapshot and WeKnora HTTP transport."""

import json
import threading

import httpx
import pytest
from deerflow.knowledge import KnowledgeRequestContext
from pydantic import ValidationError

from deerflow_extension_knowledge_suite.platform.models import Connection
from deerflow_extension_knowledge_suite.platform.postgres import StorageUnavailable
from deerflow_extension_knowledge_suite.platform.store import Store
from deerflow_extension_knowledge_suite.retrieval import WeKnoraProvider
from deerflow_extension_knowledge_suite.retrieval.config import Settings

_DSN = "postgresql://preview:synthetic-db-password@invalid/knowledge"
_READ_KEY = "synthetic-read-key"


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_DATABASE_URL", _DSN)
    monkeypatch.setenv("TEST_WEKNORA_READ_KEY", _READ_KEY)
    monkeypatch.setenv("TEST_WEKNORA_MANAGE_KEY", "synthetic-management-key")
    connection = Connection(
        id="preview",
        base_url="https://tenant.example",
        tenant_id="12",
        read_api_key_env="TEST_WEKNORA_READ_KEY",
        api_key_env="TEST_WEKNORA_MANAGE_KEY",
        tenant_wide_access=True,
        management_enabled=True,
    )
    document = {
        "id": "doc-a",
        "knowledge_base_id": "base-a",
        "tenant_id": 12,
        "title": "现有文档",
        "parse_status": "completed",
        "enable_status": "enabled",
    }
    state = {
        "connections": (connection,),
        "bases": [
            {"id": "other-tenant", "name": "Foreign library", "tenant_id": 99},
            {"id": "no-tenant", "name": "Unverified library"},
            {"id": "base-a", "name": "团队知识库", "tenant_id": 12, "capabilities": {"wiki": True}},
        ],
        "document": document,
        "calls": [],
        "db_calls": [],
    }

    def fake_connections(self):
        assert self.state._dsn == _DSN
        state["db_calls"].append(threading.get_ident())
        if "failure" in state:
            raise state["failure"]
        return state["connections"]

    monkeypatch.setattr(Store, "tenant_connections", fake_connections)

    def handle(request):
        assert request.url.host == "tenant.example"
        assert request.headers["X-API-Key"] == _READ_KEY
        assert request.headers["X-Tenant-ID"] == state["connections"][0].tenant_id
        path = request.url.path
        state["calls"].append((request.method, path, json.loads(request.content) if request.content else None))
        if path in state.get("search_responses", {}):
            data = state["search_responses"][path]
        elif path == "/api/v1/knowledge-bases":
            data = state["bases"]
        elif path == "/api/v1/knowledge-bases/base-a/knowledge":
            return httpx.Response(200, json={"success": True, "data": [state["document"]], "total": 1})
        elif path == "/api/v1/knowledge/base-a":
            pytest.fail("A knowledge base is not a document")
        elif path == "/api/v1/knowledge/doc-a":
            data = state["document"]
        elif path == "/api/v1/knowledge-bases/base-a/hybrid-search":
            data = [{"knowledge_id": "doc-a", "content": "团队知识库中的证据。"}]
        elif path == "/api/v1/knowledge-bases/base-new/hybrid-search":
            data = []
        elif path == "/api/v1/knowledgebase/base-a/wiki/search":
            return httpx.Response(
                200,
                json={
                    "pages": [
                        {"knowledge_base_id": "base-a", "status": "published", "title": "知识条目", "summary": "Wiki中的证据。"},
                    ]
                },
            )
        else:
            pytest.fail(f"Unexpected or unscoped upstream call: {request.method} {path}")
        extra = {"meta": state["rerank_meta"]} if path.endswith("/hybrid-search") and "rerank_meta" in state else {}
        return httpx.Response(200, json={"success": True, "data": data, **extra})

    provider = WeKnoraProvider({"use_platform_catalog": True}, transport=httpx.MockTransport(handle))
    return provider, state


def context(user_id="ordinary", *, scope=None):
    return KnowledgeRequestContext(user_id, scope=scope, authenticated_user_id=user_id)


async def catalog(provider, request_context):
    return await provider.catalog(context=request_context, page=1, page_size=20, search="")


def test_modes_are_explicit_and_exclusive():
    legacy = {
        "spaces": [
            {
                "base_url": "https://legacy.example",
                "tenant_id": "1",
                "api_key_env": "LEGACY_KEY",
                "user_ids": ["legacy-user"],
            }
        ]
    }
    assert not Settings.model_validate(legacy).use_platform_catalog
    assert Settings.model_validate({"use_platform_catalog": True}).spaces == ()
    for config in ({}, {"spaces": []}, {**legacy, "use_platform_catalog": True}, {"use_platform_catalog": "true"}):
        with pytest.raises(ValidationError):
            Settings.model_validate(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("user,proof", [("internal", None), ("ordinary", ""), ("ordinary", "another-user"), ("", "")])
async def test_anonymous_internal_and_unverified_context_never_read_or_call(adapter, user, proof):
    provider, state = adapter
    bad = KnowledgeRequestContext(user, authenticated_user_id=proof)
    with pytest.raises(PermissionError):
        await catalog(provider, bad)
    with pytest.raises(PermissionError):
        await provider.search_scoped("example", context=bad)
    assert state["calls"] == state["db_calls"] == []


@pytest.mark.asyncio
async def test_users_get_same_live_tenant_catalog_and_new_libraries_are_searchable(adapter):
    provider, state = adapter
    alice = await catalog(provider, context("alice"))
    bob = await catalog(provider, context("bob"))
    assert [item.name for item in bob.items] == ["团队知识库"]
    assert alice == bob
    assert bob.items[0].id.startswith("wk1_")
    state["bases"].append({"id": "base-new", "name": "刚创建的库", "tenant_id": "12"})
    assert {item.name for item in (await catalog(provider, context())).items} == {"团队知识库", "刚创建的库"}
    assert len(state["db_calls"]) == 3
    assert all(worker != threading.get_ident() for worker in state["db_calls"])
    assert len((await provider.search_scoped("evidence", context=context())).hits) == 1
    assert [(method, path) for method, path, _ in state["calls"] if method == "POST"] == [
        ("POST", "/api/v1/knowledge-bases/base-a/hybrid-search"),
        ("POST", "/api/v1/knowledge-bases/base-new/hybrid-search"),
    ]


@pytest.mark.asyncio
async def test_selected_document_retrieval_stays_kb_bound_and_rejects_wrong_tenant(adapter):
    provider, state = adapter
    dataset_id = (await catalog(provider, context())).items[0].id
    scope = {
        "version": 1,
        "mode": "selected",
        "dataset_ids": [dataset_id],
        "document_filters": [{"dataset_id": dataset_id, "document_ids": ["doc-a"]}],
    }
    page = await provider.documents(dataset_id, context=context(), page=1, page_size=20, search="")
    assert page.items[0].name == "现有文档"
    result = await provider.search_scoped("evidence", context=context(scope=scope))
    assert result.hits[0].source.dataset_name == "团队知识库"
    assert state["calls"][-1] == (
        "POST",
        "/api/v1/knowledge-bases/base-a/hybrid-search",
        {"query_text": "evidence", "match_count": 8, "skip_context_enrichment": True, "knowledge_ids": ["doc-a"]},
    )
    state["document"]["tenant_id"] = 99
    with pytest.raises(PermissionError):
        await provider.search_scoped("evidence", context=context(scope=scope))
    with pytest.raises(PermissionError):
        await provider.documents(dataset_id, context=context(), page=1, page_size=20, search="")
    assert len([call for call in state["calls"] if call[0] == "POST"]) == 1


@pytest.mark.asyncio
async def test_deleted_selection_and_database_errors_never_widen(adapter):
    provider, state = adapter
    dataset_id = (await catalog(provider, context())).items[0].id
    state["bases"] = []
    selection = {"version": 1, "mode": "selected", "dataset_ids": [dataset_id]}
    with pytest.raises(PermissionError):
        await provider.search_scoped("evidence", context=context(scope=selection))
    state["connections"] = ()
    assert not (await catalog(provider, context())).items
    before = list(state["calls"])
    state["failure"] = PermissionError("Explicit mode")
    with pytest.raises(PermissionError):
        await provider.search_scoped("evidence", context=context())
    state["failure"] = StorageUnavailable(f"Synthetic failure contains {_DSN}")
    with pytest.raises(RuntimeError) as problem:
        await catalog(provider, context())
    assert _DSN not in str(problem.value)
    assert state["calls"] == before


@pytest.mark.asyncio
async def test_missing_read_key_or_database_url_cannot_fall_back(adapter, monkeypatch):
    provider, state = adapter
    monkeypatch.delenv("TEST_WEKNORA_READ_KEY")
    with pytest.raises(RuntimeError):
        await catalog(provider, context())
    assert state["calls"] == []
    monkeypatch.delenv("KNOWLEDGE_PLATFORM_DATABASE_URL")
    with pytest.raises(RuntimeError):
        await catalog(provider, context())
    assert len(state["db_calls"]) == 1


@pytest.mark.asyncio
async def test_tenant_role_only_advertises_verified_document_retrieval(adapter):
    provider, state = adapter
    assert provider.capabilities.supports("search")
    assert not provider.capabilities.supports("entries_search")
    with pytest.raises(PermissionError):
        await provider.entries_search("example", context=context())
    assert state["calls"] == state["db_calls"] == []


@pytest.mark.asyncio
async def test_tenant_catalog_lists_and_selects_libraries_beyond_first_hundred(adapter):
    provider, state = adapter
    state["bases"].extend({"id": f"base-{index}", "name": f"Library {index}", "tenant_id": 12} for index in range(100))
    state["search_responses"] = {
        "/api/v1/knowledge-bases/base-99/hybrid-search": [],
    }
    first = await provider.catalog(context=context(), page=1, page_size=100, search="")
    last = await provider.catalog(context=context(), page=2, page_size=100, search="")
    assert first.total == last.total == 101
    assert len(first.items) == 100
    assert [item.name for item in last.items] == ["Library 99"]
    scope = {"version": 1, "mode": "selected", "dataset_ids": [last.items[0].id]}
    await provider.search_scoped("specific evidence", context=context(scope=scope))
    assert [path for method, path, _ in state["calls"] if method == "POST"] == [
        "/api/v1/knowledge-bases/base-99/hybrid-search",
    ]


@pytest.mark.asyncio
async def test_tenant_all_search_ranks_later_libraries_within_bounded_results(adapter):
    provider, state = adapter
    state["bases"].append({"id": "base-new", "name": "Later library", "tenant_id": 12})
    state["search_responses"] = {
        "/api/v1/knowledge-bases/base-a/hybrid-search": [{"knowledge_id": "doc-a", "content": f"Earlier chunk {index}", "score": 0.1} for index in range(100)],
        "/api/v1/knowledge-bases/base-new/hybrid-search": [
            {"knowledge_id": "doc-new", "content": "Best evidence in the later library", "score": 0.95},
            {"knowledge_id": "doc-new", "content": "Malformed score number", "score": 10**400},
            {"knowledge_id": "doc-new", "content": "Malformed score string", "score": "0.99"},
            {"knowledge_id": "doc-new", "content": "Malformed score boolean", "score": True},
        ],
        "/api/v1/knowledge/doc-new": {**state["document"], "id": "doc-new", "knowledge_base_id": "base-new"},
    }
    result = await provider.search_scoped("evidence", context=context())
    assert len(result.hits) == 100
    assert result.hits[0].content == "Best evidence in the later library"
    assert result.hits[0].source.dataset_name == "Later library"
    assert all(hit.score == 0.1 for hit in result.hits[1:])
    assert [path for method, path, _ in state["calls"] if method == "POST"] == [
        "/api/v1/knowledge-bases/base-a/hybrid-search",
        "/api/v1/knowledge-bases/base-new/hybrid-search",
    ]


@pytest.mark.asyncio
async def test_server_rerank_never_expands_scope_and_preserves_provider_order(adapter):
    previous, state = adapter
    provider = WeKnoraProvider(
        {
            "use_platform_catalog": True,
            "match_count": 8,
            "rerank": {"connection_id": "preview", "tenant_id": "12", "model_id": "rr-owned", "top_k": 20, "threshold": -0.3},
        },
        transport=previous._transport,
    )
    dataset = (await catalog(provider, context())).items[0].id
    scope = {"version": 1, "mode": "selected", "dataset_ids": [dataset], "document_filters": [{"dataset_id": dataset, "document_ids": ["doc-a"]}]}
    endpoint = "/api/v1/knowledge-bases/base-a/hybrid-search"
    state["search_responses"] = {
        endpoint: [
            {"knowledge_id": "doc-a", "content": "provider ranked first", "score": 0.1},
            {"knowledge_id": "doc-a", "content": "provider ranked second", "score": 0.9},
        ]
    }
    state["rerank_meta"] = {"rerank": {"applied": True, "outcome": "ok", "model_id": "rr-owned", "error": "must not be copied into retrieval diagnostics"}}
    result = await provider.search_scoped("example", context=context(scope=scope))
    assert [hit.content for hit in result.hits] == ["provider ranked first", "provider ranked second"]
    posts = [(p, b) for method, p, b in state["calls"] if method == "POST"]
    assert posts == [(endpoint, {"query_text": "example", "match_count": 8, "skip_context_enrichment": True, "knowledge_ids": ["doc-a"], "rerank": {"enabled": True, "model_id": "rr-owned", "top_k": 8, "threshold": -0.3}})]
    assert result.model_dump()["meta"]["rerank"] == {
        "applied": True,
        "outcome": "ok",
        "libraries": [{"dataset_id": dataset, "applied": True, "outcome": "ok"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ({"applied": False, "outcome": "model_error", "model_id": "rr-owned", "error": "private"}, "model_error"),
        ({"applied": True, "outcome": "ok", "model_id": "another-tenant-model"}, "unverified"),
        ({"applied": False, "outcome": "no_candidates"}, "no_candidates"),
        ({"applied": False, "outcome": "made-up"}, "unverified"),
        ({"applied": True, "outcome": "model_error"}, "unverified"),
        ({}, "unverified"),
    ],
)
async def test_rerank_reports_only_verified_applied_and_bounded_outcomes(adapter, info, expected):
    previous, state = adapter
    provider = WeKnoraProvider({"use_platform_catalog": True, "rerank": {"connection_id": "preview", "tenant_id": "12", "model_id": "rr-owned"}}, transport=previous._transport)
    state["rerank_meta"] = {"rerank": info}
    result = await provider.search_scoped("example", context=context())
    assert result.hits
    diagnostic = result.model_dump()["meta"]["rerank"]
    assert diagnostic["applied"] is False and diagnostic["outcome"] == expected
    assert len([call for call in state["calls"] if call[0] == "POST"]) == 1
    assert "private" not in result.model_dump_json() and "another-tenant-model" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_rerank_only_matches_configured_connection_and_tenant(adapter):
    previous, state = adapter
    provider = WeKnoraProvider({"use_platform_catalog": True, "rerank": {"connection_id": "preview", "tenant_id": "99", "model_id": "rr-other"}}, transport=previous._transport)
    result = await provider.search_scoped("example", context=context())
    assert len(result.hits) == 1 and "meta" not in result.model_dump()
    assert all("rerank" not in body for method, _, body in state["calls"] if method == "POST")


def test_rerank_settings_reject_missing_model_foreign_mode_and_unbounded_options():
    rerank = {"connection_id": "preview", "tenant_id": "12", "model_id": "rr-owned"}
    legacy = {"spaces": [{"base_url": "https://legacy.invalid", "tenant_id": "12", "api_key_env": "LEGACY_KEY", "access_mode": "authenticated"}]}
    for cfg in (
        {**legacy, "rerank": rerank},
        {"use_platform_catalog": True, "rerank": {**rerank, "model_id": ""}},
        {"use_platform_catalog": True, "rerank": {**rerank, "top_k": 101}},
        {"use_platform_catalog": True, "rerank": {**rerank, "threshold": 11}},
    ):
        with pytest.raises(ValidationError):
            Settings.model_validate(cfg)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("info", "outcome", "source"),
    [
        ({"applied": True, "outcome": "ok", "model_id": "new-tenant-model", "model_source": "tenant"}, "ok", "tenant"),
        ({"applied": True, "outcome": "ok", "model_id": "auto-tenant-model", "model_source": "auto"}, "ok", "auto"),
        ({"applied": True, "outcome": "ok", "model_id": "not-expected", "model_source": "request"}, "unverified", None),
        ({"applied": True, "outcome": "ok", "model_id": "../invalid", "model_source": "tenant"}, "unverified", None),
        ({"applied": True, "outcome": "ok", "model_id": None, "model_source": "tenant"}, "unverified", None),
        ({"applied": True, "outcome": "ok", "model_id": "new-tenant-model", "model_source": []}, "unverified", None),
        ({"applied": False, "outcome": "no_model"}, "no_model", None),
    ],
)
@pytest.mark.parametrize("rerank", [True, {"connection_id": "preview", "tenant_id": "12"}], ids=["switch", "legacy"])
async def test_tenant_rerank_uses_native_model_and_threshold_without_request_overrides(adapter, monkeypatch, info, outcome, source, rerank):
    previous, state = adapter
    monkeypatch.delenv("TEST_WEKNORA_MANAGE_KEY")
    provider = WeKnoraProvider({"use_platform_catalog": True, "match_count": 100, "rerank": rerank}, transport=previous._transport)
    dataset = (await catalog(provider, context())).items[0].id
    scope = {"version": 1, "mode": "selected", "dataset_ids": [dataset], "document_filters": [{"dataset_id": dataset, "document_ids": ["doc-a"]}]}
    state["rerank_meta"] = {"rerank": {**info, "error": "private provider text"}}

    result = await provider.search_scoped("example", context=context(scope=scope))

    assert result.hits
    posts = [(p, b) for method, p, b in state["calls"] if method == "POST"]
    assert posts == [
        (
            "/api/v1/knowledge-bases/base-a/hybrid-search",
            {
                "query_text": "example",
                "match_count": 100,
                "skip_context_enrichment": True,
                "knowledge_ids": ["doc-a"],
                "rerank": {"enabled": True},
            },
        )
    ]
    row = {"dataset_id": dataset, "outcome": outcome, "applied": source is not None}
    if source is not None:
        row["model_source"] = source
    assert result.model_dump()["meta"]["rerank"] == {
        "outcome": outcome,
        "applied": source is not None,
        "libraries": [row],
    }
    assert "private provider text" not in result.model_dump_json()
    if info.get("model_id"):
        assert info["model_id"] not in result.model_dump_json()


@pytest.mark.asyncio
async def test_rerank_switch_uses_new_postgres_connection_without_changes_to_config(adapter):
    previous, state = adapter
    provider = WeKnoraProvider({"use_platform_catalog": True, "rerank": True}, transport=previous._transport)
    old_dataset = (await catalog(provider, context())).items[0].id
    state["connections"] = (state["connections"][0].model_copy(update={"id": "replacement", "tenant_id": "31"}),)
    state["bases"][-1]["tenant_id"] = 31
    state["document"]["tenant_id"] = 31
    new_dataset = (await catalog(provider, context())).items[0].id
    assert new_dataset != old_dataset

    def scoped(dataset):
        return context(scope={"version": 1, "mode": "selected", "dataset_ids": [dataset], "document_filters": []})

    with pytest.raises(PermissionError):
        await provider.search_scoped("example", context=scoped(old_dataset))
    assert not any(method == "POST" for method, _, _ in state["calls"])
    result = await provider.search_scoped("example", context=scoped(new_dataset))
    assert result.hits
    posts = [(path, body["rerank"]) for method, path, body in state["calls"] if method == "POST"]
    assert posts == [("/api/v1/knowledge-bases/base-a/hybrid-search", {"enabled": True})]


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"rerank": False}, {"rerank": None}], ids=["omitted", "false", "legacy-null"])
async def test_rerank_switch_is_opt_in(adapter, options):
    previous, state = adapter
    provider = WeKnoraProvider({"use_platform_catalog": True, **options}, transport=previous._transport)
    result = await provider.search_scoped("example", context=context())
    assert result.hits and "meta" not in result.model_dump()
    assert all("rerank" not in body for method, _, body in state["calls"] if method == "POST")


def test_rerank_switch_requires_platform_mode_and_a_yaml_boolean():
    legacy = {"spaces": [{"base_url": "https://legacy.invalid", "tenant_id": "12", "api_key_env": "LEGACY_KEY", "access_mode": "authenticated"}]}
    assert Settings.model_validate({**legacy, "rerank": False}).rerank is False
    with pytest.raises(ValidationError, match="platform"):
        Settings.model_validate({**legacy, "rerank": True})
    for value in ("true", "false", 0, 1):
        with pytest.raises(ValidationError):
            Settings.model_validate({"use_platform_catalog": True, "rerank": value})


@pytest.mark.parametrize("overrides", [{"top_k": 8}, {"threshold": 0.2}])
def test_native_rerank_mode_rejects_conflicting_pinned_values(overrides):
    with pytest.raises(ValidationError, match="require a pinned model_id"):
        Settings.model_validate({"use_platform_catalog": True, "rerank": {"connection_id": "preview", "tenant_id": "12", **overrides}})


@pytest.mark.asyncio
async def test_installed_provider_runs_through_host_chat_scope_and_rerank(adapter):
    from types import SimpleNamespace

    from deerflow.config.app_config import AppConfig
    from deerflow.extensions import EXTENSION_SNAPSHOT_CONTEXT_KEY
    from deerflow.extensions.loader import ExtensionSpec, load_extensions
    from deerflow.knowledge.tools import execute_knowledge_search
    from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_RUNTIME_KEY
    from deerflow.runtime.user_context import bind_authenticated_user

    fixture, state = adapter
    spec = ExtensionSpec(
        name="knowledge-suite",
        use="deerflow_extension_knowledge_suite:install",
        required=True,
        config={"retrieval": {"use_platform_catalog": True, "rerank": {"connection_id": "preview", "tenant_id": "12", "model_id": "rr-owned"}}},
    )
    loaded, diagnostics = load_extensions([spec])
    assert not diagnostics
    provider = loaded.knowledge_providers[0][1][1]
    provider._transport = fixture._transport
    config = AppConfig.model_validate(
        {
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "knowledge_base": {"enabled": True, "scope_selection_enabled": True},
            "tools": [{"name": "knowledge_search", "group": "knowledge", "use": "deerflow.knowledge.tools:knowledge_search_tool", "provider": "weknora"}],
        }
    )
    runtime = SimpleNamespace(
        context={
            "app_config": config,
            "user_id": "ordinary",
            EXTENSION_SNAPSHOT_CONTEXT_KEY: loaded,
            KNOWLEDGE_SCOPE_RUNTIME_KEY: {"version": 1, "mode": "disabled"},
        }
    )
    with bind_authenticated_user("ordinary"):
        disabled, artifact = await execute_knowledge_search("example", runtime)
        assert "disabled" in disabled and artifact is None
        assert not state["calls"] and not state["db_calls"]

        dataset = (await catalog(provider, context())).items[0].id
        runtime.context[KNOWLEDGE_SCOPE_RUNTIME_KEY] = {
            "version": 1,
            "mode": "selected",
            "dataset_ids": [dataset],
            "document_filters": [{"dataset_id": dataset, "document_ids": ["doc-a"]}],
        }
        endpoint = "/api/v1/knowledge-bases/base-a/hybrid-search"
        state["search_responses"] = {
            endpoint: [
                {"knowledge_id": "doc-a", "content": "provider ranked first", "score": 0.1},
                {"knowledge_id": "doc-a", "content": "provider ranked second", "score": 0.9},
            ]
        }
        state["rerank_meta"] = {"rerank": {"applied": True, "outcome": "ok", "model_id": "rr-owned"}}
        message, artifact = await execute_knowledge_search("example", runtime)
        assert artifact is not None, message
        assert message.index("provider ranked first") < message.index("provider ranked second")
        assert "out of scope" not in message
        posts = [(path, body) for method, path, body in state["calls"] if method == "POST"]
        assert len(posts) == 1 and posts[0][0] == endpoint
        assert posts[0][1]["knowledge_ids"] == ["doc-a"]
        assert posts[0][1]["rerank"]["model_id"] == "rr-owned"
        state["search_responses"][endpoint].append({"knowledge_id": "foreign", "content": "out of scope"})
        denied, artifact = await execute_knowledge_search("example", runtime)
        assert "not accessible" in denied and "out of scope" not in denied and artifact is None
