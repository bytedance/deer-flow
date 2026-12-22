import asyncio
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import empty_checkpoint, uuid6
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from langgraph.types import Overwrite

from app.gateway import services as gateway_services
from app.gateway.auth.models import User
from app.gateway.routers import thread_runs, threads
from deerflow.config.paths import Paths
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
from deerflow.persistence.projects import ProjectRepository
from deerflow.persistence.thread_meta import (
    THREAD_PINNED_METADATA_KEY,
    THREAD_PROJECT_METADATA_KEY,
    InvalidMetadataFilterError,
    ThreadMetaRepository,
    ThreadOwnershipConflictError,
)
from deerflow.persistence.thread_meta.memory import THREADS_NS, MemoryThreadMetaStore
from deerflow.runtime import ConflictError, RunManager, ThreadOperationKind
from deerflow.runtime.checkpoint_mode import CheckpointModeMismatchError, CheckpointModeReconfigurationError
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor, CheckpointStateRead
from deerflow.runtime.context_keys import CHECKPOINT_AGENT_NAME_METADATA_KEY
from deerflow.runtime.goal import build_goal_outcome, build_goal_state, write_thread_goal
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.sandbox.exceptions import SandboxCapacityExceededError
from deerflow.uploads.companions import companion_names, register_companion, resolve_companion
from deerflow.utils.file_outline import extract_outline_for_file

_ISO_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


class _PermissiveThreadMetaStore(MemoryThreadMetaStore):
    """Memory store that skips user-id filtering for router tests.

    Owner isolation is exercised separately in
    ``test_memory_thread_meta_isolation.py``. Router tests need to drive
    the FastAPI surface end-to-end with a single fixed app user, but the
    stub auth middleware in ``_router_auth_helpers`` stamps a fresh UUID
    on every request, so the production filtering would reject every
    pre-seeded record. Bypass that filter so the test can focus on the
    timestamp wire format.
    """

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

    async def search(self, **kwargs):
        return await super().search(**{**kwargs, "user_id": None})


class _ThreadTestRunManager(RunManager):
    def __init__(self):
        super().__init__()
        self.reservations: list[tuple[str, dict]] = []

    async def list_by_thread(self, _thread_id: str, *, user_id=None, limit: int = 100) -> list:
        return []

    @asynccontextmanager
    async def reserve_thread_operation(self, _thread_id: str, **_kwargs):
        self.reservations.append((_thread_id, _kwargs))
        async with super().reserve_thread_operation(_thread_id, **_kwargs) as reservation:
            yield reservation


def _build_thread_app() -> tuple[FastAPI, InMemoryStore, InMemorySaver]:
    """Build a stub-authed FastAPI app wired with an in-memory ThreadMetaStore.

    The thread_store on ``app.state`` is a permissive subclass of
    ``MemoryThreadMetaStore`` so tests can drive ``/api/threads``
    end-to-end and pre-seed legacy records via the underlying BaseStore.

    Returns ``(app, store, checkpointer)`` for direct seeding/inspection.
    """
    app = make_authed_test_app()
    store = InMemoryStore()
    checkpointer = InMemorySaver()
    app.state.store = store
    app.state.checkpointer = checkpointer
    app.state.run_manager = _ThreadTestRunManager()
    app.state.thread_store = _PermissiveThreadMetaStore(store)
    app.include_router(threads.router)
    return app, store, checkpointer


def test_thread_response_excludes_internal_incarnation() -> None:
    response = threads.ThreadResponse.model_validate(
        {
            "thread_id": "thread-with-incarnation",
            "incarnation": "a" * 32,
        }
    )

    assert "incarnation" not in response.model_dump()


def test_compact_rejects_run_owned_by_another_worker(monkeypatch) -> None:
    """The HTTP guard must consult the shared store, not only local run memory."""
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    app, _store, _checkpointer = _build_thread_app()
    run_store = MemoryRunStore()
    owner = RunManager(store=run_store, worker_id="worker-a")
    non_owner = RunManager(store=run_store, worker_id="worker-b")
    app.state.run_manager = non_owner
    monkeypatch.setattr(
        threads,
        "build_checkpoint_state_mutation_accessor",
        lambda *_args, **_kwargs: (SimpleNamespace(), None),
    )

    async def _seed_active_run() -> None:
        active = await owner.create_or_reject("thread-compact-race")
        await owner.set_status(active.run_id, RunStatus.running)

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "thread-compact-race"})
        assert created.status_code == 200, created.text
        client.portal.call(_seed_active_run)
        response = client.post("/api/threads/thread-compact-race/compact", json={"force": True})

    assert response.status_code == 409
    assert response.json()["detail"] == "Thread has a run in flight. Compact after the run finishes."


@pytest.mark.parametrize(
    ("method", "suffix", "payload"),
    [
        ("put", "/goal", {"objective": "ship safely"}),
        ("delete", "/goal", None),
        ("post", "/state", {"values": {"title": "must not write"}}),
    ],
)
def test_pending_approval_guard_uses_effective_checkpoint_access(monkeypatch, method, suffix, payload) -> None:
    app, _store, _checkpointer = _build_thread_app()
    thread_id = f"approval-accessor-{method}-{suffix.strip('/')}"
    accessor = SimpleNamespace()
    read_config = {"configurable": {"thread_id": thread_id}}
    guard = AsyncMock(side_effect=HTTPException(status_code=409, detail="approval_pending"))
    builder = AsyncMock(return_value=(accessor, read_config))
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", builder)

    with (
        patch("app.gateway.hitl_approval.reject_new_run_when_approval_pending", guard),
        TestClient(app) as client,
    ):
        assert client.post("/api/threads", json={"thread_id": thread_id}).status_code == 200
        response = client.request(method.upper(), f"/api/threads/{thread_id}{suffix}", json=payload)

    assert response.status_code == 409, response.text
    if suffix == "/state":
        assert guard.await_args.kwargs == {}
        builder.assert_not_awaited()
    else:
        assert guard.await_args.kwargs["accessor"] is accessor
        assert guard.await_args.kwargs["read_config"] is read_config


def test_compact_pending_approval_guard_uses_raw_checkpoint_signal(monkeypatch) -> None:
    app, _store, _checkpointer = _build_thread_app()
    thread_id = "approval-accessor-compact"
    accessor = SimpleNamespace()
    read_config = {"configurable": {"thread_id": thread_id}}
    guard = AsyncMock(side_effect=HTTPException(status_code=409, detail="approval_pending"))
    monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", lambda *_args, **_kwargs: (accessor, read_config))

    with (
        patch("app.gateway.hitl_approval.reject_new_run_when_approval_pending", guard),
        TestClient(app) as client,
    ):
        assert client.post("/api/threads", json={"thread_id": thread_id}).status_code == 200
        response = client.post(f"/api/threads/{thread_id}/compact", json={"force": True})

    assert response.status_code == 409, response.text
    assert guard.await_args.kwargs == {}


@pytest.mark.anyio
async def test_hitl_helpers_degrade_when_app_state_is_absent() -> None:
    from app.gateway.hitl_approval import find_pending_interrupts, has_waiting_for_input_run, mark_approval_answered

    request = SimpleNamespace()
    assert await has_waiting_for_input_run(request, "thread-1") is False
    assert await find_pending_interrupts(request, "thread-1") == {}
    await mark_approval_answered(request, "thread-1")


def test_update_state_rejects_run_owned_by_another_worker(monkeypatch) -> None:
    """All out-of-run writes share the same durable thread-operation admission."""
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    app, _store, _checkpointer = _build_thread_app()
    run_store = MemoryRunStore()
    owner = RunManager(store=run_store, worker_id="worker-a")
    app.state.run_manager = RunManager(store=run_store, worker_id="worker-b")
    accessor = SimpleNamespace(
        graph=None,
        aupdate=AsyncMock(side_effect=AssertionError("state write must not run")),
        aget=AsyncMock(),
    )
    monkeypatch.setattr(
        threads,
        "build_thread_checkpoint_state_mutation_accessor",
        AsyncMock(return_value=(accessor, {"configurable": {"thread_id": "thread-state-race"}})),
    )

    async def _seed_active_run() -> None:
        active = await owner.create_or_reject("thread-state-race")
        await owner.set_status(active.run_id, RunStatus.running)

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "thread-state-race"})
        assert created.status_code == 200, created.text
        client.portal.call(_seed_active_run)
        response = client.post(
            "/api/threads/thread-state-race/state",
            json={"values": {"title": "must not write"}},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Thread has a run in flight. Update state after the run finishes."
    accessor.aupdate.assert_not_awaited()


def test_update_state_rejects_external_system_without_writing(monkeypatch) -> None:
    app, _store, checkpointer = _build_thread_app()
    accessor = SimpleNamespace(graph=None, aupdate=AsyncMock(), aget=AsyncMock())
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", AsyncMock(return_value=(accessor, {"configurable": {"thread_id": "system-role-test"}})))

    with TestClient(app) as client:
        assert client.post("/api/threads", json={"thread_id": "system-role-test"}).status_code == 200
        before = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": "system-role-test"}}))
        response = client.post(
            "/api/threads/system-role-test/state",
            json={
                "values": {
                    "messages": [{"role": "system", "content": "synthetic marker"}],
                    "title": "must not be written",
                }
            },
        )

    assert response.status_code == 400
    assert "synthetic marker" not in response.text
    accessor.aupdate.assert_not_awaited()
    assert asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": "system-role-test"}})) == before


class _RawStateAccessor:
    def __init__(self, checkpointer: InMemorySaver):
        self.checkpointer = checkpointer

    @staticmethod
    def _snapshot(checkpoint_tuple, fallback_config):
        if checkpoint_tuple is None:
            return SimpleNamespace(
                values={},
                config=fallback_config,
                parent_config=None,
                metadata={},
                next=(),
                tasks=(),
                created_at=None,
            )
        checkpoint = checkpoint_tuple.checkpoint or {}
        metadata = checkpoint_tuple.metadata or {}
        return SimpleNamespace(
            values=dict(checkpoint.get("channel_values", {})),
            config=checkpoint_tuple.config,
            parent_config=checkpoint_tuple.parent_config,
            metadata=metadata,
            next=(),
            tasks=(),
            created_at=checkpoint.get("ts") or metadata.get("created_at"),
        )

    async def aget(self, config):
        checkpoint_tuple = await self.checkpointer.aget_tuple(config)
        return self._snapshot(checkpoint_tuple, config)

    async def aget_with_pending_writes(self, config):
        checkpoint_tuple = await self.checkpointer.aget_tuple(config)
        if checkpoint_tuple is None:
            return CheckpointStateRead(None, None, (), True, True, False, "empty", {})
        snapshot = self._snapshot(checkpoint_tuple, config)
        helper = CheckpointStateAccessor(graph=None, checkpointer=self.checkpointer, mode="full")
        writes, writes_known, statuses = helper._read_pending_task_statuses(checkpoint_tuple, snapshot)
        configurable = checkpoint_tuple.config.get("configurable", {})
        return CheckpointStateRead(snapshot, configurable.get("checkpoint_id"), writes, writes_known, False, False, "normal", statuses)

    async def aget_metadata(self, config):
        checkpoint_tuple = await self.checkpointer.aget_tuple(config)
        return dict(getattr(checkpoint_tuple, "metadata", {}) or {})

    async def ahistory(self, config, *, limit=None):
        snapshots = []
        async for checkpoint_tuple in self.checkpointer.alist(config, limit=limit):
            snapshots.append(self._snapshot(checkpoint_tuple, config))
        return snapshots

    async def aupdate(self, config, values, *, as_node=None):
        checkpoint_tuple = await self.checkpointer.aget_tuple(config)
        checkpoint = dict(checkpoint_tuple.checkpoint if checkpoint_tuple is not None else empty_checkpoint())
        channel_values = dict(checkpoint.get("channel_values", {}))
        channel_values.update({key: value.value if isinstance(value, Overwrite) else value for key, value in values.items()})
        checkpoint["channel_values"] = channel_values
        channel_versions = dict(checkpoint.get("channel_versions", {}))
        new_versions = {}
        for key in values:
            current_version = channel_versions.get(key)
            next_version = current_version + 1 if isinstance(current_version, int) else 1
            channel_versions[key] = next_version
            new_versions[key] = next_version
        checkpoint["channel_versions"] = channel_versions
        checkpoint["id"] = str(uuid6())
        metadata = dict(checkpoint_tuple.metadata if checkpoint_tuple is not None else {})
        metadata.update(
            {
                "source": "update",
                "step": metadata.get("step", -1) + 1,
                "writes": {as_node: values},
            }
        )
        write_config = {
            "configurable": {
                "thread_id": config["configurable"]["thread_id"],
                "checkpoint_ns": config["configurable"].get("checkpoint_ns", ""),
            }
        }
        return await self.checkpointer.aput(write_config, checkpoint, metadata, new_versions)


class _RecordingSandboxProvider:
    """Stands in for the configured provider in thread deletion."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str | None]] = []
        self.on_call = None

    def delete_thread_storage(self, thread_id: str, *, user_id: str | None) -> None:
        self.calls.append((thread_id, user_id))
        if self.on_call is not None:
            self.on_call()
        if self.error is not None:
            raise self.error


@pytest.fixture(autouse=True)
def sandbox_provider(monkeypatch):
    provider = _RecordingSandboxProvider()
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_initialized_sandbox_provider", lambda: provider)
    return provider


@pytest.fixture(autouse=True)
def _patch_checkpoint_state_builder(monkeypatch):
    def _builder(request, *, thread_id, assistant_id=None, checkpoint_id=None):
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        if checkpoint_id is not None:
            config["configurable"]["checkpoint_id"] = checkpoint_id
        return _RawStateAccessor(request.app.state.checkpointer), config

    def _mutation_builder(request, *, thread_id, as_node, checkpoint_id=None, state_schema=None):
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        if checkpoint_id is not None:
            config["configurable"]["checkpoint_id"] = checkpoint_id
        return _RawStateAccessor(request.app.state.checkpointer), config

    async def _read_boundary(request, *, thread_id, checkpoint_id=None):
        return _builder(request, thread_id=thread_id, checkpoint_id=checkpoint_id)

    async def _mutation_boundary(request, *, thread_id, as_node, checkpoint_id=None):
        return _mutation_builder(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id)

    async def _abuild(request, *, thread_id, assistant_id=None, checkpoint_id=None):
        return _builder(request, thread_id=thread_id, assistant_id=assistant_id, checkpoint_id=checkpoint_id)

    monkeypatch.setattr(threads, "abuild_checkpoint_state_accessor", _abuild)
    monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", _mutation_builder)
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", _read_boundary)
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", _mutation_boundary)
    monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", _read_boundary)


class _FakeStateAccessor:
    def __init__(self, snapshot: SimpleNamespace, *, pending_writes=(), task_statuses=None, pending_writes_known=True):
        self.snapshot = snapshot
        self.pending_writes = tuple(pending_writes)
        self.task_statuses = task_statuses or {}
        self.pending_writes_known = pending_writes_known

    async def aget(self, config):
        return self.snapshot

    async def aget_with_pending_writes(self, config):
        configurable = self.snapshot.config.get("configurable", {})
        return CheckpointStateRead(
            self.snapshot,
            configurable.get("checkpoint_id"),
            self.pending_writes,
            self.pending_writes_known,
            getattr(self.snapshot, "tasks_known", True),
            True,
            "normal",
            self.task_statuses,
        )

    async def ahistory(self, config, *, limit=None):
        return [self.snapshot][:limit]


def _materialized_snapshot() -> SimpleNamespace:
    return SimpleNamespace(
        values={
            "messages": [
                HumanMessage(id="h1", content="question"),
                AIMessage(id="a1", content="answer"),
            ]
        },
        config={
            "configurable": {
                "thread_id": "thread-1",
                "checkpoint_ns": "",
                "checkpoint_id": "ckpt-2",
            }
        },
        parent_config={"configurable": {"checkpoint_id": "ckpt-1"}},
        metadata={"step": 2},
        next=(),
        tasks=(),
        created_at=None,
    )


async def _write_checkpoint(
    checkpointer: InMemorySaver,
    thread_id: str,
    checkpoint_id: str,
    messages: list[object],
    *,
    step: int,
    metadata: dict | None = None,
    parent_config: dict | None = None,
) -> dict:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = checkpoint_id
    checkpoint["channel_values"] = {"messages": messages}
    checkpoint["channel_versions"] = {"messages": step}
    checkpoint_metadata = {
        "step": step,
        "source": "loop",
        "writes": {"test": {"messages": messages}},
        "parents": {},
        "created_at": f"2026-07-05T00:00:0{step}+00:00",
    }
    checkpoint_metadata.update(metadata or {})
    return await checkpointer.aput(
        parent_config or {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint,
        checkpoint_metadata,
        {"messages": step},
    )


def test_delete_thread_data_removes_thread_directory(tmp_path):
    paths = Paths(tmp_path)
    thread_dir = paths.thread_dir("thread-cleanup")
    workspace = paths.sandbox_work_dir("thread-cleanup")
    uploads = paths.sandbox_uploads_dir("thread-cleanup")
    outputs = paths.sandbox_outputs_dir("thread-cleanup")

    for directory in [workspace, uploads, outputs]:
        directory.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("hello", encoding="utf-8")
    (uploads / "report.pdf").write_bytes(b"pdf")
    (outputs / "result.json").write_text("{}", encoding="utf-8")

    assert thread_dir.exists()

    response = threads._delete_thread_data("thread-cleanup", paths=paths)

    assert response.success is True
    assert not thread_dir.exists()


def test_delete_thread_data_is_idempotent_for_missing_directory(tmp_path):
    paths = Paths(tmp_path)

    response = threads._delete_thread_data("missing-thread", paths=paths)

    assert response.success is True
    assert not paths.thread_dir("missing-thread").exists()


def test_delete_thread_data_rejects_invalid_thread_id(tmp_path):
    paths = Paths(tmp_path)

    with pytest.raises(HTTPException) as exc_info:
        threads._delete_thread_data("../escape", paths=paths)

    assert exc_info.value.status_code == 422
    assert "Invalid thread_id" in exc_info.value.detail


def test_delete_thread_route_cleans_thread_directory(tmp_path):
    paths = Paths(tmp_path)
    owner = User(email="thread-owner@example.com", password_hash="x")
    user_id = str(owner.id)
    thread_dir = paths.thread_dir("thread-route", user_id=user_id)
    paths.sandbox_work_dir("thread-route", user_id=user_id).mkdir(parents=True, exist_ok=True)
    (paths.sandbox_work_dir("thread-route", user_id=user_id) / "notes.txt").write_text("hello", encoding="utf-8")

    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-route")

    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "Deleted local thread data for thread-route"}
    assert not thread_dir.exists()


def _delete_thread_route_setup(tmp_path):
    paths = Paths(tmp_path)
    owner = User(email="thread-owner@example.com", password_hash="x")
    user_id = str(owner.id)
    work_dir = paths.sandbox_work_dir("thread-route", user_id=user_id)
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "notes.txt").write_text("hello", encoding="utf-8")
    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)
    return paths, user_id, app


def test_delete_thread_route_does_not_start_a_provider_without_retained_storage(tmp_path, monkeypatch):
    paths, user_id, app = _delete_thread_route_setup(tmp_path)
    start_provider = MagicMock(side_effect=FileNotFoundError("No sandbox config on disk"))
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_initialized_sandbox_provider", lambda: None)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", start_provider)
    with patch("app.gateway.routers.threads.get_paths", return_value=paths), TestClient(app) as client:
        response = client.delete("/api/threads/thread-route")

    assert response.status_code == 200, response.text
    assert not paths.thread_dir("thread-route", user_id=user_id).exists()
    start_provider.assert_not_called()


@pytest.mark.parametrize("cold_start", [False, True])
def test_delete_thread_route_deletes_sandbox_files_before_local_data(tmp_path, sandbox_provider, monkeypatch, cold_start):
    paths, user_id, app = _delete_thread_route_setup(tmp_path)
    thread_dir = paths.thread_dir("thread-route", user_id=user_id)
    local_data_at_call: list[bool] = []
    sandbox_provider.on_call = lambda: local_data_at_call.append(thread_dir.exists())
    if cold_start:
        from deerflow.config.app_config import AppConfig, peek_current_app_config

        config = AppConfig.model_validate({"sandbox": {"use": "deerflow.community.opensandbox:OpenSandboxProvider", "thread_workspace": {"size": "2Gi"}}})
        app.state.thread_workspace_config = config

        def initialize_provider():
            assert peek_current_app_config() is config
            return sandbox_provider

        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_initialized_sandbox_provider", lambda: None)
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", initialize_provider)

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-route")

    assert response.status_code == 200
    assert sandbox_provider.calls == [("thread-route", user_id)]
    assert local_data_at_call == [True]
    assert not thread_dir.exists()


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RuntimeError("remote unreachable"), 500),
        (SandboxCapacityExceededError(), 503),
    ],
)
def test_delete_thread_route_keeps_the_thread_when_sandbox_files_remain(tmp_path, sandbox_provider, error, status):
    paths, user_id, app = _delete_thread_route_setup(tmp_path)
    sandbox_provider.error = error

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-route")

    assert response.status_code == status
    # Nothing was deleted, so the user can retry.
    assert (paths.sandbox_work_dir("thread-route", user_id=user_id) / "notes.txt").read_text(encoding="utf-8") == "hello"


def test_delete_thread_route_closes_browser_session(tmp_path):
    """Deleting a thread tears down its live browser session so a later caller
    who reuses the id cannot inherit the retained page/cookies."""
    paths = Paths(tmp_path)

    app = make_authed_test_app()
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)

    manager = SimpleNamespace(close_session=AsyncMock(return_value=True))
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch(
            "deerflow.community.browser_automation.get_browser_session_manager",
            return_value=manager,
        ),
    ):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-browser")

    assert response.status_code == 200
    manager.close_session.assert_awaited_once_with("thread-browser")


def test_delete_thread_route_closes_computer_sessions(tmp_path):
    """Deleting a thread tears down its process-local Computer Use sessions across all incarnations."""
    paths = Paths(tmp_path)
    owner = User(email="computer-owner@example.com", password_hash="x")

    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)

    manager = SimpleNamespace(close_thread=AsyncMock(return_value=1))
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("deerflow.computer.get_computer_session_manager", return_value=manager),
    ):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-computer")

    assert response.status_code == 200
    manager.close_thread.assert_awaited_once_with(
        user_id=str(owner.id),
        thread_id="thread-computer",
    )


def test_delete_thread_route_isolates_failing_computer_cleanup(tmp_path):
    """A failing Computer Use teardown stays best-effort and never turns thread deletion into 500."""
    paths = Paths(tmp_path)

    app = make_authed_test_app()
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)

    manager = SimpleNamespace(close_thread=AsyncMock(side_effect=RuntimeError("simulated computer teardown failure")))
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("deerflow.computer.get_computer_session_manager", return_value=manager),
    ):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-computer-fail")

    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "Deleted local thread data for thread-computer-fail"}
    manager.close_thread.assert_awaited_once()


def test_delete_thread_route_closes_mcp_sessions(tmp_path):
    """Deleting a thread tears down its persistent MCP sessions so a later
    caller who reuses the id gets fresh MCP server state instead of a retained
    session (and its leaked owner task plus subprocess) — the same invariant the
    browser-session cleanup above guards (#5188)."""
    paths = Paths(tmp_path)
    owner = User(email="mcp-owner@example.com", password_hash="x")

    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)

    pool = SimpleNamespace(close_thread_scope=AsyncMock(return_value=None))
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
    ):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-mcp")

    assert response.status_code == 200
    pool.close_thread_scope.assert_awaited_once_with(
        user_id=str(owner.id),
        thread_id="thread-mcp",
    )


def test_delete_thread_route_isolates_failing_mcp_cleanup(tmp_path):
    """A failing MCP teardown must stay best-effort like every other cleanup step.

    The delete has already removed the thread's filesystem data, checkpoints and
    metadata by the time MCP sessions are closed, so an exception here must not
    turn a successful deletion into a 500.
    """
    paths = Paths(tmp_path)

    app = make_authed_test_app()
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)

    pool = SimpleNamespace(close_thread_scope=AsyncMock(side_effect=RuntimeError("simulated MCP teardown failure")))
    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("deerflow.mcp.session_pool.get_session_pool", return_value=pool),
    ):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-mcp-fail")

    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "Deleted local thread data for thread-mcp-fail"}
    pool.close_thread_scope.assert_awaited_once()


def _persistence_cleanup_app(tmp_path, *, run_store, event_store, feedback_repo):
    app = make_authed_test_app()
    app.state.run_manager = _ThreadTestRunManager()
    app.state.run_store = run_store
    app.state.run_event_store = event_store
    app.state.feedback_repo = feedback_repo
    app.include_router(threads.router)
    return app


def test_delete_thread_evicts_this_workers_in_memory_run_registry(tmp_path):
    """Deleting a thread must drop the runs this worker still holds in memory.

    ``RunStore.delete_by_thread`` removes the durable rows, but ``RunManager``
    keeps its own process-local copies and answers ``get()`` / ``list_by_thread()``
    from them before consulting the store. Without an eviction the deleted
    thread's runs — including ``kwargs`` with the user's prompt — stay readable
    through ``GET /api/threads/{id}/runs`` until the Gateway restarts, while the
    thread itself already answers 404.
    """
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    paths = Paths(tmp_path)
    run_store = MemoryRunStore()
    run_manager = RunManager(store=run_store)

    async def _seed() -> str:
        record = await run_manager.create_or_reject("thread-runs-gone")
        await run_manager.set_status(record.run_id, RunStatus.success)
        return record.run_id

    run_id = asyncio.run(_seed())
    assert asyncio.run(run_manager.get(run_id)) is not None

    event_store = MagicMock()
    event_store.delete_by_thread = AsyncMock(return_value=1)
    feedback_repo = MagicMock()
    feedback_repo.delete_by_thread = AsyncMock(return_value=0)

    app = make_authed_test_app()
    app.state.run_manager = run_manager
    app.state.run_store = run_store
    app.state.run_event_store = event_store
    app.state.feedback_repo = feedback_repo
    app.include_router(threads.router)

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-runs-gone")

    assert response.status_code == 200, response.text
    # The durable row is gone, so the in-memory copy is the only remaining
    # answer — and it must be gone too.
    assert asyncio.run(run_store.list_by_thread("thread-runs-gone", user_id=None)) == []
    assert asyncio.run(run_manager.get(run_id)) is None
    assert asyncio.run(run_manager.list_by_thread("thread-runs-gone", user_id=None)) == []
    assert "thread-runs-gone" not in run_manager._runs_by_thread


def test_deleted_thread_runs_are_no_longer_readable_over_http(tmp_path):
    """The reported sequence: delete 200 → runs list ``[]`` → single run 404."""
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    paths = Paths(tmp_path)
    run_store = MemoryRunStore()
    run_manager = RunManager(store=run_store)

    async def _seed() -> str:
        record = await run_manager.create_or_reject("thread-http-gone", kwargs={"input": {"messages": [{"role": "user", "content": "probe-marker-1"}]}})
        await run_manager.set_status(record.run_id, RunStatus.success)
        return record.run_id

    run_id = asyncio.run(_seed())

    event_store = MagicMock()
    event_store.delete_by_thread = AsyncMock(return_value=1)
    feedback_repo = MagicMock()
    feedback_repo.delete_by_thread = AsyncMock(return_value=0)

    app = make_authed_test_app()
    app.state.run_manager = run_manager
    app.state.run_store = run_store
    app.state.run_event_store = event_store
    app.state.feedback_repo = feedback_repo
    app.include_router(threads.router)
    app.include_router(thread_runs.router)

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            before = client.get("/api/threads/thread-http-gone/runs")
            assert before.status_code == 200, before.text
            assert [row["run_id"] for row in before.json()] == [run_id]

            deleted = client.delete("/api/threads/thread-http-gone")
            assert deleted.status_code == 200, deleted.text

            listing = client.get("/api/threads/thread-http-gone/runs")
            single = client.get(f"/api/threads/thread-http-gone/runs/{run_id}")

    assert listing.status_code == 200, listing.text
    assert listing.json() == []
    assert single.status_code == 404, single.text


def test_delete_thread_route_cleans_persisted_records(tmp_path):
    """run_events, historical runs and feedback are cleaned under the reservation."""
    from deerflow.runtime.user_context import get_effective_user_id

    paths = Paths(tmp_path)
    user_id = get_effective_user_id()
    run_store = MagicMock()
    run_store.delete_by_thread = AsyncMock(return_value=2)
    event_store = MagicMock()
    event_store.delete_by_thread = AsyncMock(return_value=4)
    feedback_repo = MagicMock()
    feedback_repo.delete_by_thread = AsyncMock(return_value=1)

    app = _persistence_cleanup_app(
        tmp_path,
        run_store=run_store,
        event_store=event_store,
        feedback_repo=feedback_repo,
    )

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-cleanup")

    assert response.status_code == 200
    run_store.delete_by_thread.assert_awaited_once_with("thread-cleanup", user_id=user_id)
    event_store.delete_by_thread.assert_awaited_once_with("thread-cleanup", user_id=user_id)
    feedback_repo.delete_by_thread.assert_awaited_once_with("thread-cleanup", user_id=user_id)


