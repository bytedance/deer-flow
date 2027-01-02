import asyncio
import copy
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from _router_auth_helpers import call_unwrapped, make_authed_test_app
from fastapi.testclient import TestClient

from app.gateway.routers import memory
from deerflow.agents.memory import MemoryConflictError, MemoryCorruptionError
from deerflow.agents.memory.backends.deermem.deer_mem import DeerMem
from deerflow.agents.memory.backends.deermem.deermem.core.storage import MemoryStorage
from deerflow.agents.memory.backends.noop.noop_manager import NoopMemoryManager
from deerflow.config.app_config import AppConfig
from deerflow.config.memory_config import MemoryConfig


class _DocumentMemoryStorage(MemoryStorage):
    """Document-backed MemoryStorage that stores arbitrary fact IDs without filenames."""

    def __init__(self, config) -> None:
        self._config = config
        self._documents: dict[tuple[str | None, str | None], dict] = {}

    def load(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict:
        key = (user_id, agent_name)
        stored = self._documents.get(key)
        if stored is None:
            return _sample_memory()
        return copy.deepcopy(stored)

    def reload(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict:
        return self.load(agent_name, user_id=user_id)

    def save(
        self,
        memory_data: dict,
        agent_name: str | None = None,
        *,
        user_id: str | None = None,
        expected_revision: int | None = None,
    ) -> bool:
        key = (user_id, agent_name)
        current = self._documents.get(key)
        current_rev = int((current or {}).get("revision") or 0)
        if expected_revision is not None and expected_revision != current_rev:
            return False
        updated = copy.deepcopy(memory_data)
        updated["revision"] = current_rev + 1
        self._documents[key] = updated
        return True


def _sample_memory(facts: list[dict] | None = None) -> dict:
    return {
        "version": "1.0",
        "lastUpdated": "2026-03-26T12:00:00Z",
        "user": {
            "workContext": {"summary": "", "updatedAt": ""},
            "personalContext": {"summary": "", "updatedAt": ""},
            "topOfMind": {"summary": "", "updatedAt": ""},
        },
        "history": {
            "recentMonths": {"summary": "", "updatedAt": ""},
            "earlierContext": {"summary": "", "updatedAt": ""},
            "longTermBackground": {"summary": "", "updatedAt": ""},
        },
        "facts": facts or [],
    }


# ── export ─────────────────────────────────────────────────────────────────


def test_export_memory_route_returns_current_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    exported_memory = _sample_memory(facts=[{"id": "fact_export", "content": "User prefers concise responses.", "category": "preference", "confidence": 0.9, "createdAt": "2026-03-20T00:00:00Z", "source": "thread-1"}])

    mock_mgr = MagicMock()
    mock_mgr.get_memory.return_value = exported_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.get("/api/memory/export")
    assert response.status_code == 200
    assert response.json()["facts"] == exported_memory["facts"]


def test_get_memory_route_offloads_manager_call_from_event_loop() -> None:
    event_loop_thread = threading.get_ident()
    called_from: list[int] = []
    manager = MagicMock()

    def get_memory(*, user_id: str) -> dict:
        called_from.append(threading.get_ident())
        return _sample_memory()

    manager.get_memory.side_effect = get_memory
    request = SimpleNamespace()
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory._resolve_memory_user_id", return_value="user-1"),
    ):
        response = asyncio.run(call_unwrapped(memory.get_memory, request))

    assert response.facts == []
    assert called_from and called_from[0] != event_loop_thread


def test_export_memory_route_preserves_source_error() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    exported_memory = _sample_memory(
        facts=[
            {
                "id": "fact_correction",
                "content": "Use make dev for local development.",
                "category": "correction",
                "confidence": 0.95,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "thread-1",
                "sourceError": "The agent previously suggested npm start.",
            }
        ]
    )

    mock_mgr = MagicMock()
    mock_mgr.get_memory.return_value = exported_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.get("/api/memory/export")
    assert response.status_code == 200
    assert response.json()["facts"][0]["sourceError"] == "The agent previously suggested npm start."


# ── import ─────────────────────────────────────────────────────────────────


def test_import_memory_route_returns_imported_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    imported_memory = _sample_memory(facts=[{"id": "fact_import", "content": "User works on DeerFlow.", "category": "context", "confidence": 0.87, "createdAt": "2026-03-20T00:00:00Z", "source": "manual"}])

    mock_mgr = MagicMock()
    mock_mgr.import_memory.return_value = imported_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/import", json=imported_memory)
    assert response.status_code == 200
    assert response.json()["facts"] == imported_memory["facts"]
    assert "agent_name" not in mock_mgr.import_memory.call_args.kwargs


def test_import_route_without_agent_name_persists_default_bucket_markdown(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    imported_memory = _sample_memory(
        facts=[
            {
                "id": "fact_gateway_import",
                "content": "Gateway imports use the default agent bucket.",
                "category": "context",
                "confidence": 0.9,
                "createdAt": "2026-07-21T00:00:00Z",
                "source": "import",
            }
        ]
    )

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post("/api/memory/import", json=imported_memory)

    assert response.status_code == 200
    assert [fact["id"] for fact in response.json()["facts"]] == ["fact_gateway_import"]
    facts_root = tmp_path / "users" / "alice" / "agents" / "__default__" / "facts"
    assert [path.stem for path in facts_root.glob("**/*.md")] == ["fact_gateway_import"]


@pytest.mark.parametrize("agent_name", [None, "researcher"])
@pytest.mark.parametrize("backup_revision", [1, "omitted", None, True, "1", 1.0], ids=["older", "omitted", "null", "boolean", "string", "integral-float"])
def test_import_route_restores_edited_fact_from_backup(tmp_path, agent_name: str | None, backup_revision: object) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "token_counting": "char"})
    params = {"agent_name": agent_name} if agent_name else {}
    try:
        with (
            patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
            patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
            TestClient(app) as client,
        ):
            created = client.post("/api/memory/facts", params=params, json={"content": "Use PostgreSQL", "confidence": 0.9})
            assert created.status_code == 200
            fact_id = created.json()["facts"][0]["id"]
            exported = client.get("/api/memory/export", params=params)
            assert exported.status_code == 200
            backup = exported.json()
            if backup_revision == "omitted":
                backup["facts"][0].pop("revision")
            else:
                backup["facts"][0]["revision"] = backup_revision
            edited = client.patch(f"/api/memory/facts/{fact_id}", params=params, json={"content": "Use SQLite"})
            assert edited.status_code == 200

            restored = client.post("/api/memory/import", params=params, json=backup)

            assert restored.status_code == 200, restored.text
            assert restored.json()["facts"][0]["content"] == "Use PostgreSQL"
            assert restored.json()["facts"][0]["id"] == fact_id
            assert restored.json()["facts"][0]["revision"] == edited.json()["facts"][0]["revision"] + 1
            reloaded = client.post("/api/memory/reload", params=params)
            assert reloaded.status_code == 200
            assert reloaded.json()["facts"] == restored.json()["facts"]
    finally:
        manager.close()


