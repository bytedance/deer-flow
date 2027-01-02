"""Concurrent HTTP creates preserve the first admitted thread and checkpoint."""

import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from _router_auth_helpers import make_authed_test_app
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.store.memory import InMemoryStore

from app.gateway.auth.models import User
from app.gateway.routers import threads
from deerflow.config.app_config import AppConfig
from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine
from deerflow.persistence.run import RunRepository
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.thread_meta import ThreadMetaRepository
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.runtime import LangGraphThreadStateStore, RunManager, ThreadOperationKind, goal
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.store.memory import MemoryRunStore

USER = User(id=UUID("00000000-0000-0000-0000-000000000001"), email="create@example.com", password_hash="x", system_role="admin")


@pytest.fixture(params=["memory", "sqlite"])
async def thread_store(request, tmp_path):
    if request.param == "memory":
        yield MemoryThreadMetaStore(InMemoryStore())
        return
    try:
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'threads.db'}", sqlite_dir=str(tmp_path))
        yield ThreadMetaRepository(get_session_factory())
    finally:
        await close_engine()


def app_for(store, checkpointer):
    # Identity is a test double; authorization, owner filtering, the router,
    # metadata store and checkpoint storage retain their production paths.
    app = make_authed_test_app(user_factory=lambda: USER, bind_current_user=True)
    app.state.thread_store = store
    app.state.checkpointer = checkpointer
    app.state.run_manager = RunManager()
    app.state.run_event_store = MemoryRunEventStore()
    app.include_router(threads.router)
    return app


@pytest.mark.anyio
@pytest.mark.parametrize("assertion", ["metadata", "status", "checkpoint"])
async def test_racing_creates_preserve_first_thread(thread_store, monkeypatch, assertion):
    first_read = asyncio.Event()
    second_attempt = asyncio.Event()
    release = asyncio.Event()
    original_get = thread_store.get
    original_create = thread_store.create
    real_lock = threads.goal_thread_lock
    missing_reads = 0
    lock_attempts = 0
    creates = 0

    async def observed_get(thread_id, **kwargs):
        nonlocal missing_reads
        row = await original_get(thread_id, **kwargs)
        if thread_id == "same-thread" and row is None:
            missing_reads += 1
            if missing_reads == 1:
                first_read.set()
                await release.wait()
            else:
                # Baseline: both requests have observed no existing row.
                second_attempt.set()
        return row

    @asynccontextmanager
    async def observed_lock(thread_id):
        nonlocal lock_attempts
        if thread_id == "same-thread":
            lock_attempts += 1
            if lock_attempts == 2:
                # Fixed path: observe the second lock attempt before it waits.
                second_attempt.set()
        async with real_lock(thread_id):
            yield

    async def observed_create(thread_id, **kwargs):
        nonlocal creates
        row = await original_create(thread_id, **kwargs)
        creates += 1
        if creates == 1:
            await thread_store.update_status(thread_id, "busy")
            await thread_store.update_display_name(thread_id, "Existing conversation")
        return row

    class ProgressSaver(InMemorySaver):
        seed_writes = 0

        async def aput(self, config, checkpoint, metadata, versions):
            self.seed_writes += 1
            result = await super().aput(config, checkpoint, metadata, versions)
            if self.seed_writes == 1:
                # Interleave a real persisted checkpoint between the initial
                # seed and the late create. Model/worker execution is not claimed.
                progress = empty_checkpoint()
                progress["channel_values"] = {"messages": [HumanMessage(content="Keep this history")]}
                progress["channel_versions"] = {"messages": 1}
                await super().aput(result, progress, {"source": "update", "step": 0, "writes": {}}, {"messages": 1})
            return result

    saver = ProgressSaver()
    monkeypatch.setattr(thread_store, "get", observed_get)
    monkeypatch.setattr(thread_store, "create", observed_create)
    monkeypatch.setattr(threads, "goal_thread_lock", observed_lock)
    app = app_for(thread_store, saver)
    tasks = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            tasks.append(asyncio.create_task(client.post("/api/threads", json={"thread_id": "same-thread", "metadata": {"request": "first"}})))
            await asyncio.wait_for(first_read.wait(), 5)
            tasks.append(asyncio.create_task(client.post("/api/threads", json={"thread_id": "same-thread", "metadata": {"request": "second"}})))
            await asyncio.wait_for(second_attempt.wait(), 5)
            release.set()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert [response.status_code for response in responses] == [200, 200]
            row = await original_get("same-thread", user_id=str(USER.id))
            checkpoint = await saver.aget_tuple({"configurable": {"thread_id": "same-thread", "checkpoint_ns": ""}})
            if assertion == "metadata":
                assert responses[0].json()["metadata"] == responses[1].json()["metadata"] == row["metadata"]
            elif assertion == "status":
                assert row["status"] == "busy"
                assert row["display_name"] == "Existing conversation"
            else:
                assert checkpoint.checkpoint["channel_values"]["messages"][0].content == "Keep this history"
                assert saver.seed_writes == 1
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    assert not goal._goal_locks._entries_by_loop