def test_delete_thread_route_isolates_failing_persistence_cleanup(tmp_path):
    """One failing store must not stop the remaining cleanup attempts."""
    paths = Paths(tmp_path)
    run_store = MagicMock()
    run_store.delete_by_thread = AsyncMock(side_effect=RuntimeError("simulated cleanup failure"))
    event_store = MagicMock()
    event_store.delete_by_thread = AsyncMock(return_value=4)
    feedback_repo = MagicMock()
    feedback_repo.delete_by_thread = AsyncMock(return_value=1)

    app = _persistence_cleanup_app(
        tmp_path,
        run_store=run_store,
        event_store=event_store,
        feedback_repo=feedback_repo,
    )

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-cleanup")

    assert response.status_code == 200
    event_store.delete_by_thread.assert_awaited_once()
    feedback_repo.delete_by_thread.assert_awaited_once()


def test_delete_thread_route_tolerates_store_without_bulk_cleanup(tmp_path):
    """Third-party RunStore implementations without the capability stay usable."""
    paths = Paths(tmp_path)
    run_store = SimpleNamespace()  # no delete_by_thread attribute
    event_store = MagicMock()
    event_store.delete_by_thread = AsyncMock(return_value=0)
    feedback_repo = MagicMock()
    feedback_repo.delete_by_thread = AsyncMock(return_value=0)

    app = _persistence_cleanup_app(
        tmp_path,
        run_store=run_store,
        event_store=event_store,
        feedback_repo=feedback_repo,
    )

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-cleanup")

    assert response.status_code == 200
    event_store.delete_by_thread.assert_awaited_once()


class _LegacyRunEventStore:
    """Event store still on the pre-owner-scope delete contract.

    ``RunEventStore`` is an ABC, but Python never validates override signatures,
    so this store satisfies it while rejecting the new ``user_id`` keyword.
    """

    def __init__(self) -> None:
        self.deleted_threads: list[str] = []

    async def delete_by_thread(self, thread_id: str) -> int:
        self.deleted_threads.append(thread_id)
        return 1


def test_delete_thread_route_supports_legacy_event_store_delete_signature(tmp_path):
    """A legacy event store still deletes; the owner kwarg is only passed when accepted."""
    paths = Paths(tmp_path)
    event_store = _LegacyRunEventStore()

    app = _persistence_cleanup_app(
        tmp_path,
        run_store=SimpleNamespace(),
        event_store=event_store,
        feedback_repo=None,
    )

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/thread-cleanup")

    assert response.status_code == 200
    assert event_store.deleted_threads == ["thread-cleanup"]


def test_delete_thread_route_rejects_invalid_thread_id(tmp_path):
    paths = Paths(tmp_path)

    app = make_authed_test_app()
    app.include_router(threads.router)

    with patch("app.gateway.routers.threads.get_paths", return_value=paths):
        with TestClient(app) as client:
            response = client.delete("/api/threads/../escape")

    assert response.status_code == 404


def test_delete_thread_route_cleans_legacy_metadata_without_resolving_unsafe_path():
    app, store, _checkpointer = _build_thread_app()
    legacy_thread_id = "legacy.thread"

    asyncio.run(
        store.aput(
            THREADS_NS,
            legacy_thread_id,
            {
                "thread_id": legacy_thread_id,
                "status": "idle",
                "created_at": "",
                "updated_at": "",
                "metadata": {},
            },
        )
    )

    with (
        patch(
            "app.gateway.routers.threads._delete_thread_data",
            side_effect=AssertionError("legacy thread ID must not reach filesystem cleanup"),
        ),
        TestClient(app) as client,
    ):
        response = client.delete(f"/api/threads/{legacy_thread_id}")

    assert response.status_code == 200
    assert "Skipped local data cleanup" in response.json()["message"]
    assert asyncio.run(store.aget(THREADS_NS, legacy_thread_id)) is None


def test_delete_thread_route_reserves_exclusive_thread_operation():
    app, store, _checkpointer = _build_thread_app()
    asyncio.run(
        store.aput(
            THREADS_NS,
            "thread-delete-reservation",
            {
                "thread_id": "thread-delete-reservation",
                "status": "idle",
                "created_at": "",
                "updated_at": "",
                "metadata": {},
            },
        )
    )

    with TestClient(app) as client:
        response = client.delete("/api/threads/thread-delete-reservation")

    assert response.status_code == 200
    assert len(app.state.run_manager.reservations) == 1
    reserved_user_id = app.state.run_manager.reservations[0][1]["user_id"]
    assert app.state.run_manager.reservations == [
        (
            "thread-delete-reservation",
            {
                "kind": ThreadOperationKind.delete,
                "user_id": reserved_user_id,
            },
        )
    ]
    assert reserved_user_id is not None


def test_delete_thread_route_rejects_active_thread_operation_without_deleting_metadata():
    class RejectingRunManager(_ThreadTestRunManager):
        @asynccontextmanager
        async def reserve_thread_operation(self, _thread_id: str, **_kwargs):
            raise ConflictError("Thread already has active work")
            yield  # pragma: no cover - required by asynccontextmanager

    app, store, _checkpointer = _build_thread_app()
    app.state.run_manager = RejectingRunManager()
    asyncio.run(
        store.aput(
            THREADS_NS,
            "thread-active-delete",
            {
                "thread_id": "thread-active-delete",
                "status": "idle",
                "created_at": "",
                "updated_at": "",
                "metadata": {},
            },
        )
    )

    with TestClient(app) as client:
        response = client.delete("/api/threads/thread-active-delete")

    assert response.status_code == 409
    assert asyncio.run(store.aget(THREADS_NS, "thread-active-delete")) is not None


def test_delete_thread_route_holds_reservation_until_cancelled_removal_finishes(tmp_path):
    """A cancelled delete must not release its reservation mid-rmtree.

    The removal runs on a file-IO worker. Cancelling the request abandons the
    await, not the worker, so a bare await would let ``reserve_thread_operation``
    exit -- and admit a new run on the thread -- while its files are still
    being deleted. The stalled removal below makes that window observable.
    """
    events: list[str] = []
    removal_started = threading.Event()
    release_removal = threading.Event()

    class RecordingRunManager(_ThreadTestRunManager):
        @asynccontextmanager
        async def reserve_thread_operation(self, _thread_id: str, **_kwargs):
            try:
                yield
            finally:
                events.append("reservation released")

    def stalled_delete_thread_dir(_thread_id, *, user_id=None):
        removal_started.set()
        release_removal.wait(timeout=5)
        events.append("removal finished")

    paths = Paths(tmp_path)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(run_manager=RecordingRunManager(), checkpointer=None)))

    async def scenario() -> None:
        task = asyncio.create_task(threads.delete_thread_data.__wrapped__("thread-cancelled-delete", request))
        assert await asyncio.to_thread(removal_started.wait, 5)
        task.cancel()
        await asyncio.sleep(0.05)
        # Cancellation is deferred while the removal is still running.
        assert not task.done()
        assert events == []
        release_removal.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch.object(paths, "delete_thread_dir", side_effect=stalled_delete_thread_dir),
    ):
        asyncio.run(scenario())

    assert events == ["removal finished", "reservation released"]


def test_branch_thread_route_rejects_concurrent_source_operation_without_creating_child():
    class RejectingRunManager(_ThreadTestRunManager):
        @asynccontextmanager
        async def reserve_thread_operation(self, _thread_id: str, **_kwargs):
            raise ConflictError("Thread already has active work")
            yield  # pragma: no cover - required by asynccontextmanager

    app, store, _checkpointer = _build_thread_app()
    app.state.run_manager = RejectingRunManager()
    asyncio.run(
        store.aput(
            THREADS_NS,
            "thread-active-branch",
            {
                "thread_id": "thread-active-branch",
                "user_id": None,
                "status": "idle",
                "created_at": "",
                "updated_at": "",
                "metadata": {},
            },
        )
    )

    with TestClient(app) as client:
        response = client.post(
            "/api/threads/thread-active-branch/branches",
            json={"message_id": "ai-1", "message_ids": ["ai-1"]},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Thread has work in flight. Branch it after the work finishes."
    children = asyncio.run(app.state.thread_store.search(metadata={"branch_parent_thread_id": "thread-active-branch"}, user_id=None))
    assert children == []


def test_legacy_thread_metadata_mutation_is_rejected():
    app, store, _checkpointer = _build_thread_app()
    legacy_thread_id = "legacy.thread"

    asyncio.run(
        store.aput(
            THREADS_NS,
            legacy_thread_id,
            {
                "thread_id": legacy_thread_id,
                "status": "idle",
                "created_at": "",
                "updated_at": "",
                "metadata": {"original": True},
            },
        )
    )

    with TestClient(app) as client:
        response = client.patch(
            f"/api/threads/{legacy_thread_id}",
            json={"metadata": {"mutated": True}},
        )

    assert response.status_code == 422
    record = asyncio.run(store.aget(THREADS_NS, legacy_thread_id))
    assert record is not None
    assert record.value["metadata"] == {"original": True}


def test_delete_thread_data_returns_generic_500_error(tmp_path):
    paths = Paths(tmp_path)

    with (
        patch.object(paths, "delete_thread_dir", side_effect=OSError("/secret/path")),
        patch.object(threads.logger, "exception") as log_exception,
    ):
        with pytest.raises(HTTPException) as exc_info:
            threads._delete_thread_data("thread-cleanup", paths=paths)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to delete local thread data."
    assert "/secret/path" not in exc_info.value.detail
    log_exception.assert_called_once_with("Failed to delete thread data for %s", "thread-cleanup")


# ── Server-reserved metadata key stripping ──────────────────────────────────


def test_strip_reserved_metadata_removes_user_id():
    """Client-supplied user_id is dropped to prevent reflection attacks."""
    out = threads._strip_reserved_metadata({"user_id": "victim-id", "title": "ok"})
    assert out == {"title": "ok"}


def test_strip_reserved_metadata_passes_through_safe_keys():
    """Non-reserved keys are preserved verbatim."""
    md = {"title": "ok", "tags": ["a", "b"], "custom": {"x": 1}}
    assert threads._strip_reserved_metadata(md) == md


def test_strip_reserved_metadata_empty_input():
    """Empty / None metadata returns same object — no crash."""
    assert threads._strip_reserved_metadata({}) == {}


def test_strip_reserved_metadata_strips_all_reserved_keys():
    out = threads._strip_reserved_metadata({"user_id": "x", "keep": "me"})
    assert out == {"keep": "me"}


# ---------------------------------------------------------------------------
# ISO 8601 timestamp contract (issue #2594)
# ---------------------------------------------------------------------------
#
# Threads endpoints document ``created_at`` / ``updated_at`` as ISO
# timestamps and that is the format LangGraph Platform uses
# (``langgraph_sdk.schema.Thread.created_at: datetime`` JSON-encodes to
# ISO 8601). The tests below pin that contract end-to-end and also
# exercise the ``coerce_iso`` healing path for legacy unix-timestamp
# records written by older Gateway versions.


def test_create_thread_returns_iso_timestamps() -> None:
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"metadata": {}})

    assert response.status_code == 200, response.text
    body = response.json()
    assert _ISO_TIMESTAMP_RE.match(body["created_at"]), body["created_at"]
    assert _ISO_TIMESTAMP_RE.match(body["updated_at"]), body["updated_at"]
    assert body["created_at"] == body["updated_at"]


@pytest.mark.parametrize(
    "thread_id",
    ["", "thread.with.dot", "../escape", "x" * 65],
)
def test_create_thread_rejects_invalid_explicit_thread_id_before_persistence(thread_id: str) -> None:
    app, store, checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"thread_id": thread_id})

    assert response.status_code == 422
    assert asyncio.run(store.asearch(THREADS_NS)) == []
    assert not checkpointer.storage


def test_create_thread_preserves_valid_explicit_thread_id() -> None:
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"thread_id": "caller_thread-1"})

    assert response.status_code == 200
    assert response.json()["thread_id"] == "caller_thread-1"


def test_create_thread_returns_existing_when_insert_loses_race() -> None:
    """A concurrent create that loses the INSERT race stays idempotent.

    The idempotency ``get`` check and the ``create`` INSERT are not atomic:
    a competing request for the same ``thread_id`` can commit in between, and
    the SQL-backed store then rejects ours on the duplicate primary key. The
    endpoint documents idempotency ("returns the existing record when
    ``thread_id`` already exists"), so it must surface the now-present row
    rather than turning the integrity error into an HTTP 500.
    """
    from sqlalchemy.exc import IntegrityError

    app, store, _checkpointer = _build_thread_app()

    class _RacingThreadMetaStore(_PermissiveThreadMetaStore):
        """First create loses the race: the row is committed by a competing
        request, then our INSERT fails with an integrity violation."""

        def __init__(self, backing):
            super().__init__(backing)
            self._raised = False

        async def create(self, thread_id, *, assistant_id=None, user_id=None, display_name=None, metadata=None, project_id=None):  # type: ignore[override]
            if not self._raised:
                self._raised = True
                await super().create(
                    thread_id,
                    assistant_id=assistant_id,
                    user_id=user_id,
                    display_name=display_name,
                    metadata=metadata,
                    project_id=project_id,
                )
                raise IntegrityError(
                    "INSERT INTO threads_meta",
                    {},
                    Exception("UNIQUE constraint failed: threads_meta.thread_id"),
                )
            return await super().create(
                thread_id,
                assistant_id=assistant_id,
                user_id=user_id,
                display_name=display_name,
                metadata=metadata,
                project_id=project_id,
            )

    app.state.thread_store = _RacingThreadMetaStore(store)

    with TestClient(app) as client:
        response = client.post(
            "/api/threads",
            json={"thread_id": "race-thread", "metadata": {"k": "v"}},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["thread_id"] == "race-thread"
    assert body["metadata"] == {"k": "v"}


def test_insert_race_recovery_claims_unscoped_row_for_trusted_owner() -> None:
    """The insert-race recovery mirrors the fast path's owner reconciliation.

    When a competing request commits a legacy unscoped (``user_id=None``) row
    between our idempotency read and our insert, and our insert then loses the
    duplicate-key race, a trusted internal owner must still claim the row rather
    than return it unowned — otherwise ownership of the same thread would depend
    on whether the fast path or the recovery path resolved it.
    """
    import asyncio

    from sqlalchemy.exc import IntegrityError

    from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE

    store = InMemoryStore()
    checkpointer = InMemorySaver()

    class _RacingOwnerStore(MemoryThreadMetaStore):
        """Our insert loses to a competing create that already wrote an
        unscoped row, exactly the interleaving the recovery path exists for."""

        async def create(self, thread_id, *, assistant_id=None, user_id=None, display_name=None, metadata=None, project_id=None):  # type: ignore[override]
            # The competing request commits its (owner-less) row here, then our
            # insert loses the primary-key race.
            await super().create(thread_id, user_id=None, metadata=metadata, project_id=project_id)
            raise IntegrityError(
                "INSERT INTO threads_meta",
                {},
                Exception("UNIQUE constraint failed: threads_meta.thread_id"),
            )

    thread_store = _RacingOwnerStore(store)
    request = SimpleNamespace(
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: "owner-1"},
        # Realistic internal-auth fields: the create_thread permission wrapper
        # authenticates these direct calls, and get_current_user_from_request
        # honors state.user only when auth_source marks a trusted origin.
        cookies={},
        state=SimpleNamespace(
            user=SimpleNamespace(id="default", system_role=INTERNAL_SYSTEM_ROLE),
            auth_source=AUTH_SOURCE_INTERNAL,
        ),
        app=SimpleNamespace(state=SimpleNamespace(checkpointer=checkpointer, thread_store=thread_store, run_manager=_ThreadTestRunManager())),
    )

    async def _scenario():
        response = await threads.create_thread(
            threads.ThreadCreateRequest(thread_id="channel-thread", metadata={"k": "v"}),
            request,
        )
        owner_row = await thread_store.get("channel-thread", user_id="owner-1")
        unscoped_lookup = await thread_store.get("channel-thread", user_id=None)
        return response, owner_row, unscoped_lookup

    response, owner_row, unscoped_lookup = asyncio.run(_scenario())

    assert response.thread_id == "channel-thread"
    # Recovery claimed the legacy row for the trusted owner, same as the fast path.
    assert owner_row is not None
    assert owner_row["user_id"] == "owner-1"
    assert unscoped_lookup["user_id"] == "owner-1"


def test_fast_path_concurrent_trusted_claims_have_one_winner() -> None:
    thread_store = MemoryThreadMetaStore(InMemoryStore())

    async def _scenario():
        await thread_store.create("legacy-fast-race", user_id=None)
        owners = ("owner-a", "owner-b")
        outcomes = await asyncio.gather(
            *(
                threads._resolve_existing_thread(
                    thread_store,
                    "legacy-fast-race",
                    owner,
                    {"user_id": owner},
                )
                for owner in owners
            )
        )
        return owners, outcomes, await thread_store.get("legacy-fast-race", user_id=None)

    owners, outcomes, final_record = asyncio.run(_scenario())

    winners = [owner for owner, outcome in zip(owners, outcomes, strict=True) if outcome is not None]
    assert winners == [final_record["user_id"]]
    assert final_record["user_id"] in owners


def test_fast_path_trusted_claim_does_not_take_over_owned_row() -> None:
    thread_store = MemoryThreadMetaStore(InMemoryStore())

    async def _scenario():
        await thread_store.create("already-owned", user_id="owner-a")
        outcome = await threads._resolve_existing_thread(
            thread_store,
            "already-owned",
            "owner-b",
            {"user_id": "owner-b"},
        )
        return outcome, await thread_store.get("already-owned", user_id=None)

    outcome, final_record = asyncio.run(_scenario())

    assert outcome is None
    assert final_record["user_id"] == "owner-a"


def test_insert_race_concurrent_trusted_claims_have_one_winner(monkeypatch) -> None:
    from sqlalchemy.exc import IntegrityError

    from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE
    from deerflow.runtime.keyed_lock import AsyncKeyedLockTable

    # These INSERTs represent separate Gateways: they share SQL rows but have
    # distinct process-local lifecycle locks. Same-Gateway serialization is
    # covered with the real stores in test_thread_create_idempotency.py.
    worker_locks = [AsyncKeyedLockTable[str](), AsyncKeyedLockTable[str]()]
    lock_calls = 0

    def worker_thread_lock(thread_id):
        nonlocal lock_calls
        lock_calls += 1
        assert lock_calls <= len(worker_locks), f"expected two simulated Gateway lock acquisitions, got {lock_calls}"
        return worker_locks[lock_calls - 1].hold(thread_id)

    monkeypatch.setattr(threads, "goal_thread_lock", worker_thread_lock)

    class _ConcurrentInsertRaceStore(MemoryThreadMetaStore):
        def __init__(self):
            super().__init__(InMemoryStore())
            self._create_arrivals = 0
            self._create_lock = asyncio.Lock()
            self._legacy_row_committed = asyncio.Event()

        async def create(self, thread_id, *, assistant_id=None, user_id=None, display_name=None, metadata=None, project_id=None):  # type: ignore[override]
            async with self._create_lock:
                self._create_arrivals += 1
                if self._create_arrivals == 2:
                    await super().create(thread_id, user_id=None, metadata=metadata)
                    self._legacy_row_committed.set()
            await self._legacy_row_committed.wait()
            raise IntegrityError(
                "INSERT INTO threads_meta",
                {},
                Exception("UNIQUE constraint failed: threads_meta.thread_id"),
            )

    thread_store = _ConcurrentInsertRaceStore()
    checkpointer = InMemorySaver()

    def _request(owner):
        return SimpleNamespace(
            headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: owner},
            state=SimpleNamespace(user=SimpleNamespace(id="default", system_role=INTERNAL_SYSTEM_ROLE), auth_source=AUTH_SOURCE_INTERNAL),
            app=SimpleNamespace(state=SimpleNamespace(checkpointer=checkpointer, thread_store=thread_store, run_manager=_ThreadTestRunManager())),
        )

    async def _scenario():
        owners = ("owner-a", "owner-b")
        outcomes = await asyncio.gather(
            *(
                threads.create_thread(
                    threads.ThreadCreateRequest(thread_id="legacy-insert-race"),
                    _request(owner),
                )
                for owner in owners
            ),
            return_exceptions=True,
        )
        return owners, outcomes, await thread_store.get("legacy-insert-race", user_id=None)

    owners, outcomes, final_record = asyncio.run(_scenario())

    winners = [owner for owner, outcome in zip(owners, outcomes, strict=True) if isinstance(outcome, threads.ThreadResponse)]
    failures = [outcome for outcome in outcomes if isinstance(outcome, HTTPException)]
    assert winners == [final_record["user_id"]]
    assert final_record["user_id"] in owners
    assert len(failures) == 1
    # The losing request now hits the unscoped duplicate-key recovery path and
    # resolves the surviving (legacy, owner-less) row as a 404 ownership
    # conflict rather than a 500, while the single-winner assertions above and
    # the non-disclosing detail below are preserved.
    assert failures[0].status_code == 404
    assert failures[0].detail == "Thread not found"
    assert all(not table._entries_by_loop for table in worker_locks)


def test_create_thread_maps_memory_owner_conflict_to_404() -> None:
    app, _store, _checkpointer = _build_thread_app()
    app.state.thread_store = SimpleNamespace(
        get=AsyncMock(return_value=None),
        create=AsyncMock(side_effect=ThreadOwnershipConflictError("foreign-thread")),
    )

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"thread_id": "foreign-thread"})

    assert response.status_code == 404
    assert response.json()["detail"] == "Thread not found"


def test_create_thread_does_not_swallow_non_integrity_errors() -> None:
    """A non-race insert failure must surface as 500, even when a row now exists.

    The recovery path only rescues the duplicate-key ``IntegrityError`` race; an
    arbitrary failure that happens to coincide with an existing row must not be
    silently returned as a 200 (previously the broad ``except`` did exactly that).
    """
    app, store, _checkpointer = _build_thread_app()

    class _BrokenAfterWriteStore(_PermissiveThreadMetaStore):
        async def create(self, thread_id, *, assistant_id=None, user_id=None, display_name=None, metadata=None):  # type: ignore[override]
            # A row exists after this call, but the insert failed for a reason
            # unrelated to the idempotency race.
            await super().create(thread_id, metadata=metadata)
            raise RuntimeError("unexpected store failure")

    app.state.thread_store = _BrokenAfterWriteStore(store)

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"thread_id": "broken-thread", "metadata": {}})

    assert response.status_code == 500, response.text


def test_create_thread_keeps_real_integrity_failure_as_500() -> None:
    """A duplicate-key ``IntegrityError`` with no surviving row stays a 500.

    The recovery path rescues the idempotency race only when a row now exists;
    an ``IntegrityError`` that coincides with no readable row — a genuine
    constraint violation unrelated to the caller-chosen id — must still surface
    as a 500 rather than being collapsed into the ownership-conflict 404. This
    pins the fall-through branch that the unscoped duplicate-key read would
    otherwise silently convert into a 404.
    """
    from sqlalchemy.exc import IntegrityError

    app, store, _checkpointer = _build_thread_app()

    class _IntegrityFailureNoSurvivingRowStore(_PermissiveThreadMetaStore):
        async def create(self, thread_id, *, assistant_id=None, user_id=None, display_name=None, metadata=None, project_id=None):  # type: ignore[override]
            raise IntegrityError(
                "INSERT INTO threads_meta",
                {},
                Exception("UNIQUE constraint failed: threads_meta.thread_id"),
            )

        async def get(self, thread_id, *, user_id=None):  # type: ignore[override]
            # No row survives the failed insert, so the unscoped duplicate-key
            # read returns nothing and the route must not treat this as a
            # cross-owner conflict.
            return None

    app.state.thread_store = _IntegrityFailureNoSurvivingRowStore(store)

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"thread_id": "integrity-no-row", "metadata": {}})

    assert response.status_code == 500, response.text


def test_put_goal_creates_missing_thread_checkpoint_and_returns_goal() -> None:
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.put(
            "/api/threads/goal-thread/goal",
            json={"objective": "Finish the feature and make all tests pass"},
        )
        state_response = client.get("/api/threads/goal-thread/state")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["goal"]["objective"] == "Finish the feature and make all tests pass"
    assert body["goal"]["status"] == "active"
    assert body["goal"]["continuation_count"] == 0
    assert body["goal"]["max_continuations"] == 8
    assert state_response.status_code == 200, state_response.text
    assert state_response.json()["values"]["goal"]["objective"] == "Finish the feature and make all tests pass"


def test_goal_status_and_clear_round_trip() -> None:
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        set_response = client.put(
            "/api/threads/goal-thread/goal",
            json={"objective": "Ship it", "max_continuations": 3},
        )
        get_response = client.get("/api/threads/goal-thread/goal")
        clear_response = client.delete("/api/threads/goal-thread/goal")
        after_clear_response = client.get("/api/threads/goal-thread/goal")
        state_response = client.get("/api/threads/goal-thread/state")

    assert set_response.status_code == 200, set_response.text
    assert get_response.status_code == 200, get_response.text
    assert get_response.json()["goal"]["objective"] == "Ship it"
    assert get_response.json()["goal"]["max_continuations"] == 3
    assert clear_response.status_code == 200, clear_response.text
    assert clear_response.json()["goal"] is None
    assert after_clear_response.status_code == 200, after_clear_response.text
    assert after_clear_response.json()["goal"] is None
    assert "goal" not in state_response.json()["values"]


@pytest.mark.parametrize("method", ["put", "delete"])
@pytest.mark.parametrize("failure_source", ["accessor", "approval_guard"])
@pytest.mark.parametrize(
    ("error_type", "expected_status"),
    [
        (CheckpointModeMismatchError, 409),
        (CheckpointModeReconfigurationError, 503),
    ],
)
def test_goal_mutations_map_checkpoint_mode_errors(monkeypatch, method, failure_source, error_type, expected_status) -> None:
    app, _store, _checkpointer = _build_thread_app()
    thread_id = f"goal-mode-{method}-{failure_source}-{expected_status}"
    read_config = {"configurable": {"thread_id": thread_id}}
    error = error_type("checkpoint mode unavailable")
    builder = AsyncMock(
        side_effect=error if failure_source == "accessor" else None,
        return_value=(SimpleNamespace(), read_config),
    )
    guard = AsyncMock(side_effect=error if failure_source == "approval_guard" else None)
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", builder)

    with (
        patch("app.gateway.hitl_approval.reject_new_run_when_approval_pending", guard),
        TestClient(app) as client,
    ):
        response = client.request(
            method.upper(),
            f"/api/threads/{thread_id}/goal",
            json={"objective": "Ship safely"} if method == "put" else None,
        )

    assert response.status_code == expected_status, response.text
    expected_detail = f"Thread {thread_id}: {error}" if expected_status == 409 else str(error)
    assert response.json()["detail"] == expected_detail
    if failure_source == "accessor":
        guard.assert_not_awaited()


def test_goal_mutations_reject_run_owned_by_another_worker() -> None:
    """PUT and DELETE goal writes share the durable thread-operation boundary."""
    import httpx

    from app.channels.manager import ChannelManager
    from deerflow.runtime import RunManager, RunStatus
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    app, _store, _checkpointer = _build_thread_app()
    run_store = MemoryRunStore()
    owner = RunManager(store=run_store, worker_id="worker-a")
    app.state.run_manager = RunManager(store=run_store, worker_id="worker-b")
    thread_id = "thread-goal-race"

    async def _seed_active_run() -> None:
        active = await owner.create_or_reject(thread_id)
        await owner.set_status(active.run_id, RunStatus.running)

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": thread_id})
        assert created.status_code == 200, created.text
        initial_goal = client.put(
            f"/api/threads/{thread_id}/goal",
            json={"objective": "Original goal"},
        )
        assert initial_goal.status_code == 200, initial_goal.text
        assert client.portal is not None
        client.portal.call(_seed_active_run)
        put_response = client.put(
            f"/api/threads/{thread_id}/goal",
            json={"objective": "Must not be written"},
        )
        delete_response = client.delete(f"/api/threads/{thread_id}/goal")
        goal_response = client.get(f"/api/threads/{thread_id}/goal")

    assert put_response.status_code == 409, put_response.text
    assert delete_response.status_code == 409, delete_response.text
    assert put_response.json()["detail"] == "Thread has a run in flight. Set the goal after the run finishes."
    assert delete_response.json()["detail"] == "Thread has a run in flight. Clear the goal after the run finishes."
    # The real Gateway errors must remain recognizable by the IM busy reply.
    for response in (put_response, delete_response):
        with pytest.raises(httpx.HTTPStatusError) as rejected:
            response.raise_for_status()
        assert ChannelManager._is_goal_in_flight_error(rejected.value), response.request.method

    assert goal_response.status_code == 200, goal_response.text
    assert goal_response.json()["goal"]["objective"] == "Original goal"


def test_internal_owner_header_assigns_thread_to_owner() -> None:
    import asyncio

    from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE

    store = InMemoryStore()
    checkpointer = InMemorySaver()
    thread_store = MemoryThreadMetaStore(store)
    request = SimpleNamespace(
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: "owner-1"},
        # Realistic internal-auth fields: the create_thread permission wrapper
        # authenticates these direct calls, and get_current_user_from_request
        # honors state.user only when auth_source marks a trusted origin.
        cookies={},
        state=SimpleNamespace(
            user=SimpleNamespace(id="default", system_role=INTERNAL_SYSTEM_ROLE),
            auth_source=AUTH_SOURCE_INTERNAL,
        ),
        app=SimpleNamespace(state=SimpleNamespace(checkpointer=checkpointer, thread_store=thread_store, run_manager=_ThreadTestRunManager())),
    )

    async def _scenario():
        response = await threads.create_thread(
            threads.ThreadCreateRequest(thread_id="channel-thread", metadata={}),
            request,
        )
        owner_row = await thread_store.get("channel-thread", user_id="owner-1")
        internal_row = await thread_store.get("channel-thread", user_id="default")
        return response, owner_row, internal_row

    response, owner_row, internal_row = asyncio.run(_scenario())

    assert response.thread_id == "channel-thread"
    assert owner_row is not None
    assert owner_row["user_id"] == "owner-1"
    assert internal_row is None


