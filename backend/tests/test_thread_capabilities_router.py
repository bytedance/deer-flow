"""Thread capability-scope API: validated persistence and branch inheritance."""

import asyncio
from types import SimpleNamespace

import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint, uuid6
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from test_threads_router import _patch_checkpoint_state_builder  # noqa: F401 - imported pytest fixture

from app.gateway.capabilities import CapabilityInstallation, InstallationList
from app.gateway.routers import thread_capabilities, threads
from deerflow.capabilities.scope import THREAD_CAPABILITY_SCOPE_METADATA_KEY
from deerflow.persistence.thread_meta import PROJECT_FILTER_UNSET
from deerflow.persistence.thread_meta.memory import THREADS_NS, MemoryThreadMetaStore
from deerflow.runtime import RunManager
from deerflow.runtime.events.store.memory import MemoryRunEventStore


class _PermissiveThreadMetaStore(MemoryThreadMetaStore):
    """Skip owner filtering: the stub auth middleware mints a fresh user id."""

    async def _get_owned_record(self, thread_id, user_id, method_name):  # type: ignore[override]
        item = await self._store.aget(THREADS_NS, thread_id)
        return dict(item.value) if item is not None else None

    async def check_access(self, thread_id, user_id, *, require_existing=False):  # type: ignore[override]
        item = await self._store.aget(THREADS_NS, thread_id)
        if item is None:
            return not require_existing
        return True

    async def create(self, thread_id, *, assistant_id=None, user_id=None, display_name=None, metadata=None, project_id=None):  # type: ignore[override]
        return await super().create(thread_id, assistant_id=assistant_id, user_id=None, display_name=display_name, metadata=metadata, project_id=project_id)

    async def search(self, *, metadata=None, status=None, limit=100, offset=0, user_id=None, archived=None, project_id=PROJECT_FILTER_UNSET):  # type: ignore[override]
        return await super().search(metadata=metadata, status=status, limit=limit, offset=offset, user_id=None, archived=archived, project_id=project_id)


def _build_app():
    app = make_authed_test_app(bind_current_user=True)
    store = InMemoryStore()
    checkpointer = InMemorySaver()
    app.state.store = store
    app.state.checkpointer = checkpointer
    app.state.thread_store = _PermissiveThreadMetaStore(store)
    app.state.run_manager = RunManager()
    app.state.run_event_store = MemoryRunEventStore()
    app.include_router(threads.router)
    app.include_router(thread_capabilities.router)
    return app, store, checkpointer


def _install_catalog(monkeypatch, *, skills=("s1", "s2"), mcp=(("mcp-1", True, True), ("mcp-2", True, True), ("mcp-disabled", False, True), ("mcp-ambiguous", True, False))):
    async def fake_list_installations(adapter, request, config, scope="deployment"):
        if adapter == "skills":
            return InstallationList(items=[CapabilityInstallation(id=f"skill:public:{name}", adapter="skills", name=name, reference=name, enabled=True) for name in skills])
        return InstallationList(items=[CapabilityInstallation(id=identity, adapter="mcp", name=identity, reference=identity, enabled=enabled, selectable=selectable) for identity, enabled, selectable in mcp])

    monkeypatch.setattr(thread_capabilities, "list_installations", fake_list_installations)
    monkeypatch.setattr(thread_capabilities, "get_config", lambda: SimpleNamespace())


def _create_thread(client: TestClient, thread_id: str, metadata: dict | None = None) -> None:
    response = client.post("/api/threads", json={"thread_id": thread_id, "metadata": metadata or {}})
    assert response.status_code == 200, response.text


def _stored_metadata(store: InMemoryStore, thread_id: str) -> dict:
    item = asyncio.run(store.aget(THREADS_NS, thread_id))
    assert item is not None
    return item.value["metadata"]


def test_unscoped_thread_reports_no_narrowing(monkeypatch) -> None:
    app, _store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    with TestClient(app) as client:
        _create_thread(client, "plain-thread")
        response = client.get("/api/threads/plain-thread/capability-scope")

    assert response.status_code == 200, response.text
    assert response.json() == {"thread_id": "plain-thread", "skills": None, "mcp_plugins": None}


def test_put_persists_and_returns_the_selection(monkeypatch) -> None:
    app, store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    with TestClient(app) as client:
        _create_thread(client, "scoped-thread")
        response = client.put("/api/threads/scoped-thread/capability-scope", json={"skills": ["s2"], "mcp_plugins": ["mcp-2"]})
        fetched = client.get("/api/threads/scoped-thread/capability-scope")

    assert response.status_code == 200, response.text
    assert response.json() == {"thread_id": "scoped-thread", "skills": ["s2"], "mcp_plugins": ["mcp-2"]}
    assert fetched.json() == response.json()
    assert _stored_metadata(store, "scoped-thread")[THREAD_CAPABILITY_SCOPE_METADATA_KEY] == {"skills": ["s2"], "mcp_plugins": ["mcp-2"]}