@pytest.mark.parametrize("agent_name", [None, "researcher"])
@pytest.mark.parametrize("existing_id", [True, False], ids=["existing", "new"])
@pytest.mark.parametrize("revision", [0, -1, False, "0"], ids=["zero", "negative", "false", "string-zero"])
def test_import_route_rejects_invalid_revision_without_replacing_memory(tmp_path, agent_name: str | None, existing_id: bool, revision: object) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "token_counting": "char"})
    params = {"agent_name": agent_name} if agent_name else {}
    try:
        with (
            patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
            patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
            TestClient(app) as client,
        ):
            created = client.post("/api/memory/facts", params=params, json={"content": "Use PostgreSQL"})
            assert created.status_code == 200
            fact_id = created.json()["facts"][0]["id"]
            exported = client.get("/api/memory/export", params=params)
            assert exported.status_code == 200
            backup = exported.json()
            backup["facts"][0]["revision"] = revision
            if not existing_id:
                backup["facts"][0]["id"] = "new_fact"
            assert client.patch(f"/api/memory/facts/{fact_id}", params=params, json={"content": "Use SQLite"}).status_code == 200
            assert client.post("/api/memory/facts", params=params, json={"content": "Keep the post-backup fact"}).status_code == 200
            before = client.get("/api/memory/export", params=params)
            assert before.status_code == 200

            response = client.post("/api/memory/import", params=params, json=backup)

            assert response.status_code == 400, response.text
            assert response.json()["detail"] == "Invalid memory import: facts must be a list of objects with non-empty content."
            reloaded = client.post("/api/memory/reload", params=params)
            assert reloaded.status_code == 200
            assert reloaded.json() == before.json()
    finally:
        manager.close()


@pytest.mark.parametrize("agent_name", [None, "researcher"])
def test_import_requires_explicit_facts_to_replace_saved_memory(tmp_path, agent_name: str | None) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "token_counting": "char"})
    params = {"agent_name": agent_name} if agent_name else {}
    try:
        with (
            patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
            patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
            TestClient(app) as client,
        ):
            created = client.post("/api/memory/facts", params=params, json={"content": "Keep this preference"})
            assert created.status_code == 200
            before = client.get("/api/memory/export", params=params).json()
            incomplete_backup = {key: value for key, value in before.items() if key != "facts"}

            response = client.post("/api/memory/import", params=params, json=incomplete_backup)
            assert response.status_code == 422, response.text
            assert response.json()["detail"][0]["loc"] == ["body", "facts"]
            assert client.get("/api/memory/export", params=params).json() == before

            empty_backup = {**incomplete_backup, "facts": []}
            cleared = client.post("/api/memory/import", params=params, json=empty_backup)
            assert cleared.status_code == 200
            assert client.get("/api/memory/export", params=params).json()["facts"] == []
    finally:
        manager.close()


@pytest.mark.parametrize("agent_name", [None, "researcher"])
@pytest.mark.parametrize("changed_first", [False, True])
def test_import_reports_duplicate_fact_ids_without_replacing_memory(tmp_path, agent_name: str | None, changed_first: bool) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), "token_counting": "char"})
    params = {"agent_name": agent_name} if agent_name else {}
    try:
        with (
            patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
            patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
            TestClient(app) as client,
        ):
            created = client.post("/api/memory/facts", params=params, json={"content": "Keep PostgreSQL"})
            assert created.status_code == 200
            before = client.get("/api/memory/export", params=params).json()
            original = before["facts"][0]
            changed = {**original, "content": "Use SQLite instead"}
            facts = [changed, original] if changed_first else [original, changed]

            response = client.post("/api/memory/import", params=params, json={**before, "facts": facts})

            assert response.status_code == 400
            assert response.json()["detail"] == "Invalid memory import: fact IDs must be unique."
            assert client.get("/api/memory/export", params=params).json() == before
    finally:
        manager.close()


def test_import_memory_route_preserves_source_error() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    imported_memory = _sample_memory(
        facts=[
            {
                "id": "fact_correction",
                "content": "Use make dev for local development.",
                "category": "correction",
                "confidence": 0.95,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "thread-1",
                "sourceError": "The agent previously suggested npm start.",
            }
        ]
    )

    mock_mgr = MagicMock()
    mock_mgr.import_memory.return_value = imported_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/import", json=imported_memory)
    assert response.status_code == 200
    assert response.json()["facts"][0]["sourceError"] == "The agent previously suggested npm start."


def test_clear_memory_routes_persistent_write_through_mutation_drain() -> None:
    manager = MagicMock()
    manager.clear_memory.return_value = _sample_memory()
    calls: list[tuple] = []

    async def drained(action, func, expected_errors=(), /, *args, **kwargs):
        calls.append((func, expected_errors, args, kwargs))
        assert isinstance(expected_errors, tuple)
        return func(*args, **kwargs)

    request = SimpleNamespace()
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory._resolve_memory_user_id", return_value="user-1"),
        patch("app.gateway.routers.memory.run_drained_write", side_effect=drained),
    ):
        asyncio.run(call_unwrapped(memory.clear_memory, request))

    expected_errors = (NotImplementedError, MemoryConflictError, MemoryCorruptionError, OSError)
    assert calls == [(manager.clear_memory, expected_errors, (), {"user_id": "user-1"})]


# ── clear ──────────────────────────────────────────────────────────────────


def test_clear_memory_route_returns_cleared_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.clear_memory.return_value = _sample_memory()
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.delete("/api/memory")
    assert response.status_code == 200
    assert response.json()["facts"] == []
    assert "agent_name" not in mock_mgr.clear_memory.call_args.kwargs


# ── fact CRUD (normal / error) ─────────────────────────────────────────────


def test_create_memory_fact_route_returns_updated_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    updated_memory = _sample_memory(facts=[{"id": "fact_new", "content": "User prefers concise code reviews.", "category": "preference", "confidence": 0.88, "createdAt": "2026-03-20T00:00:00Z", "source": "manual"}])

    mock_mgr = MagicMock()
    mock_mgr.create_fact.return_value = (updated_memory, "fact_new")
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts", json={"content": "User prefers concise code reviews.", "category": "preference", "confidence": 0.88})
    assert response.status_code == 200
    assert response.json()["facts"] == updated_memory["facts"]