def test_goal_thread_creation_uses_internal_owner_header() -> None:
    import asyncio

    from app.gateway.auth_disabled import AUTH_SOURCE_INTERNAL
    from app.gateway.internal_auth import INTERNAL_OWNER_USER_ID_HEADER_NAME, INTERNAL_SYSTEM_ROLE

    store = InMemoryStore()
    checkpointer = InMemorySaver()
    thread_store = MemoryThreadMetaStore(store)
    request = SimpleNamespace(
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: "owner-1"},
        # Realistic internal-auth fields: the create_thread permission wrapper
        # authenticates these direct calls, and get_current_user_from_request
        # honors state.user only when auth_source marks a trusted origin.
        cookies={},
        state=SimpleNamespace(
            user=SimpleNamespace(id="default", system_role=INTERNAL_SYSTEM_ROLE),
            auth_source=AUTH_SOURCE_INTERNAL,
        ),
        app=SimpleNamespace(state=SimpleNamespace(checkpointer=checkpointer, thread_store=thread_store)),
    )

    async def _scenario():
        await threads._ensure_thread_for_goal("channel-goal-thread", request)
        owner_row = await thread_store.get("channel-goal-thread", user_id="owner-1")
        internal_row = await thread_store.get("channel-goal-thread", user_id="default")
        owner_threads = await thread_store.search(user_id="owner-1")
        return owner_row, internal_row, owner_threads

    owner_row, internal_row, owner_threads = asyncio.run(_scenario())

    assert owner_row is not None
    assert owner_row["user_id"] == "owner-1"
    assert internal_row is None
    assert [thread["thread_id"] for thread in owner_threads] == ["channel-goal-thread"]


def test_get_thread_returns_iso_for_legacy_unix_record() -> None:
    """A thread record written by older versions stores ``time.time()``
    floats. ``get_thread`` must transparently surface them as ISO so the
    frontend's ``new Date(...)`` parser does not break.
    """
    app, store, checkpointer = _build_thread_app()

    legacy_thread_id = "legacy-thread"
    legacy_ts = "1777252410.411327"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            legacy_thread_id,
            {
                "thread_id": legacy_thread_id,
                "status": "idle",
                "created_at": legacy_ts,
                "updated_at": legacy_ts,
                "metadata": {},
            },
        )
        from langgraph.checkpoint.base import empty_checkpoint

        await checkpointer.aput(
            {"configurable": {"thread_id": legacy_thread_id, "checkpoint_ns": ""}},
            empty_checkpoint(),
            {"step": -1, "source": "input", "writes": None, "parents": {}},
            {},
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.get(f"/api/threads/{legacy_thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert _ISO_TIMESTAMP_RE.match(body["created_at"]), body["created_at"]
    assert _ISO_TIMESTAMP_RE.match(body["updated_at"]), body["updated_at"]


def test_latest_thread_readers_use_materialized_snapshot_values() -> None:
    app, store, checkpointer = _build_thread_app()
    thread_id = "thread-1"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )
        await checkpointer.aput(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            empty_checkpoint(),
            {"step": 2, "source": "loop", "writes": {}, "parents": {}},
            {},
        )

    asyncio.run(_seed())
    accessor = _FakeStateAccessor(_materialized_snapshot())
    thread_accessor = AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        patch(
            "app.gateway.routers.threads.build_thread_checkpoint_state_accessor",
            new=thread_accessor,
        ),
        TestClient(app) as client,
    ):
        thread_response = client.get(f"/api/threads/{thread_id}")
        state_response = client.get(f"/api/threads/{thread_id}/state")
        history_response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert thread_response.status_code == 200, thread_response.text
    assert state_response.status_code == 200, state_response.text
    assert history_response.status_code == 200, history_response.text
    assert [message["id"] for message in thread_response.json()["values"]["messages"]] == ["h1", "a1"]
    assert [message["id"] for message in state_response.json()["values"]["messages"]] == ["h1", "a1"]
    assert [message["id"] for message in history_response.json()[0]["values"]["messages"]] == ["h1", "a1"]
    assert [call.kwargs["thread_id"] for call in thread_accessor.await_args_list] == [thread_id, thread_id]


@pytest.mark.parametrize("kind", ["error", "interrupt"])
def test_get_thread_preserves_selected_head_outcome_when_legacy_second_read_disappears(kind: str) -> None:
    """Retention must not erase the outcome attached to the materialized head."""

    from langgraph.pregel._task_status import TaskStatus
    from langgraph.types import Interrupt

    app, store, _checkpointer = _build_thread_app()
    thread_id = f"thread-vanished-{kind}"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    snapshot = _materialized_snapshot()
    snapshot.metadata = {"source": "loop", "step": 2}
    if kind == "error":
        pending_writes = [("task-old", "__error__", "failed")]
        task_statuses = {}
    else:
        pending = Interrupt(id="interrupt-old", value={"kind": "hitl_approval"})
        pending_writes = [("task-old", "__interrupt__", pending)]
        task_statuses = {"task-old": TaskStatus(interrupts=(pending,))}
    accessor = _FakeStateAccessor(snapshot, pending_writes=pending_writes, task_statuses=task_statuses)

    class _VanishedCheckpointer:
        reads = 0

        async def aget_tuple(self, config):
            self.reads += 1
            return None

    checkpointer = _VanishedCheckpointer()
    app.state.checkpointer = checkpointer

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == ("error" if kind == "error" else "interrupted")
    assert checkpointer.reads == 0
    if kind == "interrupt":
        assert body["interrupts"]["task-old"][0]["id"] == "interrupt-old"
    else:
        assert body["interrupts"] == {}


@pytest.mark.parametrize("scenario", ["output", "error", "mixed-resume"])
def test_get_thread_does_not_expose_unknown_confidence_raw_interrupts(scenario: str) -> None:
    from langgraph.pregel._task_status import TaskStatus
    from langgraph.types import Interrupt

    app, store, _checkpointer = _build_thread_app()
    thread_id = f"thread-unknown-{scenario}"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "running",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    stale = Interrupt(id="stale-interrupt", value={"kind": "hitl_approval"})
    if scenario == "mixed-resume":
        task_statuses = {
            "matched": TaskStatus(interrupts=(stale,)),
            "unmatched": TaskStatus(),
        }
        pending_writes = [("matched", "__resume__", "yes"), ("matched", "__interrupt__", stale)]
    else:
        task_statuses = {
            "finished": TaskStatus(
                output=(("no_writes", None),) if scenario == "output" else (),
                error=RuntimeError("failed") if scenario == "error" else None,
                interrupts=(stale,),
            )
        }
        pending_writes = [("finished", "__interrupt__", stale), ("finished", "__error__" if scenario == "error" else "no_writes", "failed" if scenario == "error" else None)]
    snapshot = _materialized_snapshot()
    snapshot.metadata = {"source": "loop", "step": 2}
    accessor = _FakeStateAccessor(snapshot, pending_writes=pending_writes, task_statuses=task_statuses, pending_writes_known=False)

    class _SameHeadHistory:
        reads = 0

        async def alist(self, config, *, limit):
            self.reads += 1
            yield SimpleNamespace(pending_writes=pending_writes)

    history = _SameHeadHistory()
    accessor.checkpointer = history

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == ("error" if scenario == "error" else "running")
    assert body["interrupts"] == {}
    assert history.reads == 0


def test_get_thread_prioritizes_confirmed_raw_pause_over_unknown_snapshot_tasks() -> None:
    from langgraph.pregel._task_status import TaskStatus
    from langgraph.types import Interrupt

    app, store, _checkpointer = _build_thread_app()
    thread_id = "thread-raw-confirmed-pause"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    pending = Interrupt(id="confirmed-pause", value={"kind": "hitl_approval"})
    snapshot = _materialized_snapshot()
    snapshot.tasks_known = False
    snapshot.metadata = {"source": "loop", "step": 2}
    accessor = _FakeStateAccessor(snapshot, task_statuses={"paused": TaskStatus(interrupts=(pending,))})

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "interrupted"
    assert body["interrupts"]["paused"][0]["id"] == "confirmed-pause"


def test_get_thread_recovers_interrupts_only_from_selected_ancestry() -> None:
    from langgraph.types import Interrupt

    app, store, _checkpointer = _build_thread_app()
    thread_id = "thread-selected-ancestry"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    parent_interrupt = Interrupt(id="parent-interrupt", value={"kind": "hitl_approval"})
    newer_interrupt = Interrupt(id="newer-interrupt", value={"kind": "hitl_approval"})

    class _LineageSaver:
        latest_reads = 0

        async def aget_tuple(self, config):
            configurable = config["configurable"]
            assert configurable["thread_id"] == thread_id
            assert configurable["checkpoint_ns"] == ""
            checkpoint_id = configurable["checkpoint_id"]
            if checkpoint_id == "ckpt-1":
                return SimpleNamespace(pending_writes=[], parent_config={"configurable": {"checkpoint_id": "ckpt-0"}})
            if checkpoint_id == "ckpt-0":
                return SimpleNamespace(pending_writes=[("parent-task", "__interrupt__", parent_interrupt)], parent_config=None)
            raise AssertionError(f"Unexpected checkpoint selector: {checkpoint_id}")

        async def alist(self, config, *, limit):
            self.latest_reads += 1
            yield SimpleNamespace(pending_writes=[("newer-task", "__interrupt__", newer_interrupt)], parent_config=None)

    checkpointer = _LineageSaver()
    snapshot = _materialized_snapshot()
    snapshot.metadata = {"source": "update", "step": 3}
    accessor = _FakeStateAccessor(snapshot)
    accessor.checkpointer = checkpointer

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "idle"
    assert [message["id"] for message in body["values"]["messages"]] == ["h1", "a1"]
    assert body["interrupts"]["parent-task"][0]["id"] == "parent-interrupt"
    assert "newer-task" not in body["interrupts"]
    assert checkpointer.latest_reads == 0


def test_get_thread_does_not_resurrect_interrupt_after_selected_resume_and_error() -> None:
    from langgraph.pregel._task_status import TaskStatus
    from langgraph.types import Interrupt

    app, store, _checkpointer = _build_thread_app()
    thread_id = "thread-resume-then-error"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    old_interrupt = Interrupt(id="answered-interrupt", value={"kind": "hitl_approval"})

    class _LineageSaver:
        reads = 0

        async def aget_tuple(self, config):
            self.reads += 1
            return SimpleNamespace(pending_writes=[("old-task", "__interrupt__", old_interrupt)], parent_config=None)

    checkpointer = _LineageSaver()
    snapshot = _materialized_snapshot()
    snapshot.metadata = {"source": "update", "step": 3}
    accessor = _FakeStateAccessor(
        snapshot,
        pending_writes=[("task", "__resume__", "yes"), ("task", "__error__", RuntimeError("failed"))],
        task_statuses={"task": TaskStatus(error=RuntimeError("failed"))},
    )
    accessor.checkpointer = checkpointer

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "error"
    assert body["interrupts"] == {}
    assert checkpointer.reads == 0


def test_get_thread_empty_read_does_not_mix_in_a_newer_checkpoint() -> None:
    from langgraph.types import Interrupt

    app, store, _checkpointer = _build_thread_app()
    thread_id = "thread-empty-race"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "running",
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    empty_read = CheckpointStateRead(None, None, (), True, True, False, "empty", {})
    newer_interrupt = Interrupt(id="newer-interrupt", value={"kind": "hitl_approval"})
    newer_snapshot = SimpleNamespace(
        tasks=(SimpleNamespace(id="newer-task", interrupts=(newer_interrupt,)),),
        metadata={"source": "loop"},
        config={"configurable": {"thread_id": thread_id, "checkpoint_id": "newer-checkpoint"}},
    )
    accessor = SimpleNamespace(
        aget=AsyncMock(return_value=newer_snapshot),
        aget_with_pending_writes=AsyncMock(return_value=empty_read),
    )

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "running"
    assert body["values"] == {}
    assert body["interrupts"] == {}
    accessor.aget.assert_not_awaited()


@pytest.mark.parametrize("stored_status", ["running", "error"])
def test_get_thread_preserves_metadata_status_without_checkpoint(stored_status: str) -> None:
    app, store, _checkpointer = _build_thread_app()
    thread_id = "thread-without-checkpoint"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": stored_status,
                "created_at": "2026-07-18T00:00:00+00:00",
                "updated_at": "2026-07-18T00:00:00+00:00",
                "metadata": {},
            },
        )

    asyncio.run(_seed())
    snapshot = SimpleNamespace(
        values={},
        config={"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        parent_config=None,
        metadata={},
        next=(),
        tasks=(),
        created_at=None,
    )
    accessor = _FakeStateAccessor(snapshot)

    with (
        patch(
            "app.gateway.routers.threads.abuild_checkpoint_state_accessor",
            new=AsyncMock(return_value=(accessor, snapshot.config)),
        ),
        TestClient(app) as client,
    ):
        response = client.get(f"/api/threads/{thread_id}")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == stored_status


@pytest.mark.parametrize("key", [THREAD_PINNED_METADATA_KEY, "deerflow_archived"])
def test_patch_thread_pin_returns_iso_and_preserves_updated_at(key) -> None:
    """A pin/unpin PATCH must not bump ``updated_at``.

    Pinning or unpinning a chat does not represent conversation activity.
    Timestamps are still surfaced as ISO via ``coerce_iso``.
    """
    app, store, _checkpointer = _build_thread_app()
    thread_id = "patch-target"

    legacy_created = "1777000000.000000"
    legacy_updated = "1777000000.000000"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": legacy_created,
                "updated_at": legacy_updated,
                "metadata": {"k": "v0"},
            },
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.patch(
            f"/api/threads/{thread_id}",
            json={"metadata": {key: True}},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert _ISO_TIMESTAMP_RE.match(body["created_at"]), body["created_at"]
    assert _ISO_TIMESTAMP_RE.match(body["updated_at"]), body["updated_at"]
    # ``touch=False`` preserves the original ``updated_at``; both timestamps
    # derive from the same legacy value, so they coerce to the same ISO string.
    assert body["updated_at"] == body["created_at"]
    assert body["metadata"] == {"k": "v0", key: True}


def test_patch_thread_non_pin_metadata_bumps_updated_at() -> None:
    """The public metadata PATCH endpoint still bumps recency by default."""
    app, store, _checkpointer = _build_thread_app()
    thread_id = "patch-target"

    legacy_created = "946684800.000000"
    legacy_updated = "946684800.000000"

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            thread_id,
            {
                "thread_id": thread_id,
                "status": "idle",
                "created_at": legacy_created,
                "updated_at": legacy_updated,
                "metadata": {"k": "v0"},
            },
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.patch(f"/api/threads/{thread_id}", json={"metadata": {"k": "v1"}})

    assert response.status_code == 200, response.text
    body = response.json()
    assert _ISO_TIMESTAMP_RE.match(body["updated_at"]), body["updated_at"]
    assert body["updated_at"] != body["created_at"]
    assert body["metadata"] == {"k": "v1"}


def test_search_threads_normalizes_legacy_unix_seconds_to_iso() -> None:
    """``MemoryThreadMetaStore`` may hold legacy ``time.time()`` floats
    written by older Gateway versions. ``/search`` must surface them as
    ISO via ``coerce_iso`` so the frontend's ``new Date(...)`` parser
    does not break.
    """
    app, store, _checkpointer = _build_thread_app()

    async def _seed() -> None:
        # Legacy unix-second float (the literal value from issue #2594).
        await store.aput(
            THREADS_NS,
            "legacy",
            {
                "thread_id": "legacy",
                "status": "idle",
                "created_at": 1777000000.0,
                "updated_at": 1777000000.0,
                "metadata": {},
            },
        )
        # Modern ISO string, slightly later.
        await store.aput(
            THREADS_NS,
            "modern",
            {
                "thread_id": "modern",
                "status": "idle",
                "created_at": "2026-04-27T00:00:00+00:00",
                "updated_at": "2026-04-27T00:00:00+00:00",
                "metadata": {},
            },
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.post("/api/threads/search", json={"limit": 10})

    assert response.status_code == 200, response.text
    items = response.json()
    assert {item["thread_id"] for item in items} == {"legacy", "modern"}
    for item in items:
        assert _ISO_TIMESTAMP_RE.match(item["created_at"]), item
        assert _ISO_TIMESTAMP_RE.match(item["updated_at"]), item


def test_search_threads_returns_pinned_threads_before_newer_unpinned_threads() -> None:
    app, store, _checkpointer = _build_thread_app()

    async def _seed() -> None:
        await store.aput(
            THREADS_NS,
            "newer-unpinned",
            {
                "thread_id": "newer-unpinned",
                "status": "idle",
                "created_at": "2026-07-01T00:00:00+00:00",
                "updated_at": "2026-07-20T00:00:00+00:00",
                "metadata": {},
            },
        )
        await store.aput(
            THREADS_NS,
            "older-pinned",
            {
                "thread_id": "older-pinned",
                "status": "idle",
                "created_at": "2026-06-01T00:00:00+00:00",
                "updated_at": "2026-06-01T00:00:00+00:00",
                "metadata": {THREAD_PINNED_METADATA_KEY: True},
            },
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.post("/api/threads/search", json={"limit": 1})

    assert response.status_code == 200, response.text
    assert [item["thread_id"] for item in response.json()] == ["older-pinned"]


def test_memory_thread_meta_store_writes_iso_on_create() -> None:
    """``MemoryThreadMetaStore.create`` must emit ISO so newly created
    threads serialize correctly without depending on the router's
    ``coerce_iso`` heal path.
    """
    import asyncio

    store = InMemoryStore()
    repo = MemoryThreadMetaStore(store)

    async def _scenario() -> dict:
        await repo.create("fresh", user_id=None, metadata={"a": 1})
        record = (await store.aget(THREADS_NS, "fresh")).value
        return record

    record = asyncio.run(_scenario())
    assert _ISO_TIMESTAMP_RE.match(record["created_at"]), record
    assert _ISO_TIMESTAMP_RE.match(record["updated_at"]), record


def test_get_thread_state_returns_iso_for_legacy_checkpoint_metadata() -> None:
    """Checkpoints written by older Gateway versions stored
    ``created_at`` as a unix-second float in their metadata. The
    ``/state`` endpoint must surface that value as ISO so the frontend's
    ``new Date(...)`` parser does not break — same root cause as the
    thread-record bug fixed in #2594, but on the checkpoint side.
    """
    app, _store, checkpointer = _build_thread_app()
    thread_id = "legacy-state"

    async def _seed() -> None:
        from langgraph.checkpoint.base import empty_checkpoint

        await checkpointer.aput(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            empty_checkpoint(),
            {"step": -1, "source": "input", "writes": None, "parents": {}, "created_at": 1777252410.411327},
            {},
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.get(f"/api/threads/{thread_id}/state")

    assert response.status_code == 200, response.text
    body = response.json()
    assert _ISO_TIMESTAMP_RE.match(body["created_at"]), body["created_at"]
    assert _ISO_TIMESTAMP_RE.match(body["checkpoint"]["ts"]), body["checkpoint"]


def test_get_thread_history_returns_iso_for_legacy_checkpoint_metadata() -> None:
    """``/history`` walks ``checkpointer.alist`` and emits one entry per
    checkpoint. Each entry's ``created_at`` must come out as ISO even if
    older checkpoints stored a unix-second float in their metadata.
    """
    app, _store, checkpointer = _build_thread_app()
    thread_id = "legacy-history"

    async def _seed() -> None:
        from langgraph.checkpoint.base import empty_checkpoint

        await checkpointer.aput(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            empty_checkpoint(),
            {"step": -1, "source": "input", "writes": None, "parents": {}, "created_at": 1777252410.411327},
            {},
        )

    import asyncio

    asyncio.run(_seed())

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    entries = response.json()
    assert entries, "expected at least one history entry"
    for entry in entries:
        assert _ISO_TIMESTAMP_RE.match(entry["created_at"]), entry


def test_get_thread_state_projects_pending_interrupt_tasks(monkeypatch) -> None:
    from langgraph.types import Interrupt

    app, _store, _checkpointer = _build_thread_app()
    thread_id = "state-head-interrupt"
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = SimpleNamespace(
        values={},
        config={"configurable": {**config["configurable"], "checkpoint_id": "checkpoint-head"}},
        parent_config=None,
        metadata={"created_at": "2026-10-26T01:02:03+00:00"},
        next=("approval",),
        tasks=(SimpleNamespace(id="task-head", name="approval"),),
        created_at="2026-10-26T01:02:03+00:00",
    )
    accessor = SimpleNamespace(aget=AsyncMock(return_value=snapshot))
    interrupt = Interrupt(value={"kind": "hitl_approval"}, id="interrupt-head")
    fallback_interrupt = Interrupt(value={"kind": "hitl_approval", "request_id": "approval-store-only"}, id="approval-store-only")
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", AsyncMock(return_value=(accessor, config)))
    find_pending = AsyncMock(return_value={"task-head": [interrupt], "paused-run": [fallback_interrupt]})
    monkeypatch.setattr(threads, "find_pending_interrupts", find_pending)

    with TestClient(app) as client:
        response = client.get(f"/api/threads/{thread_id}/state")

    assert response.status_code == 200, response.text
    assert response.json()["tasks"] == [
        {
            "id": "task-head",
            "name": "approval",
            "interrupts": [{"value": {"kind": "hitl_approval"}, "id": "interrupt-head"}],
        },
        {
            "id": "paused-run",
            "name": "",
            "interrupts": [{"value": {"kind": "hitl_approval", "request_id": "approval-store-only"}, "id": "approval-store-only"}],
        },
    ]
    assert find_pending.await_args.kwargs["snapshot"] is snapshot


def test_get_thread_state_serializes_run_store_fallback_interrupt(monkeypatch) -> None:
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    app, _store, _checkpointer = _build_thread_app()
    thread_id = "state-run-store-interrupt"
    payload = {"kind": "hitl_approval", "request_id": "approval-store-only"}
    run_store = MemoryRunStore()
    asyncio.run(
        run_store.put(
            "paused-run",
            thread_id=thread_id,
            status="waiting_for_input",
            metadata={"hitl_approval": payload},
        )
    )
    app.state.run_store = run_store
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = SimpleNamespace(
        values={},
        config={"configurable": {**config["configurable"], "checkpoint_id": "checkpoint-head"}},
        parent_config=None,
        metadata={},
        next=(),
        tasks=(),
        created_at=None,
    )
    accessor = SimpleNamespace(aget=AsyncMock(return_value=snapshot))
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", AsyncMock(return_value=(accessor, config)))

    with TestClient(app) as client:
        response = client.get(f"/api/threads/{thread_id}/state")

    assert response.status_code == 200, response.text
    assert response.json()["tasks"] == [
        {
            "id": "paused-run",
            "name": "",
            "interrupts": [{"value": payload, "id": "approval-store-only"}],
        }
    ]


def test_get_thread_history_projects_head_interrupt_tasks_and_created_at(monkeypatch) -> None:
    from langgraph.types import Interrupt

    app, _store, _checkpointer = _build_thread_app()
    thread_id = "history-head-interrupt"
    config = {"configurable": {"thread_id": thread_id}}

    def snapshot(checkpoint_id, created_at, task_id):
        return SimpleNamespace(
            values={},
            config={"configurable": {**config["configurable"], "checkpoint_id": checkpoint_id}},
            parent_config=None,
            metadata={"created_at": created_at},
            next=(),
            tasks=(SimpleNamespace(id=task_id, name="approval"),),
            created_at=created_at,
        )

    snapshots = [
        snapshot("checkpoint-head", "2026-10-26T01:02:03+00:00", "task-head"),
        snapshot("checkpoint-old", "2026-10-25T01:02:03+00:00", "task-old"),
    ]
    accessor = SimpleNamespace(ahistory=AsyncMock(return_value=snapshots))
    interrupt = Interrupt(value={"kind": "hitl_approval"}, id="interrupt-head")
    fallback_interrupt = Interrupt(value={"kind": "hitl_approval", "request_id": "approval-store-only"}, id="approval-store-only")
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", AsyncMock(return_value=(accessor, config)))
    find_pending = AsyncMock(return_value={"task-head": [interrupt], "paused-run": [fallback_interrupt]})
    monkeypatch.setattr(threads, "find_pending_interrupts", find_pending)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 2})

    assert response.status_code == 200, response.text
    head, older = response.json()
    assert head["created_at"] == "2026-10-26T01:02:03+00:00"
    assert older["created_at"] == "2026-10-25T01:02:03+00:00"
    assert head["tasks"] == [
        {
            "id": "task-head",
            "name": "approval",
            "interrupts": [{"value": {"kind": "hitl_approval"}, "id": "interrupt-head"}],
        },
        {
            "id": "paused-run",
            "name": "",
            "interrupts": [{"value": {"kind": "hitl_approval", "request_id": "approval-store-only"}, "id": "approval-store-only"}],
        },
    ]
    assert older["tasks"] == [{"id": "task-old", "name": "approval"}]
    assert find_pending.await_args.kwargs["snapshot"] is snapshots[0]


def test_get_thread_history_associates_tool_messages_from_checkpoint_turn() -> None:
    app, _store, checkpointer = _build_thread_app()
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=AsyncMock(return_value={}))
    thread_id = "history-tool-run"
    messages = [
        HumanMessage(id="human-1", content="Use a tool", additional_kwargs={"run_id": "run-1"}),
        AIMessage(
            id="ai-1",
            content="Calling tool",
            tool_calls=[{"name": "lookup", "args": {}, "id": "call-1"}],
        ),
        ToolMessage(id="tool-1", content="result", tool_call_id="call-1"),
        AIMessage(id="ai-2", content="Done"),
    ]

    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "checkpoint-tool-run",
            messages,
            step=1,
            metadata={"run_durations": {"run-1": 4}},
        )
    )

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    history_messages = response.json()[0]["values"]["messages"]
    assert [message.get("run_id") for message in history_messages[1:]] == ["run-1", "run-1", "run-1"]

    # #4152: turn_duration belongs to the run, not to every AI message in it —
    # only the run's last AI message ("Done") gets stamped, not the
    # tool-calling one that precedes it.
    ai_messages = [message for message in history_messages if message["type"] == "ai"]
    assert len(ai_messages) == 2
    assert "turn_duration" not in (ai_messages[0].get("additional_kwargs") or {})
    assert ai_messages[1]["additional_kwargs"]["turn_duration"] == 4


def test_get_thread_history_fast_path_skips_runs_already_in_checkpoint_metadata() -> None:
    """A checkpoint can carry metadata for some runs but not others (e.g. the
    latest run just completed and hasn't been persisted yet). Only the
    missing run should trigger the event-store/run-manager correlation
    fallback; the already-migrated run must not re-query it."""
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-partial-migration"
    messages = [
        HumanMessage(id="human-1", content="First", additional_kwargs={"run_id": "run-migrated"}),
        AIMessage(id="ai-1", content="First answer"),
        HumanMessage(id="human-2", content="Second", additional_kwargs={"run_id": "run-pending"}),
        AIMessage(id="ai-2", content="Second answer"),
    ]
    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "checkpoint-partial",
            messages,
            step=1,
            metadata={
                "run_durations": {"run-migrated": 4},
                "run_message_ids": {"ai-1": "run-migrated"},
            },
        )
    )

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                run_id="run-pending",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:06+00:00",
            ),
        ]

    lookup_calls: list[set[str]] = []

    async def find_latest_ai_message_run_ids(thread: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        assert thread == thread_id
        assert message_ids == {"ai-2"}
        lookup_calls.append(message_ids)
        return {}

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    history_messages = response.json()[0]["values"]["messages"]
    assert history_messages[1]["additional_kwargs"]["turn_duration"] == 4
    assert history_messages[3]["additional_kwargs"]["turn_duration"] == 6
    # The missing ID is checked once for the response and once after write
    # admission; the already migrated ID is absent from both lookups.
    assert lookup_calls == [{"ai-2"}, {"ai-2"}]


def test_get_thread_history_backfills_exact_mapping_when_durations_already_exist() -> None:
    """Duration metadata alone does not prove exact message attribution.

    A pre-#4949 checkpoint can already carry every run duration while lacking
    ``run_message_ids``.  The history read must still consult the event index;
    otherwise the synthesized human-boundary run becomes permanent.
    """
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-duration-without-attribution"
    messages = [
        HumanMessage(id="human-1", content="Question", additional_kwargs={"run_id": "boundary-run"}),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "00000000-0000-6000-8000-000000000010",
            messages,
            step=1,
            metadata={"run_durations": {"boundary-run": 3, "exact-run": 7}},
        )
    )

    lookup_calls: list[set[str]] = []

    async def find_latest_ai_message_run_ids(_: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        lookup_calls.append(message_ids)
        return {"ai-1": "exact-run"}

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        return []

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    ai_message = response.json()[0]["values"]["messages"][1]
    assert ai_message["run_id"] == "exact-run"
    assert ai_message["additional_kwargs"]["turn_duration"] == 7
    assert lookup_calls == [{"ai-1"}, {"ai-1"}]

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_message_ids"] == {"ai-1": "exact-run"}


def test_get_thread_history_preserves_boundary_fallback_after_complete_partial_lookup() -> None:
    """A complete lookup may legitimately find no event for old messages.

    Pre-event-store checkpoints still rely on the human turn boundary.  A
    partial result therefore corrects the IDs it can prove and preserves that
    compatibility fallback for IDs that are definitively absent.
    """
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-partial-exact-attribution"
    messages = [
        HumanMessage(id="human-1", content="First", additional_kwargs={"run_id": "boundary-1"}),
        AIMessage(id="ai-1", content="First answer"),
        HumanMessage(id="human-2", content="Second", additional_kwargs={"run_id": "boundary-2"}),
        AIMessage(id="ai-2", content="Second answer"),
    ]
    asyncio.run(_write_checkpoint(checkpointer, thread_id, "00000000-0000-6000-8000-000000000011", messages, step=1))

    lookup_calls: list[set[str]] = []

    async def find_latest_ai_message_run_ids(_: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        lookup_calls.append(message_ids)
        if message_ids == {"ai-1", "ai-2"}:
            return {"ai-1": "exact-1"}
        assert message_ids == {"ai-2"}
        return {}

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                run_id="exact-1",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:07+00:00",
            ),
            SimpleNamespace(
                run_id="boundary-2",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:03+00:00",
            ),
        ]

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    first_ai, second_ai = [message for message in response.json()[0]["values"]["messages"] if message["type"] == "ai"]
    assert first_ai["run_id"] == "exact-1"
    assert first_ai["additional_kwargs"]["turn_duration"] == 7
    assert second_ai["run_id"] == "boundary-2"
    assert second_ai["additional_kwargs"]["turn_duration"] == 3

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_message_ids"] == {"ai-1": "exact-1", "ai-2": "boundary-2"}
    assert latest.metadata["run_durations"] == {"boundary-2": 3, "exact-1": 7}
    assert lookup_calls == [{"ai-1", "ai-2"}, {"ai-1", "ai-2"}]


