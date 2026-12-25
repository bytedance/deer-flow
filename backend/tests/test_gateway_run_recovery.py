"""Gateway startup recovery for stale persisted runs."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import anyio
import pytest
from fastapi import FastAPI

import deerflow.runtime as runtime_module
from app.gateway import deps as gateway_deps
from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.persistence import engine as engine_module
from deerflow.persistence import thread_meta as thread_meta_module
from deerflow.runtime import END_SENTINEL, MemoryStreamBridge, RunManager
from deerflow.runtime.checkpointer import async_provider as checkpointer_module
from deerflow.runtime.events import store as event_store_module
from deerflow.runtime.runs.store.memory import MemoryRunStore


@asynccontextmanager
async def _fake_context(value):
    yield value


class _FakeRunManager:
    """RunManager double that records startup reconciliation calls."""

    instances: list[_FakeRunManager] = []
    recovered_runs = [SimpleNamespace(run_id="run-1", thread_id="thread-1")]
    latest_by_thread: dict[str, list[SimpleNamespace]] = {}

    def __init__(
        self,
        *,
        store,
        run_ownership_config=None,
        event_store=None,
        recovery_terminal_publisher=None,
        on_orphans_recovered=None,
    ):
        self.store = store
        self.run_ownership_config = run_ownership_config
        self.event_store = event_store
        self.recovery_terminal_publisher = recovery_terminal_publisher
        self.on_orphans_recovered = on_orphans_recovered
        self.reconcile_calls: list[dict] = []
        self.list_by_thread_calls: list[dict] = []
        self.shutdown_calls: int = 0
        _FakeRunManager.instances.append(self)

    async def reconcile_orphaned_inflight_runs(
        self,
        *,
        error: str,
        before: str | None = None,
        stop_reason: str | None = None,
    ):
        self.reconcile_calls.append({"error": error, "before": before, "stop_reason": stop_reason})
        return self.recovered_runs

    async def list_by_thread(self, thread_id: str, *, user_id=None, limit: int = 100):
        self.list_by_thread_calls.append({"thread_id": thread_id, "user_id": user_id, "limit": limit})
        return self.latest_by_thread.get(thread_id, self.recovered_runs[:limit])

    async def start_heartbeat(self) -> None:
        pass

    async def stop_heartbeat(self) -> None:
        pass

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        # No in-flight tasks in these startup-recovery tests; langgraph_runtime
        # drains the manager on teardown, so the double must accept the call.
        self.shutdown_calls += 1


class _FakeThreadStore:
    def __init__(self) -> None:
        self.status_updates: list[tuple[str, str, str | None]] = []

    async def update_status(self, thread_id: str, status: str, *, user_id=None) -> None:
        self.status_updates.append((thread_id, status, user_id))


class _FakeStreamBridge:
    def __init__(self, *, existing_streams: set[str] | None = None) -> None:
        self.publish_end_calls: list[str] = []
        self.cleanup_calls: list[tuple[str, float]] = []
        self.expired_producer_cleanup_calls: list[str] = []
        self._existing_streams: set[str] = existing_streams if existing_streams is not None else set()

    async def stream_exists(self, run_id: str) -> bool:
        return run_id in self._existing_streams

    async def publish_end(self, run_id: str) -> None:
        self.publish_end_calls.append(run_id)

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        self.cleanup_calls.append((run_id, delay))

    async def cleanup_expired_producer(self, run_id: str) -> bool:
        self.expired_producer_cleanup_calls.append(run_id)
        return True


class _RetainedMemoryStreamBridge(MemoryStreamBridge):
    """Memory bridge that records cleanup without deleting test history."""

    def __init__(self) -> None:
        super().__init__()
        self.cleanup_calls: list[tuple[str, float]] = []

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        self.cleanup_calls.append((run_id, delay))


class _DelayedCleanupStreamBridge(_FakeStreamBridge):
    def __init__(self) -> None:
        super().__init__(existing_streams={"run-1"})
        self.delayed_cleanup_started = asyncio.Event()
        self.delayed_cleanup_cancelled = asyncio.Event()

    async def cleanup(self, run_id: str, *, delay: float = 0) -> None:
        self.cleanup_calls.append((run_id, delay))
        if delay <= 0:
            return
        self.delayed_cleanup_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.delayed_cleanup_cancelled.set()
            raise


class _RetryingRecoveredStreamBridge(_FakeStreamBridge):
    producer_lease_retry_delay_seconds = 0

    def __init__(self) -> None:
        super().__init__(existing_streams={"run-1"})
        self.publish_attempts = 0

    async def publish_end(self, run_id: str) -> None:
        self.publish_attempts += 1
        if self.publish_attempts == 1:
            raise RuntimeError("producer still active")
        await super().publish_end(run_id)


class _MissingActiveRecoveredStreamBridge(_RetryingRecoveredStreamBridge):
    def __init__(self) -> None:
        super().__init__()
        self._existing_streams.clear()

    async def cleanup_expired_producer(self, run_id: str) -> bool:
        self.expired_producer_cleanup_calls.append(run_id)
        return False

    async def publish_end(self, run_id: str) -> None:
        self.publish_attempts += 1
        await _FakeStreamBridge.publish_end(self, run_id)


@pytest.mark.anyio
async def test_recovered_run_stream_end_skips_expired_stream():
    """Startup recovery should not recreate an already-expired retained stream."""
    stream_bridge = _FakeStreamBridge(existing_streams=set())

    await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="expired-run", thread_id="thread-1")],
    )

    assert stream_bridge.publish_end_calls == []
    assert stream_bridge.cleanup_calls == []
    assert stream_bridge.expired_producer_cleanup_calls == ["expired-run"]


@pytest.mark.anyio
async def test_shutdown_flushes_delayed_recovered_stream_cleanup_immediately():
    """Bridge shutdown must not abandon a delayed cleanup until the stream TTL."""
    stream_bridge = _DelayedCleanupStreamBridge()
    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=60.0,
    )
    cleanup_tasks = {task: run_id for run_id, task in cleanups}
    await asyncio.wait_for(stream_bridge.delayed_cleanup_started.wait(), timeout=0.5)

    await gateway_deps._flush_recovered_stream_cleanups(
        stream_bridge,
        cleanup_tasks,
    )

    assert stream_bridge.delayed_cleanup_cancelled.is_set()
    assert stream_bridge.cleanup_calls == [("run-1", 60.0), ("run-1", 0)]


@pytest.mark.anyio
async def test_recovered_stream_end_retries_after_producer_lease_delay():
    stream_bridge = _RetryingRecoveredStreamBridge()

    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=0,
    )
    await asyncio.gather(*(task for _run_id, task in cleanups))

    assert stream_bridge.publish_attempts == 2
    assert stream_bridge.publish_end_calls == ["run-1"]
    assert stream_bridge.cleanup_calls == [("run-1", 0)]


@pytest.mark.anyio
async def test_missing_recovered_stream_retries_while_producer_is_active():
    stream_bridge = _MissingActiveRecoveredStreamBridge()

    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=0,
    )
    await asyncio.gather(*(task for _run_id, task in cleanups))

    assert stream_bridge.expired_producer_cleanup_calls == ["run-1"]
    assert stream_bridge.publish_attempts == 1
    assert stream_bridge.publish_end_calls == ["run-1"]
    assert stream_bridge.cleanup_calls == [("run-1", 0)]


@pytest.mark.anyio
async def test_periodic_recovery_terminalizes_stream_without_thread_projection():
    """Periodic recovery must close streams without racing thread projection."""
    store = MemoryRunStore()
    stream_bridge = _RetainedMemoryStreamBridge()
    thread_store = _FakeThreadStore()
    expired = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    await store.put(
        "periodic-orphan",
        thread_id="thread-1",
        status="running",
        owner_worker_id="dead-worker",
        lease_expires_at=expired,
        created_at=expired,
    )
    await stream_bridge.publish("periodic-orphan", "values", {"step": 1})

    async def terminalize(recovered_runs):
        await gateway_deps._terminalize_recovered_runs(
            stream_bridge,
            recovered_runs,
            cleanup_delay=60.0,
        )

    manager = RunManager(
        store=store,
        worker_id="live-worker",
        run_ownership_config=RunOwnershipConfig(
            heartbeat_enabled=True,
            lease_seconds=30,
            grace_seconds=10,
        ),
        on_orphans_recovered=terminalize,
    )

    await manager._reconcile_orphans_periodic()
    await anyio.sleep(0)
    received = [
        entry
        async for entry in stream_bridge.subscribe(
            "periodic-orphan",
            heartbeat_interval=0.01,
        )
    ]
    await anyio.sleep(0)

    assert received[-1] is END_SENTINEL
    assert stream_bridge.cleanup_calls == [("periodic-orphan", 60.0)]
    assert thread_store.status_updates == []


@pytest.mark.anyio
async def test_sqlite_runtime_reconciles_orphaned_runs_on_startup(monkeypatch):
    """SQLite startup should recover stale active runs before serving requests."""
    app = FastAPI()
    config = SimpleNamespace(
        database=SimpleNamespace(backend="sqlite", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=SimpleNamespace(backend="memory"),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )
    thread_store = _FakeThreadStore()
    stream_bridge = _FakeStreamBridge(existing_streams={"run-1"})
    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = [SimpleNamespace(run_id="run-1", thread_id="thread-1")]
    _FakeRunManager.latest_by_thread = {}

    async def fake_init_engine_from_config(_database):
        return None

    async def fake_close_engine():
        return None

    monkeypatch.setattr(engine_module, "init_engine_from_config", fake_init_engine_from_config)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(engine_module, "close_engine", fake_close_engine)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(stream_bridge))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: thread_store)
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config, **_kwargs: object())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)

    async with gateway_deps.langgraph_runtime(app, config):
        pass
    await anyio.sleep(0)

    assert len(_FakeRunManager.instances) == 1
    assert _FakeRunManager.instances[0].reconcile_calls
    assert _FakeRunManager.instances[0].reconcile_calls[0]["error"]
    assert _FakeRunManager.instances[0].reconcile_calls[0]["stop_reason"] == runtime_module.ORPHAN_RECOVERY_STOP_REASON
    assert _FakeRunManager.instances[0].recovery_terminal_publisher is app.state.recovery_terminal_publisher
    assert _FakeRunManager.instances[0].list_by_thread_calls == [{"thread_id": "thread-1", "user_id": None, "limit": 1}]
    assert thread_store.status_updates == [("thread-1", "error", None)]
    assert stream_bridge.publish_end_calls == ["run-1"]
    assert stream_bridge.cleanup_calls == [("run-1", 60.0)]


@pytest.mark.anyio
async def test_sql_runtime_shares_run_repository_with_scheduler(monkeypatch):
    app = FastAPI()
    config = SimpleNamespace(
        database=SimpleNamespace(backend="sqlite", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=SimpleNamespace(backend="memory"),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )
    session_factory = object()
    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = []

    async def noop(*_args, **_kwargs):
        return None

    # This test asserts repository identity, not SQL startup/recovery. Its
    # session factory is intentionally an opaque sentinel, not a usable DB.
    monkeypatch.setattr("deerflow.extensions.host_capabilities.HostCapabilities.start", noop)
    monkeypatch.setattr("deerflow.persistence.run.producer.validate_producer_fencing", noop)
    monkeypatch.setattr("deerflow.persistence.thread_meta.directory_upgrade.upgrade_user_thread_directories", noop)
    monkeypatch.setattr(engine_module, "init_engine_from_config", noop)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(engine_module, "close_engine", noop)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(_FakeStreamBridge()))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: _FakeThreadStore())
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config, **_kwargs: object())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)

    async with gateway_deps.langgraph_runtime(app, config):
        assert app.state.scheduled_task_repo._run_repository is app.state.run_store
        assert app.state.scheduled_task_run_repo._run_repository is app.state.run_store
        assert app.state.scheduled_task_repo._recovery_terminal_publisher is app.state.recovery_terminal_publisher
        assert app.state.scheduled_task_run_repo._recovery_terminal_publisher is app.state.recovery_terminal_publisher
        assert _FakeRunManager.instances[-1].recovery_terminal_publisher is app.state.recovery_terminal_publisher


@pytest.mark.anyio
async def test_sqlite_runtime_does_not_mark_thread_error_when_newer_run_is_success(monkeypatch):
    """Startup recovery should not let an old orphaned run overwrite a newer terminal thread state."""
    app = FastAPI()
    config = SimpleNamespace(
        database=SimpleNamespace(backend="sqlite", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=SimpleNamespace(backend="memory"),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )
    thread_store = _FakeThreadStore()
    stream_bridge = _FakeStreamBridge(existing_streams={"old-running"})
    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = [SimpleNamespace(run_id="old-running", thread_id="thread-1")]
    _FakeRunManager.latest_by_thread = {"thread-1": [SimpleNamespace(run_id="newer-success", thread_id="thread-1", status="success")]}

    async def fake_init_engine_from_config(_database):
        return None

    async def fake_close_engine():
        return None

    monkeypatch.setattr(engine_module, "init_engine_from_config", fake_init_engine_from_config)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(engine_module, "close_engine", fake_close_engine)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(stream_bridge))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: thread_store)
    monkeypatch.setattr(event_store_module, "make_run_event_store", lambda _config, **_kwargs: object())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)

    async with gateway_deps.langgraph_runtime(app, config):
        pass
    await anyio.sleep(0)

    assert len(_FakeRunManager.instances) == 1
    assert _FakeRunManager.instances[0].list_by_thread_calls == [{"thread_id": "thread-1", "user_id": None, "limit": 1}]
    assert thread_store.status_updates == []
    assert stream_bridge.publish_end_calls == ["old-running"]
    assert stream_bridge.cleanup_calls == [("old-running", 60.0)]


@pytest.mark.anyio
async def test_recovered_stream_end_retry_does_not_recreate_stream_cleaned_during_delay():
    stream_bridge = _RetryingRecoveredStreamBridge()

    cleanups = await gateway_deps._publish_recovered_run_stream_end(
        stream_bridge,
        [SimpleNamespace(run_id="run-1", thread_id="thread-1")],
        cleanup_delay=0,
    )
    # Model another owner/retention cleanup winning before the delayed retry.
    stream_bridge._existing_streams.clear()
    await asyncio.gather(*(task for _run_id, task in cleanups))

    assert stream_bridge.publish_attempts == 1
    assert stream_bridge.publish_end_calls == []
    assert stream_bridge.cleanup_calls == []
    assert stream_bridge.expired_producer_cleanup_calls == ["run-1"]


def _patch_startup_to_event_store(monkeypatch):
    """Stub everything langgraph_runtime builds before the run-event store."""

    async def noop(*_args, **_kwargs):
        return None

    _FakeRunManager.instances.clear()
    _FakeRunManager.recovered_runs = []
    monkeypatch.setattr(engine_module, "init_engine_from_config", noop)
    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)
    monkeypatch.setattr(engine_module, "close_engine", noop)
    monkeypatch.setattr(runtime_module, "make_stream_bridge", lambda _config: _fake_context(_FakeStreamBridge()))
    monkeypatch.setattr(checkpointer_module, "make_checkpointer", lambda _config: _fake_context(object()))
    monkeypatch.setattr(runtime_module, "make_store", lambda _config: _fake_context(object()))
    monkeypatch.setattr(thread_meta_module, "make_thread_store", lambda _sf, _store: _FakeThreadStore())
    monkeypatch.setattr(gateway_deps, "RunManager", _FakeRunManager)


def _startup_config(backend: str):
    from deerflow.config.run_events_config import RunEventsConfig

    return SimpleNamespace(
        database=SimpleNamespace(backend="memory", checkpoint_channel_mode="full", checkpoint_delta=SimpleNamespace(snapshot_frequency=10)),
        run_events=RunEventsConfig(backend=backend),
        stream_bridge=SimpleNamespace(recovered_stream_cleanup_delay_seconds=60.0),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("database", "backend", "volatile"),
    [
        ("sqlite", "memory", True),
        ("memory", "db", True),
        ("sqlite", "db", False),
        ("sqlite", "jsonl", False),
    ],
)
async def test_startup_warns_only_for_in_memory_chat_history(monkeypatch, tmp_path, caplog, database, backend, volatile):
    from deerflow.config.app_config import AppConfig
    from deerflow.config.paths import Paths

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", Paths(str(tmp_path)))
    config = AppConfig.model_validate(
        {
            "database": {"backend": database, "sqlite_dir": str(tmp_path / "db")},
            "run_events": {"backend": backend},
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        }
    )
    app = FastAPI()
    async with gateway_deps.langgraph_runtime(app, config):
        assert isinstance(app.state.run_event_store, event_store_module.MemoryRunEventStore) is volatile
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "run_events.backend" in r.getMessage()]
        if not volatile:
            assert not warnings
            return
        assert len(warnings) == 1
        assert f"run_events.backend={backend}" in warnings[0]
        assert f"database.backend={database}" in warnings[0]
        assert "chat history" in warnings[0]
        assert "restart" in warnings[0]
        assert "run_events.backend=db" in warnings[0]


@pytest.mark.anyio
async def test_startup_fails_for_unknown_backend(monkeypatch):
    from deerflow.extensions import EMPTY_EXTENSIONS

    _patch_startup_to_event_store(monkeypatch)
    app = FastAPI()
    app.state.extensions = EMPTY_EXTENSIONS
    app.state.extension_diagnostics = []

    with pytest.raises(RuntimeError, match="run_events.backend 'custom'") as exc_info:
        async with gateway_deps.langgraph_runtime(app, _startup_config("custom")):
            pytest.fail("startup must not serve with an unresolved run-event backend")
    assert "memory" in str(exc_info.value)
    assert not hasattr(app.state, "run_event_store")
    assert _FakeRunManager.instances == []


@pytest.mark.anyio
async def test_startup_names_the_extension_whose_store_factory_raised(monkeypatch):
    from deerflow.extensions.registry import ExtensionRegistry

    def factory(_config):
        raise ConnectionError("node unreachable")

    _patch_startup_to_event_store(monkeypatch)
    registry = ExtensionRegistry()
    with registry.attributed_to("custom_ext:install"):
        registry.run_event_store("custom", factory)
    app = FastAPI()
    app.state.extensions = registry.build()
    app.state.extension_diagnostics = []

    with pytest.raises(RuntimeError, match="Gateway startup stopped: .*custom_ext:install failed: node unreachable"):
        async with gateway_deps.langgraph_runtime(app, _startup_config("custom")):
            pytest.fail("startup must not serve when the store factory failed")
    assert not hasattr(app.state, "run_event_store")


@pytest.mark.anyio
async def test_startup_fails_when_optional_provider_plugin_failed(monkeypatch):
    from deerflow.extensions import load_extensions
    from deerflow.extensions.loader import ExtensionSpec

    _patch_startup_to_event_store(monkeypatch)
    # An optional (required: false) plugin that fails to load is skipped with a
    # diagnostic; the backend it would have provided must not fall back.
    loaded, diagnostics = load_extensions([ExtensionSpec(use="missing_custom_provider_pkg:install")])
    app = FastAPI()
    app.state.extensions = loaded
    app.state.extension_diagnostics = diagnostics

    with pytest.raises(RuntimeError) as exc_info:
        async with gateway_deps.langgraph_runtime(app, _startup_config("custom")):
            pytest.fail("startup must not serve with an unresolved run-event backend")
    message = str(exc_info.value)
    assert "'custom'" in message
    assert "missing_custom_provider_pkg:install" in message
    assert not hasattr(app.state, "run_event_store")