def test_explicit_empty_selection_and_null_reset_are_distinct(monkeypatch) -> None:
    app, store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    with TestClient(app) as client:
        _create_thread(client, "reset-thread")
        denied = client.put("/api/threads/reset-thread/capability-scope", json={"skills": [], "mcp_plugins": []})
        reset = client.put("/api/threads/reset-thread/capability-scope", json={"skills": None, "mcp_plugins": None})

    assert denied.status_code == 200, denied.text
    assert denied.json() == {"thread_id": "reset-thread", "skills": [], "mcp_plugins": []}
    assert reset.status_code == 200, reset.text
    assert reset.json() == {"thread_id": "reset-thread", "skills": None, "mcp_plugins": None}
    assert _stored_metadata(store, "reset-thread")[THREAD_CAPABILITY_SCOPE_METADATA_KEY] == {"skills": None, "mcp_plugins": None}


def test_put_rejects_entries_outside_the_live_catalog(monkeypatch) -> None:
    app, _store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    with TestClient(app) as client:
        _create_thread(client, "reject-thread")
        unknown_skill = client.put("/api/threads/reject-thread/capability-scope", json={"skills": ["not-enabled"], "mcp_plugins": None})
        disabled_mcp = client.put("/api/threads/reject-thread/capability-scope", json={"skills": None, "mcp_plugins": ["mcp-disabled"]})
        ambiguous_mcp = client.put("/api/threads/reject-thread/capability-scope", json={"skills": None, "mcp_plugins": ["mcp-ambiguous"]})

    assert unknown_skill.status_code == 422
    assert disabled_mcp.status_code == 422
    assert ambiguous_mcp.status_code == 422


def test_put_rejects_unknown_fields_and_malformed_selections(monkeypatch) -> None:
    app, _store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    with TestClient(app) as client:
        _create_thread(client, "malformed-thread")
        unknown_field = client.put("/api/threads/malformed-thread/capability-scope", json={"skills": ["s1"], "mcp": ["mcp-1"]})
        not_a_list = client.put("/api/threads/malformed-thread/capability-scope", json={"skills": "s1"})

    assert unknown_field.status_code == 422
    assert not_a_list.status_code == 422


def test_duplicate_entries_are_normalized(monkeypatch) -> None:
    app, _store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    with TestClient(app) as client:
        _create_thread(client, "duplicate-thread")
        response = client.put("/api/threads/duplicate-thread/capability-scope", json={"skills": ["s1", "s1"], "mcp_plugins": ["mcp-1", "mcp-1"]})

    assert response.status_code == 200, response.text
    assert response.json()["skills"] == ["s1"]
    assert response.json()["mcp_plugins"] == ["mcp-1"]


def test_generic_thread_metadata_routes_cannot_write_the_reserved_scope(monkeypatch) -> None:
    app, store, _checkpointer = _build_app()
    _install_catalog(monkeypatch)
    forged = {"skills": ["s1"], "mcp_plugins": ["mcp-1"]}
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "forged-thread", "metadata": {THREAD_CAPABILITY_SCOPE_METADATA_KEY: forged}})
        patched = client.patch("/api/threads/forged-thread", json={"metadata": {THREAD_CAPABILITY_SCOPE_METADATA_KEY: forged}})

    assert created.status_code == 200, created.text
    assert patched.status_code == 200, patched.text
    assert THREAD_CAPABILITY_SCOPE_METADATA_KEY not in _stored_metadata(store, "forged-thread")


@pytest.mark.usefixtures("_patch_checkpoint_state_builder")
def test_branch_inherits_the_source_scope(monkeypatch) -> None:
    app, store, checkpointer = _build_app()
    _install_catalog(monkeypatch)
    source_thread_id = "scope-source"
    human = HumanMessage(id="human-1", content="Question")
    ai = AIMessage(id="ai-1", content="Answer")

    async def _seed(parent_config: dict) -> None:
        after_human = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human], step=1, parent_config=parent_config)
        await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human, ai], step=2, parent_config=after_human)

    with TestClient(app) as client:
        _create_thread(client, source_thread_id)
        scoped = client.put(f"/api/threads/{source_thread_id}/capability-scope", json={"skills": ["s1"], "mcp_plugins": ["mcp-1"]})
        assert scoped.status_code == 200, scoped.text
        initial = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}))
        assert initial is not None
        asyncio.run(_seed(initial.config))
        branched = client.post(f"/api/threads/{source_thread_id}/branches", json={"message_id": "ai-1", "message_ids": ["ai-1"]})

    assert branched.status_code == 200, branched.text
    branch_id = branched.json()["thread_id"]
    assert _stored_metadata(store, branch_id)[THREAD_CAPABILITY_SCOPE_METADATA_KEY] == {"skills": ["s1"], "mcp_plugins": ["mcp-1"]}


async def _write_checkpoint(checkpointer: InMemorySaver, thread_id: str, checkpoint_id: str, messages: list[object], *, step: int, parent_config: dict | None = None) -> dict:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = checkpoint_id
    checkpoint["channel_values"] = {"messages": messages}
    checkpoint["channel_versions"] = {"messages": step}
    metadata = {
        "step": step,
        "source": "loop",
        "writes": {"test": {"messages": messages}},
        "parents": {},
        "created_at": f"2026-07-05T00:00:0{step}+00:00",
    }
    return await checkpointer.aput(
        parent_config or {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        metadata,
        {"messages": step},
    )
