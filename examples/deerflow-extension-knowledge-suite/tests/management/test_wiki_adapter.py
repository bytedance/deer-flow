import asyncio

import httpx
import pytest

from deerflow_extension_knowledge_suite.management.administration.wiki import WeKnoraWiki, wiki_slug


def test_fixed_native_paths_bare_responses_scope_and_distinct_keys(monkeypatch):
    monkeypatch.setenv("W_TEST_READ", "wiki-read-secret")
    monkeypatch.setenv("W_TEST_MANAGE", "wiki-manager-secret")
    calls = []
    page = {
        "id": "page",
        "tenant_id": 10,
        "knowledge_base_id": "kb",
        "slug": "topic/中文",
        "title": "实际标题",
        "page_type": "concept",
        "status": "published",
        "version": 2,
        "content": "**wiki**",
        "chunk_refs": ["private-chunk"],
        "page_metadata": {"raw": True},
    }

    async def request(req):
        calls.append((req.method, req.url.raw_path, req.headers["X-API-Key"], req.headers["X-Tenant-ID"]))
        return httpx.Response(200, json=page)

    adapter = WeKnoraWiki("https://weknora.example", "10", "W_TEST_READ", "W_TEST_MANAGE", transport=httpx.MockTransport(request))
    result = asyncio.run(adapter.execute("page_get", kb="kb", slug="topic/中文"))
    assert result["title"] == "实际标题" and result["content"] == "**wiki**"
    assert "chunk_refs" not in result and "page_metadata" not in result
    asyncio.run(adapter.execute("page_update", kb="kb", slug="topic/中文", data={"version": 1, "content": "**wiki**"}))
    assert calls == [
        ("GET", b"/api/v1/knowledgebase/kb/wiki/pages/topic/%E4%B8%AD%E6%96%87", "wiki-read-secret", "10"),
        ("PUT", b"/api/v1/knowledgebase/kb/wiki/pages/topic/%E4%B8%AD%E6%96%87", "wiki-manager-secret", "10"),
    ]
    page["tenant_id"] = 99
    with pytest.raises(PermissionError):
        asyncio.run(adapter.execute("page_get", kb="kb", slug="topic/中文"))


@pytest.mark.parametrize("bad", ["..", "x/../y", "x/%2e%2e", "x//y", "/x", "x\\y", "x\ny", "x?y", "x#y"])
def test_forbidden_slug_is_never_encodable(bad):
    with pytest.raises(ValueError):
        wiki_slug(bad)


def test_adapter_conflict_sanitized_and_no_retry(monkeypatch):
    monkeypatch.setenv("W_TEST_READ", "R")
    monkeypatch.setenv("W_TEST_MANAGE", "M")
    calls = []

    async def conflict(req):
        calls.append(req)
        return httpx.Response(409, json={"error": "do-not-expose"})

    adapter = WeKnoraWiki("https://weknora.example", "10", "W_TEST_READ", "W_TEST_MANAGE", transport=httpx.MockTransport(conflict))
    with pytest.raises(FileExistsError, match="resource conflict"):
        asyncio.run(adapter.execute("page_update", kb="kb", slug="topic", data={"version": 1, "title": "New"}))
    assert len(calls) == 1


