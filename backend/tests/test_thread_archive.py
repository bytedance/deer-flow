"""Archive is an owner-scoped list filter, never deletion or run state."""

from uuid import uuid4

import httpx
import pytest
from _router_auth_helpers import make_authed_test_app
from langgraph.store.memory import InMemoryStore

from app.gateway.auth.models import User
from app.gateway.routers.threads import router as threads_router
from deerflow.persistence.thread_meta import THREAD_PINNED_METADATA_KEY
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.persistence.thread_meta.sql import ThreadMetaRepository

ARCHIVED = "deerflow_archived"


@pytest.fixture(params=["memory", "sqlite"])
async def archive_store(request, tmp_path):
    if request.param == "memory":
        yield MemoryThreadMetaStore(InMemoryStore())
        return
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine

    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'archive.db'}", sqlite_dir=str(tmp_path))
    try:
        yield ThreadMetaRepository(get_session_factory())
    finally:
        await close_engine()


@pytest.mark.anyio
async def test_archive_filter_precedes_pagination_and_includes_legacy(archive_store):
    store = archive_store
    for name, metadata in [("legacy", {}), ("false", {ARCHIVED: False}), ("null", {ARCHIVED: None}), ("string", {ARCHIVED: "true"}), ("integer", {ARCHIVED: 1})]:
        await store.create(name, user_id="owner", metadata=metadata)
    for index in range(4):
        await store.create(f"archived-{index}", user_id="owner", metadata={ARCHIVED: True})
    await store.create("other", user_id="other", metadata={ARCHIVED: True})

    active = await store.search(archived=False, user_id="owner")
    assert {row["thread_id"] for row in active} == {"legacy", "false", "null", "string", "integer"}
    first = await store.search(archived=False, limit=2, user_id="owner")
    second = await store.search(archived=False, limit=3, offset=2, user_id="owner")
    assert first + second == active
    archived = await store.search(archived=True, user_id="owner")
    assert {row["thread_id"] for row in archived} == {f"archived-{index}" for index in range(4)}
    assert len(await store.search(user_id="owner")) == 9


@pytest.mark.anyio
async def test_restore_preserves_thread_metadata_status_and_timestamps(archive_store):
    store = archive_store
    original = await store.create("chat", user_id="owner", display_name="Report", metadata={"deerflow_pinned": True})
    await store.update_metadata("chat", {ARCHIVED: True}, touch=False, user_id="owner")
    assert await store.search(archived=False, user_id="owner") == []
    await store.update_metadata("chat", {ARCHIVED: False}, touch=False, user_id="other")
    assert (await store.get("chat", user_id="owner"))["metadata"][ARCHIVED] is True
    await store.update_metadata("chat", {ARCHIVED: False}, touch=False, user_id="owner")
    restored = await store.get("chat", user_id="owner")
    assert restored["updated_at"] == original["updated_at"]
    assert restored["display_name"] == "Report"
    assert restored["status"] == original["status"]
    assert restored["metadata"] == {"deerflow_pinned": True, ARCHIVED: False}
    assert len(await store.search(archived=False, user_id="owner")) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("reader", ["get", "search"])
async def test_local_metadata_edits_leave_http_search_unchanged(archive_store, reader):
    user = User(id=uuid4(), email="archive@example.com", password_hash="x", system_role="user")
    owner = str(user.id)
    app = make_authed_test_app(user_factory=lambda: user, bind_current_user=True)
    app.state.thread_store = archive_store
    app.include_router(threads_router)
    metadata = {ARCHIVED: False, THREAD_PINNED_METADATA_KEY: False, "nested": {"items": ["original"]}}
    await archive_store.create("weekly", user_id=owner, display_name="Weekly report", metadata=metadata)
    # Sorts before "weekly" even if the store assigns both the same timestamp.
    await archive_store.create("z-monthly", user_id=owner, display_name="Monthly report")

    filters = {"archived": False, "query": "weekly", "limit": 1}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = await client.post("/api/threads/search", json=filters)
        assert before.status_code == 200
        assert [row["thread_id"] for row in before.json()] == ["weekly"]

        if reader == "get":
            view = await archive_store.get("weekly", user_id=owner)
        else:
            (view,) = await archive_store.search(query="weekly", user_id=owner)
        view["metadata"][THREAD_PINNED_METADATA_KEY] = True
        ordered = await client.post("/api/threads/search", json={"archived": False})
        assert ordered.status_code == 200
        assert [row["thread_id"] for row in ordered.json()] == ["z-monthly", "weekly"]

        view["metadata"][ARCHIVED] = True
        view["metadata"]["nested"]["items"].append("local edit")

        after = await client.post("/api/threads/search", json=filters)
        assert after.status_code == 200
        assert after.json() == before.json()

        # The filters are live: an explicit store update still takes effect.
        await archive_store.update_metadata("weekly", {THREAD_PINNED_METADATA_KEY: True}, touch=False, user_id=owner)
        pinned = await client.post("/api/threads/search", json={"archived": False})
        assert pinned.status_code == 200
        assert [row["thread_id"] for row in pinned.json()] == ["weekly", "z-monthly"]
        await archive_store.update_metadata("weekly", {ARCHIVED: True}, touch=False, user_id=owner)
        archived = await client.post("/api/threads/search", json=filters)
        assert archived.status_code == 200
        assert archived.json() == []
