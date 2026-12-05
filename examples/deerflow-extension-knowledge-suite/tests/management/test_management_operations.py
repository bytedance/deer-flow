"""Pinned WeKnora v0.8.3 text previews, settings and saved-model debug."""

import asyncio
import json

import httpx
import pytest

from deerflow_extension_knowledge_suite.management.administration.operations import WeKnoraOperations

R, M = "fake-advanced-read-key", "fake-advanced-management-key"


def reply(data, **page):
    return httpx.Response(200, json={"success": True, "data": data, **page})


def candidate(**edits):
    return {
        **{"id": "chunk-a", "knowledge_id": "doc-a", "knowledge_base_id": "kb-a", "tenant_id": 42, "chunk_type": "text", "chunk_index": 2, "is_enabled": True, "content": "visible text"},
        **edits,
    }


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setenv("TEST_PHASE2_R", R)
    monkeypatch.setenv("TEST_PHASE2_M", M)
    monkeypatch.setenv("KNOWLEDGE_PLATFORM_MODEL_ORIGINS", "https://sandbox.invalid")
    seen = []

    def make(handler):
        def request(req):
            seen.append(req)
            return handler(req)

        return WeKnoraOperations("http://weknora-fixture", "42", "TEST_PHASE2_R", "TEST_PHASE2_M", transport=httpx.MockTransport(request))

    return make, seen


def docs(req):
    return req.url.path == "/api/v1/knowledge/doc-a"


def document_reply():
    return reply({"id": "doc-a", "tenant_id": 42, "knowledge_base_id": "kb-a"})


def test_chunks_use_read_key_fixed_type_and_only_project_parsed_text(wire):
    make, seen = wire

    def handler(req):
        assert req.headers["x-api-key"] == R
        return (
            document_reply()
            if docs(req)
            else reply(
                [candidate(content=f"visible resource://hidden-object and {R}", storage_path="/app/private", image_info={"private": "private"})],
                page=1,
                page_size=20,
                total=1,
            )
        )

    value = asyncio.run(make(handler).list_chunks("kb-a", "doc-a", page=1, page_size=20))
    assert value["items"][0]["chunk_index"] == 2 and value["items"][0]["id"] == "chunk-a"
    assert "visible" in value["items"][0]["content"]
    assert not any(marker in json.dumps(value) for marker in (R, "/app/private", "resource://hidden", "image_info", "knowledge_base_id"))
    assert seen[-1].url.path == "/api/v1/chunks/doc-a"
    assert dict(seen[-1].url.params) == {"page": "1", "page_size": "20", "chunk_type": "text"}


@pytest.mark.parametrize(
    "changes",
    [
        {"tenant_id": 43},
        {"knowledge_base_id": "outside"},
        {"knowledge_id": "outside"},
        {"id": "not-requested"},
        {"chunk_type": "image_caption"},
    ],
)
def test_exact_chunk_read_rejects_cross_scope_or_non_text(wire, changes):
    make, _ = wire
    with pytest.raises((PermissionError, FileNotFoundError)):
        asyncio.run(make(lambda req: document_reply() if docs(req) else reply(candidate(**changes))).chunk("kb-a", "doc-a", "chunk-a"))


def test_cross_scope_parent_document_never_touches_chunk_route(wire):
    make, seen = wire
    with pytest.raises(PermissionError):
        asyncio.run(make(lambda req: reply({"id": "doc-a", "tenant_id": 43, "knowledge_base_id": "kb-a"})).chunk("kb-a", "doc-a", "chunk-a"))
    assert len(seen) == 1


def test_tenant_retrieval_settings_named_singleton_use_management_key(wire):
    make, seen = wire
    baseline = {"embedding_top_k": 30, "vector_threshold": 0.2, "keyword_threshold": 0.3, "rerank_top_k": 7, "rerank_threshold": -0.2, "rerank_model_id": "", "rrf_k": 60, "rrf_vector_weight": 0.7}

    def handler(req):
        assert req.headers["x-api-key"] == M
        assert req.url.path == "/api/v1/tenants/kv/retrieval-config"
        return reply(baseline if req.method == "GET" else json.loads(req.content))

    adapter = make(handler)
    value = asyncio.run(adapter.retrieval_settings())
    assert value == baseline
    assert asyncio.run(adapter.replace_retrieval_settings({**value, "rerank_top_k": 3})) == {**baseline, "rerank_top_k": 3}
    assert [req.method for req in seen] == ["GET", "PUT"]