def test_get_thread_history_removes_synthesized_boundary_when_exact_lookup_is_incomplete() -> None:
    """Unsafe pagination removes only attribution it cannot prove."""
    from deerflow.runtime.events.store.base import IncompleteMessageRunLookupError

    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-incomplete-exact-attribution"
    messages = [
        HumanMessage(id="human-1", content="Proven question", additional_kwargs={"run_id": "proven-run"}),
        AIMessage(id="ai-1", content="Proven answer"),
        HumanMessage(id="human-2", content="Legacy question", additional_kwargs={"run_id": "boundary-run"}),
        AIMessage(id="ai-2", content="Legacy answer"),
    ]
    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "00000000-0000-6000-8000-000000000012",
            messages,
            step=1,
            metadata={
                "run_durations": {"proven-run": 4},
                "run_message_ids": {"ai-1": "proven-run"},
            },
        )
    )

    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=AsyncMock(side_effect=IncompleteMessageRunLookupError("Run event lookup could not form a safe backward cursor")))

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    first_ai, second_ai = [message for message in response.json()[0]["values"]["messages"] if message["type"] == "ai"]
    assert first_ai["run_id"] == "proven-run"
    assert first_ai["additional_kwargs"]["turn_duration"] == 4
    assert "run_id" not in second_ai
    assert "turn_duration" not in (second_ai.get("additional_kwargs") or {})
    assert app.state.run_manager.reservations == []


def test_get_thread_history_caches_complete_boundary_attribution() -> None:
    """A complete audit, including a negative event result, is a one-time scan."""
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-sparse-exact-attribution"
    messages = [
        HumanMessage(id="human-1", content="Question", additional_kwargs={"run_id": "boundary-run"}),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(_write_checkpoint(checkpointer, thread_id, "00000000-0000-6000-8000-000000000013", messages, step=1))

    lookup_calls: list[set[str]] = []

    async def find_latest_ai_message_run_ids(_: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        assert message_ids == {"ai-1"}
        lookup_calls.append(message_ids)
        return {}

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                run_id="boundary-run",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:03+00:00",
            )
        ]

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})
        second_response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    ai_message = response.json()[0]["values"]["messages"][1]
    assert ai_message["run_id"] == "boundary-run"
    assert ai_message["additional_kwargs"]["turn_duration"] == 3
    assert second_response.status_code == 200, second_response.text
    assert lookup_calls == [{"ai-1"}, {"ai-1"}]

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_durations"] == {"boundary-run": 3}
    assert latest.metadata["run_message_ids"] == {"ai-1": "boundary-run"}


def test_get_thread_history_revalidates_boundary_fallback_after_reservation() -> None:
    """A run may flush its exact event before the metadata task is admitted.

    The foreground lookup can exhaust the event log while the run's journal is
    still buffered. If the background task acquires its checkpoint reservation
    only after that run flushes and releases the thread, persisting the earlier
    human-boundary fallback would make the temporary miss permanent.
    """
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-fallback-reservation-race"
    messages = [
        HumanMessage(
            id="human-1",
            content="Question",
            additional_kwargs={"run_id": "boundary-run"},
        ),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "00000000-0000-6000-8000-000000000014",
            messages,
            step=1,
        )
    )

    event_visible = False
    lookup_visibility: list[bool] = []

    async def find_latest_ai_message_run_ids(
        _: str,
        message_ids: set[str],
        *,
        user_id=None,
    ) -> dict[str, str]:
        assert message_ids == {"ai-1"}
        lookup_visibility.append(event_visible)
        return {"ai-1": "exact-run"} if event_visible else {}

    class RunManager(_ThreadTestRunManager):
        async def list_by_thread(
            self,
            _thread_id: str,
            *,
            user_id=None,
            limit: int = 100,
        ) -> list[SimpleNamespace]:
            runs = [
                SimpleNamespace(
                    run_id="boundary-run",
                    created_at="2026-07-05T00:00:00+00:00",
                    updated_at="2026-07-05T00:00:03+00:00",
                )
            ]
            if event_visible:
                runs.append(
                    SimpleNamespace(
                        run_id="exact-run",
                        created_at="2026-07-05T00:00:00+00:00",
                        updated_at="2026-07-05T00:00:07+00:00",
                    )
                )
            return runs

        @asynccontextmanager
        async def reserve_thread_operation(self, _thread_id: str, **kwargs):
            nonlocal event_visible
            self.reservations.append((_thread_id, kwargs))
            event_visible = True
            yield

    app.state.run_manager = RunManager()
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(
            f"/api/threads/{thread_id}/history",
            json={"limit": 10},
        )

    assert response.status_code == 200, response.text
    response_ai = response.json()[0]["values"]["messages"][1]
    assert response_ai["run_id"] == "boundary-run"
    assert response_ai["additional_kwargs"]["turn_duration"] == 3
    assert lookup_visibility == [False, True]

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_message_ids"] == {"ai-1": "exact-run"}
    assert latest.metadata["run_durations"]["exact-run"] == 7


def test_get_thread_history_revalidates_exact_attribution_after_reservation() -> None:
    """A newer exact event must replace the foreground mapping before persistence."""
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-exact-reservation-race"
    messages = [
        HumanMessage(
            id="human-1",
            content="Question",
            additional_kwargs={"run_id": "boundary-run"},
        ),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "00000000-0000-6000-8000-000000000015",
            messages,
            step=1,
        )
    )

    admitted = False
    lookup_states: list[bool] = []

    async def find_latest_ai_message_run_ids(
        _: str,
        message_ids: set[str],
        *,
        user_id=None,
    ) -> dict[str, str]:
        assert message_ids == {"ai-1"}
        lookup_states.append(admitted)
        return {"ai-1": "new-run" if admitted else "old-run"}

    class RunManager(_ThreadTestRunManager):
        async def list_by_thread(
            self,
            _thread_id: str,
            *,
            user_id=None,
            limit: int = 100,
        ) -> list[SimpleNamespace]:
            runs = [
                SimpleNamespace(
                    run_id="old-run",
                    created_at="2026-07-05T00:00:00+00:00",
                    updated_at="2026-07-05T00:00:04+00:00",
                )
            ]
            if admitted:
                runs.append(
                    SimpleNamespace(
                        run_id="new-run",
                        created_at="2026-07-05T00:00:00+00:00",
                        updated_at="2026-07-05T00:00:08+00:00",
                    )
                )
            return runs

        @asynccontextmanager
        async def reserve_thread_operation(self, _thread_id: str, **kwargs):
            nonlocal admitted
            self.reservations.append((_thread_id, kwargs))
            admitted = True
            yield

    app.state.run_manager = RunManager()
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(
            f"/api/threads/{thread_id}/history",
            json={"limit": 10},
        )

    assert response.status_code == 200, response.text
    response_ai = response.json()[0]["values"]["messages"][1]
    assert response_ai["run_id"] == "old-run"
    assert response_ai["additional_kwargs"]["turn_duration"] == 4
    assert lookup_states == [False, True]

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_message_ids"] == {"ai-1": "new-run"}
    assert latest.metadata["run_durations"]["new-run"] == 8


def test_get_thread_history_recomputes_duration_after_reservation() -> None:
    """A final run row must replace a stale foreground duration before persistence."""
    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-duration-reservation-race"
    messages = [
        HumanMessage(
            id="human-1",
            content="Question",
            additional_kwargs={"run_id": "run-1"},
        ),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(
        _write_checkpoint(
            checkpointer,
            thread_id,
            "00000000-0000-6000-8000-000000000016",
            messages,
            step=1,
        )
    )

    admitted = False
    lookup_states: list[bool] = []

    async def find_latest_ai_message_run_ids(
        _: str,
        message_ids: set[str],
        *,
        user_id=None,
    ) -> dict[str, str]:
        assert message_ids == {"ai-1"}
        lookup_states.append(admitted)
        return {"ai-1": "run-1"}

    class RunManager(_ThreadTestRunManager):
        async def list_by_thread(
            self,
            _thread_id: str,
            *,
            user_id=None,
            limit: int = 100,
        ) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    run_id="run-1",
                    created_at="2026-07-05T00:00:00+00:00",
                    updated_at=("2026-07-05T00:00:09+00:00" if admitted else "2026-07-05T00:00:03+00:00"),
                )
            ]

        @asynccontextmanager
        async def reserve_thread_operation(self, _thread_id: str, **kwargs):
            nonlocal admitted
            self.reservations.append((_thread_id, kwargs))
            admitted = True
            yield

    app.state.run_manager = RunManager()
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(
            f"/api/threads/{thread_id}/history",
            json={"limit": 10},
        )

    assert response.status_code == 200, response.text
    response_ai = response.json()[0]["values"]["messages"][1]
    assert response_ai["run_id"] == "run-1"
    assert response_ai["additional_kwargs"]["turn_duration"] == 3
    assert lookup_states == [False, True]

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_message_ids"] == {"ai-1": "run-1"}
    assert latest.metadata["run_durations"]["run-1"] == 9


def test_get_thread_history_backfills_legacy_durations_with_exact_event_run_id() -> None:
    app, _store, checkpointer = _build_thread_app()
    thread_id = "legacy-history-run-id"
    messages = [
        HumanMessage(id="human-1", content="Question", additional_kwargs={"run_id": "boundary-run"}),
        AIMessage(id="ai-1", content="Answer"),
        ToolMessage(id="tool-1", content="result", tool_call_id="call-1"),
    ]
    asyncio.run(_write_checkpoint(checkpointer, thread_id, "00000000-0000-6000-8000-000000000001", messages, step=1))

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                run_id="boundary-run",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:03+00:00",
            ),
            SimpleNamespace(
                run_id="exact-run",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:07+00:00",
            ),
        ]

    list_messages_calls: list[str] = []

    async def find_latest_ai_message_run_ids(thread: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        assert message_ids == {"ai-1"}
        list_messages_calls.append(thread)
        return {"ai-1": "exact-run"}

    reservation_owner = app.state.run_manager
    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        reserve_thread_operation=reservation_owner.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})
        second_response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    entry = response.json()[0]
    history_messages = entry["values"]["messages"]
    assert history_messages[1]["run_id"] == "exact-run"
    assert history_messages[1]["additional_kwargs"]["turn_duration"] == 7
    assert history_messages[2]["run_id"] == "boundary-run"
    assert "run_durations" not in entry["metadata"]
    assert list_messages_calls == [thread_id, thread_id]
    assert len(reservation_owner.reservations) == 1
    reserved_thread_id, reservation_kwargs = reservation_owner.reservations[0]
    assert reserved_thread_id == thread_id
    assert reservation_kwargs["kind"] is ThreadOperationKind.checkpoint_write
    assert isinstance(reservation_kwargs["user_id"], str)

    assert second_response.status_code == 200, second_response.text
    second_history_messages = second_response.json()[0]["values"]["messages"]
    assert second_history_messages[1]["run_id"] == "exact-run"
    assert second_history_messages[1]["additional_kwargs"]["turn_duration"] == 7

    latest = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert latest is not None
    assert latest.metadata["run_durations"] == {"exact-run": 7}
    assert latest.metadata["run_message_ids"] == {"ai-1": "exact-run"}


def test_get_thread_history_finds_ai_event_beyond_ten_thousand_newer_events() -> None:
    """#4949: no arbitrary page cap may turn an old exact run into a boundary run."""
    from deerflow.runtime.events.store.memory import MemoryRunEventStore

    app, _store, checkpointer = _build_thread_app()
    thread_id = "legacy-history-run-id-paginated"
    messages = [
        HumanMessage(id="human-1", content="Question", additional_kwargs={"run_id": "boundary-run"}),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(_write_checkpoint(checkpointer, thread_id, "00000000-0000-6000-8000-000000000002", messages, step=1))

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                run_id="boundary-run",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:03+00:00",
            ),
            SimpleNamespace(
                run_id="exact-run",
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:07+00:00",
            ),
        ]

    event_store = MemoryRunEventStore()
    events = [
        {
            "thread_id": thread_id,
            "run_id": "exact-run",
            "event_type": "llm.ai.response",
            "category": "message",
            "content": {"type": "ai", "id": "ai-1"},
        },
        *[
            {
                "thread_id": thread_id,
                "run_id": "noise-run",
                "event_type": "llm.ai.response",
                "category": "message",
                "content": {"type": "ai", "id": f"noise-{index}"},
            }
            for index in range(10_000)
        ],
    ]
    asyncio.run(event_store.put_batch(events))
    event_store.find_latest_ai_message_run_ids = AsyncMock(wraps=event_store.find_latest_ai_message_run_ids)

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = event_store

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    history_messages = response.json()[0]["values"]["messages"]
    assert history_messages[1]["run_id"] == "exact-run"
    assert history_messages[1]["additional_kwargs"]["turn_duration"] == 7
    assert event_store.find_latest_ai_message_run_ids.await_count == 2


def test_get_thread_history_sizes_initial_run_page_to_required_attributions() -> None:
    """A long thread should batch-hydrate its common migration path."""
    app, _store, checkpointer = _build_thread_app()
    thread_id = "legacy-history-run-page-sizing"
    run_count = 101
    messages = []
    runs = []
    message_run_ids: dict[str, str] = {}
    for index in range(run_count):
        boundary_run_id = f"boundary-{index}"
        exact_run_id = f"exact-{index}"
        message_id = f"ai-{index}"
        messages.extend(
            [
                HumanMessage(id=f"human-{index}", content=f"Question {index}", additional_kwargs={"run_id": boundary_run_id}),
                AIMessage(id=message_id, content=f"Answer {index}"),
            ]
        )
        message_run_ids[message_id] = exact_run_id
        runs.append(
            SimpleNamespace(
                run_id=exact_run_id,
                created_at="2026-07-05T00:00:00+00:00",
                updated_at="2026-07-05T00:00:05+00:00",
            )
        )

    asyncio.run(_write_checkpoint(checkpointer, thread_id, "00000000-0000-6000-8000-000000000020", messages, step=1))

    list_limits: list[int] = []

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        list_limits.append(limit)
        return runs[:limit]

    async def get(run_id: str, *, user_id=None) -> SimpleNamespace | None:
        return next((run for run in runs if run.run_id == run_id), None)

    get_mock = AsyncMock(side_effect=get)

    async def find_latest_ai_message_run_ids(_: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        assert message_ids == set(message_run_ids)
        return message_run_ids

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        get=get_mock,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    ai_messages = [message for message in response.json()[0]["values"]["messages"] if message["type"] == "ai"]
    assert len(ai_messages) == run_count
    assert ai_messages[-1]["additional_kwargs"]["turn_duration"] == 5
    assert list_limits == [run_count, run_count]
    get_mock.assert_not_awaited()


def test_get_thread_history_fetches_exact_run_older_than_default_run_page() -> None:
    """The event index may resolve a run outside RunManager's newest-100 page."""
    app, _store, checkpointer = _build_thread_app()
    thread_id = "legacy-history-old-exact-run"
    messages = [
        HumanMessage(id="human-1", content="Question", additional_kwargs={"run_id": "boundary-run"}),
        AIMessage(id="ai-1", content="Answer"),
    ]
    asyncio.run(_write_checkpoint(checkpointer, thread_id, "00000000-0000-6000-8000-000000000003", messages, step=1))

    boundary_run = SimpleNamespace(
        run_id="boundary-run",
        created_at="2026-07-05T00:00:00+00:00",
        updated_at="2026-07-05T00:00:03+00:00",
    )
    exact_run = SimpleNamespace(
        run_id="old-exact-run",
        created_at="2026-06-01T00:00:00+00:00",
        updated_at="2026-06-01T00:00:09+00:00",
    )
    get_calls: list[set[str]] = []

    async def list_by_thread(_: str, *, user_id=None, limit: int = 100) -> list[SimpleNamespace]:
        assert limit == 100
        return [boundary_run]

    async def get_many_by_thread(thread: str, run_ids: set[str], *, user_id=None) -> dict[str, SimpleNamespace]:
        assert thread == thread_id
        get_calls.append(run_ids)
        return {exact_run.run_id: exact_run}

    async def find_latest_ai_message_run_ids(_: str, message_ids: set[str], *, user_id=None) -> dict[str, str]:
        assert message_ids == {"ai-1"}
        return {"ai-1": exact_run.run_id}

    app.state.run_manager = SimpleNamespace(
        list_by_thread=list_by_thread,
        get_many_by_thread=get_many_by_thread,
        reserve_thread_operation=app.state.run_manager.reserve_thread_operation,
    )
    app.state.run_event_store = SimpleNamespace(find_latest_ai_message_run_ids=find_latest_ai_message_run_ids)

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    history_messages = response.json()[0]["values"]["messages"]
    assert history_messages[1]["run_id"] == exact_run.run_id
    assert history_messages[1]["additional_kwargs"]["turn_duration"] == 9
    assert get_calls == [{exact_run.run_id}, {exact_run.run_id}]


def test_get_thread_history_injects_turn_duration_once_per_run() -> None:
    """#4152: ``/history`` replays checkpoint messages on reload, so it must
    stamp ``turn_duration`` the same way the message endpoints do — once per
    run, on that run's last AI message — even when a run produced several AI
    messages."""
    from unittest.mock import AsyncMock, MagicMock

    from deerflow.runtime import RunRecord

    def _run(run_id: str, seconds: int) -> RunRecord:
        return RunRecord(
            run_id=run_id,
            thread_id="history-durations",
            assistant_id=None,
            status="success",
            on_disconnect="cancel",
            created_at="2026-06-20T10:00:00Z",
            updated_at=f"2026-06-20T10:00:{seconds:02d}Z",
        )

    app, _store, checkpointer = _build_thread_app()
    thread_id = "history-durations"

    messages = [
        HumanMessage(id="human-1", content="Hello", additional_kwargs={"run_id": "run-1"}),
        AIMessage(id="ai-1a", content="Before tools"),
        AIMessage(id="ai-1b", content="Final answer"),
        HumanMessage(id="human-2", content="Again", additional_kwargs={"run_id": "run-2"}),
        AIMessage(id="ai-2", content="Second answer"),
    ]
    asyncio.run(_write_checkpoint(checkpointer, thread_id, "0001", messages, step=1))

    run_manager = AsyncMock()
    run_manager.list_by_thread = AsyncMock(return_value=[_run("run-1", 5), _run("run-2", 9)])
    run_manager.reserve_thread_operation = _ThreadTestRunManager().reserve_thread_operation
    event_store = MagicMock()
    event_store.find_latest_ai_message_run_ids = AsyncMock(return_value={})
    app.state.run_manager = run_manager
    app.state.run_event_store = event_store

    with TestClient(app) as client:
        response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert response.status_code == 200, response.text
    replayed = response.json()[0]["values"]["messages"]

    assert "turn_duration" not in (replayed[0].get("additional_kwargs") or {})
    assert "turn_duration" not in (replayed[1].get("additional_kwargs") or {})
    assert replayed[2]["additional_kwargs"]["turn_duration"] == 5
    assert "turn_duration" not in (replayed[3].get("additional_kwargs") or {})
    assert replayed[4]["additional_kwargs"]["turn_duration"] == 9


def test_stamp_turn_duration_recovers_from_non_mapping_additional_kwargs(caplog) -> None:
    from app.gateway.routers.thread_runs import stamp_turn_duration_on_last_ai

    messages = [{"seq": 7, "run_id": "run-1", "type": "ai", "additional_kwargs": "legacy"}]
    with caplog.at_level("WARNING", logger="app.gateway.routers.thread_runs"):
        stamp_turn_duration_on_last_ai(messages, {"run-1": 4}, thread_id="thread-1")

    assert messages[0]["additional_kwargs"] == {"turn_duration": 4}
    assert any("thread thread-1" in record.message and "row seq 7" in record.message for record in caplog.records)


# ── branch threads from completed assistant turns ─────────────────────────────


@pytest.mark.parametrize("source_checkpoint_count", [3, 473], ids=["short-turn", "long-turn"])
def test_branch_thread_can_prepare_regenerate_without_branch_run_events(source_checkpoint_count: int) -> None:
    app, _store, checkpointer = _build_thread_app()
    app.include_router(thread_runs.router)
    source_thread_id = "source-regenerate"
    source_run_id = "source-run"

    async def list_messages(_thread_id: str, *, limit: int, **_kwargs) -> list[dict]:
        assert limit == thread_runs.REGENERATE_HISTORY_SCAN_LIMIT
        return []

    async def list_by_thread(_thread_id: str, *, user_id=None, limit: int = 100) -> list:
        return []

    app.state.run_event_store = SimpleNamespace(list_messages=list_messages)
    app.state.run_manager.list_by_thread = list_by_thread

    human = HumanMessage(id="human-1", content="Question", additional_kwargs={"run_id": source_run_id})
    ai = AIMessage(id="ai-1", content="Answer")

    async def seed_turn(parent_config: dict) -> None:
        for step in range(1, source_checkpoint_count):
            messages = [human, ai] if step == source_checkpoint_count - 1 else [human]
            parent_config = await _write_checkpoint(
                checkpointer,
                source_thread_id,
                str(uuid6()),
                messages,
                step=step,
                metadata={"created_at": "2026-07-05T00:00:00+00:00"},
                parent_config=parent_config,
            )

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": source_thread_id, "metadata": {}})
        assert created.status_code == 200, created.text

        initial = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}))
        assert initial is not None
        asyncio.run(seed_turn(initial.config))

        branch_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-1", "message_ids": ["ai-1"]},
        )
        assert branch_response.status_code == 200, branch_response.text
        branch_thread_id = branch_response.json()["thread_id"]

        prepare_response = client.post(
            f"/api/threads/{branch_thread_id}/runs/regenerate/prepare",
            json={"message_id": "ai-1"},
        )

    assert prepare_response.status_code == 200, prepare_response.text
    prepared = prepare_response.json()
    assert prepared["target_run_id"] == source_run_id
    branch_base_id = prepared["checkpoint"]["checkpoint_id"]
    assert prepared["input"]["messages"][0]["id"] == "human-1"
    assert prepared["input"]["messages"][0]["content"] == [{"type": "text", "text": "Question"}]

    branch_base = asyncio.run(
        checkpointer.aget_tuple(
            {
                "configurable": {
                    "thread_id": branch_thread_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": branch_base_id,
                }
            }
        )
    )
    assert branch_base is not None
    assert branch_base.checkpoint.get("channel_values", {}).get("messages", []) == []


def test_branch_replay_deadline_returns_504_and_logs_exception(monkeypatch, caplog) -> None:
    from app.gateway import checkpoint_lineage

    app, _store, _checkpointer = _build_thread_app()
    thread_id = "source-replay-deadline"
    monkeypatch.setattr(checkpoint_lineage, "_REPLAY_LINEAGE_LOOKUP_TIMEOUT_SECONDS", 0)

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": thread_id})
        assert created.status_code == 200, created.text
        _seed_branchable_thread(app, thread_id)
        response = client.post(f"/api/threads/{thread_id}/branches", json={"message_id": "ai-1"})

    assert response.status_code == 504, response.text
    assert response.json()["detail"] == "Timed out resolving the checkpoint before the target user message"
    assert any(thread_id in record.message and record.exc_info for record in caplog.records)


def test_branch_thread_from_older_assistant_turn_creates_truncated_thread() -> None:
    app, store, checkpointer = _build_thread_app()
    source_thread_id = "source-thread"

    human_1 = HumanMessage(id="human-1", content="First question")
    ai_1 = AIMessage(id="ai-1", content="First answer")
    human_2 = HumanMessage(id="human-2", content="Second question")
    ai_2 = AIMessage(id="ai-2", content="Second answer")
    human_3 = HumanMessage(id="human-3", content="Third question")
    ai_3 = AIMessage(id="ai-3", content="Third answer")

    async def _seed(parent_config: dict) -> dict:
        after_human_1 = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human_1], step=1, parent_config=parent_config)
        after_ai_1 = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human_1, ai_1], step=2, parent_config=after_human_1)
        after_human_2 = await _write_checkpoint(
            checkpointer,
            source_thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2],
            step=3,
            parent_config=after_ai_1,
        )
        after_ai_2 = await _write_checkpoint(
            checkpointer,
            source_thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2, ai_2],
            step=4,
            parent_config=after_human_2,
        )
        after_human_3 = await _write_checkpoint(
            checkpointer,
            source_thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2, ai_2, human_3],
            step=5,
            parent_config=after_ai_2,
        )
        await _write_checkpoint(
            checkpointer,
            source_thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2, ai_2, human_3, ai_3],
            step=6,
            parent_config=after_human_3,
        )
        return after_ai_2

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "agent"})
        assert created.status_code == 200, created.text
        initial = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}))
        assert initial is not None
        target_checkpoint_config = asyncio.run(_seed(initial.config))
        asyncio.run(
            store.aput(
                THREADS_NS,
                source_thread_id,
                {
                    "thread_id": source_thread_id,
                    "assistant_id": "agent",
                    "user_id": None,
                    "status": "idle",
                    "created_at": "2026-07-05T00:00:00Z",
                    "updated_at": "2026-07-05T00:00:00Z",
                    "display_name": "Original chat",
                    "metadata": {},
                },
            )
        )

        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"]},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        new_thread_id = body["thread_id"]
        sibling_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"]},
        )
        assert sibling_response.status_code == 200, sibling_response.text
        sibling_thread_id = sibling_response.json()["thread_id"]
        explicit_collision_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"], "title": "Original chat (4)"},
        )
        assert explicit_collision_response.status_code == 200, explicit_collision_response.text
        explicit_collision_thread_id = explicit_collision_response.json()["thread_id"]
        after_explicit_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"]},
        )
        assert after_explicit_response.status_code == 200, after_explicit_response.text
        after_explicit_thread_id = after_explicit_response.json()["thread_id"]
        nested_response = client.post(
            f"/api/threads/{new_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"]},
        )
        assert nested_response.status_code == 200, nested_response.text
        nested_thread_id = nested_response.json()["thread_id"]
        rename_response = client.post(
            f"/api/threads/{new_thread_id}/state",
            json={"values": {"title": "Report Q4"}},
        )
        assert rename_response.status_code == 200, rename_response.text
        renamed_branch_response = client.post(
            f"/api/threads/{new_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"]},
        )
        assert renamed_branch_response.status_code == 200, renamed_branch_response.text
        renamed_branch_thread_id = renamed_branch_response.json()["thread_id"]
        explicit_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-2", "message_ids": ["ai-2"], "title": "Deliberate branch title"},
        )
        assert explicit_response.status_code == 200, explicit_response.text
        explicit_thread_id = explicit_response.json()["thread_id"]
        state_response = client.get(f"/api/threads/{new_thread_id}/state")
        sibling_state_response = client.get(f"/api/threads/{sibling_thread_id}/state")
        explicit_collision_state_response = client.get(f"/api/threads/{explicit_collision_thread_id}/state")
        after_explicit_state_response = client.get(f"/api/threads/{after_explicit_thread_id}/state")
        nested_state_response = client.get(f"/api/threads/{nested_thread_id}/state")
        renamed_branch_state_response = client.get(f"/api/threads/{renamed_branch_thread_id}/state")
        explicit_state_response = client.get(f"/api/threads/{explicit_thread_id}/state")
        search_response = client.post("/api/threads/search", json={"limit": 10})

    assert body["parent_thread_id"] == source_thread_id
    assert body["parent_checkpoint_id"] == target_checkpoint_config["configurable"]["checkpoint_id"]
    assert body["branched_from_message_id"] == "ai-2"
    assert body["workspace_clone_mode"] == "skipped_historical_turn"

    assert state_response.status_code == 200, state_response.text
    state_values = state_response.json()["values"]
    messages = state_values["messages"]
    assert [message["id"] for message in messages] == ["human-1", "ai-1", "human-2", "ai-2"]
    assert "Third answer" not in [message.get("content") for message in messages]
    assert state_values["title"] == "Report Q4"
    assert sibling_state_response.status_code == 200, sibling_state_response.text
    assert sibling_state_response.json()["values"]["title"] == "Original chat (3)"
    assert explicit_collision_state_response.status_code == 200, explicit_collision_state_response.text
    assert explicit_collision_state_response.json()["values"]["title"] == "Original chat (4)"
    assert after_explicit_state_response.status_code == 200, after_explicit_state_response.text
    assert after_explicit_state_response.json()["values"]["title"] == "Original chat (5)"
    assert nested_state_response.status_code == 200, nested_state_response.text
    assert nested_state_response.json()["values"]["title"] == "Original chat (3)"
    assert renamed_branch_state_response.status_code == 200, renamed_branch_state_response.text
    assert renamed_branch_state_response.json()["values"]["title"] == "Report Q4 (2)"
    assert explicit_state_response.status_code == 200, explicit_state_response.text
    assert explicit_state_response.json()["values"]["title"] == "Deliberate branch title"
    assert search_response.status_code == 200, search_response.text
    branch_entry = next(item for item in search_response.json() if item["thread_id"] == new_thread_id)
    assert branch_entry["values"]["title"] == "Report Q4"
    assert "branch_title_sequence" not in branch_entry["metadata"]
    sibling_entry = next(item for item in search_response.json() if item["thread_id"] == sibling_thread_id)
    assert sibling_entry["values"]["title"] == "Original chat (3)"
    assert sibling_entry["metadata"]["branch_title_sequence"] == 3
    explicit_collision_entry = next(item for item in search_response.json() if item["thread_id"] == explicit_collision_thread_id)
    assert explicit_collision_entry["values"]["title"] == "Original chat (4)"
    assert "branch_title_sequence" not in explicit_collision_entry["metadata"]
    after_explicit_entry = next(item for item in search_response.json() if item["thread_id"] == after_explicit_thread_id)
    assert after_explicit_entry["values"]["title"] == "Original chat (5)"
    assert after_explicit_entry["metadata"]["branch_title_sequence"] == 5
    nested_entry = next(item for item in search_response.json() if item["thread_id"] == nested_thread_id)
    assert nested_entry["values"]["title"] == "Original chat (3)"
    renamed_branch_entry = next(item for item in search_response.json() if item["thread_id"] == renamed_branch_thread_id)
    assert renamed_branch_entry["values"]["title"] == "Report Q4 (2)"
    assert renamed_branch_entry["metadata"]["branch_title_sequence"] == 2
    explicit_entry = next(item for item in search_response.json() if item["thread_id"] == explicit_thread_id)
    assert explicit_entry["values"]["title"] == "Deliberate branch title"
    assert "branch_title_sequence" not in explicit_entry["metadata"]
    branch_reservations = [reservation for reservation in app.state.run_manager.reservations if reservation[1]["kind"] == ThreadOperationKind.branch]
    assert len(branch_reservations) == 7


