"""Mock only: capture pinned v0.8.3 envelopes without using real credentials."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from deerflow_extension_api.auth import ExtensionPrincipal

from deerflow_extension_knowledge_suite.management import contracts
from deerflow_extension_knowledge_suite.management.administration import WeKnoraAdministration
from deerflow_extension_knowledge_suite.management.catalog import WeKnoraCatalog
from deerflow_extension_knowledge_suite.management.weknora import WeKnoraManagement

_TENANT = 10000
_BASE = "kb-1"
_DOC = "document-1"
_R = "fake-retriever-key-123"
_M = "fake-management-key-123"
_TERMINAL = "解析已结束，无法取消"


def _doc(**kwargs):
    return {**{"id": _DOC, "knowledge_base_id": _BASE, "tenant_id": _TENANT, "title": "File", "parse_status": "processing"}, **kwargs}


def _tag(**kwargs):
    return {"id": "tag-1", "name": "One", "tenant_id": _TENANT, "knowledge_base_id": _BASE, "secret_key": "do-not-forward", **kwargs}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("TEST_ADMIN_KEY", _M)
    monkeypatch.setenv("TEST_READ_KEY", _R)


def _reply(data, *, status=200, paginated=False):
    envelope = {"success": True, "data": data}
    if paginated:
        envelope.update(page=1, page_size=20, total=len(data))
    return httpx.Response(status, json=envelope)


def _manager(reply, *, base=_BASE, preflight_doc=None):
    paths = []

    def handle(req):
        assert req.headers["x-api-key"] == _M
        assert req.headers["x-tenant-id"] == str(_TENANT)
        paths.append((req.method, req.url.path))
        if req.method == "POST":
            return reply
        return _reply({"id": base} if "knowledge-bases" in req.url.path else (preflight_doc or _doc()))

    provider = WeKnoraManagement(
        {
            "connections": [
                {
                    "id": "preview",
                    "base_url": "http://mock-weknora",
                    "tenant_id": str(_TENANT),
                    "api_key_env": "TEST_ADMIN_KEY",
                    "grants": [{"user_id": "admin", "knowledge_base_ids": [base], "operations": ["cancel", "reprocess"]}],
                }
            ]
        },
        transport=httpx.MockTransport(handle),
    )
    return provider, paths


def _run_processing(provider, action="cancel"):
    context = contracts.ManagementContext(ExtensionPrincipal("admin", is_admin=True))
    return asyncio.run(provider.process(context, "preview", _BASE, _DOC, action, contracts.ProcessingOptions()))


def _error(message=_TERMINAL, code=1000, *, success=False, status=400, details=None):
    return httpx.Response(status, json={"success": success, "error": {"code": code, "message": message, "details": details}})


def test_exact_terminal_conflict_only_after_authorized_cancel_and_no_secret_message():
    provider, requests = _manager(_error())
    with pytest.raises(RuntimeError) as caught:
        _run_processing(provider)
    assert type(caught.value).__name__ == "ParseAlreadyFinished"
    assert str(caught.value) == "Document parsing has already finished"
    assert requests == [
        ("GET", "/api/v1/knowledge-bases/kb-1"),
        ("GET", "/api/v1/knowledge/document-1"),
        ("POST", "/api/v1/knowledge/document-1/cancel-parse"),
    ]


@pytest.mark.parametrize(
    ("response", "action"),
    [
        (_error("知识正在删除中，无法取消解析"), "cancel"),
        (_error("prefix-" + _TERMINAL), "cancel"),
        (_error(_TERMINAL + " credential"), "cancel"),
        (_error(code="1000"), "cancel"),
        (_error(code=1001), "cancel"),
        (_error(success=True), "cancel"),
        (_error(status=500), "cancel"),
        (_error(details={"policy": "private"}), "cancel"),
        (httpx.Response(400, content=b"x" * 8193), "cancel"),
        (_error(), "reprocess"),
    ],
)
def test_other_failures_do_not_relabel_arbitrary_upstream_response(response, action):
    provider, requests = _manager(response)
    with pytest.raises(RuntimeError) as caught:
        _run_processing(provider, action)
    assert type(caught.value) is RuntimeError
    assert "credential" not in str(caught.value) and _TERMINAL not in str(caught.value)
    assert requests[-1][0] == "POST"


def test_other_library_document_does_not_reach_cancel():
    provider, requests = _manager(_error(), preflight_doc=_doc(knowledge_base_id="elsewhere"))
    with pytest.raises(PermissionError):
        _run_processing(provider)
    assert all(method == "GET" for method, _ in requests)


def _read(row, action):
    def source(req):
        assert req.headers["x-api-key"] == _R
        return _reply(row, paginated=False) if action == "document_get" else _reply([row], paginated=True)

    transport = httpx.MockTransport(source)
    if action == "catalog":
        catalog = WeKnoraCatalog(transport=transport)
        connection = SimpleNamespace(base_url="http://mock-weknora", read_api_key_env="TEST_READ_KEY", tenant_id=str(_TENANT))
        return asyncio.run(catalog.documents(connection, _BASE, page=1, page_size=20))["items"][0]
    adapter = WeKnoraAdministration("http://mock-weknora", _TENANT, "TEST_READ_KEY", "TEST_ADMIN_KEY", transport=transport)
    if action == "document_get":
        return asyncio.run(adapter.execute(action, kb=_BASE, doc=_DOC))
    return asyncio.run(adapter.execute(action, kb=_BASE))["items"][0]


@pytest.mark.parametrize("action", ["catalog", "documents_list", "document_get"])
def test_same_scope_native_tags_project_only_public_label_and_ids(action):
    tag = _tag()
    row = _read(_doc(tags=[tag]), action)
    assert row["tags"] == [{"id": "tag-1", "name": "One"}]
    assert row["tag_ids"] == ["tag-1"]
    assert "tag_id" not in row


@pytest.mark.parametrize("action", ["catalog", "documents_list", "document_get"])
@pytest.mark.parametrize("override", [{"tenant_id": 9000}, {"knowledge_base_id": "kb-elsewhere"}])
def test_cross_scope_tag_dto_is_never_projected(action, override):
    tag = {**_tag(), **override}
    with pytest.raises(PermissionError):
        _read(_doc(tags=[tag]), action)


@pytest.mark.parametrize("action", ["catalog", "documents_list", "document_get"])
def test_bounded_explicit_legacy_tag_ids_have_canonical_string_shape(action):
    row = _read(_doc(tag_id=7, tag_ids=["tag-1", 7]), action)
    assert row["tag_id"] == "7" and row["tag_ids"] == ["tag-1", "7"]
    assert "tags" not in row
    invalid = _read(_doc(tag_id=True, tag_ids=["tag-1", {"id": "untrusted"}]), action)
    assert "tag_id" not in invalid and "tag_ids" not in invalid
