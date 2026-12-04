"""Scheduled rollback keeps ownership until its saver and terminal CAS settle."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.agents.thread_state import get_thread_state_schema
from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.persistence.base import Base
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args, dsn_with_search_path
from deerflow.persistence.run import sql as run_sql
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.runs import manager as run_manager
from deerflow.runtime.runs import worker
from deerflow.runtime.runs.manager import ConflictError, RunManager
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.utils import time as runtime_time


def _asyncpg_fixture_url(uri: str) -> URL:
    url = make_url(uri)
    query = dict(url.query)
    if "sslmode" in query:
        query["ssl"] = query.pop("sslmode")
    return url.set(drivername="postgresql+asyncpg", query=query)


@pytest.mark.parametrize("sslmode", [None, "disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
def test_asyncpg_fixture_url_preserves_sslmode_and_other_connect_options(sslmode):
    uri = "postgresql://user:password@localhost:5432/deerflow?target_session_attrs=read-write"
    if sslmode is not None:
        uri += f"&sslmode={sslmode}"
    url = _asyncpg_fixture_url(uri)
    _args, kwargs = url.get_dialect()().create_connect_args(url)
    assert url.drivername == "postgresql+asyncpg"
    assert kwargs["target_session_attrs"] == "read-write"
    assert "sslmode" not in kwargs
    if sslmode is None:
        assert "ssl" not in kwargs
    else:
        assert kwargs["ssl"] == sslmode
    assert make_url(dsn_with_search_path(uri, "fixture_schema")).query.get("sslmode") == sslmode


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def database_runtime(request, tmp_path):
    schema = None
    if request.param == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("TEST_POSTGRES_URI is not set")
        postgres = pytest.importorskip("langgraph.checkpoint.postgres.aio")
        schema = "scheduled_rollback_" + uuid4().hex
        engine = create_async_engine(_asyncpg_fixture_url(uri), connect_args=build_asyncpg_connect_args(schema))
        saver_context = postgres.AsyncPostgresSaver.from_conn_string(dsn_with_search_path(uri, schema))
    else:
        path = tmp_path / "shared.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 2})
        saver_context = AsyncSqliteSaver.from_conn_string(str(path))
    try:
        async with engine.begin() as connection:
            if schema:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with saver_context as saver:
            await saver.setup()
            yield RunRepository(async_sessionmaker(engine, expire_on_commit=False)), saver
    finally:
        if schema:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


def _bridge():
    return SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())


def _graph(checkpointer, mode, answer):
    graph = StateGraph(get_thread_state_schema(mode))
    graph.add_node("answer", lambda state: {"messages": [AIMessage(content=answer)], "title": "Report"})
    graph.add_edge(START, "answer")
    graph.add_edge("answer", END)
    return graph.compile(checkpointer=checkpointer)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("origin", ["remote", "local"])
async def test_slow_late_rollback_renews_slot_and_cannot_erase_peer_turn(database_runtime, monkeypatch, mode, origin):
    store, checkpointer = database_runtime
    clock_time = datetime.now(UTC)

    class ClockType(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)

    # Preserve ordinary datetimes when serializing rows and binding SQL values.
    class Clock(datetime, metaclass=ClockType):
        fromisoformat = staticmethod(datetime.fromisoformat)

        @classmethod
        def now(cls, tz=None):
            return clock_time.replace(tzinfo=None) if tz is None else clock_time.astimezone(tz)

    for module in (run_manager, run_sql, runtime_time):
        monkeypatch.setattr(module, "datetime", Clock)

    # Keep real database time checks inside the default lease throughout the
    # test. Advance the application clock explicitly to test peer recovery.
    ownership = RunOwnershipConfig(heartbeat_enabled=True, grace_seconds=0)
    owner = RunManager(store=store, worker_id="owner", run_ownership_config=ownership)
    peer = RunManager(store=store, worker_id="peer", run_ownership_config=ownership)
    metadata = {"scheduled_task_id": "task", "scheduled_task_run_id": "occurrence", "scheduled_goal_objective": "Report"}
    record = await owner.create_or_reject("result", user_id="alice", metadata=metadata)
    entered, release = asyncio.Event(), asyncio.Event()
    original_rollback, original_write = worker._rollback_to_pre_run_checkpoint, worker.write_thread_goal
    accepted = []

    async def late_cancel(*args, **kwargs):
        if args[2] is None and not accepted:
            if origin == "remote":
                accepted.append(await store.request_cancel(record.run_id, action="rollback"))
                await owner._renew_leases()
            else:
                accepted.append(await owner.cancel(record.run_id, action="rollback"))
        return await original_write(*args, **kwargs)

    async def slow_rollback(*args, **kwargs):
        if kwargs["run_id"] == record.run_id:
            entered.set()
            await release.wait()
        return await original_rollback(*args, **kwargs)

    async def evaluate(*args, **kwargs):
        return {"satisfied": True, "blocker": "none", "reason": "Verified", "relied_on_assumption": False}

    monkeypatch.setattr(worker, "write_thread_goal", late_cancel)
    monkeypatch.setattr(worker, "_rollback_to_pre_run_checkpoint", slow_rollback)
    monkeypatch.setattr(worker, "evaluate_goal_completion", evaluate)
    monkeypatch.setattr(worker, "create_goal_evaluator_model", lambda **kwargs: object())
    compiled = _graph(checkpointer, mode, "Cancelled scheduled answer")
    record.task = asyncio.create_task(
        worker.run_agent(
            _bridge(),
            owner,
            record,
            ctx=worker.RunContext(checkpointer=checkpointer, checkpoint_channel_mode=mode, scheduled_task_runtime={"task_id": "task", "occurrence_id": "occurrence", "user_id": "alice", "goal_objective": "Report"}),
            agent_factory=lambda config: compiled,
            graph_input={"messages": [HumanMessage(content="Report")]},
            config={"configurable": {"thread_id": "result"}, "context": {"non_interactive": True}},
        )
    )
    try:
        async with asyncio.timeout(20):
            await entered.wait()
            initial_deadline = datetime.fromisoformat(record.lease_expires_at)
            pending_during_rollback = record.scheduled_goal_cleanup_pending
            # Run a heartbeat renewal while rollback is parked, then move
            # beyond the original lease before the peer checks for recovery.
            clock_time += timedelta(seconds=ownership.lease_seconds // 2)
            await owner._renew_leases()
            clock_time = initial_deadline + timedelta(seconds=1)
            row = await store.get(record.run_id, user_id="alice")
            recovered = await peer.reconcile_orphaned_inflight_runs(error="Peer recovery during a live rollback")
            early = None
            try:
                early = await peer.create_or_reject("result", user_id="alice")
            except ConflictError:
                pass
            peer_graph = _graph(checkpointer, mode, "New authoritative peer answer")
            if early is not None:
                await worker.run_agent(
                    _bridge(),
                    peer,
                    early,
                    ctx=worker.RunContext(checkpointer=checkpointer, checkpoint_channel_mode=mode),
                    agent_factory=lambda config: peer_graph,
                    graph_input={"messages": [HumanMessage(content="New request")]},
                    config={"configurable": {"thread_id": "result"}},
                )
            release.set()
            await record.task
            assert pending_during_rollback
            assert row["status"] == "running"
            assert datetime.fromisoformat(row["lease_expires_at"]) > clock_time
            assert not recovered
            assert early is None
            assert not record.ownership_lost
            assert (await store.get(record.run_id, user_id="alice"))["status"] == "error"
            assert not record.scheduled_goal_cleanup_pending
            later = await peer.create_or_reject("result", user_id="alice")
            await worker.run_agent(
                _bridge(),
                peer,
                later,
                ctx=worker.RunContext(checkpointer=checkpointer, checkpoint_channel_mode=mode),
                agent_factory=lambda config: peer_graph,
                graph_input={"messages": [HumanMessage(content="New request after rollback")]},
                config={"configurable": {"thread_id": "result"}},
            )
            snapshot = await peer_graph.aget_state({"configurable": {"thread_id": "result"}})
            answers = [message.content for message in snapshot.values.get("messages", []) if isinstance(message, AIMessage)]
            assert "New authoritative peer answer" in answers
            assert "Cancelled scheduled answer" not in answers
    finally:
        release.set()
        await record.task
        await owner.stop_heartbeat()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "error"])
@pytest.mark.parametrize("writer", ["owner", "peer"])
async def test_terminal_commit_heartbeat_distinguishes_owner_outcome_from_takeover(database_runtime, status, writer):
    store, _ = database_runtime
    manager = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    record = await manager.create_or_reject("result", user_id="alice")
    record.scheduled_goal_cleanup_pending = True
    verdict = {"satisfied": status == "success", "relied_on_assumption": False}
    error = "Rolled back by user" if status == "error" else None
    await manager.set_status(record.run_id, RunStatus(status), error=error, goal_verdict=verdict, persist=False)
    if writer == "owner":
        await manager.set_status_if_not_cancelled(record.run_id, RunStatus(status), error=error, goal_verdict=verdict)
    else:
        # Identical fields and preserved owner still cannot prove attribution.
        assert (await store.finalize_if_not_cancelled(record.run_id, status=status, error=error, goal_verdict=verdict)).finalized
    # The durable terminal write has completed while the worker is still
    # receiving its acknowledgement; the local finalization barrier is held.
    await manager._renew_leases()
    assert record.ownership_lost is (writer == "peer")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "error"])
@pytest.mark.parametrize("path", ["ack_before_renewal", "ack_during_renewal"])
async def test_terminal_attempt_ack_arbitrates_rejected_renewal(database_runtime, monkeypatch, status, path):
    store, _ = database_runtime
    manager = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    record = await manager.create_or_reject("result", user_id="alice")
    record.scheduled_goal_cleanup_pending = True
    verdict = {"satisfied": status == "success", "relied_on_assumption": False}
    error = "Rolled back by user" if status == "error" else None
    await manager.set_status(record.run_id, RunStatus(status), error=error, goal_verdict=verdict, persist=False)
    committed, release, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finalize, renew = store.finalize_if_not_cancelled, store.renew_lease

    async def hold_ack(*args, **kwargs):
        result = await finalize(*args, **kwargs)
        committed.set()
        await release.wait()
        return result

    async def observe_rejection(*args, **kwargs):
        result = await renew(*args, **kwargs)
        assert not result.renewed
        rejected.set()
        return result

    monkeypatch.setattr(store, "finalize_if_not_cancelled", hold_ack)
    monkeypatch.setattr(store, "renew_lease", observe_rejection)
    commit = asyncio.create_task(manager.set_status_if_not_cancelled(record.run_id, RunStatus(status), error=error, goal_verdict=verdict))
    renewal = None
    try:
        await asyncio.wait_for(committed.wait(), 2)
        if path == "ack_before_renewal":
            release.set()
            await asyncio.wait_for(commit, 2)
        renewal = asyncio.create_task(manager._renew_leases())
        if path == "ack_during_renewal":
            await asyncio.wait_for(rejected.wait(), 2)
            assert record.scheduled_goal_cleanup_pending
            assert not record.terminal_status_persisted
            release.set()
        await asyncio.wait_for(asyncio.gather(commit, renewal), 2)
        assert not record.ownership_lost
        assert record.status.value == status
        assert not record.scheduled_goal_cleanup_pending
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(commit, *([renewal] if renewal else []), return_exceptions=True), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "error"])
async def test_delayed_terminal_ack_preserves_worker_hook_and_stream_end(database_runtime, monkeypatch, status):
    store, checkpointer = database_runtime
    manager = RunManager(store=store, worker_id="owner", run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    metadata = {"scheduled_task_id": "task", "scheduled_task_run_id": "occurrence", "scheduled_goal_objective": "Report"}
    record = await manager.create_or_reject("result", user_id="alice", metadata=metadata)
    committed, release, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finalize, update_status, renew, write_goal = store.finalize_if_not_cancelled, store.update_status, store.renew_lease, worker.write_thread_goal
    intercepted, cancelled = [], []

    async def observe_rejection(*args, **kwargs):
        result = await renew(*args, **kwargs)
        if not result.renewed:
            rejected.set()
        return result

    async def commit_with_delayed_ack(operation, run_id, **kwargs):
        result = await operation(run_id, **kwargs)
        if run_id == record.run_id and kwargs["status"] == status and not intercepted:
            intercepted.append(status)
            committed.set()
            await release.wait()
        return result

    async def finalize_with_ack(run_id, **kwargs):
        return await commit_with_delayed_ack(finalize, run_id, **kwargs)

    async def update_with_ack(run_id, value, **kwargs):
        async def operation(selected_id, *, status, **fields):
            return await update_status(selected_id, status, **fields)

        return await commit_with_delayed_ack(operation, run_id, status=value, **kwargs)

    async def cancel_for_error(*args, **kwargs):
        if status == "error" and args[2] is None and not cancelled:
            cancelled.append(await store.request_cancel(record.run_id, action="rollback"))
            await manager._renew_leases()
        return await write_goal(*args, **kwargs)

    async def evaluate(*args, **kwargs):
        return {"satisfied": True, "blocker": "none", "reason": "Verified", "relied_on_assumption": False}

    monkeypatch.setattr(store, "renew_lease", observe_rejection)
    monkeypatch.setattr(store, "finalize_if_not_cancelled", finalize_with_ack)
    monkeypatch.setattr(store, "update_status", update_with_ack)
    monkeypatch.setattr(worker, "write_thread_goal", cancel_for_error)
    monkeypatch.setattr(worker, "evaluate_goal_completion", evaluate)
    monkeypatch.setattr(worker, "create_goal_evaluator_model", lambda **kwargs: object())
    compiled = _graph(checkpointer, "full", "Report verified")
    bridge, completed = _bridge(), AsyncMock()
    record.task = asyncio.create_task(
        worker.run_agent(
            bridge,
            manager,
            record,
            ctx=worker.RunContext(checkpointer=checkpointer, on_run_completed=completed, scheduled_task_runtime={"task_id": "task", "occurrence_id": "occurrence", "user_id": "alice", "goal_objective": "Report"}),
            agent_factory=lambda config: compiled,
            graph_input={"messages": [HumanMessage(content="Report")]},
            config={"configurable": {"thread_id": "result"}, "context": {"non_interactive": True}},
        )
    )
    renewal = None
    try:
        await asyncio.wait_for(committed.wait(), 5)
        renewal = asyncio.create_task(manager._renew_leases())
        await asyncio.wait_for(rejected.wait(), 2)
        assert not record.terminal_status_persisted
        assert record.terminal_commit_pending
        release.set()
        await asyncio.wait_for(asyncio.gather(record.task, renewal), 5)
        assert intercepted == [status]
        assert not record.ownership_lost
        assert record.status.value == status
        completed.assert_awaited_once_with(record)
        bridge.publish_end.assert_awaited_once_with(record.run_id)
    finally:
        release.set()
        if not record.task.done():
            record.task.cancel()
        await asyncio.wait_for(asyncio.gather(record.task, *([renewal] if renewal else []), return_exceptions=True), 2)