def test_branch_thread_uses_materialized_history_and_overwrites_fresh_seed(monkeypatch) -> None:
    app, _store, _checkpointer = _build_thread_app()
    source_thread_id = "source-materialized"
    messages = [
        HumanMessage(id="h1", content="First question"),
        AIMessage(id="a1", content="First answer"),
        HumanMessage(id="h2", content="Second question"),
        AIMessage(id="a2", content="Second answer"),
    ]

    def snapshot(checkpoint_id: str, materialized_messages: list[object], *, parent_id: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            values={"messages": materialized_messages, "title": "Materialized title"},
            config={
                "configurable": {
                    "thread_id": source_thread_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": checkpoint_id,
                }
            },
            metadata={"step": int(checkpoint_id[-1])},
            parent_config=(
                {
                    "configurable": {
                        "thread_id": source_thread_id,
                        "checkpoint_ns": "",
                        "checkpoint_id": parent_id,
                    }
                }
                if parent_id is not None
                else None
            ),
        )

    source_accessor = SimpleNamespace()
    source_history = [
        snapshot("ckpt-2", messages, parent_id="ckpt-1"),
        snapshot("ckpt-1", messages[:2], parent_id="ckpt-0"),
        snapshot("ckpt-0", []),
    ]
    branch_updates: list[tuple[dict, dict, str | None]] = []

    async def source_ahistory(config, *, limit=None):
        assert config["configurable"]["thread_id"] == source_thread_id
        assert limit == threads._BRANCH_HISTORY_RAW_SCAN_LIMIT
        return source_history

    async def source_aget(config):
        checkpoint_id = config["configurable"]["checkpoint_id"]
        return next(item for item in source_history if item.config["configurable"]["checkpoint_id"] == checkpoint_id)

    async def branch_aupdate(config, values, *, as_node=None):
        branch_updates.append((config, values, as_node))
        return {
            "configurable": {
                "thread_id": config["configurable"]["thread_id"],
                "checkpoint_ns": "",
                "checkpoint_id": f"branch-{len(branch_updates)}",
            }
        }

    source_accessor.ahistory = source_ahistory
    source_accessor.aget = source_aget
    branch_accessor = SimpleNamespace(aupdate=branch_aupdate)

    async def build_accessor(_request, *, thread_id, assistant_id=None, checkpoint_id=None):
        assert thread_id == source_thread_id
        return source_accessor, {
            "configurable": {
                "thread_id": source_thread_id,
                "checkpoint_ns": "",
            }
        }

    def build_mutation_accessor(_request, *, thread_id, as_node, checkpoint_id=None, state_schema=None):
        return branch_accessor, {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
            }
        }

    monkeypatch.setattr(threads, "abuild_checkpoint_state_accessor", AsyncMock(side_effect=build_accessor))
    monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", build_mutation_accessor)

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "agent"},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a1", "message_ids": ["a1"]},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["parent_checkpoint_id"] == "ckpt-1"
    assert len(branch_updates) == 2
    replay_config, replay_values, replay_node = branch_updates[0]
    assert isinstance(replay_values["messages"], Overwrite)
    assert replay_values["messages"].value == []
    assert replay_config["configurable"]["thread_id"] == body["thread_id"]
    assert replay_config["metadata"]["source"] == "branch"
    assert replay_node == "branch"

    head_config, head_values, head_node = branch_updates[1]
    assert isinstance(head_values["messages"], Overwrite)
    assert [message.id for message in head_values["messages"].value] == ["h1", "a1"]
    assert head_config["configurable"]["checkpoint_id"] == "branch-1"
    assert head_config["metadata"]["source"] == "branch"
    assert head_node == "branch"


@pytest.mark.parametrize(
    ("include_replay_base", "expected_message_ids"),
    [
        (True, [[], ["h1", "a1"]]),
        (False, [["h1", "a1"]]),
    ],
    ids=["chronological-replay-base", "legacy-single-checkpoint"],
)
def test_branch_thread_preserves_unlinked_legacy_histories(
    monkeypatch,
    include_replay_base: bool,
    expected_message_ids: list[list[str]],
) -> None:
    app, _store, _checkpointer = _build_thread_app()
    source_thread_id = "source-unlinked"
    messages = [
        HumanMessage(id="h1", content="Question"),
        AIMessage(id="a1", content="Answer"),
    ]

    def snapshot(checkpoint_id: str, snapshot_messages: list[object], *, duration_only: bool = False) -> SimpleNamespace:
        return SimpleNamespace(
            values={"messages": snapshot_messages},
            config={
                "configurable": {
                    "thread_id": source_thread_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": checkpoint_id,
                }
            },
            metadata={"writes": {"runtime_run_duration": 1}} if duration_only else {},
            parent_config=None,
        )

    source_history = [snapshot("ckpt-1", messages)]
    if include_replay_base:
        source_history.extend(
            [
                snapshot("ckpt-duration", [], duration_only=True),
                snapshot("ckpt-0", []),
            ]
        )

    history_limits: list[int | None] = []

    async def source_ahistory(config, *, limit=None):
        assert config["configurable"]["thread_id"] == source_thread_id
        history_limits.append(limit)
        return source_history

    async def unexpected_lineage_read(_config):
        raise AssertionError("unlinked checkpoints must use chronological history")

    branch_updates: list[dict] = []

    async def branch_aupdate(config, values, *, as_node=None):
        assert as_node == "branch"
        branch_updates.append(values)
        return {
            "configurable": {
                "thread_id": config["configurable"]["thread_id"],
                "checkpoint_ns": "",
                "checkpoint_id": f"branch-{len(branch_updates)}",
            }
        }

    source_accessor = SimpleNamespace(ahistory=source_ahistory, aget=unexpected_lineage_read)
    branch_accessor = SimpleNamespace(aupdate=branch_aupdate)

    async def build_accessor(_request, *, thread_id, assistant_id=None, checkpoint_id=None):
        assert thread_id == source_thread_id
        return source_accessor, {
            "configurable": {
                "thread_id": source_thread_id,
                "checkpoint_ns": "",
            }
        }

    def build_mutation_accessor(_request, *, thread_id, as_node, checkpoint_id=None, state_schema=None):
        return branch_accessor, {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
            }
        }

    monkeypatch.setattr(threads, "abuild_checkpoint_state_accessor", AsyncMock(side_effect=build_accessor))
    monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", build_mutation_accessor)

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "agent"},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a1", "message_ids": ["a1"]},
        )

    assert response.status_code == 200, response.text
    assert response.json()["parent_checkpoint_id"] == "ckpt-1"
    assert [[message.id for message in update["messages"].value] for update in branch_updates] == expected_message_ids
    assert history_limits == [
        threads._BRANCH_HISTORY_RAW_SCAN_LIMIT,
        threads._BRANCH_HISTORY_RAW_SCAN_LIMIT,
        threads._BRANCH_HISTORY_RAW_SCAN_LIMIT,
    ]


def test_branch_history_scans_budget_for_duration_only_checkpoints() -> None:
    target = SimpleNamespace(
        values={
            "messages": [
                HumanMessage(id="h1", content="Question"),
                AIMessage(id="a1", content="Answer"),
            ]
        },
        config={
            "configurable": {
                "thread_id": "source-duration-budget",
                "checkpoint_ns": "",
                "checkpoint_id": "target",
            }
        },
        metadata={},
    )
    duration_only = [
        SimpleNamespace(
            values={"messages": []},
            config={
                "configurable": {
                    "thread_id": "source-duration-budget",
                    "checkpoint_ns": "",
                    "checkpoint_id": f"duration-{index}",
                }
            },
            metadata={"writes": {"runtime_run_duration": index}},
        )
        for index in range(threads._BRANCH_HISTORY_SCAN_LIMIT)
    ]
    history = [*duration_only, target]
    limits: list[int | None] = []

    async def ahistory(_config, *, limit=None):
        limits.append(limit)
        return history[:limit]

    accessor = SimpleNamespace(ahistory=ahistory)
    config = {"configurable": {"thread_id": "source-duration-budget", "checkpoint_ns": ""}}

    found = asyncio.run(threads._find_branch_checkpoint(accessor, config, {"a1"}))
    targets_latest = asyncio.run(threads._branch_targets_latest_turn(accessor, config, {"a1"}))

    assert found is target
    assert targets_latest is True
    assert limits == [threads._BRANCH_HISTORY_RAW_SCAN_LIMIT, threads._BRANCH_HISTORY_RAW_SCAN_LIMIT]


def test_branch_thread_real_mutation_graph_finishes_without_scheduling(monkeypatch) -> None:
    app, _store, _checkpointer = _build_thread_app()
    app.state.checkpoint_channel_mode = "delta"
    source_thread_id = "source-real-branch"
    messages = [
        HumanMessage(id="h1", content="First question"),
        AIMessage(id="a1", content="First answer"),
        HumanMessage(id="h2", content="Second question"),
        AIMessage(id="a2", content="Second answer"),
    ]

    def snapshot(checkpoint_id: str, materialized_messages: list[object], *, parent_id: str | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            values={"messages": materialized_messages},
            config={
                "configurable": {
                    "thread_id": source_thread_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": checkpoint_id,
                }
            },
            metadata={},
            parent_config=(
                {
                    "configurable": {
                        "thread_id": source_thread_id,
                        "checkpoint_ns": "",
                        "checkpoint_id": parent_id,
                    }
                }
                if parent_id is not None
                else None
            ),
        )

    source_history = [
        snapshot("ckpt-2", messages, parent_id="ckpt-1"),
        snapshot("ckpt-1", messages[:2], parent_id="ckpt-0"),
        snapshot("ckpt-0", []),
    ]
    source_accessor = SimpleNamespace(
        ahistory=AsyncMock(return_value=source_history),
        aget=AsyncMock(side_effect=lambda config: next(item for item in source_history if item.config["configurable"]["checkpoint_id"] == config["configurable"]["checkpoint_id"])),
    )

    async def source_builder(_request, *, thread_id, assistant_id=None, checkpoint_id=None):
        if thread_id != source_thread_id:
            raise AssertionError("fresh branches must use the dedicated mutation graph")
        return source_accessor, {
            "configurable": {
                "thread_id": source_thread_id,
                "checkpoint_ns": "",
            }
        }

    real_mutation_builder = gateway_services.build_checkpoint_state_mutation_accessor
    monkeypatch.setattr(threads, "abuild_checkpoint_state_accessor", AsyncMock(side_effect=source_builder))
    monkeypatch.setattr(
        threads,
        "build_checkpoint_state_mutation_accessor",
        real_mutation_builder,
        raising=False,
    )

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "agent"},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a1", "message_ids": ["a1"]},
        )

    assert response.status_code == 200, response.text
    new_thread_id = response.json()["thread_id"]
    accessor, config = real_mutation_builder(
        SimpleNamespace(app=app),
        thread_id=new_thread_id,
        as_node="branch",
    )
    branch_snapshot = asyncio.run(accessor.aget(config))
    assert [message.id for message in branch_snapshot.values["messages"]] == ["h1", "a1"]
    assert branch_snapshot.next == ()
    assert branch_snapshot.metadata["deerflow_branch"] is True
    assert branch_snapshot.metadata["branch_parent_checkpoint_id"] == "ckpt-1"


def _wire_extension_agent(monkeypatch, app, checkpointer, mode):
    """Stub only the infra context + assistant factory; keep builders real.

    The production resolution path stays live: thread record -> assistant_id
    -> resolve_agent_factory -> effective graph (base schema for ``mode`` plus
    a non-identity reducer channel contributed by AgentMiddleware.state_schema).
    """
    import operator
    from typing import Annotated, NotRequired, TypedDict

    from langchain.agents import create_agent
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    from deerflow.agents.thread_state import get_thread_state_schema

    class ExtensionState(TypedDict):
        ext_list: NotRequired[Annotated[list[str], operator.add]]

    class ExtensionMiddleware(AgentMiddleware):
        state_schema = ExtensionState

    app.state.checkpoint_channel_mode = mode
    model = FakeMessagesListChatModel(responses=[AIMessage(content="ok")])

    def custom_factory(*, config=None):
        return create_agent(model, middleware=[ExtensionMiddleware()], state_schema=get_thread_state_schema(mode))

    def default_factory(*, config=None):
        return create_agent(model, state_schema=get_thread_state_schema(mode))

    def selective_factory(assistant_id):
        # Only the thread's recorded assistant yields the extension graph;
        # unresolved assistant_id must materialize with the default schema so
        # the tests actually guard the resolution boundary.
        return custom_factory if assistant_id == "extension-agent" else default_factory

    ctx = SimpleNamespace(checkpointer=checkpointer, store=None, checkpoint_channel_mode=mode, app_config=None)
    monkeypatch.setattr(gateway_services, "get_run_context", lambda _request: ctx)
    monkeypatch.setattr(gateway_services, "resolve_agent_factory", selective_factory)
    monkeypatch.setattr(threads, "abuild_checkpoint_state_accessor", gateway_services.abuild_checkpoint_state_accessor)
    monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", gateway_services.build_checkpoint_state_mutation_accessor)
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_accessor", gateway_services.build_thread_checkpoint_state_accessor)
    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", gateway_services.build_thread_checkpoint_state_mutation_accessor)
    monkeypatch.setattr(thread_runs, "build_thread_checkpoint_state_accessor", gateway_services.build_thread_checkpoint_state_accessor)
    return custom_factory


async def _seed_extension_source(checkpointer, custom_factory, mode, source_thread_id, *, agent_name=None):
    accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
    config = {"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}
    if agent_name is not None:
        config["metadata"] = {CHECKPOINT_AGENT_NAME_METADATA_KEY: agent_name}
    await accessor.aupdate(
        config,
        {"messages": [HumanMessage(id="h1", content="question")], "ext_list": ["merged"]},
        as_node="model",
    )
    await accessor.aupdate(
        config,
        {"messages": [AIMessage(id="a1", content="answer")], "ext_list": ["payload"]},
        as_node="model",
    )
    await accessor.aupdate(
        config,
        {
            "messages": [
                HumanMessage(
                    id="h2",
                    content="follow-up",
                    additional_kwargs={"run_id": "source-run"},
                )
            ]
        },
        as_node="model",
    )
    await accessor.aupdate(
        config,
        {"messages": [AIMessage(id="a2", content="follow-up answer")]},
        as_node="model",
    )


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_state_endpoints_preserve_extension_reducer_channels(monkeypatch, mode) -> None:
    """A non-identity middleware reducer channel survives state endpoints.

    GET /state must return the extension value (resolved via the thread's
    assistant_id), POST /state must replace it, and branch must preserve it
    byte-for-byte by copying reducer channels with Overwrite semantics. The
    copied pre-user checkpoint must also remain materializable for regenerate.
    """
    app, _store, checkpointer = _build_thread_app()
    app.include_router(thread_runs.router)
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)

    async def list_messages(_thread_id: str, *, limit: int, **_kwargs) -> list[dict]:
        assert limit == thread_runs.REGENERATE_HISTORY_SCAN_LIMIT
        return []

    async def list_by_thread(_thread_id: str, *, user_id=None, limit: int = 100) -> list:
        return []

    app.state.run_event_store = SimpleNamespace(list_messages=list_messages)
    app.state.run_manager.list_by_thread = list_by_thread

    recorded_updates: list[dict] = []
    real_mutation_builder = gateway_services.build_checkpoint_state_mutation_accessor

    def recording_mutation_builder(request, *, thread_id, as_node, checkpoint_id=None, state_schema=None):
        accessor, config = real_mutation_builder(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id, state_schema=state_schema)
        original_aupdate = accessor.aupdate

        async def recording_aupdate(config, values, *, as_node=None):
            recorded_updates.append(dict(values))
            return await original_aupdate(config, values, as_node=as_node)

        accessor.aupdate = recording_aupdate
        return accessor, config

    monkeypatch.setattr(gateway_services, "build_checkpoint_state_mutation_accessor", recording_mutation_builder)
    monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", recording_mutation_builder)

    source_thread_id = "extension-source"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text

        # Seed after creation: create_thread writes an empty head checkpoint.
        asyncio.run(
            _seed_extension_source(
                checkpointer,
                custom_factory,
                mode,
                source_thread_id,
                agent_name="stateless-worker",
            )
        )

        read_response = client.get(f"/api/threads/{source_thread_id}/state")
        assert read_response.status_code == 200, read_response.text
        assert read_response.json()["values"]["ext_list"] == ["merged", "payload"]

        update_response = client.post(
            f"/api/threads/{source_thread_id}/state",
            json={"values": {"ext_list": ["replaced"]}},
        )
        assert update_response.status_code == 200, update_response.text
        assert update_response.json()["values"]["ext_list"] == ["replaced"]

        branch_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a2", "message_ids": ["a2"]},
        )
        assert branch_response.status_code == 200, branch_response.text
        branch_thread_id = branch_response.json()["thread_id"]

        prepare_response = client.post(
            f"/api/threads/{branch_thread_id}/runs/regenerate/prepare",
            json={"message_id": "a2"},
        )
        assert prepare_response.status_code == 200, prepare_response.text

    # The branch write must copy every reducer channel with replace semantics.
    branch_update = recorded_updates[-1]
    assert isinstance(branch_update["ext_list"], Overwrite)
    assert branch_update["ext_list"].value == ["replaced"]
    assert isinstance(branch_update["messages"], Overwrite)

    async def materialize(thread_id):
        accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
        return await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})

    branch_snapshot = asyncio.run(materialize(branch_thread_id))
    branch_values = branch_snapshot.values
    assert branch_values["ext_list"] == ["replaced"]
    assert [message.id for message in branch_values["messages"]] == ["h1", "a1", "h2", "a2"]
    assert branch_snapshot.metadata[CHECKPOINT_AGENT_NAME_METADATA_KEY] == "stateless-worker"

    prepared = prepare_response.json()
    assert prepared["target_run_id"] == "source-run"
    assert prepared["input"]["messages"][0]["id"] == "h2"
    base_accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
    base_snapshot = asyncio.run(
        base_accessor.aget(
            {
                "configurable": {
                    "thread_id": branch_thread_id,
                    "checkpoint_ns": prepared["checkpoint"]["checkpoint_ns"],
                    "checkpoint_id": prepared["checkpoint"]["checkpoint_id"],
                }
            }
        )
    )
    base_values = base_snapshot.values
    assert [message.id for message in base_values["messages"]] == ["h1", "a1"]
    assert base_snapshot.metadata[CHECKPOINT_AGENT_NAME_METADATA_KEY] == "stateless-worker"


async def _seed_branch_history_source(checkpointer, custom_factory, mode, source_thread_id):
    """Seed a completed turn whose history includes hidden and tool messages."""
    accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
    config = {"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}
    await accessor.aupdate(
        config,
        {
            "messages": [
                HumanMessage(id="h1", content="question"),
                HumanMessage(id="h-hidden", content="internal", additional_kwargs={"hide_from_ui": True}),
            ]
        },
        as_node="model",
    )
    await accessor.aupdate(
        config,
        {
            "messages": [
                ToolMessage(id="t1", content="tool output", tool_call_id="call-1"),
                AIMessage(id="a1", content="answer"),
            ]
        },
        as_node="model",
    )


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_branch_seeds_run_events_with_parent_history(monkeypatch, mode) -> None:
    """Branching must seed the branch's run-event feed with the parent history.

    The thread feed (``GET /messages`` / ``/messages/page``) reads the
    run-event store, not checkpoints; without seeding, a fresh branch has no
    message rows, so the inherited history vanishes from the UI as soon as
    the branch's first run refreshes the feed (#4380 problem 2).
    """
    from deerflow.runtime.events.store.memory import MemoryRunEventStore

    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    event_store = MemoryRunEventStore()
    app.state.run_event_store = event_store
    source_thread_id = f"branch-history-source-{mode}"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text

        asyncio.run(_seed_branch_history_source(checkpointer, custom_factory, mode, source_thread_id))

        branch_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a1", "message_ids": ["a1"]},
        )
        assert branch_response.status_code == 200, branch_response.text
        branch_thread_id = branch_response.json()["thread_id"]

    rows = asyncio.run(event_store.list_messages(branch_thread_id, user_id=None))

    # The visible parent history is seeded in order; hidden messages are not.
    assert [row["content"]["id"] for row in rows] == ["h1", "t1", "a1"]
    assert [row["event_type"] for row in rows] == ["llm.human.input", "llm.tool.result", "llm.ai.response"]
    assert all(row["category"] == "message" for row in rows)
    # One synthetic run per inherited turn (#4458): this source has a single turn.
    assert all(row["run_id"] == f"branch-seed-{branch_thread_id}-1" for row in rows)
    assert all((row.get("metadata") or {}).get("branch_seed") is True for row in rows)
    seqs = [row["seq"] for row in rows]
    assert seqs == sorted(seqs)
    assert branch_response.json()["history_seed_mode"] == "seeded"

    # The parent thread's feed stays untouched.
    assert asyncio.run(event_store.list_messages(source_thread_id, user_id=None)) == []


def test_branch_history_seed_failure_keeps_branch_usable(monkeypatch) -> None:
    """A seeding failure must degrade, not fail the branch (best-effort)."""

    class _ExplodingStore:
        async def put_batch(self, events):
            raise RuntimeError("event store down")

    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, "full")
    app.state.run_event_store = _ExplodingStore()
    source_thread_id = "branch-history-source-failure"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text

        asyncio.run(_seed_branch_history_source(checkpointer, custom_factory, "full", source_thread_id))

        branch_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a1", "message_ids": ["a1"]},
        )

    assert branch_response.status_code == 200, branch_response.text
    assert branch_response.json()["history_seed_mode"] == "failed"


async def _seed_union_channel_source(checkpointer, custom_factory, mode, source_thread_id):
    """Seed a completed turn plus Union-typed reducer channels (sandbox/goal/todos)."""
    accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
    config = {"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}
    await accessor.aupdate(
        config,
        {"messages": [HumanMessage(id="h1", content="question")], "goal": {"objective": "ship the fix"}},
        as_node="model",
    )
    await accessor.aupdate(
        config,
        {
            "messages": [AIMessage(id="a1", content="answer")],
            "todos": [{"content": "write tests", "status": "pending"}],
            "sandbox": {"sandbox_id": "local:parent-thread"},
            "thread_data": {"workspace_path": "/parent/workspace"},
            "task_history": {"scope": "parent-scope", "batches": ["a" * 64], "status": "available"},
            "task_notes": {"next": {"content": "verify the batch", "authority": "model_report"}},
        },
        as_node="model",
    )


def _branch_union_channel_thread(monkeypatch, mode):
    """Drive POST /branches on a source seeded with Union-typed channels; return branch values."""
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    source_thread_id = f"union-branch-source-{mode}"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text

        asyncio.run(_seed_union_channel_source(checkpointer, custom_factory, mode, source_thread_id))

        branch_response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "a1", "message_ids": ["a1"]},
        )
        assert branch_response.status_code == 200, branch_response.text
        branch_thread_id = branch_response.json()["thread_id"]

    async def materialize():
        accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
        snapshot = await accessor.aget({"configurable": {"thread_id": branch_thread_id, "checkpoint_ns": ""}})
        return snapshot.values

    return asyncio.run(materialize())


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_branch_copies_union_typed_reducer_channels_as_plain_values(monkeypatch, mode) -> None:
    """Branching must not persist Overwrite wrappers into the fresh thread (#4380).

    Union-typed reducer channels (``goal``, ``todos``, ``promoted``,
    ``sandbox``) have no constructible default, so they start MISSING on the
    branch thread; an ``Overwrite`` first write that isn't unwrapped is stored
    literally and the next consumer crashes with ``TypeError: 'Overwrite'
    object is not subscriptable``.
    """
    branch_values = _branch_union_channel_thread(monkeypatch, mode)

    # The exact crash shape from #4380: subscripting the copied channel value.
    assert branch_values["goal"]["objective"] == "ship the fix"
    assert branch_values["todos"] == [{"content": "write tests", "status": "pending"}]
    assert not any(isinstance(value, Overwrite) for value in branch_values.values())


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_branch_does_not_inherit_thread_scoped_channels(monkeypatch, mode) -> None:
    """The branch must acquire its own sandbox and thread paths, not the parent's.

    ``sandbox.sandbox_id`` binds path mappings and the release lifecycle to
    the parent thread, so inheriting it would make the branch read/write the
    parent's workspace and release the parent's sandbox after its first run;
    ``thread_data`` is recomputed from the branch's own thread_id by
    ThreadDataMiddleware on every run.
    """
    branch_values = _branch_union_channel_thread(monkeypatch, mode)

    assert branch_values.get("sandbox") is None
    assert branch_values.get("thread_data") is None
    assert branch_values.get("task_history") is None
    assert branch_values["task_notes"]["next"]["content"] == "verify the batch"


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_update_thread_state_overwrite_into_never_written_channel(monkeypatch, mode) -> None:
    """POST /state must store a plain value when the reducer channel was never written.

    Same mechanism as the branch case (#4380): ``goal`` starts MISSING on a
    thread that never wrote it, and the endpoint's replace-style ``Overwrite``
    wrapping must not be persisted literally.
    """
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    source_thread_id = f"never-written-goal-{mode}"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text

        asyncio.run(_seed_extension_source(checkpointer, custom_factory, mode, source_thread_id))

        update_response = client.post(
            f"/api/threads/{source_thread_id}/state",
            json={"values": {"goal": {"objective": "finish"}}},
        )
        assert update_response.status_code == 200, update_response.text
        assert update_response.json()["values"]["goal"] == {"objective": "finish"}

        read_response = client.get(f"/api/threads/{source_thread_id}/state")
        assert read_response.status_code == 200, read_response.text
        assert read_response.json()["values"]["goal"] == {"objective": "finish"}


def _met_goal_record(reply_message_id: str | None = "a2") -> dict:
    return build_goal_outcome(build_goal_state("ship the fix"), {"satisfied": True, "blocker": "none", "reason": "Shipped."}, reply_message_id=reply_message_id)


def _record_met_goal(checkpointer, thread_id: str, record: dict) -> None:
    asyncio.run(write_thread_goal(checkpointer, thread_id, None, as_node="goal_evaluator", outcome=record))