@pytest.mark.parametrize(
    "action,extra,method,suffix,raw,status",
    [
        ("pages_list", {"params": {"status": "published"}}, "GET", "/pages", {"pages": None, "total": 0, "page": 1, "page_size": 20, "total_pages": 0}, 200),
        ("page_create", {"data": {"slug": "concept/note", "title": "Title", "page_type": "concept", "content": "Text"}}, "POST", "/pages", "@page", 201),
        ("page_delete", {"slug": "concept/note"}, "DELETE", "/pages/concept/note", None, 204),
        ("folders_list", {"params": {"parent_id": "f1"}}, "GET", "/folders?parent_id=f1", {"parent_id": "f1", "folders": []}, 200),
        ("folder_create", {"data": {"name": "Folder"}}, "POST", "/folders", "@folder", 201),
        ("folder_update", {"folder": "f1", "data": {"name": "Renamed"}}, "PUT", "/folders/f1", "@folder", 200),
        ("folder_delete", {"folder": "f1"}, "DELETE", "/folders/f1", None, 204),
        ("move_page", {"data": {"slug": "concept/note", "folder_id": "f1"}}, "PUT", "/move-page", "@page", 200),
        ("search", {"params": {"q": "Topic"}}, "GET", "/search?q=Topic", {"pages": []}, 200),
        ("stats", {}, "GET", "/stats", {"total_pages": 0, "recent_updates": []}, 200),
        ("graph", {"params": {"mode": "overview"}}, "GET", "/graph?mode=overview", {"nodes": [], "edges": [], "meta": {"mode": "overview", "total": 0, "returned": 0, "truncated": False}}, 200),
        ("revisions", {"slug": "concept/note"}, "GET", "/revisions/concept/note", {"revisions": [], "current_version": 2, "total": 0}, 200),
        ("revisions", {"slug": "concept/note", "params": {"version": 2}}, "GET", "/revisions/concept/note?version=2", "@page", 200),
        ("revert", {"data": {"slug": "concept/note", "version": 2}}, "POST", "/revert", "@page", 200),
        ("lint", {}, "GET", "/lint", {"knowledge_base_id": "kb", "health_score": 100, "issues": []}, 200),
        ("issues_list", {}, "GET", "/issues", [], 200),
        ("issue_update", {"issue": "problem", "data": {"status": "resolved"}}, "PUT", "/issues/problem/status", {"message": "internal"}, 200),
        ("rebuild_links", {}, "POST", "/rebuild-links", {"message": "internal"}, 200),
        ("auto_fix", {}, "POST", "/auto-fix", {"fixed": 3, "message": "internal"}, 200),
    ],
)
def test_all_reviewed_native_methods_and_bare_response_shapes(monkeypatch, action, extra, method, suffix, raw, status):
    monkeypatch.setenv("W_TEST_READ", "wiki-retrieve")
    monkeypatch.setenv("W_TEST_MANAGE", "wiki-manage")
    if raw == "@page":
        raw = {"id": "page", "tenant_id": 10, "knowledge_base_id": "kb", "slug": "concept/note", "title": "Page", "page_type": "concept", "status": "published", "version": 2, "content": "Text"}
    if raw == "@folder":
        raw = {"id": "f1", "tenant_id": 10, "knowledge_base_id": "kb", "parent_id": "", "name": "Folder"}
    calls = []

    async def request(req):
        calls.append((req.method, req.url.raw_path.decode(), req.headers["X-API-Key"]))
        return httpx.Response(status, json=raw) if status != 204 else httpx.Response(status)

    adapter = WeKnoraWiki("https://weknora.example", "10", "W_TEST_READ", "W_TEST_MANAGE", transport=httpx.MockTransport(request))
    output = asyncio.run(adapter.execute(action, kb="kb", **extra))
    recorded_method, path, key = calls.pop()
    assert recorded_method == method
    assert path.removeprefix("/api/v1/knowledgebase/kb/wiki") == suffix or (action == "pages_list" and path.endswith("/pages?status=published"))
    assert key == ("wiki-retrieve" if method == "GET" else "wiki-manage")
    assert isinstance(output, dict) and not calls


def test_index_is_not_forwarded_and_duplicate_keys_cannot_write(monkeypatch):
    calls = []
    monkeypatch.setenv("W_TEST_READ", "same-value")
    monkeypatch.setenv("W_TEST_MANAGE", "same-value")

    async def request(req):
        calls.append(req)
        pytest.fail("No outbound request is permitted")

    from deerflow_extension_knowledge_suite.management.contracts import ManagementCredentialUnavailable

    adapter = WeKnoraWiki("https://weknora.example", "10", "W_TEST_READ", "W_TEST_MANAGE", transport=httpx.MockTransport(request))
    with pytest.raises(ValueError, match="Unknown Wiki action"):
        asyncio.run(adapter.execute("index", kb="kb"))
    with pytest.raises(ManagementCredentialUnavailable):
        asyncio.run(adapter.execute("rebuild_links", kb="kb"))
    assert not calls