def test_scoped_memory_read_and_fact_crud_preserve_requested_agent_name() -> None:
    """The gateway must not remap a case-sensitive remote backend identity."""
    app = make_authed_test_app()
    app.include_router(memory.router)
    selected_memory = _sample_memory(
        facts=[
            {
                "id": "fact_shared-id",
                "content": "Research agent preference",
                "category": "preference",
                "confidence": 0.9,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    manager = MagicMock()
    manager.supports_agent_scoped_management = True
    manager.get_memory.return_value = selected_memory
    manager.create_fact.return_value = (selected_memory, "fact_shared-id")
    manager.update_fact.return_value = selected_memory
    manager.confirm_fact.return_value = selected_memory
    manager.delete_fact.return_value = _sample_memory()

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        fetched = client.get("/api/memory?agent_name=Research-Agent")
        created = client.post(
            "/api/memory/facts?agent_name=Research-Agent",
            json={"content": "Research agent preference"},
        )
        updated = client.patch(
            "/api/memory/facts/fact_shared-id?agent_name=Research-Agent",
            json={"confidence": 0.95},
        )
        confirmed = client.post("/api/memory/facts/fact_shared-id/confirm?agent_name=Research-Agent")
        deleted = client.delete("/api/memory/facts/fact_shared-id?agent_name=Research-Agent")

    assert fetched.status_code == 200
    assert created.status_code == 200
    assert updated.status_code == 200
    assert confirmed.status_code == 200
    assert deleted.status_code == 200
    manager.get_memory.assert_called_once_with(user_id="alice", agent_name="Research-Agent")
    assert manager.create_fact.call_args.kwargs["agent_name"] == "Research-Agent"
    assert manager.update_fact.call_args.kwargs["agent_name"] == "Research-Agent"
    assert manager.confirm_fact.call_args.kwargs["agent_name"] == "Research-Agent"
    assert manager.delete_fact.call_args.kwargs["agent_name"] == "Research-Agent"


def test_scoped_import_and_clear_preserve_requested_agent_name() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    selected_memory = _sample_memory()
    manager = MagicMock()
    manager.supports_agent_scoped_management = True
    manager.import_memory.return_value = selected_memory
    manager.clear_memory.return_value = selected_memory

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        imported = client.post("/api/memory/import?agent_name=Research-Agent", json=selected_memory)
        cleared = client.delete("/api/memory?agent_name=Research-Agent")

    assert imported.status_code == 200
    assert cleared.status_code == 200
    assert manager.import_memory.call_args.kwargs == {"user_id": "alice", "agent_name": "Research-Agent"}
    assert manager.clear_memory.call_args.kwargs == {"user_id": "alice", "agent_name": "Research-Agent"}


def test_scoped_fact_import_preserves_shared_summaries(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    shared_memory = _sample_memory()
    shared_memory["user"]["workContext"] = {
        "summary": "Shared work context",
        "updatedAt": "2026-09-30T00:00:00Z",
    }
    shared_memory["history"]["recentMonths"] = {
        "summary": "Shared recent history",
        "updatedAt": "2026-09-30T00:00:00Z",
    }
    manager.import_memory(shared_memory, user_id="alice")
    fact_only_import = {
        "facts": [
            {
                "id": "fact-agent-a",
                "content": "Agent A preference",
                "category": "preference",
                "confidence": 0.9,
                "createdAt": "2026-09-30T00:00:00Z",
                "source": "import",
            }
        ]
    }

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post(
            "/api/memory/import?agent_name=agent-a",
            json=fact_only_import,
        )

    assert response.status_code == 200
    imported = response.json()
    assert [fact["id"] for fact in imported["facts"]] == ["fact-agent-a"]
    assert imported["user"]["workContext"]["summary"] == "Shared work context"
    assert imported["history"]["recentMonths"]["summary"] == "Shared recent history"


def test_scoped_import_export_and_clear_are_isolated_between_agent_buckets(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    agent_a = _sample_memory(
        facts=[
            {
                "id": "fact-agent-a",
                "content": "Agent A preference",
                "category": "preference",
                "confidence": 0.9,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "import",
            }
        ]
    )
    agent_b = _sample_memory(
        facts=[
            {
                "id": "fact-agent-b",
                "content": "Agent B preference",
                "category": "preference",
                "confidence": 0.9,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "import",
            }
        ]
    )

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        assert client.post("/api/memory/import?agent_name=agent-a", json=agent_a).status_code == 200
        assert client.post("/api/memory/import?agent_name=agent-b", json=agent_b).status_code == 200
        exported_a = client.get("/api/memory/export?agent_name=agent-a")
        cleared_a = client.delete("/api/memory?agent_name=agent-a")
        exported_b = client.get("/api/memory/export?agent_name=agent-b")

    assert [fact["id"] for fact in exported_a.json()["facts"]] == ["fact-agent-a"]
    assert cleared_a.status_code == 200
    assert cleared_a.json()["facts"] == []
    assert [fact["id"] for fact in exported_b.json()["facts"]] == ["fact-agent-b"]


def test_scoped_management_rejects_backend_without_scope_capability() -> None:
    """A backend that ignores agent_name must not silently expose the default bucket."""
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = MagicMock()
    manager.supports_agent_scoped_management = False

    with patch("app.gateway.routers.memory.get_memory_manager", return_value=manager):
        with TestClient(app) as client:
            read_response = client.get("/api/memory?agent_name=research-agent")
            import_response = client.post("/api/memory/import?agent_name=research-agent", json=_sample_memory())
            clear_response = client.delete("/api/memory?agent_name=research-agent")
            confirm_response = client.post("/api/memory/facts/fact_edit/confirm?agent_name=research-agent")

    assert read_response.status_code == 501
    assert import_response.status_code == 501
    assert clear_response.status_code == 501
    assert confirm_response.status_code == 501
    assert "agent-scoped management" in read_response.json()["detail"]
    manager.get_memory.assert_not_called()
    manager.import_memory.assert_not_called()
    manager.clear_memory.assert_not_called()
    manager.confirm_fact.assert_not_called()


def test_scoped_memory_read_rejects_malformed_agent_name() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = MagicMock()
    manager.supports_agent_scoped_management = True

    with patch("app.gateway.routers.memory.get_memory_manager", return_value=manager):
        with TestClient(app) as client:
            response = client.get("/api/memory?agent_name=../other-user")

    assert response.status_code == 422
    manager.get_memory.assert_not_called()


def test_scoped_reload_fallback_reads_the_same_agent_bucket() -> None:
    """A backend without reload support must not lose scope on read fallback."""
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = MagicMock()
    manager.supports_agent_scoped_management = True
    manager.reload_memory.side_effect = NotImplementedError("no cache")
    manager.get_memory.return_value = _sample_memory()

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post("/api/memory/reload?agent_name=Research-Agent")

    assert response.status_code == 200
    manager.reload_memory.assert_called_once_with(user_id="alice", agent_name="Research-Agent")
    manager.get_memory.assert_called_once_with(user_id="alice", agent_name="Research-Agent")


def test_create_memory_fact_route_maps_conflict_to_409() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.create_fact.side_effect = MemoryConflictError("stale write")

    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts", json={"content": "fact"})

    assert response.status_code == 409
    assert response.json()["detail"] == "Memory changed concurrently; reload and retry."


def test_create_memory_fact_route_maps_duplicate_to_409() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.create_fact.side_effect = ValueError("Duplicate fact")

    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts", json={"content": "fact"})

    assert response.status_code == 409
    assert response.json()["detail"] == "A fact with the same content already exists."


def test_get_memory_route_maps_corruption_to_stable_500() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.get_memory.side_effect = MemoryCorruptionError("private path and parser detail")

    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.get("/api/memory")

    assert response.status_code == 500
    assert response.json()["detail"] == "Stored memory data is corrupted."


def test_delete_memory_fact_route_returns_updated_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    updated_memory = _sample_memory(facts=[{"id": "fact_keep", "content": "User likes Python", "category": "preference", "confidence": 0.9, "createdAt": "2026-03-20T00:00:00Z", "source": "thread-1"}])

    mock_mgr = MagicMock()
    mock_mgr.delete_fact.return_value = updated_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.delete("/api/memory/facts/fact_delete")
    assert response.status_code == 200
    assert response.json()["facts"] == updated_memory["facts"]


def test_delete_memory_fact_route_returns_404_for_missing_fact() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.delete_fact.side_effect = KeyError("fact_missing")
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.delete("/api/memory/facts/fact_missing")
    assert response.status_code == 404
    assert response.json()["detail"] == "Memory fact 'fact_missing' not found."


def test_update_memory_fact_route_returns_updated_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    updated_memory = _sample_memory(facts=[{"id": "fact_edit", "content": "User prefers spaces", "category": "workflow", "confidence": 0.91, "createdAt": "2026-03-20T00:00:00Z", "source": "manual"}])

    mock_mgr = MagicMock()
    mock_mgr.update_fact.return_value = updated_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.patch("/api/memory/facts/fact_edit", json={"content": "User prefers spaces", "category": "workflow", "confidence": 0.91})
    assert response.status_code == 200
    assert response.json()["facts"] == updated_memory["facts"]


def test_settings_fact_crud_without_agent_name_uses_default_agent(tmp_path) -> None:
    """The current Settings API sends no agent_name; it must remain usable."""
    app = make_authed_test_app()
    app.include_router(memory.router)
    memory_path = tmp_path / "users" / "alice" / "memory.json"
    memory_path.parent.mkdir(parents=True)
    legacy = _sample_memory(
        facts=[
            {
                "id": "fact_legacy",
                "content": "Legacy global fact",
                "category": "context",
                "confidence": 0.9,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    memory_path.write_text(json.dumps(legacy), encoding="utf-8")
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        # A metadata-only edit looks up one fact before any full memory read.
        edited = client.patch("/api/memory/facts/fact_legacy", json={"confidence": 0.7})
        assert edited.status_code == 200
        assert edited.json()["facts"][0]["confidence"] == 0.7

        fetched = client.get("/api/memory")
        assert fetched.status_code == 200
        assert [fact["content"] for fact in fetched.json()["facts"]] == ["Legacy global fact"]

        exported = client.get("/api/memory/export")
        assert exported.status_code == 200
        assert [fact["content"] for fact in exported.json()["facts"]] == ["Legacy global fact"]

        created = client.post("/api/memory/facts", json={"content": "Project uses Python", "category": "context", "confidence": 0.8})
        assert created.status_code == 200
        assert all(isinstance(fact["source"], str) for fact in created.json()["facts"])
        fact_id = next(fact["id"] for fact in created.json()["facts"] if fact["content"] == "Project uses Python")

        updated = client.patch(f"/api/memory/facts/{fact_id}", json={"content": "Project uses Python 3.12"})
        assert updated.status_code == 200
        assert updated.json()["facts"][0]["content"] == "Project uses Python 3.12"

        confirmed = client.post(f"/api/memory/facts/{fact_id}/confirm")
        assert confirmed.status_code == 200
        assert confirmed.json()["facts"][0]["content"] == "Project uses Python 3.12"
        assert confirmed.json()["facts"][0]["confirmationCount"] == 1
        assert confirmed.json()["facts"][0]["lastConfirmedAt"]

        deleted = client.delete(f"/api/memory/facts/{fact_id}")
        assert deleted.status_code == 200
        assert [fact["id"] for fact in deleted.json()["facts"]] == ["fact_legacy"]

        deleted_legacy = client.delete("/api/memory/facts/fact_legacy")
        assert deleted_legacy.status_code == 200
        assert deleted_legacy.json()["facts"] == []

    facts_root = tmp_path / "users" / "alice" / "agents" / "__default__" / "facts"
    assert facts_root.exists()
    assert not list(facts_root.glob("**/*.md"))
    assert "facts" not in json.loads(memory_path.read_text(encoding="utf-8"))


def test_scoped_fact_mutation_does_not_cross_agent_bucket_with_same_fact_id(
    tmp_path,
) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    shared_id = "fact_01HZZZZZZZZZZZZZZZZZZZZZZZ"
    agent_a = _sample_memory(
        facts=[
            {
                "id": shared_id,
                "content": "Agent A original",
                "category": "context",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    agent_b = _sample_memory(
        facts=[
            {
                "id": shared_id,
                "content": "Agent B original",
                "category": "context",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    manager.import_memory(agent_a, user_id="alice", agent_name="agent-a")
    manager.import_memory(agent_b, user_id="alice", agent_name="agent-b")

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.patch(
            f"/api/memory/facts/{shared_id}?agent_name=agent-a",
            json={"content": "Agent A updated"},
        )

    assert response.status_code == 200
    assert manager.get_memory(user_id="alice", agent_name="agent-a")["facts"][0]["content"] == "Agent A updated"
    assert manager.get_memory(user_id="alice", agent_name="agent-b")["facts"][0]["content"] == "Agent B original"


def test_update_memory_fact_route_preserves_omitted_fields() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    updated_memory = _sample_memory(facts=[{"id": "fact_edit", "content": "User prefers spaces", "category": "preference", "confidence": 0.8, "createdAt": "2026-03-20T00:00:00Z", "source": "manual"}])

    mock_mgr = MagicMock()
    mock_mgr.update_fact.return_value = updated_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.patch("/api/memory/facts/fact_edit", json={"content": "User prefers spaces"})
    assert response.status_code == 200
    # The router calls _require_capability("update_fact") -> getattr(mgr, "update_fact")
    # which returns mock_mgr.update_fact (a MagicMock).  Then the call is
    #   update_fact(fact_id=..., content=..., category=..., confidence=..., user_id=...)
    mock_mgr.update_fact.assert_called_once()
    call_kwargs = mock_mgr.update_fact.call_args.kwargs
    assert call_kwargs.get("fact_id") == "fact_edit"
    assert call_kwargs.get("content") == "User prefers spaces"
    assert call_kwargs.get("category") is None
    assert call_kwargs.get("confidence") is None
    assert "user_id" in call_kwargs
    assert response.json()["facts"] == updated_memory["facts"]


def test_update_memory_fact_route_returns_404_for_missing_fact() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.update_fact.side_effect = KeyError("fact_missing")
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.patch("/api/memory/facts/fact_missing", json={"content": "User prefers spaces", "category": "workflow", "confidence": 0.91})
    assert response.status_code == 404
    assert response.json()["detail"] == "Memory fact 'fact_missing' not found."


def test_update_memory_fact_route_returns_specific_error_for_invalid_confidence() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.update_fact.side_effect = ValueError("confidence")
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.patch("/api/memory/facts/fact_edit", json={"content": "User prefers spaces", "confidence": 0.91})
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid confidence value; must be between 0 and 1."


def test_confirm_memory_fact_route_returns_updated_memory() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    confirmed_memory = _sample_memory(
        facts=[
            {
                "id": "fact_edit",
                "content": "User prefers spaces",
                "category": "preference",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
                "lastConfirmedAt": "2026-08-13T12:00:00Z",
                "confirmationCount": 1,
            }
        ]
    )

    mock_mgr = MagicMock()
    mock_mgr.confirm_fact.return_value = confirmed_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts/fact_edit/confirm")
    assert response.status_code == 200
    fact = response.json()["facts"][0]
    assert fact["id"] == "fact_edit"
    assert fact["lastConfirmedAt"] == "2026-08-13T12:00:00Z"
    assert fact["confirmationCount"] == 1
    assert fact["content"] == "User prefers spaces"
    assert fact["category"] == "preference"
    assert fact["confidence"] == 0.8
    mock_mgr.confirm_fact.assert_called_once()
    assert mock_mgr.confirm_fact.call_args.args == ("fact_edit",)
    assert "user_id" in mock_mgr.confirm_fact.call_args.kwargs


def test_confirm_memory_fact_route_returns_404_for_missing_fact() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.confirm_fact.side_effect = KeyError("fact_missing")
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts/fact_missing/confirm")
    assert response.status_code == 404
    assert response.json()["detail"] == "Memory fact 'fact_missing' not found."


def test_confirm_memory_fact_route_maps_conflict_to_409() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.confirm_fact.side_effect = MemoryConflictError("stale write")
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts/fact_edit/confirm")
    assert response.status_code == 409
    assert response.json()["detail"] == "Memory changed concurrently; reload and retry."


def test_confirm_memory_fact_route_forwards_displayed_identity() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    mock_mgr = MagicMock()
    mock_mgr.confirm_fact.return_value = _sample_memory(
        facts=[
            {
                "id": "fact_edit",
                "content": "User prefers tabs",
                "category": "preference",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
                "lastConfirmedAt": "2026-08-13T12:00:00Z",
                "confirmationCount": 1,
            }
        ]
    )
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with TestClient(app) as client:
            response = client.post(
                "/api/memory/facts/fact_edit/confirm",
                json={"expected_revision": 1, "expected_content": "User prefers tabs"},
            )
    assert response.status_code == 200
    assert mock_mgr.confirm_fact.call_args.kwargs["expected_revision"] == 1
    assert mock_mgr.confirm_fact.call_args.kwargs["expected_content"] == "User prefers tabs"


def test_confirm_memory_fact_route_returns_409_for_stale_displayed_identity(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        created = client.post("/api/memory/facts", json={"content": "Use tabs", "category": "preference", "confidence": 0.8})
        assert created.status_code == 200
        fact = created.json()["facts"][0]
        updated = client.patch(f"/api/memory/facts/{fact['id']}", json={"content": "Use spaces"})
        assert updated.status_code == 200
        confirmed = client.post(
            f"/api/memory/facts/{fact['id']}/confirm",
            json={"expected_revision": fact["revision"], "expected_content": fact["content"]},
        )
        assert confirmed.status_code == 409
        fetched = client.get("/api/memory")
    stored = fetched.json()["facts"][0]
    assert stored["content"] == "Use spaces"
    assert "confirmationCount" not in stored
    assert "lastConfirmedAt" not in stored


def test_confirm_memory_fact_route_rejects_preconditions_the_backend_cannot_enforce(tmp_path) -> None:
    class _IdOnlyConfirm(DeerMem):
        def confirm_fact(self, fact_id, *, agent_name=None, user_id=None):
            return super().confirm_fact(fact_id, agent_name=agent_name, user_id=user_id)

    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = _IdOnlyConfirm(backend_config={"storage_path": str(tmp_path)})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        fact = client.post("/api/memory/facts", json={"content": "Use tabs", "category": "preference", "confidence": 0.8}).json()["facts"][0]
        url = f"/api/memory/facts/{fact['id']}/confirm"
        rejected = client.post(url, json={"expected_revision": fact["revision"], "expected_content": fact["content"]})
        assert rejected.status_code == 501
        assert "confirmationCount" not in client.get("/api/memory").json()["facts"][0]
        confirmed = client.post(url)
    assert confirmed.status_code == 200
    assert confirmed.json()["facts"][0]["confirmationCount"] == 1


def test_confirm_memory_fact_route_returns_404_for_malformed_deermem_id(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post("/api/memory/facts/fact.1/confirm")
    assert response.status_code == 404
    assert response.json()["detail"] == "Memory fact 'fact.1' not found."


@pytest.mark.parametrize("storage_config", [{}, {"storage_class": "markdown"}], ids=["file", "markdown"])
@pytest.mark.parametrize("fact_id", ["fact.1", "..secret"])
def test_delete_memory_fact_route_returns_404_for_malformed_deermem_id(tmp_path, storage_config: dict[str, str], fact_id: str) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), **storage_config})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.delete(f"/api/memory/facts/{fact_id}")
    assert response.status_code == 404
    assert response.json()["detail"] == f"Memory fact '{fact_id}' not found."


@pytest.mark.parametrize("storage_config", [{}, {"storage_class": "markdown"}], ids=["file", "markdown"])
@pytest.mark.parametrize("fact_id", ["fact.1", "..secret"])
@pytest.mark.parametrize("payload", [{"category": "preference"}, {"confidence": 0.9}, {"content": "Updated"}])
def test_patch_memory_fact_route_returns_404_for_malformed_deermem_id(
    tmp_path,
    storage_config: dict[str, str],
    fact_id: str,
    payload: dict[str, object],
) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path), **storage_config})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.patch(f"/api/memory/facts/{fact_id}", json=payload)
    assert response.status_code == 404
    assert response.json()["detail"] == f"Memory fact '{fact_id}' not found."


def test_custom_document_storage_supports_dotted_fact_id_import_edit_confirm_and_delete(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(
        backend_config={
            "storage_path": str(tmp_path),
            "storage_class": f"{__name__}._DocumentMemoryStorage",
        }
    )
    payload = _sample_memory(
        facts=[
            {
                "id": "fact.1",
                "content": "Prefers concise answers",
                "category": "context",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        imported = client.post("/api/memory/import", json=payload)
        assert imported.status_code == 200
        exported = client.get("/api/memory/export")
        assert exported.status_code == 200
        assert [fact["id"] for fact in exported.json()["facts"]] == ["fact.1"]

        edited = client.patch("/api/memory/facts/fact.1", json={"content": "Prefers bullet points"})
        assert edited.status_code == 200
        assert edited.json()["facts"][0]["content"] == "Prefers bullet points"

        patched_category = client.patch("/api/memory/facts/fact.1", json={"category": "preference"})
        assert patched_category.status_code == 200
        assert patched_category.json()["facts"][0]["category"] == "preference"
        assert patched_category.json()["facts"][0]["content"] == "Prefers bullet points"

        confirmed = client.post("/api/memory/facts/fact.1/confirm")
        assert confirmed.status_code == 200
        assert confirmed.json()["facts"][0]["confirmationCount"] == 1

        deleted = client.delete("/api/memory/facts/fact.1")
        assert deleted.status_code == 200
        assert deleted.json()["facts"] == []

        after_export = client.get("/api/memory/export")
        assert after_export.status_code == 200
        assert after_export.json()["facts"] == []

        missing = client.delete("/api/memory/facts/fact.1")
        assert missing.status_code == 404
        assert missing.json()["detail"] == "Memory fact 'fact.1' not found."


def test_confirm_memory_fact_route_returns_501_for_noop_backend() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = NoopMemoryManager.from_config({})
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=manager):
        with TestClient(app) as client:
            response = client.post("/api/memory/facts/fact_edit/confirm")
    assert response.status_code == 501
    assert "confirm fact" in response.json()["detail"]
    assert "NoopMemoryManager" in response.json()["detail"]


def test_confirm_memory_fact_route_offloads_manager_call_from_event_loop() -> None:
    event_loop_thread = threading.get_ident()
    called_from: list[int] = []
    manager = MagicMock()

    def confirm_fact(fact_id: str, *, user_id: str) -> dict:
        called_from.append(threading.get_ident())
        return _sample_memory(
            facts=[
                {
                    "id": fact_id,
                    "content": "User prefers spaces",
                    "category": "preference",
                    "confidence": 0.8,
                    "createdAt": "2026-03-20T00:00:00Z",
                    "source": "manual",
                    "lastConfirmedAt": "2026-08-13T12:00:00Z",
                    "confirmationCount": 1,
                }
            ]
        )

    manager.confirm_fact.side_effect = confirm_fact
    request = SimpleNamespace()
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory._resolve_memory_user_id", return_value="user-1"),
    ):
        response = asyncio.run(call_unwrapped(memory.confirm_memory_fact_endpoint, "fact_edit", request))

    assert response.facts[0].confirmationCount == 1
    assert response.facts[0].lastConfirmedAt == "2026-08-13T12:00:00Z"
    assert called_from and called_from[0] != event_loop_thread


def test_scoped_confirm_does_not_cross_agent_bucket_with_same_fact_id(tmp_path) -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    shared_id = "fact_01HZZZZZZZZZZZZZZZZZZZZZZZ"
    agent_a = _sample_memory(
        facts=[
            {
                "id": shared_id,
                "content": "Agent A original",
                "category": "context",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    agent_b = _sample_memory(
        facts=[
            {
                "id": shared_id,
                "content": "Agent B original",
                "category": "context",
                "confidence": 0.8,
                "createdAt": "2026-03-20T00:00:00Z",
                "source": "manual",
            }
        ]
    )
    manager.import_memory(agent_a, user_id="alice", agent_name="agent-a")
    manager.import_memory(agent_b, user_id="alice", agent_name="agent-b")

    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post(f"/api/memory/facts/{shared_id}/confirm?agent_name=agent-a")

    assert response.status_code == 200
    confirmed_a = manager.get_memory(user_id="alice", agent_name="agent-a")["facts"][0]
    unchanged_b = manager.get_memory(user_id="alice", agent_name="agent-b")["facts"][0]
    assert confirmed_a["content"] == "Agent A original"
    assert confirmed_a["confirmationCount"] == 1
    assert confirmed_a["lastConfirmedAt"]
    assert "confirmationCount" not in unchanged_b
    assert "lastConfirmedAt" not in unchanged_b
    assert unchanged_b["content"] == "Agent B original"


# ── config / status ────────────────────────────────────────────────────────


def _get_config_route(route: str, config: MemoryConfig):
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = MagicMock()
    manager.get_memory.return_value = _sample_memory()
    with (
        patch("app.gateway.routers.memory.get_memory_config", return_value=config),
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        TestClient(app) as client,
    ):
        response = client.get(route)
    assert response.status_code == 200
    return response


@pytest.mark.parametrize(("route", "config_path"), [("/api/memory/config", ()), ("/api/memory/status", ("config",))])
def test_memory_config_routes_mask_resolved_backend_secrets(monkeypatch, route: str, config_path: tuple[str, ...]) -> None:
    """Loading resolves ``$VAR`` references, so backend keys reached these routes in plaintext."""
    monkeypatch.setenv("TEST_MEMORY_LLM_KEY", "sk-memory-llm-secret")
    monkeypatch.setenv("TEST_HONCHO_KEY", "hk-honcho-secret")
    raw = {
        "memory": {
            "enabled": True,
            "manager_class": "honcho",
            "backend_config": {
                "base_url": "https://honcho.example",
                "api_key": "$TEST_HONCHO_KEY",
                "model": {"provider": "openai", "model": "gpt-4o-mini", "api_key": "$TEST_MEMORY_LLM_KEY", "default_headers": {"Authorization": "Bearer header-secret"}},
                "peers": [{"name": "deerflow", "accessToken": "list-token-secret"}],
                "api_keys": {"prod": "plural-secret"},
                "credentials": {"client_id": "deerflow-client", "client_secret": "container-secret"},
            },
        }
    }
    config = MemoryConfig(**AppConfig.resolve_env_variables(raw)["memory"])

    response = _get_config_route(route, config)

    for secret in ("sk-memory-llm-secret", "hk-honcho-secret", "header-secret", "list-token-secret", "plural-secret", "container-secret"):
        assert secret not in response.text
    body = response.json()
    for key in config_path:
        body = body[key]
    assert body["backend_config"] == {
        "base_url": "https://honcho.example",
        "api_key": "***",
        "model": {"provider": "openai", "model": "gpt-4o-mini", "api_key": "***", "default_headers": {"Authorization": "***"}},
        "peers": [{"name": "deerflow", "accessToken": "***"}],
        # A secret-named container is masked whole: its keys can be arbitrary names.
        "api_keys": "***",
        "credentials": "***",
    }
    assert config.backend_config["model"]["api_key"] == "sk-memory-llm-secret", "the backend itself still gets the real key"


def test_memory_config_keeps_non_secret_and_unset_backend_values() -> None:
    backend_config = {
        "api_key_env": "OPENVIKING_API_KEY",
        "token_counting": "tiktoken",
        "max_injection_tokens": 2000,
        "guaranteed_token_budget": 500,
        "model": {"model": "gpt-4o-mini", "api_key": None, "base_url": ""},
        "password": "",
    }

    response = _get_config_route("/api/memory/config", MemoryConfig(enabled=True, backend_config=backend_config))

    assert response.json()["backend_config"] == backend_config


# ── bound-owner (internal caller) ──────────────────────────────────────────


def _internal_owner_request(owner_user_id: str) -> SimpleNamespace:
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE
    from deerflow.runtime.user_context import DEFAULT_USER_ID

    return SimpleNamespace(
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: owner_user_id},
        state=SimpleNamespace(user=SimpleNamespace(id=DEFAULT_USER_ID, system_role=INTERNAL_SYSTEM_ROLE)),
    )


def test_get_memory_honors_bound_owner_header() -> None:
    seen: dict[str, str] = {}

    def fake_get_memory(*, user_id: str) -> dict:
        seen["user_id"] = user_id
        return _sample_memory(facts=[{"id": "f", "content": "owner fact", "category": "context", "confidence": 0.9, "createdAt": "", "source": "owner"}])

    mock_mgr = MagicMock()
    mock_mgr.get_memory.side_effect = fake_get_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        response = asyncio.run(call_unwrapped(memory.get_memory, _internal_owner_request("owner-1")))
    assert seen["user_id"] == "owner-1"
    assert response.facts[0].content == "owner fact"


def test_get_memory_sanitizes_unsafe_owner_header() -> None:
    from deerflow.config.paths import make_safe_user_id

    raw_owner = "feishu|ou_AbC/123"
    seen: dict[str, str] = {}

    def fake_get_memory(*, user_id: str) -> dict:
        seen["user_id"] = user_id
        return _sample_memory()

    mock_mgr = MagicMock()
    mock_mgr.get_memory.side_effect = fake_get_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        asyncio.run(call_unwrapped(memory.get_memory, _internal_owner_request(raw_owner)))
    expected = make_safe_user_id(raw_owner)
    assert seen["user_id"] == expected
    assert seen["user_id"] != raw_owner


def test_get_memory_falls_back_to_effective_user_for_browser_requests() -> None:
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME

    seen: dict[str, str] = {}

    def fake_get_memory(*, user_id: str) -> dict:
        seen["user_id"] = user_id
        return _sample_memory()

    browser_request = SimpleNamespace(
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: "owner-1"},
        state=SimpleNamespace(user=SimpleNamespace(id="real-user", system_role="user")),
    )

    mock_mgr = MagicMock()
    mock_mgr.get_memory.side_effect = fake_get_memory
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        with patch("app.gateway.routers.memory.get_effective_user_id", return_value="real-user"):
            asyncio.run(call_unwrapped(memory.get_memory, browser_request))
    assert seen["user_id"] == "real-user"


def _browser_request_with_spoofed_owner_header() -> SimpleNamespace:
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME

    return SimpleNamespace(
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: "owner-1"},
        state=SimpleNamespace(user=SimpleNamespace(id="real-user", system_role="user")),
    )


def test_clear_memory_scopes_destructive_write_to_bound_owner() -> None:
    seen: dict[str, str] = {}

    def fake_clear(*, user_id: str) -> dict:
        seen["user_id"] = user_id
        return _sample_memory()

    mock_mgr = MagicMock()
    mock_mgr.clear_memory.side_effect = fake_clear
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        asyncio.run(call_unwrapped(memory.clear_memory, _internal_owner_request("owner-1")))
        assert seen["user_id"] == "owner-1"

        with patch("app.gateway.routers.memory.get_effective_user_id", return_value="real-user"):
            asyncio.run(call_unwrapped(memory.clear_memory, _browser_request_with_spoofed_owner_header()))
        assert seen["user_id"] == "real-user"


def test_import_memory_scopes_overwrite_to_bound_owner() -> None:
    seen: dict[str, str] = {}
    payload = memory.MemoryResponse(**_sample_memory())

    def fake_import(_data: dict, *, user_id: str) -> dict:
        seen["user_id"] = user_id
        return _sample_memory()

    mock_mgr = MagicMock()
    mock_mgr.import_memory.side_effect = fake_import
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=mock_mgr):
        asyncio.run(call_unwrapped(memory.import_memory, payload, _internal_owner_request("owner-1")))
        assert seen["user_id"] == "owner-1"

        with patch("app.gateway.routers.memory.get_effective_user_id", return_value="real-user"):
            asyncio.run(call_unwrapped(memory.import_memory, payload, _browser_request_with_spoofed_owner_header()))
        assert seen["user_id"] == "real-user"


# ── unsupported-backend 501s ────────────────────────────────────────────────
# A minimal backend (only add + get_context) inherits the tier-2/tier-3 default
# raise for get_memory / clear_memory / import_memory / reload_memory. Before
# the contract change these were @abstractmethod (every backend implemented
# them, so the endpoints could never raise); now the endpoints catch
# NotImplementedError -> 501 so an unsupported backend gets a clean "not
# supported" instead of a raw 500 (there is no global NotImplementedError
# handler, so an uncaught raise is a 500).


def _unsupported_manager() -> MagicMock:
    """Mock a minimal backend: read/manage ops raise NotImplementedError."""
    mock_mgr = MagicMock()
    mock_mgr.get_memory.side_effect = NotImplementedError("get_memory not supported")
    mock_mgr.clear_memory.side_effect = NotImplementedError("clear_memory not supported")
    mock_mgr.import_memory.side_effect = NotImplementedError("import_memory not supported")
    mock_mgr.reload_memory.side_effect = NotImplementedError("reload_memory not supported")
    mock_mgr.confirm_fact.side_effect = NotImplementedError("confirm_fact not supported")
    return mock_mgr


def test_get_memory_route_returns_501_for_unsupported_backend() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=_unsupported_manager()):
        with TestClient(app) as client:
            response = client.get("/api/memory")
    assert response.status_code == 501
    assert "not supported" in response.json()["detail"]


def test_export_memory_route_returns_501_for_unsupported_backend() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=_unsupported_manager()):
        with TestClient(app) as client:
            response = client.get("/api/memory/export")
    assert response.status_code == 501


def test_memory_status_route_returns_501_for_unsupported_backend() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    cfg = SimpleNamespace(
        enabled=True,
        mode="middleware",
        injection_enabled=True,
        shutdown_flush_timeout_seconds=30.0,
        manager_class="minimal",
        backend_config={},
    )
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=_unsupported_manager()),
        patch("app.gateway.routers.memory.get_memory_config", return_value=cfg),
    ):
        with TestClient(app) as client:
            response = client.get("/api/memory/status")
    assert response.status_code == 501


def test_clear_memory_route_returns_501_for_unsupported_backend() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=_unsupported_manager()):
        with TestClient(app) as client:
            response = client.delete("/api/memory")
    assert response.status_code == 501


def test_import_memory_route_returns_501_for_unsupported_backend() -> None:
    app = make_authed_test_app()
    app.include_router(memory.router)
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=_unsupported_manager()):
        with TestClient(app) as client:
            response = client.post("/api/memory/import", json=_sample_memory())
    assert response.status_code == 501


def test_reload_memory_route_returns_501_when_read_also_unsupported() -> None:
    """reload falls back to get_memory; if both raise (minimal backend), the
    fallback surfaces 501 instead of a raw 500 from the uncaught raise."""
    app = make_authed_test_app()
    app.include_router(memory.router)
    with patch("app.gateway.routers.memory.get_memory_manager", return_value=_unsupported_manager()):
        with TestClient(app) as client:
            response = client.post("/api/memory/reload")
    assert response.status_code == 501


def test_import_blank_fact_returns_400_without_replacing_saved_memory(tmp_path):
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    before = manager.import_memory(_sample_memory(facts=[{"id": "keep", "content": "Saved preference"}]), user_id="alice")
    payload = _sample_memory(facts=[{**before["facts"][0], "content": "   "}])
    app = make_authed_test_app()
    app.include_router(memory.router)
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post("/api/memory/import", json=payload)
    assert response.status_code == 400
    assert manager.get_memory(user_id="alice") == before


# ── Windows reserved agent names ────────────────────────────────────────────


@pytest.mark.parametrize("agent_name", ["NUL", "nul", "Nul", "CON", "COM1", "LPT9"])
def test_create_fact_rejects_windows_reserved_agent_name(tmp_path, agent_name):
    """An agent scope is a directory under ``agents/``, so a device name cannot be written.

    ``AGENT_NAME_PATTERN`` admits ``NUL``/``CON``/``COM1``. DeerMem resolves the
    scope to ``{storage}/users/{uid}/agents/{name}/facts`` and creates it on the
    first write; on Windows that path never appears and the write raises
    ``FileNotFoundError``, which the endpoint's ``OSError`` branch turned into
    ``500 Failed to create memory fact``. Reject the scope up front instead.
    """
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post("/api/memory/facts", params={"agent_name": agent_name}, json={"content": "hello"})

    assert response.status_code == 422
    assert not (tmp_path / "users" / "alice" / "agents").exists()


@pytest.mark.parametrize("agent_name", ["NUL", "CON"])
def test_import_rejects_windows_reserved_agent_name(tmp_path, agent_name):
    """The import path creates the same scope directory and needs the same guard."""
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    fact = {
        "id": "fact-reserved",
        "content": "Agent-scoped import",
        "category": "context",
        "confidence": 0.5,
        "createdAt": "2026-07-21T00:00:00Z",
        "source": "import",
    }
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.post("/api/memory/import", params={"agent_name": agent_name}, json=_sample_memory(facts=[fact]))

    assert response.status_code == 422
    assert not (tmp_path / "users" / "alice" / "agents").exists()


def test_read_routes_keep_working_for_windows_reserved_agent_name(tmp_path):
    """Reads must stay permissive so an older release's scope can still be drained.

    ``windows_incompatible_segment()`` applies when a name is created. Refusing a
    stored scope on read would leave the owner unable to export or clear it.
    """
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.get("/api/memory/export", params={"agent_name": "NUL"})

    assert response.status_code == 200


def test_clear_route_keeps_working_for_windows_reserved_agent_name(tmp_path):
    """Deletes must stay permissive so an older release's scope can still be cleared.

    ``windows_incompatible_segment()`` applies when a name is created, not when an
    existing scope is removed. A delete-only change set on a fresh scope writes
    nothing under ``agents/``, so a legacy reserved-name scope stored by an older
    Linux release remains clearable (200) rather than rejected with 422.
    """
    app = make_authed_test_app()
    app.include_router(memory.router)
    manager = DeerMem(backend_config={"storage_path": str(tmp_path)})
    with (
        patch("app.gateway.routers.memory.get_memory_manager", return_value=manager),
        patch("app.gateway.routers.memory.get_effective_user_id", return_value="alice"),
        TestClient(app) as client,
    ):
        response = client.delete("/api/memory", params={"agent_name": "NUL"})

    assert response.status_code == 200
    assert not (tmp_path / "users" / "alice" / "agents").exists()