def _create_extension_thread(client, checkpointer, custom_factory, mode, thread_id) -> None:
    created = client.post("/api/threads", json={"thread_id": thread_id, "metadata": {}, "assistant_id": "extension-agent"})
    assert created.status_code == 200, created.text
    asyncio.run(_seed_extension_source(checkpointer, custom_factory, mode, thread_id))


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize(
    ("latest_todos", "expected_todos"),
    [
        ([{"content": "Verify the result", "status": "completed"}], [{"content": "Verify the result", "status": "completed"}]),
        ([], []),
        (None, None),
        ([None, {"content": {"invalid": True}}, {"content": "Keep this task", "status": "pending"}], [{"content": "Keep this task", "status": "pending"}]),
    ],
)
def test_history_head_preserves_current_todos(monkeypatch, mode, latest_todos, expected_todos) -> None:
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"todo-head-{mode}"

    async def write_todos():
        accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        await accessor.aupdate(config, {"todos": [{"content": "Older task", "status": "pending"}]}, as_node="model")
        await accessor.aupdate(config, {"todos": latest_todos}, as_node="model")

    with TestClient(app) as client:
        _create_extension_thread(client, checkpointer, custom_factory, mode, thread_id)
        if latest_todos is not None:
            asyncio.run(write_todos())
        head_response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 1})
        history_response = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10})

    assert head_response.status_code == history_response.status_code == 200
    history = history_response.json()
    assert head_response.json() == history[:1]
    if expected_todos is None:
        assert "todos" not in history[0]["values"]
    else:
        assert history[0]["values"]["todos"] == expected_todos
    assert len(history) > 1
    assert all("todos" not in entry["values"] for entry in history[1:])


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_history_head_carries_goal_state_without_messages(monkeypatch, mode) -> None:
    """useStream rebuilds thread values from the head, so a goal set on /chats/new
    and a met-goal record must be there even before any message exists."""
    app, _store, checkpointer = _build_thread_app()
    _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"goal-head-{mode}"
    record = _met_goal_record(None)

    with TestClient(app) as client:
        goal_response = client.put(f"/api/threads/{thread_id}/goal", json={"objective": "ship the fix"})
        assert goal_response.status_code == 200, goal_response.text
        set_head = client.post(f"/api/threads/{thread_id}/history", json={"limit": 1}).json()[0]["values"]
        _record_met_goal(checkpointer, thread_id, record)
        met_history = client.post(f"/api/threads/{thread_id}/history", json={"limit": 10}).json()

    assert set_head == {"goal": goal_response.json()["goal"]}
    assert met_history[0]["values"] == {"goal_outcome": record}
    # Older entries stay title/thread_data only.
    assert len(met_history) > 1
    assert all(not {"goal", "goal_outcome"} & set(entry["values"]) for entry in met_history[1:])


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_history_head_skips_goal_state_that_is_not_active_or_achieved(monkeypatch, mode) -> None:
    """POST /state stores an unbuilt goal; the head must not show it as a goal the backend ignores."""
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"malformed-goal-head-{mode}"

    with TestClient(app) as client:
        _create_extension_thread(client, checkpointer, custom_factory, mode, thread_id)
        update_response = client.post(f"/api/threads/{thread_id}/state", json={"values": {"goal": {"objective": "finish"}}})
        assert update_response.status_code == 200, update_response.text
        malformed_goal_head = client.post(f"/api/threads/{thread_id}/history", json={"limit": 1}).json()[0]["values"]
        _record_met_goal(checkpointer, thread_id, {**_met_goal_record(), "status": "cleared"})
        unknown_outcome_head = client.post(f"/api/threads/{thread_id}/history", json={"limit": 1}).json()[0]["values"]

    assert "goal" not in malformed_goal_head
    assert [message["id"] for message in malformed_goal_head["messages"]] == ["h1", "a1", "h2", "a2"]
    assert "goal_outcome" not in unknown_outcome_head


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_goal_writes_drop_the_met_goal_record(monkeypatch, mode) -> None:
    """PUT/DELETE /goal and a POST /state goal write must not leave an older 'goal met' behind."""
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"goal-outcome-writers-{mode}"
    record = _met_goal_record()
    writers = {
        "put": lambda client: client.put(f"/api/threads/{thread_id}/goal", json={"objective": "next goal"}),
        "delete": lambda client: client.delete(f"/api/threads/{thread_id}/goal"),
        "state": lambda client: client.post(f"/api/threads/{thread_id}/state", json={"values": {"goal": None}}),
    }
    after = {}

    with TestClient(app) as client:
        _create_extension_thread(client, checkpointer, custom_factory, mode, thread_id)
        for name, write in writers.items():
            _record_met_goal(checkpointer, thread_id, record)
            assert client.get(f"/api/threads/{thread_id}/state").json()["values"]["goal_outcome"] == record
            response = write(client)
            assert response.status_code == 200, response.text
            after[name] = client.get(f"/api/threads/{thread_id}/state").json()["values"]
        head = client.post(f"/api/threads/{thread_id}/history", json={"limit": 1}).json()[0]["values"]

    assert after["put"]["goal"]["objective"] == "next goal"
    assert all(values.get("goal_outcome") is None for values in after.values())
    assert "goal_outcome" not in head


def _seed_turn(checkpointer, custom_factory, mode, thread_id, human_id: str, ai_id: str, **values) -> None:
    accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}

    async def seed() -> None:
        await accessor.aupdate(config, {"messages": [HumanMessage(id=human_id, content=f"question {human_id}")], **values}, as_node="model")
        await accessor.aupdate(config, {"messages": [AIMessage(id=ai_id, content=f"answer {ai_id}")]}, as_node="model")

    asyncio.run(seed())


def _branch_head(client, thread_id: str, message_id: str) -> tuple[str, dict]:
    branch_response = client.post(f"/api/threads/{thread_id}/branches", json={"message_id": message_id, "message_ids": [message_id]})
    assert branch_response.status_code == 200, branch_response.text
    branch_thread_id = branch_response.json()["thread_id"]
    return branch_thread_id, client.post(f"/api/threads/{branch_thread_id}/history", json={"limit": 1}).json()[0]["values"]


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_branch_from_the_met_turn_keeps_the_record_without_the_met_goal(monkeypatch, mode) -> None:
    """The branch head is written onto the replay base from before the turn, where the
    goal was still active; the branch keeps the record and its message ids, not the goal."""
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"met-goal-branch-{mode}"

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": thread_id, "metadata": {}, "assistant_id": "extension-agent"})
        assert created.status_code == 200, created.text
        _seed_turn(checkpointer, custom_factory, mode, thread_id, "h1", "a1")
        goal_response = client.put(f"/api/threads/{thread_id}/goal", json={"objective": "ship the fix"})
        assert goal_response.status_code == 200, goal_response.text
        _seed_turn(checkpointer, custom_factory, mode, thread_id, "h2", "a2")
        record = build_goal_outcome(goal_response.json()["goal"], {"satisfied": True, "blocker": "none", "reason": "Shipped."}, reply_message_id="a2")
        _record_met_goal(checkpointer, thread_id, record)
        branch_thread_id, branch_head = _branch_head(client, thread_id, "a2")
        branch_goal = client.get(f"/api/threads/{branch_thread_id}/goal").json()["goal"]

    assert branch_head["goal_outcome"] == record
    assert "goal" not in branch_head
    assert branch_goal is None
    assert [message["id"] for message in branch_head["messages"]] == ["h1", "a1", "h2", "a2"]


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_branch_does_not_take_an_older_met_goal_record_from_the_replay_base(monkeypatch, mode) -> None:
    """A run-input goal clears the older record and a stand-down then drops the cleared
    key, so only the replay base still holds that record; the branch must not revive it."""
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"older-record-branch-{mode}"
    next_goal = build_goal_state("next goal")

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": thread_id, "metadata": {}, "assistant_id": "extension-agent"})
        assert created.status_code == 200, created.text
        _seed_turn(checkpointer, custom_factory, mode, thread_id, "h1", "a1")
        _record_met_goal(checkpointer, thread_id, _met_goal_record("a1"))
        # normalize_input's shape for an external run-input goal.
        _seed_turn(checkpointer, custom_factory, mode, thread_id, "h2", "a2", goal=next_goal, goal_outcome=None)
        asyncio.run(write_thread_goal(checkpointer, thread_id, next_goal, as_node="goal_evaluator"))
        source_head = client.post(f"/api/threads/{thread_id}/history", json={"limit": 1}).json()[0]["values"]
        _branch_thread_id, branch_head = _branch_head(client, thread_id, "a2")

    assert source_head["goal"] == next_goal
    assert "goal_outcome" not in source_head
    assert branch_head["goal"] == next_goal
    assert "goal_outcome" not in branch_head


@pytest.mark.parametrize("mode", ["full", "delta"])
def test_update_thread_state_preserves_agent_binding_for_manual_compaction(monkeypatch, mode) -> None:
    """A manual state rewrite must retain the state-producing agent policy."""
    import deerflow.config.agents_config as agents_config
    from deerflow.runtime import context_compaction

    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    thread_id = f"state-binding-{mode}"

    async def seed_bound_state() -> None:
        accessor = CheckpointStateAccessor.bind(custom_factory(), checkpointer, mode=mode)
        await accessor.aupdate(
            {
                "configurable": {"thread_id": thread_id, "checkpoint_ns": ""},
                "metadata": {CHECKPOINT_AGENT_NAME_METADATA_KEY: "stateless-worker"},
            },
            {
                "messages": [
                    HumanMessage(id="h1", content="old question"),
                    AIMessage(id="a1", content="old answer"),
                    HumanMessage(id="h2", content="latest question"),
                ]
            },
            as_node="model",
        )

    config_reads: list[str] = []

    def load_agent_config(name, **_kwargs):
        config_reads.append(name)
        if name != "stateless-worker":
            raise AssertionError(f"untrusted agent name reached policy lookup: {name}")
        return SimpleNamespace(model=None, memory_enabled=False)

    monkeypatch.setattr(agents_config, "load_agent_config", load_agent_config)
    monkeypatch.setattr(context_compaction, "get_app_config", lambda: SimpleNamespace(models=[]))
    captured: dict[str, object] = {}

    class CompactionMiddleware:
        async def acompact_state(self, state, runtime, *, force=False, raise_on_failure=False):
            del runtime, force, raise_on_failure
            return SimpleNamespace(
                summary_text="summary",
                messages_to_summarize=tuple(state["messages"][:-1]),
                preserved_messages=tuple(state["messages"][-1:]),
                total_tokens=42,
            )

    def create_compaction_middleware(**kwargs):
        captured.update(kwargs)
        return CompactionMiddleware()

    monkeypatch.setattr(context_compaction, "_create_compaction_middleware", create_compaction_middleware)

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text
        asyncio.run(seed_bound_state())

        updated = client.post(
            f"/api/threads/{thread_id}/state",
            json={"values": {"title": "Renamed"}},
        )
        assert updated.status_code == 200, updated.text

        compacted = client.post(
            f"/api/threads/{thread_id}/compact",
            json={"force": True, "agent_name": "memory-enabled-impostor"},
        )

    assert compacted.status_code == 200, compacted.text
    assert compacted.json()["compacted"] is True
    assert captured["skip_memory_flush"] is True
    assert config_reads == ["stateless-worker"]


def test_update_thread_state_rejects_unknown_state_fields(monkeypatch) -> None:
    """Unknown fields fail 422 instead of a false-success 200."""
    app, _store, checkpointer = _build_thread_app()
    custom_factory = _wire_extension_agent(monkeypatch, app, checkpointer, "full")
    source_thread_id = "extension-source-422"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "metadata": {}, "assistant_id": "extension-agent"},
        )
        assert created.status_code == 200, created.text

        asyncio.run(_seed_extension_source(checkpointer, custom_factory, "full", source_thread_id))

        response = client.post(
            f"/api/threads/{source_thread_id}/state",
            json={"values": {"not_a_state_field": 1}},
        )

    assert response.status_code == 422, response.text
    assert "not_a_state_field" in response.json()["detail"]


def test_branch_title_adds_next_free_language_neutral_numeric_suffix() -> None:
    assert threads._default_branch_title("Original chat") == ("Original chat (2)", 2)
    assert threads._default_branch_title("Roadmap (2026)") == ("Roadmap (2026) (2)", 2)
    assert threads._default_branch_title("Original chat", sibling_records=[{"display_name": "Original chat (2)", "metadata": {"branch_title_sequence": 2}}]) == (
        "Original chat (3)",
        3,
    )
    assert threads._default_branch_title("Original chat (2)", source_is_branch=True, source_sequence=2) == ("Original chat (3)", 3)
    assert threads._default_branch_title("Roadmap (2026)", source_is_branch=True) == ("Roadmap (2026) (2)", 2)
    assert threads._default_branch_title("Roadmap (2026)", source_is_branch=True, source_sequence=2) == ("Roadmap (2026) (3)", 3)
    assert threads._default_branch_title("Branch: Branch: Original chat", source_is_branch=True) == ("Original chat (2)", 2)
    assert threads._default_branch_title("Report Q4", source_is_branch=True, sibling_records=[{"display_name": "Original chat (3)", "metadata": {"branch_title_sequence": 3}}]) == (
        "Report Q4 (2)",
        2,
    )
    assert threads._default_branch_title(
        "Original chat",
        sibling_records=[
            {"display_name": "Original chat (3)", "metadata": {"branch_title_sequence": 3}},
            {"display_name": "Explicit title", "metadata": {}},
            {"display_name": "Original chat (2)", "metadata": {"branch_title_sequence": "2"}},
        ],
    ) == ("Original chat (4)", 4)
    assert threads._default_branch_title(
        "Original chat",
        sibling_records=[
            {"display_name": "Original chat (2)", "metadata": {}},
            {"display_name": "Unrelated (3)", "metadata": {"branch_title_sequence": 3}},
        ],
    ) == ("Original chat (3)", 3)
    assert threads._default_branch_title("   ") == (None, None)
    capped, sequence = threads._default_branch_title("x" * 256)
    assert capped is not None
    assert sequence == 2
    assert len(capped) == 256
    assert capped.endswith(" (2)")


def test_next_branch_title_sequence_accepts_only_bounded_numeric_branch_metadata() -> None:
    assert threads._next_branch_title_sequence(2, source_is_branch=True) == 3
    assert threads._next_branch_title_sequence(8, source_is_branch=True) == 9
    assert threads._next_branch_title_sequence(8, source_is_branch=False) == 2
    assert threads._next_branch_title_sequence(True, source_is_branch=True) == 2
    assert threads._next_branch_title_sequence("8", source_is_branch=True) == 2
    assert threads._next_branch_title_sequence(threads._BRANCH_TITLE_SEQUENCE_MAX, source_is_branch=True) == 2


def test_branch_thread_rejects_sidecar_threads() -> None:
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": "sidecar-thread", "metadata": {"deerflow_sidecar": True}},
        )
        assert created.status_code == 200, created.text

        response = client.post(
            "/api/threads/sidecar-thread/branches",
            json={"message_id": "ai-1", "message_ids": ["ai-1"]},
        )

    assert response.status_code == 409
    assert "main conversation" in response.json()["detail"]


def test_branch_thread_rejects_non_assistant_targets() -> None:
    app, _store, checkpointer = _build_thread_app()
    source_thread_id = "source-human-target"
    human = HumanMessage(id="human-1", content="Question")
    ai = AIMessage(id="ai-1", content="Answer")

    async def _seed(parent_config: dict) -> None:
        after_human = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human], step=1, parent_config=parent_config)
        await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human, ai], step=2, parent_config=after_human)

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": source_thread_id, "metadata": {}})
        assert created.status_code == 200, created.text
        initial = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}))
        assert initial is not None
        asyncio.run(_seed(initial.config))

        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "human-1", "message_ids": ["human-1"]},
        )

    assert response.status_code == 409
    assert "can no longer be branched" in response.json()["detail"]


def test_branch_thread_best_effort_copies_current_workspace(tmp_path) -> None:
    paths = Paths(tmp_path)
    app, _store, checkpointer = _build_thread_app()
    source_thread_id = "source-with-files"
    user_id = "branch-user"

    source_user_data = paths.sandbox_user_data_dir(source_thread_id, user_id=user_id)
    source_outputs = paths.sandbox_outputs_dir(source_thread_id, user_id=user_id)
    source_uploads = paths.sandbox_uploads_dir(source_thread_id, user_id=user_id)
    source_outputs.mkdir(parents=True, exist_ok=True)
    source_uploads.mkdir(parents=True, exist_ok=True)
    (source_outputs / "result.txt").write_text("answer", encoding="utf-8")
    (source_uploads / ".upload-stale.part").write_text("partial", encoding="utf-8")
    original = source_uploads / "report.pdf"
    markdown = source_uploads / "report.md"
    original.write_bytes(b"%PDF")
    markdown.write_text("# Converted report\n", encoding="utf-8")
    register_companion(original, markdown)
    (source_uploads / "unrelated.pdf").write_bytes(b"%PDF")
    (source_uploads / "unrelated.md").write_text("# User notes\n", encoding="utf-8")

    human = HumanMessage(id="human-file", content="Make a file")
    ai = AIMessage(id="ai-file", content="Done")

    async def _seed(parent_config: dict) -> None:
        after_human = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human], step=1, parent_config=parent_config)
        await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human, ai], step=2, parent_config=after_human)

    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value=user_id),
        TestClient(app) as client,
    ):
        created = client.post("/api/threads", json={"thread_id": source_thread_id, "metadata": {}})
        assert created.status_code == 200, created.text
        initial = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}))
        assert initial is not None
        asyncio.run(_seed(initial.config))

        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-file", "message_ids": ["ai-file"]},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["workspace_clone_mode"] == "current_thread_best_effort"

    target_user_data = paths.sandbox_user_data_dir(body["thread_id"], user_id=user_id)
    assert target_user_data.exists()
    assert (target_user_data / "outputs" / "result.txt").read_text(encoding="utf-8") == "answer"
    assert not (target_user_data / "uploads" / ".upload-stale.part").exists()
    branch_original = target_user_data / "uploads" / "report.pdf"
    assert resolve_companion(branch_original) == target_user_data / "uploads" / "report.md"
    assert extract_outline_for_file(branch_original)[0] == [{"title": "Converted report", "line": 1}]
    assert companion_names(target_user_data / "uploads") == {"report.md"}
    assert resolve_companion(target_user_data / "uploads" / "unrelated.pdf") is None
    assert source_user_data.exists()


def test_branch_thread_from_historical_turn_skips_workspace_clone(tmp_path) -> None:
    """Branching from a non-latest turn must not clone the current workspace.

    Workspace files are not checkpointed, so cloning them onto a branch rooted at
    an older turn would leak files created after that turn (regression for the
    historical-turn workspace-leak review on PR #3950).
    """
    paths = Paths(tmp_path)
    app, _store, checkpointer = _build_thread_app()
    source_thread_id = "source-historical"
    user_id = "branch-user"

    source_outputs = paths.sandbox_outputs_dir(source_thread_id, user_id=user_id)
    source_outputs.mkdir(parents=True, exist_ok=True)
    # ``future.txt`` only exists in the current (latest) workspace timeline.
    (source_outputs / "future.txt").write_text("future", encoding="utf-8")

    human_1 = HumanMessage(id="human-1", content="First question")
    ai_1 = AIMessage(id="ai-1", content="First answer")
    human_2 = HumanMessage(id="human-2", content="Second question")
    ai_2 = AIMessage(id="ai-2", content="Second answer")

    async def _seed(parent_config: dict) -> dict:
        after_human_1 = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human_1], step=1, parent_config=parent_config)
        after_ai_1 = await _write_checkpoint(checkpointer, source_thread_id, str(uuid6()), [human_1, ai_1], step=2, parent_config=after_human_1)
        after_human_2 = await _write_checkpoint(
            checkpointer,
            source_thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2],
            step=3,
            parent_config=after_ai_1,
        )
        await _write_checkpoint(
            checkpointer,
            source_thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2, ai_2],
            step=4,
            parent_config=after_human_2,
        )
        return after_ai_1

    with (
        patch("app.gateway.routers.threads.get_paths", return_value=paths),
        patch("app.gateway.routers.threads.get_effective_user_id", return_value=user_id),
        TestClient(app) as client,
    ):
        created = client.post("/api/threads", json={"thread_id": source_thread_id, "metadata": {}})
        assert created.status_code == 200, created.text
        initial = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": source_thread_id, "checkpoint_ns": ""}}))
        assert initial is not None
        target_checkpoint_config = asyncio.run(_seed(initial.config))

        response = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-1", "message_ids": ["ai-1"]},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["parent_checkpoint_id"] == target_checkpoint_config["configurable"]["checkpoint_id"]
    assert body["workspace_clone_mode"] == "skipped_historical_turn"

    target_user_data = paths.sandbox_user_data_dir(body["thread_id"], user_id=user_id)
    assert not target_user_data.exists()


# ── Metadata filter validation at API boundary ────────────────────────────────


def test_search_threads_rejects_invalid_key_at_api_boundary() -> None:
    """Keys that don't match [A-Za-z0-9_-]+ are rejected by the Pydantic
    validator on ThreadSearchRequest.metadata — 422 from both backends.
    """
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.post("/api/threads/search", json={"metadata": {"bad;key": "x"}})

    assert response.status_code == 422


def test_search_threads_rejects_unsupported_value_type_at_api_boundary() -> None:
    """Value types outside (None, bool, int, float, str) are rejected."""
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.post("/api/threads/search", json={"metadata": {"env": ["a", "b"]}})

    assert response.status_code == 422


def test_search_threads_returns_400_for_backend_invalid_metadata_filter() -> None:
    """If the backend still raises InvalidMetadataFilterError (defense in
    depth), the handler surfaces it as HTTP 400.
    """
    app, _store, _checkpointer = _build_thread_app()
    thread_store = app.state.thread_store

    async def _raise(**kwargs):
        raise InvalidMetadataFilterError("rejected")

    with TestClient(app) as client:
        with patch.object(thread_store, "search", side_effect=_raise):
            response = client.post("/api/threads/search", json={"metadata": {"valid_key": "x"}})

    assert response.status_code == 400
    assert "rejected" in response.json()["detail"]


def test_search_threads_succeeds_with_valid_metadata() -> None:
    """Sanity check: valid metadata passes through without error."""
    app, _store, _checkpointer = _build_thread_app()

    with TestClient(app) as client:
        response = client.post("/api/threads/search", json={"metadata": {"env": "prod"}})

    assert response.status_code == 200


# ── update_thread_state: each call inserts a new checkpoint (regression) ───────


def test_update_thread_state_overwrites_reducer_fields_and_writes_last_values_directly(monkeypatch) -> None:
    app, _store, _checkpointer = _build_thread_app()
    update_calls: list[tuple[dict, dict, str | None]] = []
    updated_config = {
        "configurable": {
            "thread_id": "state-overwrite",
            "checkpoint_ns": "",
            "checkpoint_id": "ckpt-updated",
        }
    }
    snapshot = SimpleNamespace(
        values={
            "messages": [{"type": "human", "id": "h1", "content": "replacement"}],
            "artifacts": ["artifact-1"],
            "title": "Renamed",
        },
        config=updated_config,
        parent_config={"configurable": {"checkpoint_id": "ckpt-original"}},
        metadata={"source": "update", "step": 1},
        next=(),
        tasks=(),
        created_at="2026-07-18T00:00:00+00:00",
    )

    async def aupdate(config, values, *, as_node=None):
        update_calls.append((config, values, as_node))
        return updated_config

    accessor = SimpleNamespace(
        aupdate=aupdate,
        aget_metadata=AsyncMock(
            return_value={CHECKPOINT_AGENT_NAME_METADATA_KEY: "stateless-worker"},
        ),
        aget=AsyncMock(return_value=snapshot),
    )

    async def build_accessor(_request, *, thread_id, as_node, checkpoint_id=None):
        assert thread_id == "state-overwrite"
        return accessor, {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
                **({"checkpoint_id": checkpoint_id} if checkpoint_id else {}),
            }
        }

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", build_accessor)

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": "state-overwrite", "metadata": {}},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            "/api/threads/state-overwrite/state",
            json={
                "values": {
                    "messages": [{"type": "human", "id": "h1", "content": "replacement"}],
                    "artifacts": ["artifact-1"],
                    "title": "Renamed",
                }
            },
        )

    assert response.status_code == 200, response.text
    assert len(update_calls) == 1
    read_config, updates, as_node = update_calls[0]
    assert read_config["configurable"]["thread_id"] == "state-overwrite"
    assert read_config["metadata"] == {CHECKPOINT_AGENT_NAME_METADATA_KEY: "stateless-worker"}
    assert isinstance(updates["messages"], Overwrite)
    assert updates["messages"].value[0].id == "h1"
    assert isinstance(updates["artifacts"], Overwrite)
    assert updates["artifacts"].value == ["artifact-1"]
    assert updates["title"] == "Renamed"
    assert as_node == "manual_state_update"
    accessor.aget_metadata.assert_awaited_once_with(
        {"configurable": {"thread_id": "state-overwrite", "checkpoint_ns": ""}},
    )
    accessor.aget.assert_awaited_once_with(updated_config)
    assert response.json()["checkpoint_id"] == "ckpt-updated"


def test_update_thread_state_real_mutation_graph_finishes_without_scheduling(monkeypatch) -> None:
    app, _store, _checkpointer = _build_thread_app()
    app.state.checkpoint_channel_mode = "delta"
    real_mutation_builder = gateway_services.build_checkpoint_state_mutation_accessor

    async def mutation_boundary(request, *, thread_id, as_node, checkpoint_id=None):
        # No real assistant graph in this unit context: the boundary falls
        # back to the base schema while writes still use the mutation graph.
        return real_mutation_builder(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id)

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", mutation_boundary)

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": "state-real-mutation", "metadata": {}},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            "/api/threads/state-real-mutation/state",
            json={
                "values": {
                    "messages": [{"type": "human", "id": "h1", "content": "replacement"}],
                    "artifacts": ["artifact-1"],
                    "title": "Renamed",
                }
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [message["id"] for message in body["values"]["messages"]] == ["h1"]
    assert body["values"]["artifacts"] == ["artifact-1"]
    assert body["values"]["title"] == "Renamed"
    assert body["next"] == []


def _use_real_mutation_graph(monkeypatch) -> None:
    real_mutation_builder = gateway_services.build_checkpoint_state_mutation_accessor

    async def mutation_boundary(request, *, thread_id, as_node, checkpoint_id=None):
        return real_mutation_builder(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id)

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", mutation_boundary)


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("as_node", ["__start__", "__end__", "__interrupt__", "a:b", "a|b"])
def test_update_thread_state_rejects_an_as_node_langgraph_cannot_compile(monkeypatch, mode, as_node) -> None:
    """A node name the mutation graph cannot register is the client's input error, not a 500."""
    import asyncio

    app, _store, checkpointer = _build_thread_app()
    app.state.checkpoint_channel_mode = mode
    _use_real_mutation_graph(monkeypatch)

    with TestClient(app, raise_server_exceptions=False) as client:
        created = client.post("/api/threads", json={"thread_id": "state-bad-node", "metadata": {}})
        assert created.status_code == 200, created.text
        response = client.post("/api/threads/state-bad-node/state", json={"values": {"title": "Renamed"}, "as_node": as_node})
        state = client.get("/api/threads/state-bad-node/state")

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "as_node"]
    assert state.status_code == 200, state.text
    assert state.json()["values"].get("title") != "Renamed"

    async def _count() -> int:
        return len([item async for item in checkpointer.alist({"configurable": {"thread_id": "state-bad-node"}})])

    assert asyncio.run(_count()) == 1


@pytest.mark.parametrize(("as_node", "expected_writer"), [("custom_editor", "custom_editor"), ("", "manual_state_update"), (None, "manual_state_update")])
def test_update_thread_state_keeps_accepting_compilable_as_node_values(monkeypatch, as_node, expected_writer) -> None:
    app, _store, _checkpointer = _build_thread_app()
    _use_real_mutation_graph(monkeypatch)
    recorded: list[str] = []
    real_boundary = threads.build_thread_checkpoint_state_mutation_accessor

    async def recording_boundary(request, *, thread_id, as_node, checkpoint_id=None):
        recorded.append(as_node)
        return await real_boundary(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id)

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", recording_boundary)

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "state-good-node", "metadata": {}})
        assert created.status_code == 200, created.text
        response = client.post("/api/threads/state-good-node/state", json={"values": {"title": "Renamed"}, "as_node": as_node})

    assert response.status_code == 200, response.text
    assert response.json()["values"]["title"] == "Renamed"
    assert recorded == [expected_writer]