@pytest.mark.anyio
async def test_cancelled_waiter_keeps_other_threads_available(thread_store, monkeypatch):
    attempted = asyncio.Event()
    real_lock = threads.goal_thread_lock

    @asynccontextmanager
    async def observed_lock(thread_id):
        if thread_id == "held-thread":
            attempted.set()
        async with real_lock(thread_id):
            yield

    monkeypatch.setattr(threads, "goal_thread_lock", observed_lock)
    saver = InMemorySaver()
    app = app_for(thread_store, saver)
    task = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            async with real_lock("held-thread"):
                task = asyncio.create_task(client.post("/api/threads", json={"thread_id": "held-thread"}))
                await asyncio.wait_for(attempted.wait(), 5)
                # A wait on this id must not stop another conversation.
                other = await asyncio.wait_for(client.post("/api/threads", json={"thread_id": "other-thread"}), 5)
                assert other.status_code == 200
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert await thread_store.get("held-thread", user_id=str(USER.id)) is None
            retry = await asyncio.wait_for(client.post("/api/threads", json={"thread_id": "held-thread"}), 5)
            assert retry.status_code == 200
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert not goal._goal_locks._entries_by_loop


@pytest.mark.anyio
async def test_cancelled_holder_allows_create_retry(thread_store, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    original_get = thread_store.get
    first = True

    async def held_get(thread_id, **kwargs):
        nonlocal first
        row = await original_get(thread_id, **kwargs)
        if thread_id == "cancelled-create" and row is None and first:
            first = False
            entered.set()
            await release.wait()
        return row

    monkeypatch.setattr(thread_store, "get", held_get)
    saver = InMemorySaver()
    app = app_for(thread_store, saver)
    task = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            task = asyncio.create_task(client.post("/api/threads", json={"thread_id": "cancelled-create"}))
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await original_get("cancelled-create", user_id=str(USER.id)) is None
            release.set()
            retry = await asyncio.wait_for(client.post("/api/threads", json={"thread_id": "cancelled-create", "metadata": {"retry": True}}), 5)
            assert retry.status_code == 200
            assert retry.json()["metadata"] == {"retry": True}
            assert await saver.aget_tuple({"configurable": {"thread_id": "cancelled-create", "checkpoint_ns": ""}}) is not None
        finally:
            release.set()
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert not goal._goal_locks._entries_by_loop


@pytest.mark.anyio
async def test_retry_repairs_failed_initial_checkpoint(thread_store, monkeypatch):
    monkeypatch.setattr("app.gateway.deps.get_config", lambda: AppConfig.model_validate({"sandbox": {"use": "test"}}))
    saver = InMemorySaver()
    original_put = saver.aput

    async def failed_put(*args, **kwargs):
        raise RuntimeError("injected checkpoint failure")

    monkeypatch.setattr(saver, "aput", failed_put)
    app = app_for(thread_store, saver)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        failed = await client.post("/api/threads", json={"thread_id": "failed-seed", "metadata": {"keep": True}})
        assert failed.status_code == 500
        assert await saver.aget_tuple({"configurable": {"thread_id": "failed-seed"}}) is None
        assert not goal._goal_locks._entries_by_loop
        monkeypatch.setattr(saver, "aput", original_put)
        retry = await asyncio.wait_for(client.post("/api/threads", json={"thread_id": "failed-seed", "metadata": {"keep": False}}), 5)
        assert retry.status_code == 200
        assert retry.json()["metadata"] == {"keep": True}
        state = await client.get("/api/threads/failed-seed/state")
        assert state.status_code == 200, state.text
        assert state.json()["checkpoint_id"]
        checkpoint = await saver.aget_tuple({"configurable": {"thread_id": "failed-seed", "checkpoint_ns": ""}})
        assert checkpoint.metadata["keep"] is True
        assert checkpoint.metadata["created_at"] == retry.json()["created_at"]
    assert not goal._goal_locks._entries_by_loop


@pytest.mark.anyio
async def test_seed_repair_respects_other_workers(thread_store):
    thread_id = "busy-seed"
    owner = str(USER.id)
    await thread_store.create(thread_id, user_id=owner)
    store = MemoryRunStore()
    writer = RunManager(store=store, worker_id="writer")
    saver = InMemorySaver()
    app = app_for(thread_store, saver)
    app.state.run_manager = RunManager(store=store, worker_id="retry")
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async with writer.reserve_thread_operation(thread_id, kind=ThreadOperationKind.checkpoint_write, user_id=owner):
            busy = await client.post("/api/threads", json={"thread_id": thread_id})
            assert busy.status_code == 409
            assert await saver.aget_tuple(config) is None
            head = await saver.aput(config, empty_checkpoint(), {"source": "update", "step": 7}, {})
            complete = await client.post("/api/threads", json={"thread_id": thread_id})
            assert complete.status_code == 200
        assert (await saver.aget_tuple(config)).config == head


@pytest.mark.anyio
async def test_create_retry_preserves_saved_goal_with_a_stale_reader(thread_store):
    thread_id = "stale-reader"
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    saver = InMemorySaver()
    app = app_for(thread_store, saver)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/threads", json={"thread_id": thread_id})).status_code == 200
        saved_goal = goal.build_goal_state("Keep the saved objective")
        await goal.write_thread_goal(saver, thread_id, saved_goal)
        before = await saver.aget_tuple(config)
        app.state.thread_state_store = LangGraphThreadStateStore(InMemorySaver())
        assert not await app.state.thread_state_store.aexists(config)

        retry = await client.post("/api/threads", json={"thread_id": thread_id})
    assert retry.status_code == 200, retry.text
    assert await goal.read_thread_goal(saver, thread_id) == saved_goal
    assert await saver.aget_tuple(config) == before


@pytest.mark.anyio
async def test_retry_preserves_checkpoint_published_before_reservation(thread_store, monkeypatch):
    thread_id = "concurrent-seed"
    await thread_store.create(thread_id, user_id=str(USER.id))
    saver = InMemorySaver()
    app = app_for(thread_store, saver)
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    progress = empty_checkpoint()
    reserve = app.state.run_manager.reserve_thread_operation

    @asynccontextmanager
    async def publish_then_reserve(*args, **kwargs):
        # Another worker publishes its checkpoint after the optimistic read
        # sees no head, but before this worker acquires the writer reservation.
        await saver.aput(config, progress, {"source": "update", "step": 7}, {})
        async with reserve(*args, **kwargs) as reservation:
            yield reservation

    monkeypatch.setattr(app.state.run_manager, "reserve_thread_operation", publish_then_reserve)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/threads", json={"thread_id": thread_id})
    assert response.status_code == 200
    assert [row.checkpoint["id"] async for row in saver.alist(config)] == [progress["id"]]


@pytest.mark.anyio
@pytest.mark.parametrize("thread_store", ["sqlite"], indirect=True)
@pytest.mark.parametrize(
    ("pause_at", "heartbeat"),
    [("read", True), ("read", False), ("seed", True), ("seed", False)],
    ids=["heartbeat-cancels-read", "before-next-heartbeat", "heartbeat-before-seed-starts", "seed-before-next-heartbeat"],
)
async def test_create_losing_lease_preserves_peer_checkpoint(thread_store, pause_at, heartbeat, monkeypatch, tmp_path):
    thread_id = "expired-seed"
    sessions = get_session_factory()
    runs = RunRepository(sessions)
    ownership = RunOwnershipConfig(heartbeat_enabled=True)
    owner = RunManager(store=runs, worker_id="creator", run_ownership_config=ownership)
    peer = RunManager(store=runs, worker_id="peer", run_ownership_config=ownership)
    paused, resume, read_cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reserve = owner.reserve_thread_operation
    active_run_id = None

    @asynccontextmanager
    async def observe_reservation(*args, **kwargs):
        # Distinguish the reserved read from the optimistic read without a DB query on each.
        nonlocal active_run_id
        async with reserve(*args, **kwargs) as reservation:
            active_run_id = reservation.run_id
            try:
                yield reservation
            finally:
                active_run_id = None

    monkeypatch.setattr(owner, "reserve_thread_operation", observe_reservation)
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        if pause_at == "read":
            get_tuple = saver.aget_tuple

            async def pause_reserved_read(config):
                head = await get_tuple(config)
                if active_run_id is not None:
                    paused.set()
                    try:
                        await resume.wait()
                    except asyncio.CancelledError:
                        read_cancelled.set()
                        raise
                return head

            monkeypatch.setattr(saver, "aget_tuple", pause_reserved_read)
        else:
            drain = threads.await_drained

            async def defer_seed(seed):
                async def queued_seed():
                    # Let the peer take over after admission but before the seed coroutine runs.
                    paused.set()
                    await resume.wait()
                    await seed

                await drain(queued_seed())

            monkeypatch.setattr(threads, "await_drained", defer_seed)
        app = app_for(thread_store, saver)
        app.state.run_manager = owner
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            post = asyncio.create_task(client.post("/api/threads", json={"thread_id": thread_id}))
            pause_waiter = asyncio.create_task(paused.wait())
            try:
                # Allow for slow SQLite setup, but surface an early response or exception immediately.
                done, _ = await asyncio.wait((pause_waiter, post), timeout=15, return_when=asyncio.FIRST_COMPLETED)
                if post in done:
                    early = await post
                    pytest.fail(f"POST /api/threads returned HTTP {early.status_code} before the {pause_at} pause")
                if pause_waiter not in done:
                    timeout_message = f"Timed out waiting for the {pause_at} pause ({active_run_id=})"
                    # Cancelling a blocked SQLite write can strand connection teardown.
                    # Let a late POST finish before the unconditional cleanup below.
                    resume.set()
                    await asyncio.wait({post}, timeout=1)
                    pytest.fail(timeout_message)
                [operation] = await runs.list_inflight()
                assert operation["run_id"] == active_run_id
                assert operation["thread_id"] == thread_id
                assert operation["owner_worker_id"] == "creator"
                assert operation["operation_kind"] == ThreadOperationKind.checkpoint_write.value
                assert operation["lease_expires_at"] is not None
                async with sessions.begin() as session:
                    row = await session.get(RunRow, operation["run_id"])
                    row.lease_expires_at = datetime(2000, 1, 1, tzinfo=UTC)
                await peer.reconcile_orphaned_inflight_runs(error="expired")
                async with peer.reserve_thread_operation(thread_id, kind=ThreadOperationKind.checkpoint_write, user_id=str(USER.id)):
                    progress = empty_checkpoint()
                    progress["channel_values"] = {"messages": [HumanMessage(content="Saved by the new writer")]}
                    progress["channel_versions"] = {"messages": 1}
                    await saver.aput(config, progress, {"source": "update", "step": 7}, progress["channel_versions"])
                    if heartbeat:
                        await owner._renew_leases()
                    resume.set()
                    response = await asyncio.wait_for(post, 5)
                assert response.status_code == 409
                assert [row.checkpoint["id"] async for row in saver.alist(config)] == [progress["id"]]
                assert read_cancelled.is_set() == (pause_at == "read" and heartbeat)
            finally:
                resume.set()
                pause_waiter.cancel()
                post.cancel()
                await asyncio.gather(pause_waiter, post, return_exceptions=True)


@pytest.mark.anyio
async def test_create_drains_seed_already_in_progress_on_lease_loss(thread_store, monkeypatch):
    runs = MemoryRunStore()
    manager = RunManager(store=runs)
    saver = InMemorySaver()
    put = saver.aput

    async def lose_lease_during_put(*args):
        [row] = await runs.list_inflight()
        reservation = await manager.get(row["run_id"])
        # Fence from a separate task, as a heartbeat would while the saver is writing.
        await asyncio.create_task(manager._mark_ownership_lost(reservation, reason="test lease loss"))
        assert await runs.list_inflight()
        return await put(*args)

    monkeypatch.setattr(saver, "aput", lose_lease_during_put)
    app = app_for(thread_store, saver)
    app.state.run_manager = manager
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/threads", json={"thread_id": "started-seed"})
    assert response.status_code == 409
    assert await saver.aget_tuple({"configurable": {"thread_id": "started-seed"}}) is not None
    assert await runs.list_inflight() == []


@pytest.mark.anyio
@pytest.mark.parametrize("database", ["sqlite", "postgres"])
@pytest.mark.parametrize("changed", ["lease", "incarnation"])
async def test_sql_seed_is_fenced_until_commit(database, changed, monkeypatch, tmp_path):
    thread_id = str(uuid4())
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    if database == "sqlite":
        open_saver = AsyncSqliteSaver.from_conn_string
        dsn = str(tmp_path / "checkpoints.db")
        probe = "SELECT 1 FROM checkpoints WHERE thread_id = ?"
        lock_timeout, lock_error = "PRAGMA busy_timeout=50", sqlite3.OperationalError
    else:
        dsn = os.getenv("TEST_POSTGRES_URI")
        if not dsn:
            pytest.skip("requires TEST_POSTGRES_URI")
        open_saver = pytest.importorskip("langgraph.checkpoint.postgres.aio").AsyncPostgresSaver.from_conn_string
        from psycopg.errors import LockNotAvailable

        probe = "SELECT 1 FROM checkpoints WHERE thread_id = %s"
        lock_timeout, lock_error = "SET lock_timeout='50ms'", LockNotAvailable

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("app.gateway.deps.get_config", lambda: AppConfig.model_validate({"sandbox": {"use": "test"}}))
    async with open_saver(dsn) as writer, open_saver(dsn) as peer:
        await writer.setup()
        await peer.setup()
        await peer.conn.execute(lock_timeout)
        store = MemoryThreadMetaStore(InMemoryStore())
        app = app_for(store, writer)
        runs = MemoryRunStore()
        app.state.run_manager = RunManager(store=runs)
        get_thread = store.get
        saw_staged_seed = False

        async def change_at_commit(thread_id, **kwargs):
            nonlocal saw_staged_seed
            async with await writer.conn.execute(probe, (thread_id,)) as cursor:
                if await cursor.fetchone() is None:
                    return await get_thread(thread_id, **kwargs)
            saw_staged_seed = True
            assert await peer.aget_tuple(config) is None
            # An independent connection may read, but deletion must wait for
            # the pending publication even when it sees no checkpoint rows.
            with pytest.raises(lock_error, match="lock"):
                await threads.delete_thread_checkpoints(peer, thread_id)
            if changed == "lease":
                [reservation] = await runs.list_inflight()
                await runs.update_status(reservation["run_id"], status="error", error="lease lost")
            else:
                await store.delete(thread_id, **kwargs)
                await store.create(thread_id, **kwargs)
            return await get_thread(thread_id, **kwargs)

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                monkeypatch.setattr(store, "get", change_at_commit)
                failed = await client.post("/api/threads", json={"thread_id": thread_id, "metadata": {"generation": "old"}})
                assert saw_staged_seed
                assert failed.status_code == 409, failed.text
                assert await peer.aget_tuple(config) is None
                monkeypatch.setattr(store, "get", get_thread)
                deleted = await client.delete(f"/api/threads/{thread_id}")
                assert deleted.status_code == 200, deleted.text
                created = await client.post("/api/threads", json={"thread_id": thread_id, "metadata": {"generation": "new"}})
                assert created.status_code == 200, created.text
                state = await client.get(f"/api/threads/{thread_id}/state")
                assert state.status_code == 200, state.text
                assert state.json()["metadata"]["generation"] == created.json()["metadata"]["generation"] == "new"
                assert [row.checkpoint["id"] async for row in peer.alist(config)] == [state.json()["checkpoint_id"]]
        finally:
            await writer.adelete_thread(thread_id)