def test_bad_retrieval_settings_and_unknown_stored_fields_fail_closed(wire):
    make, seen = wire
    adapter = make(lambda req: reply({"api_key": R}))
    with pytest.raises(ValueError):
        asyncio.run(adapter.replace_retrieval_settings({"rerank_top_k": True}))
    assert seen == []
    with pytest.raises(RuntimeError):
        asyncio.run(adapter.retrieval_settings())


def model(**edits):
    return {**{"id": "model-a", "tenant_id": 42, "status": "active", "source": "remote", "is_builtin": False, "type": "KnowledgeQA", "parameters": {"provider": "openai", "base_url": "https://sandbox.invalid/v1"}}, **edits}


def test_debug_is_a_bounded_saved_model_multipart_not_an_arbitrary_proxy(wire):
    make, seen = wire

    def handler(req):
        assert req.headers["x-api-key"] == M
        if req.method == "GET":
            return reply(model())
        assert req.url.path == "/api/v1/models/model-a/debug"
        assert "multipart/form-data" in req.headers["content-type"]
        assert b'name="input"' in req.content and b"tiny user prompt" in req.content
        assert b"filename=" not in req.content and b"confirm_cost" not in req.content
        return reply({"ok": True, "elapsed_ms": 23, "request": {"credential": "do-not-expose"}, "raw_response": {"content": f"Result {M}", "stream_events": [{"request": "do-not-expose"}]}})

    outcome = asyncio.run(make(handler).debug_model("model-a", confirm_cost=True, input="tiny user prompt"))
    assert outcome["ok"] is True and outcome["model_type"] == "KnowledgeQA" and outcome["elapsed_ms"] == 23
    assert "Result" in outcome["text"] and M not in json.dumps(outcome) and "do-not-expose" not in json.dumps(outcome)
    assert [req.method for req in seen] == ["GET", "POST"]


@pytest.mark.parametrize(
    "case",
    [
        {"confirm_cost": False, "input": "x"},
        {"confirm_cost": True, "input": "x" * 4097},
        {"confirm_cost": True, "input": "x", "options": {"custom_headers": {"apiKey": "forbidden"}}},
    ],
)
def test_bad_debug_input_never_queries_saved_model_or_bills(wire, case):
    make, seen = wire
    with pytest.raises(ValueError):
        asyncio.run(make(lambda _: pytest.fail("unexpected upstream call")).debug_model("model-a", **case))
    assert seen == []


@pytest.mark.parametrize(
    "edits",
    [
        {"tenant_id": 43},
        {"is_builtin": True},
        {"status": "inactive"},
        {"parameters": {"base_url": "https://not-approved.invalid/v1"}},
        {"parameters": {}},
    ],
)
def test_unowned_inactive_redacted_or_unapproved_debug_model_never_bills(wire, edits):
    make, seen = wire
    with pytest.raises((PermissionError, ValueError)):
        asyncio.run(make(lambda req: reply(model(**edits))).debug_model("model-a", confirm_cost=True, input="tiny"))
    assert [req.method for req in seen] == ["GET"]


def test_debug_projects_only_ranked_id_and_score_without_reflecting_samples(wire):
    make, _ = wire

    def handler(req):
        return (
            reply(model(type="Rerank"))
            if req.method == "GET"
            else reply(
                {
                    "ok": True,
                    "raw_response": [{"index": 1, "relevance_score": 0.8, "content": "leave-behind"}, {"index": 0, "relevance_score": 0.2}, {"index": 99, "relevance_score": 0.1}],
                }
            )
        )

    value = asyncio.run(make(handler).debug_model("model-a", confirm_cost=True, input="query", documents=["a", "b"]))
    assert value["scores"] == [{"index": 1, "score": 0.8}, {"index": 0, "score": 0.2}]
    assert "leave-behind" not in json.dumps(value)