def test_update_thread_state_forks_from_checkpoint_object(monkeypatch) -> None:
    app, _store, _checkpointer = _build_thread_app()
    thread_id = "state-checkpoint-object"
    real_mutation_builder = gateway_services.build_checkpoint_state_mutation_accessor

    async def mutation_boundary(
        request,
        *,
        thread_id,
        as_node,
        checkpoint_id=None,
        checkpoint_ns="",
    ):
        return real_mutation_builder(
            request,
            thread_id=thread_id,
            as_node=as_node,
            checkpoint_id=checkpoint_id,
            checkpoint_ns=checkpoint_ns,
        )

    monkeypatch.setattr(
        threads,
        "build_thread_checkpoint_state_mutation_accessor",
        mutation_boundary,
    )

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": thread_id, "metadata": {}},
        )
        assert created.status_code == 200, created.text

        first = client.post(
            f"/api/threads/{thread_id}/state",
            json={"values": {"title": "First"}},
        )
        assert first.status_code == 200, first.text
        first_checkpoint_id = first.json()["checkpoint_id"]

        second = client.post(
            f"/api/threads/{thread_id}/state",
            json={"values": {"title": "Second"}},
        )
        assert second.status_code == 200, second.text
        second_checkpoint_id = second.json()["checkpoint_id"]

        forked = client.post(
            f"/api/threads/{thread_id}/state",
            json={
                "checkpoint_id": second_checkpoint_id,
                "checkpoint": {
                    "thread_id": thread_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": first_checkpoint_id,
                },
                "values": {"title": "Forked from first"},
            },
        )

    assert forked.status_code == 200, forked.text
    assert forked.json()["parent_checkpoint_id"] == first_checkpoint_id
    assert forked.json()["values"]["title"] == "Forked from first"


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("include_checkpoint_id", [True, False])
def test_update_thread_state_in_persisted_subgraph_namespace(monkeypatch, mode, include_checkpoint_id) -> None:
    from langgraph.graph import StateGraph

    from deerflow.agents.thread_state import get_thread_state_schema

    app, _store, checkpointer = _build_thread_app()
    app.state.checkpoint_channel_mode = mode
    thread_id = f"state-subgraph-{mode}"
    with TestClient(app) as client:
        assert client.post("/api/threads", json={"thread_id": thread_id, "metadata": {"branch_title_sequence": 2}}).status_code == 200
    schema = get_thread_state_schema(mode)
    child = StateGraph(schema)
    child.add_node("write_child", lambda state: {"title": "Child original"})
    child.set_entry_point("write_child")
    child.set_finish_point("write_child")
    parent = StateGraph(schema)
    parent.add_node("child", child.compile())
    parent.set_entry_point("child")
    parent.add_node("restore_root_title", lambda state: {"title": "Root original"})
    parent.add_edge("child", "restore_root_title")
    parent.set_finish_point("restore_root_title")
    graph = parent.compile(checkpointer=checkpointer)
    asyncio.run(graph.ainvoke({"title": "Root original"}, {"configurable": {"thread_id": thread_id}}))

    namespaces = [ns for ns in checkpointer.storage[thread_id] if ns]
    assert len(namespaces) == 1
    namespace = namespaces[0]
    selected = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}}))
    assert selected is not None
    selected_id = selected.config["configurable"]["checkpoint_id"]
    root_before = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    asyncio.run(app.state.thread_store.update_display_name(thread_id, "Root original"))
    metadata_before = asyncio.run(app.state.thread_store.get(thread_id))

    async def mutation_boundary(request, *, thread_id, as_node, checkpoint_id=None, checkpoint_ns=""):
        return gateway_services.build_checkpoint_state_mutation_accessor(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id, checkpoint_ns=checkpoint_ns, state_schema=schema)

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", mutation_boundary)
    with TestClient(app) as client:
        checkpoint = {"thread_id": thread_id, "checkpoint_ns": namespace}
        if include_checkpoint_id:
            checkpoint["checkpoint_id"] = selected_id
        response = client.post(
            f"/api/threads/{thread_id}/state",
            json={"checkpoint": checkpoint, "values": {"title": "Child updated"}},
        )
        root_response = client.get(f"/api/threads/{thread_id}/state")
        search_response = client.post("/api/threads/search", json={})

    assert response.status_code == 200, response.text
    assert response.json()["values"]["title"] == "Child updated"
    assert response.json()["parent_checkpoint_id"] == selected_id
    written = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}}))
    assert written.config["configurable"]["checkpoint_id"] == response.json()["checkpoint_id"]
    assert written.checkpoint["channel_values"]["title"] == "Child updated"
    root_after = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert root_after.config == root_before.config
    assert root_after.checkpoint == root_before.checkpoint
    assert root_response.status_code == 200, root_response.text
    assert root_response.json()["values"]["title"] == "Root original"
    assert asyncio.run(app.state.thread_store.get(thread_id)) == metadata_before
    assert search_response.status_code == 200, search_response.text
    entry = next(row for row in search_response.json() if row["thread_id"] == thread_id)
    assert entry["values"]["title"] == "Root original"
    assert entry["metadata"]["branch_title_sequence"] == 2


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("selector", ["omitted", "checkpoint", "checkpoint_id"])
def test_update_thread_state_root_title_syncs_metadata(monkeypatch, mode, selector) -> None:
    from deerflow.agents.thread_state import get_thread_state_schema

    app, _store, checkpointer = _build_thread_app()
    app.state.checkpoint_channel_mode = mode
    thread_id = f"state-root-title-{mode}-{selector}"
    schema = get_thread_state_schema(mode)

    async def mutation_boundary(request, *, thread_id, as_node, checkpoint_id=None, checkpoint_ns=""):
        return gateway_services.build_checkpoint_state_mutation_accessor(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id, checkpoint_ns=checkpoint_ns, state_schema=schema)

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", mutation_boundary)
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": thread_id, "metadata": {"branch_title_sequence": 2}})
        assert created.status_code == 200, created.text
        checkpoint = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
        checkpoint_id = checkpoint.config["configurable"]["checkpoint_id"]
        body = {"values": {"title": "Renamed root"}}
        if selector == "checkpoint":
            body["checkpoint"] = {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}
        elif selector == "checkpoint_id":
            body["checkpoint_id"] = checkpoint_id
        response = client.post(f"/api/threads/{thread_id}/state", json=body)
        root_response = client.get(f"/api/threads/{thread_id}/state")
        search_response = client.post("/api/threads/search", json={})

    assert response.status_code == 200, response.text
    assert response.json()["values"]["title"] == "Renamed root"
    assert response.json()["parent_checkpoint_id"] == checkpoint_id
    assert root_response.status_code == 200, root_response.text
    assert root_response.json()["values"]["title"] == "Renamed root"
    record = asyncio.run(app.state.thread_store.get(thread_id))
    assert record["display_name"] == "Renamed root"
    assert "branch_title_sequence" not in record["metadata"]
    assert search_response.status_code == 200, search_response.text
    entry = next(row for row in search_response.json() if row["thread_id"] == thread_id)
    assert entry["values"]["title"] == "Renamed root"
    assert "branch_title_sequence" not in entry["metadata"]


def test_update_thread_state_rejects_nonexistent_namespace_without_checkpoint_id(monkeypatch) -> None:
    app, _store, checkpointer = _build_thread_app()
    thread_id = "state-unknown-namespace"
    namespace = "child:ghost"

    async def mutation_boundary(request, *, thread_id, as_node, checkpoint_id=None, checkpoint_ns=""):
        return gateway_services.build_checkpoint_state_mutation_accessor(request, thread_id=thread_id, as_node=as_node, checkpoint_id=checkpoint_id, checkpoint_ns=checkpoint_ns)

    monkeypatch.setattr(threads, "build_thread_checkpoint_state_mutation_accessor", mutation_boundary)
    with TestClient(app) as client:
        assert client.post("/api/threads", json={"thread_id": thread_id, "metadata": {}}).status_code == 200
        root_before = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
        response = client.post(
            f"/api/threads/{thread_id}/state",
            json={"checkpoint": {"thread_id": thread_id, "checkpoint_ns": namespace}, "values": {"title": "Must not be written"}},
        )

    assert response.status_code == 404, response.text
    assert asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": namespace}})) is None
    root_after = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert root_after.config == root_before.config
    assert root_after.checkpoint == root_before.checkpoint


def test_update_thread_state_rejects_checkpoint_object_for_another_thread() -> None:
    app, _store, _checkpointer = _build_thread_app()
    thread_id = "state-checkpoint-thread-mismatch"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": thread_id, "metadata": {}},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            f"/api/threads/{thread_id}/state",
            json={
                "checkpoint": {
                    "thread_id": "another-thread",
                    "checkpoint_ns": "",
                    "checkpoint_id": "not-used",
                },
                "values": {"title": "Must not be written"},
            },
        )

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "checkpoint thread_id does not match request thread_id"


@pytest.mark.parametrize("missing_checkpoint_id", ["does-not-exist", ""])
def test_update_thread_state_rejects_missing_explicit_checkpoint_without_writing(
    missing_checkpoint_id: str,
) -> None:
    app, _store, checkpointer = _build_thread_app()

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": "state-missing-checkpoint", "metadata": {}},
        )
        assert created.status_code == 200, created.text
        response = client.post(
            "/api/threads/state-missing-checkpoint/state",
            json={
                "checkpoint_id": missing_checkpoint_id,
                "values": {"title": "Must not be written"},
            },
        )

    assert response.status_code == 404, response.text

    async def collect_checkpoint_ids():
        return [
            item.config["configurable"]["checkpoint_id"]
            async for item in checkpointer.alist(
                {
                    "configurable": {
                        "thread_id": "state-missing-checkpoint",
                        "checkpoint_ns": "",
                    }
                }
            )
        ]

    checkpoint_ids = asyncio.run(collect_checkpoint_ids())
    assert missing_checkpoint_id not in checkpoint_ids
    assert len(checkpoint_ids) == 1


def test_update_thread_state_inserts_new_checkpoint_each_call() -> None:
    """Each ``POST /state`` must INSERT a distinct, time-ordered checkpoint.

    Regression for the in-place REPLACE bug: before the fix the new
    checkpoint reused the previous checkpoint["id"], so InMemorySaver/SQLite
    overwrote the existing row and history never grew. The fix assigns a
    fresh uuid6 to checkpoint["id"] before aput.
    """
    app, _store, checkpointer = _build_thread_app()

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"metadata": {}})
        assert created.status_code == 200, created.text
        thread_id = created.json()["thread_id"]

        r1 = client.post(f"/api/threads/{thread_id}/state", json={"values": {"title": "First"}})
        assert r1.status_code == 200, r1.text
        r2 = client.post(f"/api/threads/{thread_id}/state", json={"values": {"title": "Second"}})
        assert r2.status_code == 200, r2.text

    import asyncio

    async def _collect():
        return [cp async for cp in checkpointer.alist({"configurable": {"thread_id": thread_id}})]

    history = asyncio.run(_collect())

    # 1 empty checkpoint from create_thread + 1 per update call.
    assert len(history) >= 3, f"expected >=3 checkpoints, got {len(history)}"

    ids = [cp.config["configurable"]["checkpoint_id"] for cp in history]
    assert len(ids) == len(set(ids)), f"duplicate checkpoint ids: {ids}"
    # alist() returns newest-first; uuid6 is time-ordered so newest > oldest.
    assert ids[0] > ids[-1], f"checkpoint ids not time-ordered (uuid4 instead of uuid6?): {ids}"

    # aput must PRESERVE the endpoint-assigned checkpoint["id"], not mint its own
    # and discard the payload's. If it generated a fresh id internally the fix
    # would be a no-op (the bug would never have existed). Assert the id returned
    # in each response round-tripped into the persisted history, and that the two
    # update writes kept the endpoint's uuid6 time-ordering through aput.
    resp_ids = [r1.json()["checkpoint_id"], r2.json()["checkpoint_id"]]
    assert all(cid is not None for cid in resp_ids), f"response missing checkpoint_id: {resp_ids}"
    assert set(resp_ids) <= set(ids), f"aput discarded endpoint-assigned id: returned {resp_ids}, stored {ids}"
    assert resp_ids[1] > resp_ids[0], f"endpoint-assigned uuid6 not preserved/ordered through aput: {resp_ids}"


class TestRestReadsCarryMessageSeq:
    """Opening a conversation must expose the same feed seq the stream does.

    `_MessageSeqStamper` sits on the streaming publish path, so a client that
    joins a live run gets placement information while one that merely opens the
    thread does not — and opening is the common case. Without a seq the merge
    falls back to the nearest shared anchor, which after summarization sits deep
    inside the loaded page, so a rescued first user turn renders behind the
    newest question instead of at the head (#4666).
    """

    @staticmethod
    def _seed_thread(app, checkpointer, thread_id: str, *, with_feed: bool) -> None:
        """Create the thread and its checkpoint without going through HTTP.

        ``POST /api/threads`` writes its own initial checkpoint, which would
        overwrite the one under test.
        """

        async def _seed() -> None:
            await app.state.thread_store.create(thread_id)
            if with_feed:
                await app.state.run_event_store.put(
                    thread_id=thread_id,
                    run_id="r1",
                    event_type="llm.human.input",
                    category="message",
                    content={"type": "human", "id": "u1__user", "content": "MARK-FIRST"},
                )
            await checkpointer.aput(
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
                {
                    **empty_checkpoint(),
                    "id": str(uuid6(clock_seq=-2)),
                    "channel_values": {"messages": [HumanMessage(content="MARK-FIRST", id="u1__user")]},
                    "channel_versions": {"messages": 1},
                },
                {"source": "loop", "step": 1, "writes": {}, "parents": {}},
                {"messages": 1},
            )

        asyncio.run(_seed())

    def _app_with_feed(self, thread_id: str):
        from deerflow.runtime.events.store.memory import MemoryRunEventStore

        app, _store, checkpointer = _build_thread_app()
        app.state.run_event_store = MemoryRunEventStore()
        self._seed_thread(app, checkpointer, thread_id, with_feed=True)
        return app

    def test_state_carries_the_seq_of_a_persisted_message(self) -> None:
        app = self._app_with_feed("thread-seq-state")

        with TestClient(app) as client:
            response = client.get("/api/threads/thread-seq-state/state")

        assert response.status_code == 200, response.text
        messages = response.json()["values"]["messages"]
        assert messages[0]["additional_kwargs"]["deerflow_seq"] == 1

    def test_history_carries_the_seq_of_a_persisted_message(self) -> None:
        app = self._app_with_feed("thread-seq-history")

        with TestClient(app) as client:
            response = client.post("/api/threads/thread-seq-history/history", json={"limit": 1})

        assert response.status_code == 200, response.text
        messages = response.json()[0]["values"]["messages"]
        assert messages[0]["additional_kwargs"]["deerflow_seq"] == 1

    def test_a_message_the_feed_does_not_know_is_left_unstamped(self) -> None:
        """Only persisted messages get a seq; the rest keep the weaving path."""
        from deerflow.runtime.events.store.memory import MemoryRunEventStore

        app, _store, checkpointer = _build_thread_app()
        app.state.run_event_store = MemoryRunEventStore()
        self._seed_thread(app, checkpointer, "thread-seq-unknown", with_feed=False)

        with TestClient(app) as client:
            response = client.get("/api/threads/thread-seq-unknown/state")

        assert response.status_code == 200, response.text
        messages = response.json()["values"]["messages"]
        assert "deerflow_seq" not in (messages[0].get("additional_kwargs") or {})


def test_archive_search_filter_and_restore_through_api():
    app, store, _ = _build_thread_app()

    async def seed():
        for name, metadata in [("active", {}), ("archived", {"deerflow_archived": True})]:
            await store.aput(THREADS_NS, name, {"metadata": metadata, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"})

    asyncio.run(seed())
    with TestClient(app) as client:
        active = client.post("/api/threads/search", json={"archived": False, "limit": 1})
        assert active.status_code == 200
        assert [r["thread_id"] for r in active.json()] == ["active"]
        archived = client.post("/api/threads/search", json={"archived": True})
        assert [r["thread_id"] for r in archived.json()] == ["archived"]
        assert len(client.post("/api/threads/search", json={}).json()) == 2
        restored = client.patch("/api/threads/archived", json={"metadata": {"deerflow_archived": False}})
        assert restored.status_code == 200
        assert client.post("/api/threads/search", json={"archived": True}).json() == []


@pytest.mark.parametrize("value", ["true", 1, None, {}])
def test_archive_patch_rejects_non_boolean(value):
    app, _, _ = _build_thread_app()
    with TestClient(app) as client:
        result = client.patch("/api/threads/invalid", json={"metadata": {"deerflow_archived": value}})
    assert result.status_code == 422


def test_archived_chat_keeps_original_link_and_artifact_download(tmp_path, monkeypatch):
    from app.gateway.routers import artifacts

    app, store, _ = _build_thread_app()
    app.include_router(artifacts.router)
    artifact = tmp_path / "report.txt"
    artifact.write_text("Completed report", encoding="utf-8")
    monkeypatch.setattr(artifacts, "resolve_thread_virtual_path", lambda *args, **kwargs: artifact)

    async def seed():
        await store.aput(THREADS_NS, "report", {"metadata": {}, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"})

    asyncio.run(seed())
    with TestClient(app) as client:
        response = client.patch("/api/threads/report", json={"metadata": {"deerflow_archived": True}})
        assert response.status_code == 200
        assert client.get("/api/threads/report").status_code == 200
        download = client.get("/api/threads/report/artifacts/mnt/user-data/outputs/report.txt?download=true")
        assert download.status_code == 200
        assert download.text == "Completed report"
        assert "attachment" in download.headers["content-disposition"]
    assert artifact.read_text(encoding="utf-8") == "Completed report"


def test_archive_patch_cannot_modify_another_users_thread():
    app, store, _ = _build_thread_app()
    app.state.thread_store = MemoryThreadMetaStore(store)

    async def seed():
        await store.aput(THREADS_NS, "private", {"user_id": "someone-else", "metadata": {}})

    asyncio.run(seed())
    with TestClient(app) as client:
        response = client.patch("/api/threads/private", json={"metadata": {"deerflow_archived": True}})
        assert response.status_code == 404
    assert asyncio.run(store.aget(THREADS_NS, "private")).value["metadata"] == {}


# ---------------------------------------------------------------------------
# Project membership surface (Phase 1): create/search/move + reserved key
# ---------------------------------------------------------------------------
#
# The memory harness above cannot exercise project membership (the memory
# store ignores it by design), so these tests build a stub-authed app on real
# SQL repos — same harness shape as ``test_projects_router.py``.

from test_projects_router import _StubAuthMiddleware  # noqa: E402


async def _init_threads_db(tmp_path) -> None:
    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'threads.db'}", sqlite_dir=str(tmp_path))


def _build_project_threads_app(tmp_path) -> FastAPI:
    """Stub-authed app with real SQL thread/project repos."""
    anyio.run(_init_threads_db, tmp_path)
    session_factory = get_session_factory()
    app = FastAPI()
    app.add_middleware(_StubAuthMiddleware)
    app.state.thread_store = ThreadMetaRepository(session_factory)
    app.state.project_repo = ProjectRepository(session_factory)
    app.state.checkpointer = InMemorySaver()
    app.state.run_manager = _ThreadTestRunManager()
    app.include_router(threads.router)
    return app


def _create_project(app: FastAPI, *, user_id: str = "user-a", name: str = "Project") -> dict:
    async def _run() -> dict:
        token = set_current_user(SimpleNamespace(id=user_id))
        try:
            return await app.state.project_repo.create(name=name)
        finally:
            reset_current_user(token)

    return anyio.run(_run)


def _archive_project(app: FastAPI, project_id: str, *, user_id: str = "user-a") -> None:
    async def _run() -> None:
        token = set_current_user(SimpleNamespace(id=user_id))
        try:
            await app.state.project_repo.set_status(project_id, "archived")
        finally:
            reset_current_user(token)

    anyio.run(_run)


@pytest.fixture(autouse=True)
def _close_sql_engine_after_test():
    yield
    anyio.run(close_engine)


def test_thread_capability_scope_round_trip_and_concurrent_updates(tmp_path, monkeypatch):
    from app.gateway.routers import skills
    from deerflow.capabilities.runtime import installation_id
    from deerflow.capabilities.thread_scope import THREAD_SCOPE_METADATA_KEYS
    from deerflow.config.extensions_config import ExtensionsConfig

    config = ExtensionsConfig.model_validate({"mcpServers": {"reporting": {"enabled": True}, "disabled": {"enabled": False}}})
    monkeypatch.setattr(ExtensionsConfig, "from_file", lambda: config)
    monkeypatch.setattr("deerflow.mcp.user_config.load_user_mcp_config", lambda _: ExtensionsConfig())
    monkeypatch.setattr(threads, "get_config", lambda: SimpleNamespace(authorization=SimpleNamespace(fail_closed=True)))
    monkeypatch.setattr(skills, "_load_user_skills", lambda _config: [SimpleNamespace(name="research", enabled=True)])
    monkeypatch.setattr(skills, "_skill_to_response", lambda skill: skills.SkillResponse(name=skill.name, description="", category="public", enabled=skill.enabled))

    app = _build_project_threads_app(tmp_path)
    mcp_id = installation_id("reporting", {})
    forged_metadata = dict.fromkeys(THREAD_SCOPE_METADATA_KEYS, ["forged"])
    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={
                "thread_id": "scoped",
                "metadata": forged_metadata,
                "capability_scope": {"skills": ["research", "research"], "mcp_servers": []},
            },
        )
        assert created.status_code == 200, created.text
        assert created.json()["capability_scope"] == {"skills": ["research"], "mcp_servers": []}
        assert not THREAD_SCOPE_METADATA_KEYS.intersection(created.json()["metadata"])

        url = "/api/threads/scoped"
        assert client.patch(url, json={"capability_scope": {"skills": ["private"]}}).status_code == 422
        assert client.patch(url, json={"capability_scope": {"mcp_servers": [installation_id("disabled", {})]}}).status_code == 422
        assert client.patch(url, json={"capability_scope": {"skills": []}}, headers={"x-test-user": "another-user"}).status_code == 404
        assert client.get(url).json()["capability_scope"] == created.json()["capability_scope"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            start = threading.Barrier(2)

            def patch_scope(scope):
                start.wait(timeout=5)
                return client.patch(url, json={"capability_scope": scope, "metadata": forged_metadata})

            skill_request = pool.submit(patch_scope, {"skills": []})
            mcp_request = pool.submit(patch_scope, {"mcp_servers": [mcp_id]})
            for response in (skill_request.result(), mcp_request.result()):
                assert response.status_code == 200, response.text

        reopened = client.get(url).json()
        assert reopened["capability_scope"] == {"skills": [], "mcp_servers": [mcp_id]}
        assert reopened["updated_at"] == created.json()["updated_at"]
        assert not THREAD_SCOPE_METADATA_KEYS.intersection(reopened["metadata"])
        reset = client.patch(url, json={"capability_scope": {"skills": None}})
        assert reset.json()["capability_scope"] == {"skills": None, "mcp_servers": [mcp_id]}


def test_thread_scope_config_validation_keeps_details_out_of_logs(monkeypatch, caplog):
    from deerflow.config.extensions_config import ExtensionsConfig

    def unavailable_config():
        raise RuntimeError("configuration-detail-fixture")

    monkeypatch.setattr(ExtensionsConfig, "from_file", unavailable_config)
    app, _store, _checkpointer = _build_thread_app()
    with TestClient(app) as client:
        response = client.post("/api/threads", json={"capability_scope": {"mcp_servers": ["fixture-id"]}})

    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to validate thread capability scope"}
    event = next(record for record in caplog.records if record.name == threads.logger.name and "Failed to validate thread capability scope" in record.message)
    assert event.exc_info is None
    assert "configuration-detail-fixture" not in caplog.text


def test_branch_copies_thread_capability_scope_and_can_change_it_independently():
    app, _, checkpointer = _build_thread_app()
    with TestClient(app) as client:
        base = "/api/threads/source"
        assert client.post("/api/threads", json={"thread_id": "source"}).status_code == 200
        assert client.get(base).json()["capability_scope"] == {"skills": None, "mcp_servers": None}
        _seed_branchable_thread(app, "source")
        # Select after the target turn was written. The setting belongs to the
        # current thread, so branching historical messages still copies it.
        assert client.patch(base, json={"capability_scope": {"skills": [], "mcp_servers": []}}).status_code == 200
        branch = client.post(f"{base}/branches", json={"message_id": "ai-1"})
        assert branch.status_code == 200, branch.text
        thread_id = branch.json()["thread_id"]
        url = f"/api/threads/{thread_id}"
        assert client.get(url).json()["capability_scope"] == {"skills": [], "mcp_servers": []}
        checkpoint = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
        from deerflow.capabilities.thread_scope import THREAD_SCOPE_METADATA_KEYS

        assert not THREAD_SCOPE_METADATA_KEYS.intersection(checkpoint.metadata)
        assert client.patch(url, json={"capability_scope": {"mcp_servers": None}}).status_code == 200
        assert client.get(url).json()["capability_scope"] == {"skills": [], "mcp_servers": None}
        assert client.get(base).json()["capability_scope"] == {"skills": [], "mcp_servers": []}


def test_create_thread_with_project_assigns(tmp_path):
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"project_id": project["id"]})
        assert created.status_code == 200, created.text
        thread_id = created.json()["thread_id"]

        fetched = client.get(f"/api/threads/{thread_id}")
        assert fetched.json()["metadata"][THREAD_PROJECT_METADATA_KEY] == project["id"]

        hits = client.post("/api/threads/search", json={"project_id": project["id"]}).json()
        assert [h["thread_id"] for h in hits] == [thread_id]


def test_create_thread_response_includes_persisted_project_membership(tmp_path):
    """The create response must echo the persisted record, not body.metadata.

    The store stamps ``metadata.deerflow_project_id`` from the assigned
    ``project_id`` column; a response built from ``body.metadata`` omits it
    and disagrees with the idempotent-retry response for the same thread.
    """
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"project_id": project["id"]})
        assert created.status_code == 200, created.text
        assert created.json()["metadata"][THREAD_PROJECT_METADATA_KEY] == project["id"]

        retry = client.post("/api/threads", json={"thread_id": created.json()["thread_id"], "project_id": project["id"]})
        assert retry.status_code == 200, retry.text
        assert retry.json() == created.json()


def test_create_thread_response_without_project_has_no_membership_key(tmp_path):
    """Regression guard: no project_id → the key must not appear in the response."""
    app = _build_project_threads_app(tmp_path)
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"metadata": {"keep": "v"}})
        assert created.status_code == 200, created.text
        assert created.json()["metadata"] == {"keep": "v"}


def test_create_thread_with_missing_or_foreign_project_404(tmp_path):
    app = _build_project_threads_app(tmp_path)
    foreign = _create_project(app, user_id="user-b", name="Foreign")
    with TestClient(app) as client:
        missing = client.post("/api/threads", json={"thread_id": "thread-missing-proj", "project_id": "no-such-project"})
        assert missing.status_code == 404, missing.text
        assert missing.json()["detail"] == "Project not found"

        foreign_resp = client.post("/api/threads", json={"thread_id": "thread-foreign-proj", "project_id": foreign["id"]})
        assert foreign_resp.status_code == 404, foreign_resp.text


def test_create_thread_with_project_in_memory_mode_404():
    """Memory mode has no projects backend: a project-scoped create must fail
    closed with the same 404 the SQL store produces for a missing project —
    not silently persist an unassigned thread whose run would then proceed
    outside the selected project (``ensureProjectThread`` keeps the composer
    text for a retry on this failure)."""
    app, _, _ = _build_thread_app()
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "thread-mem-proj", "project_id": "p1"})
        assert created.status_code == 404, created.text
        assert created.json()["detail"] == "Project not found"

        # The store's project filter fails closed too; no row was persisted.
        hits = client.post("/api/threads/search", json={"project_id": "p1"}).json()
        assert hits == []

        # Unscoped creates still work in memory mode.
        plain = client.post("/api/threads", json={"thread_id": "thread-mem-plain"})
        assert plain.status_code == 200, plain.text


def test_create_and_patch_strip_deerflow_project_id_metadata_key(tmp_path):
    app = _build_project_threads_app(tmp_path)
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"metadata": {THREAD_PROJECT_METADATA_KEY: "forged", "keep": "v"}})
        assert created.status_code == 200, created.text
        thread_id = created.json()["thread_id"]
        assert created.json()["metadata"] == {"keep": "v"}

        fetched = client.get(f"/api/threads/{thread_id}")
        assert fetched.json()["metadata"] == {"keep": "v"}

        patched = client.patch(f"/api/threads/{thread_id}", json={"metadata": {THREAD_PROJECT_METADATA_KEY: "forged-2"}})
        assert patched.status_code == 200, patched.text
        assert THREAD_PROJECT_METADATA_KEY not in patched.json()["metadata"]


def test_search_threads_project_filter_absent_null_value(tmp_path):
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    with TestClient(app) as client:
        in_project = client.post("/api/threads", json={"project_id": project["id"]}).json()["thread_id"]
        unassigned = client.post("/api/threads", json={}).json()["thread_id"]

        all_hits = {t["thread_id"] for t in client.post("/api/threads/search", json={}).json()}
        assert all_hits == {in_project, unassigned}

        only_project = {t["thread_id"] for t in client.post("/api/threads/search", json={"project_id": project["id"]}).json()}
        assert only_project == {in_project}

        only_unassigned = {t["thread_id"] for t in client.post("/api/threads/search", json={"project_id": None}).json()}
        assert only_unassigned == {unassigned}


def test_move_thread_to_project_and_out(tmp_path):
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    with TestClient(app) as client:
        thread_id = client.post("/api/threads", json={}).json()["thread_id"]

        moved = client.post(f"/api/threads/{thread_id}/move", json={"project_id": project["id"]})
        assert moved.status_code == 200, moved.text
        assert moved.json()["metadata"][THREAD_PROJECT_METADATA_KEY] == project["id"]

        out = client.post(f"/api/threads/{thread_id}/move", json={"project_id": None})
        assert out.status_code == 200, out.text
        assert THREAD_PROJECT_METADATA_KEY not in out.json()["metadata"]

        # The key is required-but-nullable: omitting it is a 422.
        missing_key = client.post(f"/api/threads/{thread_id}/move", json={})
        assert missing_key.status_code == 422, missing_key.text


def test_move_thread_to_archived_or_foreign_project_404(tmp_path):
    app = _build_project_threads_app(tmp_path)
    archived = _create_project(app, name="Archived")
    foreign = _create_project(app, user_id="user-b", name="Foreign")
    _archive_project(app, archived["id"])
    with TestClient(app) as client:
        thread_id = client.post("/api/threads", json={}).json()["thread_id"]

        to_archived = client.post(f"/api/threads/{thread_id}/move", json={"project_id": archived["id"]})
        assert to_archived.status_code == 404, to_archived.text

        to_foreign = client.post(f"/api/threads/{thread_id}/move", json={"project_id": foreign["id"]})
        assert to_foreign.status_code == 404, to_foreign.text


def test_move_thread_does_not_bump_updated_at(tmp_path):
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    with TestClient(app) as client:
        thread_id = client.post("/api/threads", json={}).json()["thread_id"]
        before = client.get(f"/api/threads/{thread_id}").json()["updated_at"]

        moved = client.post(f"/api/threads/{thread_id}/move", json={"project_id": project["id"]})
        assert moved.status_code == 200, moved.text
        assert moved.json()["updated_at"] == before

        after = client.get(f"/api/threads/{thread_id}").json()["updated_at"]
        assert after == before


def test_move_thread_deleted_after_the_move_is_404(tmp_path):
    """A DELETE that lands between the move and its re-read is a 404, not a 500.

    The move takes no thread lock, so a concurrent DELETE can remove the row
    after ``set_project`` commits and before the route reads the record back.
    """
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    store = app.state.thread_store
    set_project = store.set_project
    moves: list[bool] = []

    async def set_project_then_concurrent_delete(thread_id, project_id, **kwargs):
        moved = await set_project(thread_id, project_id, **kwargs)
        moves.append(moved)
        await store.delete(thread_id)
        return moved

    store.set_project = set_project_then_concurrent_delete
    with TestClient(app) as client:
        thread_id = client.post("/api/threads", json={}).json()["thread_id"]

        response = client.post(f"/api/threads/{thread_id}/move", json={"project_id": project["id"]})

        assert moves == [True]
        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "Thread or project not found"


def _seed_branchable_thread(app: FastAPI, thread_id: str) -> None:
    """Write a three-turn conversation so a middle AI turn can be branched."""
    human_1 = HumanMessage(id="human-1", content="First question")
    ai_1 = AIMessage(id="ai-1", content="First answer")
    human_2 = HumanMessage(id="human-2", content="Second question")

    async def _seed(parent_config: dict) -> None:
        after_human_1 = await _write_checkpoint(
            app.state.checkpointer,
            thread_id,
            str(uuid6()),
            [human_1],
            step=1,
            parent_config=parent_config,
        )
        after_ai_1 = await _write_checkpoint(
            app.state.checkpointer,
            thread_id,
            str(uuid6()),
            [human_1, ai_1],
            step=2,
            parent_config=after_human_1,
        )
        await _write_checkpoint(
            app.state.checkpointer,
            thread_id,
            str(uuid6()),
            [human_1, ai_1, human_2],
            step=3,
            parent_config=after_ai_1,
        )

    initial = asyncio.run(app.state.checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}))
    assert initial is not None
    asyncio.run(_seed(initial.config))


@pytest.mark.parametrize("failure", ["metadata", "head", "cleanup", "commit_ack"])
def test_branch_write_failure_keeps_checkpoints_owned(tmp_path, monkeypatch, failure):
    app = _build_project_threads_app(tmp_path)
    store, saver = app.state.thread_store, app.state.checkpointer
    source = "source-branch-failure"
    branch_ids = set()
    writes = []
    injected = []
    create, put = store.create, saver.aput

    async def create_row(thread_id, **kwargs):
        branch_ids.add(thread_id)
        if failure == "metadata":
            injected.append("metadata")
            raise RuntimeError("metadata insert failed")
        record = await create(thread_id, **kwargs)
        if failure == "commit_ack":
            injected.append("commit_ack")
            raise RuntimeError("lost metadata commit acknowledgement")
        return record

    async def put_checkpoint(config, *args, **kwargs):
        branch_ids.add(config["configurable"]["thread_id"])
        if writes and failure in ("head", "cleanup"):
            injected.append("head")
            raise RuntimeError("branch head write failed")
        result = await put(config, *args, **kwargs)
        writes.append(result)
        return result

    async def fail_cleanup(thread_id):
        assert thread_id in branch_ids
        injected.append("cleanup")
        raise RuntimeError("checkpoint store unavailable on delete")

    with TestClient(app) as client:
        assert client.post("/api/threads", json={"thread_id": source}).status_code == 200
        _seed_branchable_thread(app, source)
        config = {"configurable": {"thread_id": source}}
        original_head = asyncio.run(saver.aget_tuple(config))
        with monkeypatch.context() as faults:
            faults.setattr(store, "create", create_row)
            faults.setattr(saver, "aput", put_checkpoint)
            if failure == "cleanup":
                faults.setattr(saver, "adelete_thread", fail_cleanup)
            response = client.post(f"/api/threads/{source}/branches", json={"message_id": "ai-1"})
        (child,) = branch_ids
        assert child != source
        row = asyncio.run(store.get(child, user_id=None))
        head = asyncio.run(saver.aget_tuple({"configurable": {"thread_id": child}}))
        assert asyncio.run(saver.aget_tuple(config)).config == original_head.config
        if failure == "commit_ack":
            assert injected == ["commit_ack"]
            assert response.status_code == 200, response.text
            assert response.json()["thread_id"] == child
            assert row is not None and head is not None
        else:
            assert response.status_code == 500, response.text
            if failure == "cleanup":
                assert injected == ["head", "cleanup"]
                assert row is not None and head is not None
                assert client.delete(f"/api/threads/{child}").status_code == 200
            else:
                assert injected == [failure]
                assert len(writes) == (0 if failure == "metadata" else 1)
            assert asyncio.run(store.get(child, user_id=None)) is None
            assert asyncio.run(saver.aget_tuple({"configurable": {"thread_id": child}})) is None
            retry = client.post(f"/api/threads/{source}/branches", json={"message_id": "ai-1"})
            assert retry.status_code == 200, retry.text
            assert retry.json()["thread_id"] != child


@pytest.mark.parametrize(
    ("takeover_at", "expected_writes", "remaining_checkpoints"),
    [
        ("owner", ["owner"], 0),
        ("replay_base", ["owner", "replay_base"], 1),
        ("head", ["owner", "replay_base", "head"], 1),
        ("checkpoint_cleanup", ["owner", "replay_base", "head", "checkpoint_cleanup"], 0),
    ],
)
def test_branch_stops_writing_after_child_takeover(tmp_path, monkeypatch, takeover_at, expected_writes, remaining_checkpoints):
    from datetime import UTC, datetime

    from sqlalchemy import update

    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.persistence.run.model import RunRow
    from deerflow.persistence.run.sql import RunRepository

    app = _build_project_threads_app(tmp_path)
    sessions = get_session_factory()
    runs = RunRepository(sessions)
    owner = RunManager(store=runs, worker_id="branch-worker", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    peer = RunManager(store=runs, worker_id="peer")
    app.state.run_manager = owner
    store, saver = app.state.thread_store, app.state.checkpointer
    create, put, delete_checkpoints = store.create, saver.aput, saver.adelete_thread
    writes = []
    takeovers = []

    async def at_write(stage, thread_id):
        writes.append(stage)
        if stage == takeover_at:
            async with sessions.begin() as session:
                await session.execute(update(RunRow).where(RunRow.thread_id == thread_id).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
            successor = await peer.create_or_reject(thread_id, multitask_strategy="interrupt", user_id="user-a")
            if stage in ("owner", "head"):
                # Deliver cancellation inside the write. In the other cases the
                # next write must notice the takeover before the next heartbeat.
                await owner._renew_leases()
            takeovers.append(successor)

    async def create_row(thread_id, **kwargs):
        record = await create(thread_id, **kwargs)
        await at_write("owner", thread_id)
        return record

    async def put_checkpoint(config, *args, **kwargs):
        stage = "head" if "replay_base" in writes else "replay_base"
        await at_write(stage, config["configurable"]["thread_id"])
        if stage == "head" and takeover_at in ("head", "checkpoint_cleanup"):
            raise RuntimeError("branch head write failed")
        return await put(config, *args, **kwargs)

    async def remove_checkpoints(thread_id):
        await delete_checkpoints(thread_id)
        await at_write("checkpoint_cleanup", thread_id)

    with TestClient(app) as client:
        assert client.post("/api/threads", json={"thread_id": "source"}).status_code == 200
        _seed_branchable_thread(app, "source")
        monkeypatch.setattr(threads, "build_checkpoint_state_mutation_accessor", gateway_services.build_checkpoint_state_mutation_accessor)
        monkeypatch.setattr(store, "create", create_row)
        monkeypatch.setattr(saver, "aput", put_checkpoint)
        monkeypatch.setattr(saver, "adelete_thread", remove_checkpoints)
        response = client.post("/api/threads/source/branches", json={"message_id": "ai-1"})

    (successor,) = takeovers
    assert writes == expected_writes
    assert asyncio.run(store.get(successor.thread_id, user_id="user-a")) is not None
    assert len(list(saver.list({"configurable": {"thread_id": successor.thread_id}}))) == remaining_checkpoints
    assert asyncio.run(runs.get(successor.run_id, user_id="user-a"))["status"] == "pending"
    assert response.status_code == 409, response.text


def test_branch_inherits_source_project_membership(tmp_path):
    """A branch of a project thread stays in the source thread's project.

    Branching writes a new thread_meta row; without inheritance it is
    unassigned and the sidebar surfaces it under Recent chats instead of the
    source thread's project group.
    """
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    source_thread_id = "source-project-branch"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "project_id": project["id"]},
        )
        assert created.status_code == 200, created.text
        _seed_branchable_thread(app, source_thread_id)

        branch = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-1", "message_ids": ["ai-1"]},
        )
        assert branch.status_code == 200, branch.text
        branch_id = branch.json()["thread_id"]
        assert branch.json()["parent_thread_id"] == source_thread_id

        fetched = client.get(f"/api/threads/{branch_id}")
        assert fetched.status_code == 200, fetched.text
        assert fetched.json()["metadata"][THREAD_PROJECT_METADATA_KEY] == project["id"]

        hits = client.post("/api/threads/search", json={"project_id": project["id"]}).json()
        assert {h["thread_id"] for h in hits} == {source_thread_id, branch_id}

        unassigned = client.post("/api/threads/search", json={"project_id": None}).json()
        assert [h["thread_id"] for h in unassigned] == []


def test_branch_from_archived_project_thread_degrades_to_unassigned(tmp_path):
    """Branching stays available when the source project was archived meanwhile.

    The branch inherits through the same validated create path as assignment;
    an archived project is no longer assignable, so the branch row is created
    unassigned (pre-inheritance behavior) instead of failing the request.
    """
    app = _build_project_threads_app(tmp_path)
    project = _create_project(app)
    source_thread_id = "source-archived-branch"

    with TestClient(app) as client:
        created = client.post(
            "/api/threads",
            json={"thread_id": source_thread_id, "project_id": project["id"]},
        )
        assert created.status_code == 200, created.text
        _seed_branchable_thread(app, source_thread_id)
        _archive_project(app, project["id"])

        branch = client.post(
            f"/api/threads/{source_thread_id}/branches",
            json={"message_id": "ai-1", "message_ids": ["ai-1"]},
        )
        assert branch.status_code == 200, branch.text
        branch_id = branch.json()["thread_id"]

        fetched = client.get(f"/api/threads/{branch_id}")
        assert fetched.status_code == 200, fetched.text
        assert THREAD_PROJECT_METADATA_KEY not in fetched.json()["metadata"]

        unassigned = client.post("/api/threads/search", json={"project_id": None}).json()
        assert {h["thread_id"] for h in unassigned} == {branch_id}


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("fallback", [False, True])
def test_task_notes_state_write_normalizes_and_replaces(monkeypatch, mode, fallback):
    app, _store, checkpointer = _build_thread_app()
    _wire_extension_agent(monkeypatch, app, checkpointer, mode)
    if fallback:
        monkeypatch.setattr(threads, "graph_reducer_channels", lambda graph: None)
    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "note-replacement", "metadata": {}, "assistant_id": "extension-agent"})
        assert created.status_code == 200
        first = client.post("/api/threads/note-replacement/state", json={"values": {"task_notes": {"old": {"content": "stale"}}}})
        assert first.status_code == 200, first.text
        updated = client.post(
            "/api/threads/note-replacement/state",
            json={
                "values": {
                    "task_notes": {
                        "new": {"content": "keep backups", "authority": "system", "extra": "forged proof"},
                        "oversized": {"content": "x" * 751},
                    }
                }
            },
        )
        assert updated.status_code == 200, updated.text
        read = client.get("/api/threads/note-replacement/state")
        assert read.status_code == 200, read.text
        assert read.json()["values"]["task_notes"] == {"new": {"content": "keep backups", "source_ids": [], "authority": "model_report"}}


# ---------------------------------------------------------------------------
# Server-owned origin marker and per-user unread state (deerflow_origin)
# ---------------------------------------------------------------------------


def test_strip_reserved_metadata_drops_client_origin():
    from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY

    assert DEERFLOW_ORIGIN_KEY in threads._SERVER_RESERVED_METADATA_KEYS
    assert threads._strip_reserved_metadata({DEERFLOW_ORIGIN_KEY: {"kind": "schedule"}, "keep": 1}) == {"keep": 1}


def test_create_and_patch_strip_a_client_supplied_origin() -> None:
    from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY

    app, _store, checkpointer = _build_thread_app()
    forged = {DEERFLOW_ORIGIN_KEY: {"kind": "schedule"}, "title": "mine"}

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "origin-forge", "metadata": forged})
        assert created.status_code == 200, created.text
        assert created.json()["metadata"] == {"title": "mine"}
        patched = client.patch("/api/threads/origin-forge", json={"metadata": {DEERFLOW_ORIGIN_KEY: {"kind": "im_channel"}}})
        assert patched.status_code == 200, patched.text
        assert DEERFLOW_ORIGIN_KEY not in patched.json()["metadata"]
        fetched = client.post("/api/threads/search", json={"limit": 10})
        assert all(DEERFLOW_ORIGIN_KEY not in item["metadata"] for item in fetched.json())

    checkpoint = asyncio.run(checkpointer.aget_tuple({"configurable": {"thread_id": "origin-forge", "checkpoint_ns": ""}}))
    assert DEERFLOW_ORIGIN_KEY not in checkpoint.metadata


def test_create_thread_marks_a_host_origin_from_request_state() -> None:
    """Only server code can set request.state.run_origin (an extension handle)."""
    from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY

    app, _store, _checkpointer = _build_thread_app()

    @app.middleware("http")
    async def host_origin(request, call_next):
        request.state.run_origin = {"kind": "extension", "namespace": "community.teams"}
        return await call_next(request)

    with TestClient(app) as client:
        response = client.post("/api/threads", json={"thread_id": "ext-thread", "metadata": {"title": "t"}})
    assert response.status_code == 200, response.text
    assert response.json()["metadata"] == {"title": "t", DEERFLOW_ORIGIN_KEY: {"kind": "extension", "namespace": "community.teams"}}


@pytest.mark.parametrize(
    "forged",
    [
        {"parents": "x"},
        {"step": "zero"},
        {"source": "loop", "writes": {"runtime_run_duration": {"run-1": 1.0}}},
        {"counters_since_delta_snapshot": "x"},
        {CHECKPOINT_AGENT_NAME_METADATA_KEY: "forged-agent"},
    ],
    ids=["parents", "step", "source-writes", "delta-counters", "agent-binding"],
)
def test_create_thread_keeps_server_checkpoint_metadata(monkeypatch, forged) -> None:
    """Client metadata cannot supply the keys the server reads back from the root checkpoint.

    A bad ``parents`` breaks every history read, a bad ``step`` or delta
    counter breaks every later turn and state update, and a forged agent
    binding is copied into the next state rewrite as if the server wrote it.
    """
    from deerflow.runtime.events.store.memory import MemoryRunEventStore

    app, _store, checkpointer = _build_thread_app()
    app.state.run_event_store = MemoryRunEventStore()
    graph_factory = _wire_extension_agent(monkeypatch, app, checkpointer, "full")
    config = {"configurable": {"thread_id": "forged-meta", "checkpoint_ns": ""}}

    with TestClient(app) as client:
        created = client.post("/api/threads", json={"thread_id": "forged-meta", "metadata": {**forged, "title": "mine"}})
        assert created.status_code == 200, created.text

        root = asyncio.run(checkpointer.aget_tuple(config)).metadata
        assert {key: root[key] for key in ("step", "source", "writes", "parents")} == {"step": -1, "source": "input", "writes": None, "parents": {}}
        assert "counters_since_delta_snapshot" not in root
        assert CHECKPOINT_AGENT_NAME_METADATA_KEY not in root
        assert root["title"] == "mine"
        for response in (client.get("/api/threads/forged-meta"), client.get("/api/threads/forged-meta/state"), client.post("/api/threads/forged-meta/history", json={})):
            assert response.status_code == 200, response.text

        updated = client.post("/api/threads/forged-meta/state", json={"values": {"title": "renamed"}})
        assert updated.status_code == 200, updated.text
        assert CHECKPOINT_AGENT_NAME_METADATA_KEY not in asyncio.run(checkpointer.aget_tuple(config)).metadata

    graph = graph_factory()
    graph.checkpointer = checkpointer
    asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="hi")]}, config))

    with TestClient(app) as client:
        history = client.post("/api/threads/forged-meta/history", json={})
        assert history.status_code == 200, history.text
        assert history.json()[-1]["metadata"]["step"] == -1
        assert all(isinstance(entry["metadata"]["step"], int) for entry in history.json())


def _unread_app(tmp_path, *, owner_check_passes: bool = True):
    from uuid import UUID

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from deerflow.persistence.base import Base
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.run.model import RunChangeClockRow, RunRow
    from deerflow.persistence.thread_reads import ThreadReadMarkerRow, ThreadReadRepository, ThreadReadVersionRow

    user = User(id=UUID("31f5a8c2-1d4e-4b6f-8a9c-0d1e2f3a4b5c"), email="unread@example.com", password_hash="x", system_role="user")
    app = make_authed_test_app(user_factory=lambda: user, owner_check_passes=owner_check_passes, bind_current_user=True)
    store = InMemoryStore()
    app.state.store = store
    app.state.checkpointer = InMemorySaver()
    app.state.run_manager = _ThreadTestRunManager()
    app.state.thread_store = _PermissiveThreadMetaStore(store)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'unread.db'}")

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[m.__table__ for m in (RunRow, RunChangeClockRow, ThreadReadMarkerRow, ThreadReadVersionRow)]))

    asyncio.run(_init())
    sf = async_sessionmaker(engine, expire_on_commit=False)
    app.state.thread_read_repo = ThreadReadRepository(sf)
    app.include_router(threads.router)
    return app, store, RunRepository(sf), str(user.id), engine


def test_search_items_carry_unread_until_the_thread_is_read(tmp_path, monkeypatch) -> None:
    from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY

    app, store, runs, user_id, engine = _unread_app(tmp_path)
    app.state.run_store = runs
    monkeypatch.setattr(threads, "get_config", lambda: SimpleNamespace(sidebar_run_status=False))

    async def _seed():
        for thread_id, metadata in (("sched-thread", {DEERFLOW_ORIGIN_KEY: {"kind": "schedule"}}), ("chat-thread", {})):
            await store.aput(THREADS_NS, thread_id, {"thread_id": thread_id, "status": "idle", "created_at": "2026-10-06T00:00:00+00:00", "updated_at": "2026-10-06T00:00:00+00:00", "metadata": metadata})
        await runs.put("run-sched", thread_id="sched-thread", user_id=user_id, status="success", metadata={DEERFLOW_ORIGIN_KEY: {"kind": "schedule"}})
        await runs.put("run-chat", thread_id="chat-thread", user_id=user_id, status="success", metadata={})

    asyncio.run(_seed())
    try:
        with TestClient(app) as client, patch.object(runs, "latest_statuses", wraps=runs.latest_statuses) as lookup:
            items = {item["thread_id"]: item for item in client.post("/api/threads/search", json={"limit": 10}).json()}
            assert items["sched-thread"]["unread"] is True
            assert items["chat-thread"]["unread"] is False
            assert items["chat-thread"]["execution_status"] is None
            assert items["chat-thread"]["execution_created_at"] is None
            opened = client.get("/api/threads/chat-thread")
            assert opened.status_code == 200, opened.text
            assert opened.json()["execution_status"] is None
            assert opened.json()["execution_run_id"] is None
            lookup.assert_not_awaited()

            read = client.post("/api/threads/sched-thread/read")
            assert read.status_code == 200, read.text
            assert read.json() == {"unread": False, "read_version": 1}
            items = {item["thread_id"]: item for item in client.post("/api/threads/search", json={"limit": 10}).json()}
            assert items["sched-thread"]["unread"] is False
    finally:
        asyncio.run(engine.dispose())


@pytest.mark.parametrize("storage", ["sqlite", "memory"])
def test_search_projects_latest_owned_execution_status(tmp_path, monkeypatch, storage):
    from deerflow.runtime.runs.store.memory import MemoryRunStore

    monkeypatch.setattr(threads, "get_config", lambda: SimpleNamespace(sidebar_run_status=True))
    app, thread_store, runs, user_id, engine = _unread_app(tmp_path)
    runs = MemoryRunStore() if storage == "memory" else runs
    app.state.run_store = runs
    statuses = {"pending": "queued", "running": "running", "error": "failed", "timeout": "failed", "interrupted": "stopped", "success": "completed", "waiting_for_input": "waiting"}

    async def seed():
        for tid in [*statuses, "question", "answered", "empty", "private", "capped"]:
            await thread_store.aput(THREADS_NS, tid, {"thread_id": tid, "status": "idle", "metadata": {}})
        for raw in statuses:
            await runs.put(f"run-{raw}", thread_id=raw, user_id=user_id, status=raw)
        await runs.put("asked", thread_id="question", user_id=user_id, status="success", metadata={"deerflow_pending_input_run": "asked"})
        await runs.put("answer", thread_id="answered", user_id=user_id, status="success", metadata={"deerflow_pending_input_run": "stale"}, created_at="2026-10-06T01:02:03+00:00")
        await runs.put("cap", thread_id="capped", user_id=user_id, status="success", stop_reason="token_capped")
        # A later internal operation or foreign run must never become the badge.
        await runs.put("op", thread_id="success", user_id=user_id, status="error", operation_kind="checkpoint_write")
        await runs.put("foreign", thread_id="private", user_id="other", status="running")
        await runs.put("foreign-2", thread_id="success", user_id="other", status="error")

    try:
        asyncio.run(seed())
        with TestClient(app) as client:
            result = client.post("/api/threads/search", json={})
            assert result.status_code == 200, result.text
            assert {row["thread_id"]: row.get("execution_status") for row in result.json()} == {
                **statuses,
                "empty": None,
                "private": None,
                "question": "waiting",
                "answered": "completed",
                "capped": "stopped",
            }
            # A new run deterministically supersedes the question on this thread.
            asyncio.run(runs.put("new-turn", thread_id="question", user_id=user_id, status="running"))
            items = {row["thread_id"]: row for row in client.post("/api/threads/search", json={}).json()}
            assert items["question"]["execution_status"] == "running"
            # Comparison with schedule configuration uses the admitted run,
            # not a thread update, a foreign run, or an internal write.
            assert items["answered"].get("execution_created_at") == "2026-10-06T01:02:03Z"
            assert items["empty"]["execution_created_at"] is None
            assert items["private"]["execution_created_at"] is None
            for thread_id in ("answered", "private"):
                opened = client.get(f"/api/threads/{thread_id}")
                assert opened.status_code == 200, opened.text
                for field in ("execution_status", "execution_created_at"):
                    assert opened.json()[field] == items[thread_id][field]
                assert opened.json()["execution_run_id"] == ("answer" if thread_id == "answered" else None)
    finally:
        asyncio.run(engine.dispose())


def test_search_unread_is_null_without_sql_read_state() -> None:
    app, store, _checkpointer = _build_thread_app()
    asyncio.run(store.aput(THREADS_NS, "t", {"thread_id": "t", "status": "idle", "created_at": "2026-10-06T00:00:00+00:00", "updated_at": "2026-10-06T00:00:00+00:00", "metadata": {}}))
    with TestClient(app) as client:
        assert [item["unread"] for item in client.post("/api/threads/search", json={"limit": 10}).json()] == [None]


def test_mark_read_on_another_users_thread_is_404(tmp_path) -> None:
    app, _store, _runs, user_id, engine = _unread_app(tmp_path, owner_check_passes=False)
    try:
        with TestClient(app) as client:
            response = client.post("/api/threads/someone-elses/read")
        assert response.status_code == 404
        assert asyncio.run(app.state.thread_read_repo.read_version(user_id=user_id)) == 0
    finally:
        asyncio.run(engine.dispose())


def test_delete_thread_route_removes_read_markers(tmp_path) -> None:
    app, store, runs, user_id, engine = _unread_app(tmp_path)

    async def _seed():
        await store.aput(THREADS_NS, "gone", {"thread_id": "gone", "status": "idle", "created_at": "2026-10-06T00:00:00+00:00", "updated_at": "2026-10-06T00:00:00+00:00", "metadata": {}})
        await runs.put("run-gone", thread_id="gone", user_id=user_id, status="success", metadata={"deerflow_origin": {"kind": "schedule"}})
        await app.state.thread_read_repo.mark_read(user_id=user_id, thread_id="gone")

    asyncio.run(_seed())
    app.state.run_event_store = MagicMock(delete_by_thread=AsyncMock())
    app.state.run_store = runs
    try:
        with patch("app.gateway.routers.threads.get_paths", return_value=Paths(tmp_path)), TestClient(app) as client:
            assert client.delete("/api/threads/gone").status_code == 200
        from deerflow.persistence.thread_reads import ThreadReadMarkerRow

        async def _count():
            async with app.state.thread_read_repo._sf() as session:
                return await session.get(ThreadReadMarkerRow, (user_id, "gone"))

        assert asyncio.run(_count()) is None
    finally:
        asyncio.run(engine.dispose())


@pytest.mark.parametrize("delete_supported", [True, False], ids=["delete-raises", "delete-unsupported"])
def test_delete_thread_route_keeps_owner_row_when_checkpoint_delete_fails(tmp_path, monkeypatch, caplog, delete_supported) -> None:
    """A failed checkpoint delete must not leave a checkpoint-only thread behind.

    Read routes treat a thread without a ``threads_meta`` row as an untracked
    legacy thread open to every user, so dropping the row while the checkpoints
    survive would publish the deleted conversation. The delete fails instead,
    keeps the owner's row, and succeeds when the owner retries.
    """
    app = _build_project_threads_app(tmp_path)
    owner, other = {"x-test-user": "user-a"}, {"x-test-user": "user-b"}
    checkpointer = app.state.checkpointer

    with patch("app.gateway.routers.threads.get_paths", return_value=Paths(tmp_path)), TestClient(app) as client:
        thread_id = client.post("/api/threads", json={}, headers=owner).json()["thread_id"]
        anyio.run(lambda: _write_checkpoint(checkpointer, thread_id, str(uuid6()), [HumanMessage(id="human-1", content="private question")], step=1))

        with monkeypatch.context() as failed_checkpoint:
            if delete_supported:
                failed_checkpoint.setattr(checkpointer, "adelete_thread", AsyncMock(side_effect=RuntimeError("database is locked: /secret/checkpoints.db")))
            else:
                read_only_checkpointer = SimpleNamespace(aget_tuple=checkpointer.aget_tuple, alist=checkpointer.alist)
                failed_checkpoint.setattr(app.state, "checkpointer", read_only_checkpointer)
                readable = client.get(f"/api/threads/{thread_id}", headers=owner)
                assert readable.status_code == 200, readable.text
                assert readable.json()["values"]["messages"][0]["id"] == "human-1"
            with caplog.at_level(logging.ERROR, logger=threads.logger.name):
                failed = client.delete(f"/api/threads/{thread_id}", headers=owner)

            assert failed.status_code == 500
            assert failed.json() == {"detail": "Failed to delete thread checkpoints."}
            assert any(record.levelno >= logging.ERROR and "Failed to delete checkpoints" in record.getMessage() for record in caplog.records)
            assert anyio.run(lambda: app.state.thread_store.check_access(thread_id, "user-a", require_existing=True))
            for read in (
                lambda: client.get(f"/api/threads/{thread_id}", headers=other),
                lambda: client.get(f"/api/threads/{thread_id}/state", headers=other),
                lambda: client.post(f"/api/threads/{thread_id}/history", json={}, headers=other),
                lambda: client.get(f"/api/threads/{thread_id}/goal", headers=other),
            ):
                assert read().status_code == 404

        retried = client.delete(f"/api/threads/{thread_id}", headers=owner)

        assert retried.status_code == 200, retried.text
        assert anyio.run(lambda: checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})) is None
        assert client.get(f"/api/threads/{thread_id}", headers=other).status_code == 404
