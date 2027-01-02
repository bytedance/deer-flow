"""Storage contract for native task checkpoint closure. No agent or external model."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, closing
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from langgraph.checkpoint.base import empty_checkpoint
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.config.app_config import AppConfig
from deerflow.config.checkpointer_config import CheckpointerConfig
from deerflow.persistence.bootstrap import bootstrap_schema
from deerflow.persistence.thread_meta.sql import ThreadMetaRepository
from deerflow.runtime.checkpointer.async_provider import make_checkpointer
from deerflow.runtime.checkpointer.subagent_closure import _GUARDS, ClosureError, SubagentClosureStore, WriterIdentity
from scripts.subagent_history_inventory import _GUARD_DIGEST, inspect_thread

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def history(tmp_path):
    config = AppConfig.model_validate(
        {
            "database": {"backend": "sqlite", "sqlite_dir": str(tmp_path)},
            "subagent_runtime": {"checkpoint_enabled": True},
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        }
    )
    engine = create_async_engine(config.database.app_sqlalchemy_url)
    try:
        await bootstrap_schema(engine, backend="sqlite")
        thread = await ThreadMetaRepository(async_sessionmaker(engine, expire_on_commit=False)).create("thread", user_id=None)
    finally:
        await engine.dispose()
    execution_id = str(uuid4())
    writer = WriterIdentity(
        thread_id="thread",
        thread_incarnation=thread["incarnation"],
        execution_id=execution_id,
        checkpoint_ns=f"tools:node|deerflow_subagent:{execution_id}|1",
        parent_run_id="parent",
    )
    return config, writer


def _config(writer):
    return {"configurable": {"thread_id": writer.thread_id, "checkpoint_ns": writer.checkpoint_ns}}


def _metadata(writer):
    return {"deerflow_subagent_execution_id": writer.execution_id, "deerflow_parent_run_id": writer.parent_run_id}


def _state(conn, writer):
    return conn.execute(
        "SELECT write_revision, closure_seq, closed_at_ms FROM subagent_checkpoint_writers WHERE thread_id=? AND checkpoint_ns=?",
        (writer.thread_id, writer.checkpoint_ns),
    ).fetchone()


@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_close_reopen_and_fence_exact_namespace(history, mode):
    config, writer = history
    config.database.checkpoint_channel_mode = mode
    checkpoint = empty_checkpoint()
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        assert store is not None
        await store.register(writer)
        with pytest.raises(ClosureError):
            await store.register(writer)
        # LangGraph can submit writes before it publishes their checkpoint.
        head = _config(writer)
        head["configurable"]["checkpoint_id"] = checkpoint["id"]
        await saver.aput_writes(head, [("messages", "value"), ("other", "value")], "task")
        with pytest.raises(ClosureError):
            await store.close_writer(writer, expected_revision=2)
        await saver.aput(_config(writer), checkpoint, _metadata(writer), {})
        # INSERT OR IGNORE is a write attempt even when it adds no logical row.
        await saver.aput_writes(head, [("messages", "duplicate")], "task")
        with pytest.raises(ClosureError):
            await store.close_writer(writer, expected_revision=3)
        record = await store.close_writer(writer, expected_revision=4)
        assert record.closure_seq == 1
        assert record.closed_at_ms > 0

    async with make_checkpointer(config) as new_saver:
        reopened = await SubagentClosureStore.install(new_saver, config)
        assert await reopened.close_writer(writer, expected_revision=4) == record
        with pytest.raises(ClosureError):
            await reopened.close_writer(writer, expected_revision=3)
        with pytest.raises(ClosureError):
            await reopened.register(writer)
        with pytest.raises(sqlite3.IntegrityError, match="writer closed"):
            await new_saver.aput_writes(head, [("messages", "late")], "new-task")
        with pytest.raises(sqlite3.IntegrityError, match="writer closed"):
            await new_saver.aput_writes(head, [("messages", "late")], "task")
        with pytest.raises(sqlite3.IntegrityError, match="writer closed"):
            await new_saver.aput(_config(writer), checkpoint, _metadata(writer), {})

        # Closing a child must leave the parent, untracked addresses and siblings writable.
        await new_saver.aput({"configurable": {"thread_id": "thread", "checkpoint_ns": ""}}, empty_checkpoint(), {}, {})
        await new_saver.aput({"configurable": {"thread_id": "other", "checkpoint_ns": writer.checkpoint_ns}}, empty_checkpoint(), {}, {})
        sibling_id = str(uuid4())
        sibling = replace(writer, execution_id=sibling_id, checkpoint_ns=f"tools:node|deerflow_subagent:{sibling_id}", parent_run_id=None)
        await reopened.register(sibling)
        await new_saver.aput(_config(sibling), empty_checkpoint(), {"deerflow_subagent_execution_id": sibling_id}, {})
        assert (await reopened.close_writer(sibling, expected_revision=1)).closure_seq == 2

    with closing(sqlite3.connect(config.database.sqlite_path)) as db:
        assert _state(db, writer) == (4, 1, record.closed_at_ms)
        assert db.execute("SELECT count(*) FROM writes").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == (4,)
        for statement in (
            "UPDATE writes SET value=NULL WHERE checkpoint_ns=?",
            "UPDATE checkpoints SET metadata=NULL WHERE thread_id='thread' AND checkpoint_ns=?",
            "UPDATE checkpoints SET checkpoint_ns=? WHERE checkpoint_ns=''",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement, (writer.checkpoint_ns,))
            assert not db.in_transaction


async def test_competing_connection_invalidates_revision_and_fenced_batch_rolls_back(history):
    config, writer = history
    async with make_checkpointer(config) as saver, make_checkpointer(config) as other:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(writer)
        checkpoint = empty_checkpoint()
        await saver.aput(_config(writer), checkpoint, _metadata(writer), {})
        await other.aput(_config(writer), checkpoint, _metadata(writer), {})
        with pytest.raises(ClosureError):
            await store.close_writer(writer, expected_revision=1)
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, writer) == (2, None, None)
            assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == (1,)

        # A different execution closes before another connection attempts a mixed batch.
        eid = str(uuid4())
        closed = replace(writer, execution_id=eid, checkpoint_ns=f"tools:node|deerflow_subagent:{eid}")
        await store.register(closed)
        await saver.aput(_config(closed), empty_checkpoint(), _metadata(closed), {})
        await store.close_writer(closed, expected_revision=1)
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            with pytest.raises(sqlite3.IntegrityError, match="writer closed"):
                db.executemany(
                    "INSERT OR IGNORE INTO writes(thread_id,checkpoint_ns,checkpoint_id,task_id,idx,channel) VALUES ('thread',?,'id','t',0,'ch')",
                    [(writer.checkpoint_ns,), (closed.checkpoint_ns,)],
                )
            assert not db.in_transaction
            assert db.execute("SELECT count(*) FROM writes").fetchone() == (0,)
            assert _state(db, writer) == (2, None, None)


@pytest.mark.parametrize("case", ["missing", "invalid", "wrong_execution", "wrong_parent", "orphan_write", "new_incarnation"])
async def test_close_refuses_incomplete_or_conflicting_history(history, case):
    config, writer = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(writer)
        meta = _metadata(writer)
        if case == "missing":
            meta.pop("deerflow_subagent_execution_id")
        elif case == "wrong_execution":
            meta["deerflow_subagent_execution_id"] = str(uuid4())
        elif case == "wrong_parent":
            meta["deerflow_parent_run_id"] = "other"
        if case == "invalid":
            with closing(sqlite3.connect(config.database.sqlite_path)) as db, db:
                db.execute("INSERT INTO checkpoints(thread_id,checkpoint_ns,checkpoint_id,metadata) VALUES ('thread',?,'id','{')", (writer.checkpoint_ns,))
        elif case == "orphan_write":
            head = _config(writer)
            head["configurable"]["checkpoint_id"] = "absent"
            await saver.aput_writes(head, [("name", "data")], "task")
        else:
            await saver.aput(_config(writer), empty_checkpoint(), meta, {})
        # A valid final checkpoint must not hide an earlier failure.
        await saver.aput(_config(writer), empty_checkpoint(), _metadata(writer), {})
        if case == "new_incarnation":
            with closing(sqlite3.connect(config.database.sqlite_path)) as db, db:
                db.execute("UPDATE threads_meta SET incarnation='new'")
        with pytest.raises(ClosureError):
            await store.close_writer(writer, expected_revision=2)
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, writer) == (2, None, None)


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("field", ["deerflow_subagent_execution_id", "deerflow_parent_run_id"])
@pytest.mark.parametrize("stage", ["close", "reopen"])
async def test_duplicate_identity_keys_prevent_closure_and_invalidate_old_proofs(history, mode, field, stage):
    config, owner = history
    config.database.checkpoint_channel_mode = mode
    # SQLite's saver drops lone surrogates when UTF-8 encoding metadata.
    # These two keys become identical on disk. JSON readers can disagree.
    metadata = _metadata(owner) | {field + "\ud800": "different"}
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        head = await saver.aput(_config(owner), empty_checkpoint(), metadata, {})
        assert (await saver.aget_tuple(head)).metadata[field] == "different"
        if stage == "close":
            with pytest.raises(ClosureError):
                await store.close_writer(owner, expected_revision=1)
    path = Path(config.database.sqlite_path)
    with closing(sqlite3.connect(path)) as db, db:
        assert _state(db, owner) == (1, None, None)
        # Simulate a proof issued by an earlier, first-key-only verifier.
        if stage == "reopen":
            db.execute("UPDATE subagent_checkpoint_writers SET closure_seq=1, closed_at_ms=123")
    [row] = inspect_thread(path, owner.thread_id)
    assert row["status"] == "unknown / retained"
    assert "closure_seq" not in row and "closed_at_ms" not in row
    assert row["checkpoint_rows"] == 1


@pytest.mark.parametrize("field", ["deerflow_subagent_execution_id", "deerflow_parent_run_id"])
@pytest.mark.parametrize("part", ["key", "value"])
@pytest.mark.parametrize("stage", ["close", "reopen"])
async def test_escaped_nul_in_identity_prevents_closure_and_invalidates_old_proofs(history, field, part, stage):
    config, owner = history
    path = Path(config.database.sqlite_path)
    metadata = _metadata(owner)
    if part == "key":
        metadata[field + "\x00extra"] = metadata.pop(field)
    else:
        metadata[field] += "\x00extra"

    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        # The saver strips NULs from string values. Write the exact JSON an older verifier could see.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "INSERT INTO checkpoints(thread_id, checkpoint_ns, checkpoint_id, metadata) VALUES (?, ?, 'id', ?)",
                (owner.thread_id, owner.checkpoint_ns, json.dumps(metadata).encode()),
            )
        if stage == "close":
            with pytest.raises(ClosureError, match="metadata"):
                await store.close_writer(owner, expected_revision=1)
    with closing(sqlite3.connect(path)) as db, db:
        assert _state(db, owner) == (1, None, None)
        if stage == "reopen":
            db.execute("UPDATE subagent_checkpoint_writers SET closure_seq=1, closed_at_ms=123")
    [row] = inspect_thread(path, owner.thread_id)
    assert row["status"] == "unknown / retained"
    assert "closure_seq" not in row and "closed_at_ms" not in row


@pytest.mark.parametrize("damage", ["nul_tail", "invalid_utf8"])
@pytest.mark.parametrize("stage", ["close", "reopen"])
async def test_corrupt_metadata_prevents_closure_and_invalidates_old_proofs(history, damage, stage):
    config, owner = history
    path = Path(config.database.sqlite_path)
    valid = json.dumps(_metadata(owner)).encode()
    corrupt = valid + b"\x00trailing" if damage == "nul_tail" else valid[:-1] + b',"other":"\xff"}'
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        head = await saver.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        # Preserve the real checkpoint payload and both matching identity fields.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                """INSERT OR REPLACE INTO checkpoints
                   (thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, metadata)
                   SELECT thread_id, checkpoint_ns, checkpoint_id, type, checkpoint, ? FROM checkpoints""",
                (corrupt,),
            )
        with pytest.raises(json.JSONDecodeError if damage == "nul_tail" else UnicodeDecodeError):
            await saver.aget_tuple(head)
        if stage == "close":
            with pytest.raises(ClosureError, match="metadata"):
                await store.close_writer(owner, expected_revision=2)
    with closing(sqlite3.connect(path)) as db, db:
        assert _state(db, owner) == (2, None, None)
        if stage == "reopen":
            db.execute("UPDATE subagent_checkpoint_writers SET closure_seq=1, closed_at_ms=123")
    [row] = inspect_thread(path, owner.thread_id)
    assert row["checkpoint_rows"] == 1
    assert row["status"] == "unknown / retained"
    assert "closure_seq" not in row and "closed_at_ms" not in row


async def test_duplicate_execution_claims_also_disqualify_other_namespaces(history):
    config, owner = history
    other_id = str(uuid4())
    other = replace(owner, execution_id=other_id, checkpoint_ns=owner.checkpoint_ns.replace(owner.execution_id, other_id))
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        for writer in (owner, other):
            await store.register(writer)
            await saver.aput(_config(writer), empty_checkpoint(), _metadata(writer), {})
            await store.close_writer(writer, expected_revision=1)
        # A third address claims both executions. Neither the first nor the
        # last decoded value can be discarded when detecting shared addresses.
        third = replace(owner, checkpoint_ns=owner.checkpoint_ns.replace(owner.execution_id, str(uuid4())))
        metadata = _metadata(owner) | {"deerflow_subagent_execution_id\ud800": other.execution_id}
        await saver.aput(_config(third), empty_checkpoint(), metadata, {})
    rows = inspect_thread(Path(config.database.sqlite_path), owner.thread_id)
    assert len(rows) == 3
    assert all(row["status"] == "unknown / retained" and row["checkpoint_rows"] == 1 for row in rows)


@pytest.mark.parametrize("table", ["checkpoints", "writes"])
async def test_no_backfill_or_reuse_of_namespace(history, table):
    config, writer = history
    async with make_checkpointer(config) as saver:
        if table == "checkpoints":
            await saver.aput(_config(writer), empty_checkpoint(), _metadata(writer), {})
        else:
            head = _config(writer)
            head["configurable"]["checkpoint_id"] = "pending"
            await saver.aput_writes(head, [("ch", 1)], "task")
        store = await SubagentClosureStore.install(saver, config)
        with pytest.raises(ClosureError):
            await store.register(writer)
        with pytest.raises(ClosureError):
            await store.close_writer(writer, expected_revision=1)
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, writer) is None


async def test_registration_requires_current_thread_and_one_child_address(history):
    config, writer = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        for ns in ("", "tools:node", f"|deerflow_subagent:{writer.execution_id}", writer.checkpoint_ns + "|2", writer.checkpoint_ns[:-1] + "other", writer.checkpoint_ns[:-1] + "１"):
            with pytest.raises(ClosureError):
                await store.register(replace(writer, checkpoint_ns=ns))
        for incarnation in ("", "stale"):
            with pytest.raises(ClosureError):
                await store.register(replace(writer, thread_incarnation=incarnation))
        await store.register(writer)
        with pytest.raises(ClosureError):
            await store.register(replace(writer, checkpoint_ns=writer.checkpoint_ns[:-1] + "2"))
        with pytest.raises(ClosureError):
            await store.close_writer(writer, expected_revision=0)
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, writer) == (0, None, None)


@pytest.mark.parametrize("replacement", [False, True])
async def test_missing_or_changed_guard_is_not_silently_reinstalled(history, replacement):
    config, writer = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(writer)
        await saver.aput(_config(writer), empty_checkpoint(), _metadata(writer), {})
        with closing(sqlite3.connect(config.database.sqlite_path)) as db, db:
            db.execute("DROP TRIGGER df_dcr_v1_writes_insert")
            if replacement:
                db.execute("CREATE TRIGGER df_dcr_v1_writes_insert BEFORE INSERT ON writes BEGIN SELECT 1; END")
        with pytest.raises(ClosureError, match="trigger"):
            await store.close_writer(writer, expected_revision=1)
        with pytest.raises(ClosureError, match="trigger"):
            await SubagentClosureStore.install(saver, config)
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, writer) == (1, None, None)


async def test_disabled_and_split_database_leave_checkpoints_alone(history, tmp_path):
    config, _ = history
    config.subagent_runtime.checkpoint_enabled = False
    async with make_checkpointer(config) as saver:
        assert await SubagentClosureStore.install(saver, config) is None
    config.subagent_runtime.checkpoint_enabled = True
    legacy_path = tmp_path / "legacy.db"
    # Even a second database with the expected schema isn't the host's application store.
    with closing(sqlite3.connect(config.database.sqlite_path)) as source, closing(sqlite3.connect(legacy_path)) as target:
        source.backup(target)
    config.checkpointer = CheckpointerConfig(type="sqlite", connection_string=str(legacy_path))
    async with make_checkpointer(config) as saver:
        assert await SubagentClosureStore.install(saver, config) is None
    for path in (config.database.sqlite_path, legacy_path):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT count(*) FROM sqlite_schema WHERE name GLOB 'df_dcr_v1_*'").fetchone() == (0,)


async def test_cancellation_during_commit_keeps_lock_until_closure_is_visible(history):
    config, writer = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(writer)
        await saver.aput(_config(writer), empty_checkpoint(), _metadata(writer), {})
        loop = asyncio.get_running_loop()
        committing = asyncio.Event()
        release = threading.Event()

        def pause_commit(statement):
            if statement == "COMMIT":
                loop.call_soon_threadsafe(committing.set)
                release.wait(10)

        await saver.conn.set_trace_callback(pause_commit)
        task = asyncio.create_task(store.close_writer(writer, expected_revision=1))
        try:
            await asyncio.wait_for(committing.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert saver.lock.locked()
            with closing(sqlite3.connect(config.database.sqlite_path)) as db:
                assert _state(db, writer) == (1, None, None)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await saver.conn.set_trace_callback(None)
        assert task.cancelled()
        assert not saver.lock.locked()
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, writer)[1] == 1


async def test_guard_installation_rejects_incomplete_schema_before_affecting_root(history):
    config, _ = history
    async with make_checkpointer(config) as saver:
        with closing(sqlite3.connect(config.database.sqlite_path)) as db, db:
            db.execute("ALTER TABLE subagent_checkpoint_writers RENAME COLUMN write_revision TO wrong_revision")
        with pytest.raises(ClosureError, match="schema"):
            await SubagentClosureStore.install(saver, config)
        await saver.aput({"configurable": {"thread_id": "thread", "checkpoint_ns": ""}}, empty_checkpoint(), {}, {})
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert db.execute("SELECT count(*) FROM sqlite_schema WHERE name GLOB 'df_dcr_v1_*'").fetchone() == (0,)


async def test_concurrent_connections_serialize_sibling_closures(history):
    config, writer = history
    eid = str(uuid4())
    sibling = replace(writer, execution_id=eid, checkpoint_ns=f"tools:node|deerflow_subagent:{eid}")
    async with make_checkpointer(config) as first, make_checkpointer(config) as second:
        left, right = await asyncio.gather(SubagentClosureStore.install(first, config), SubagentClosureStore.install(second, config))
        await asyncio.gather(left.register(writer), right.register(sibling))
        await first.aput(_config(writer), empty_checkpoint(), _metadata(writer), {})
        await second.aput(_config(sibling), empty_checkpoint(), _metadata(sibling), {})
        a, b = await asyncio.gather(left.close_writer(writer, expected_revision=1), right.close_writer(sibling, expected_revision=1))
        assert {a.closure_seq, b.closure_seq} == {1, 2}
        assert await right.close_writer(writer, expected_revision=1) == a
        assert await left.close_writer(sibling, expected_revision=1) == b
        with closing(sqlite3.connect(config.database.sqlite_path)) as db, db:
            db.execute("UPDATE threads_meta SET incarnation='other'")
        with pytest.raises(ClosureError):
            await left.close_writer(writer, expected_revision=1)


@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_writer_tracks_clones_sync_and_async_and_seals_delayed_calls(history, mode):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    config.database.checkpoint_channel_mode = mode
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, replace(owner, checkpoint_ns=owner.checkpoint_ns.removesuffix("|1")))
        tracked = writer.wrap(saver)
        clone = tracked.with_allowlist({("builtins", "dict")})
        cp = empty_checkpoint()
        head = _config(owner)
        head["configurable"]["checkpoint_id"] = cp["id"]
        # Several graph operations may compete to register the same first address.
        await asyncio.gather(
            clone.aput_writes(head, [("messages", "first"), ("extra", "second")], "t1", task_path="node"),
            tracked.aput(_config(owner), cp, _metadata(owner), {}),
        )
        await asyncio.to_thread(clone.put_writes, head, [("messages", "first")], "t1", "node")
        await asyncio.to_thread(tracked.put, _config(owner), cp, _metadata(owner), {})
        assert (await clone.aget_tuple(head)).checkpoint["id"] == cp["id"]
        assert (await asyncio.to_thread(tracked.get_tuple, head)).checkpoint["id"] == cp["id"]
        async with aclosing(tracked.alist(_config(owner))) as async_rows:
            assert (await anext(async_rows)).checkpoint["id"] == cp["id"]
        assert len([row async for row in tracked.alist(_config(owner))]) == 1
        assert len(await asyncio.to_thread(lambda: list(clone.list(_config(owner))))) == 1
        rows = clone.list(_config(owner))
        assert (await asyncio.to_thread(next, rows)).checkpoint["id"] == cp["id"]
        delayed = clone.aput_writes(head, [("messages", "late")], "late")
        writer.producer_finished()
        writer.seal()
        with pytest.raises(ClosureError, match="sealed"):
            await delayed
        await asyncio.to_thread(rows.close)
        with pytest.raises(ClosureError, match="sealed"):
            await clone.aput_writes(head, [], "empty-late")
        with pytest.raises(ClosureError, match="sealed"):
            await asyncio.to_thread(tracked.put, _config(owner), cp, _metadata(owner), {})
        record = await writer.drain_and_close()
        assert record.closure_seq == 1
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, owner) == (5, 1, record.closed_at_ms)
            assert db.execute("SELECT task_path, count(*) FROM writes GROUP BY task_path").fetchall() == [("node", 2)]


@pytest.mark.parametrize("case", ["empty", "no_checkpoint", "incomplete", "collision", "other_thread", "other_namespace", "second_counter", "missing_config"])
async def test_writer_cannot_certify_ambiguous_or_incomplete_history(history, case):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, replace(owner, checkpoint_ns=owner.checkpoint_ns.removesuffix("|1")))
        tracked = writer.wrap(saver)
        head = _config(owner)
        head["configurable"]["checkpoint_id"] = "pending"
        if case == "empty":
            await tracked.aput_writes(head, [], "empty")
        elif case == "collision":
            await saver.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
            for _ in range(2):
                with pytest.raises(ClosureError):
                    await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        elif case == "no_checkpoint":
            await tracked.aput_writes(head, [("messages", "pending")], "t")
        else:
            await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
            if case == "second_counter":
                sibling = replace(owner, checkpoint_ns=owner.checkpoint_ns[:-1] + "2")
                with pytest.raises(ClosureError):
                    await tracked.aput(_config(sibling), empty_checkpoint(), _metadata(owner), {})
                assert await saver.aget_tuple(_config(sibling)) is None
            elif case == "missing_config":
                with pytest.raises(KeyError):
                    await tracked.aput({}, empty_checkpoint(), _metadata(owner), {})
            elif case in ("other_thread", "other_namespace"):
                key = "thread_id" if case == "other_thread" else "checkpoint_ns"
                head["configurable"][key] = "other"
                with pytest.raises(ClosureError):
                    await tracked.aput(head, empty_checkpoint(), _metadata(owner), {})
        if case != "incomplete":
            writer.producer_finished()
        writer.seal()
        assert await writer.drain_and_close() is None
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert db.execute("SELECT count(*) FROM subagent_checkpoint_writers WHERE closure_seq IS NOT NULL").fetchone() == (0,)
            if case in {"empty", "collision"}:
                assert _state(db, owner) is None
            if case == "collision":
                assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == (1,)


@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_second_namespace_cannot_overwrite_existing_history(history, mode):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    config.database.checkpoint_channel_mode = mode
    sibling = replace(owner, checkpoint_ns=owner.checkpoint_ns[:-1] + "2")
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        checkpoint = empty_checkpoint()
        head = await saver.aput(_config(sibling), checkpoint, _metadata(sibling) | {"marker": "original"}, {})
        await saver.aput_writes(head, [("__error__", "original")], "task")
        writer = CheckpointWriter(store, replace(owner, checkpoint_ns=owner.checkpoint_ns.removesuffix("|1")))
        tracked = writer.wrap(saver)
        await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        with pytest.raises(ClosureError):
            await tracked.aput(_config(sibling), checkpoint, _metadata(sibling) | {"marker": "replacement"}, {})
        with pytest.raises(ClosureError):
            await tracked.aput_writes(head, [("__error__", "replacement")], "task")
        writer.producer_finished()
        writer.seal()
        assert await writer.drain_and_close() is None
        original = await saver.aget_tuple(head)
        assert original.metadata["marker"] == "original"
        assert original.pending_writes == [("task", "__error__", "original")]
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, owner) == (1, None, None)
            assert _state(db, sibling) is None


async def test_writer_rolls_back_failed_batch_and_latches_failure_across_later_success(history):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, owner)
        tracked = writer.wrap(saver)
        head = await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        # Fail the second item with ABORT (not ROLLBACK), leaving a pending
        # transaction that must not be committed by the next successful put.
        await saver.conn.execute("CREATE TEMP TRIGGER fail_batch BEFORE INSERT ON writes WHEN NEW.idx = 1 BEGIN SELECT RAISE(ABORT, 'second item'); END")
        with pytest.raises(sqlite3.IntegrityError, match="second item"):
            await tracked.aput_writes(head, [("first", 1), ("second", 2)], "task")
        assert not saver.conn.in_transaction
        await tracked.aput(head, empty_checkpoint(), _metadata(owner), {})
        writer.producer_finished()
        writer.seal()
        assert await writer.drain_and_close() is None
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert db.execute("SELECT count(*) FROM writes").fetchone() == (0,)
            assert _state(db, owner) == (2, None, None)


@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_reader_waits_for_failed_batch_rollback(history, mode):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    config.database.checkpoint_channel_mode = mode
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        reader = CheckpointWriter(store, None).wrap(saver).with_allowlist({("builtins", "dict")})
        head = await saver.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        await saver.conn.execute("CREATE TEMP TRIGGER fail_batch BEFORE INSERT ON writes WHEN NEW.idx = 1 BEGIN SELECT RAISE(ABORT, 'second item'); END")
        started = asyncio.Event()

        async def read():
            started.set()
            return await reader.aget_tuple(head)

        # Let a sibling enter the read path in the gap between the saver
        # releasing its lock on ABORT and the store rolling back the batch.
        async with asyncio.TaskGroup() as tasks:
            with pytest.raises(sqlite3.IntegrityError, match="second item"):
                async with store.write_unit():
                    try:
                        await saver.aput_writes(head, [("first", 1), ("second", 2)], "task")
                    except sqlite3.IntegrityError:
                        assert saver.conn.in_transaction
                        pending = tasks.create_task(read())
                        await started.wait()
                        raise
        assert not saver.conn.in_transaction
        assert pending.result().pending_writes == (await reader.aget_tuple(head)).pending_writes == []


async def test_inventory_guard_digest_matches_checkpoint_triggers():
    guards = sorted((name, table, sql) for name, (table, sql) in _GUARDS.items())
    payload = json.dumps(guards, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(payload).hexdigest() == _GUARD_DIGEST


async def test_inventory_reports_only_committed_evidence_in_the_same_wal_snapshot(history, monkeypatch):
    config, owner = history
    path = Path(config.database.sqlite_path)
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        await saver.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        # An open registration with no history must not invent another item.
        other = str(uuid4())
        await store.register(replace(owner, execution_id=other, checkpoint_ns=owner.checkpoint_ns.replace(owner.execution_id, other)))

        connect = sqlite3.connect
        loop = asyncio.get_running_loop()
        committed = None

        def publish():
            nonlocal committed
            if committed is None:
                # The reader is in another thread with a live WAL snapshot.
                future = asyncio.run_coroutine_threadsafe(store.close_writer(owner, expected_revision=1), loop)
                committed = future.result(timeout=10)
            return 1

        def reader(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.create_function("publish", 0, publish)
            db.execute("CREATE TEMP VIEW checkpoints AS SELECT * FROM main.checkpoints WHERE publish()")
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", reader)
            [before] = await asyncio.to_thread(inspect_thread, path, owner.thread_id)
        assert committed and before["status"] == "unknown / retained"
        assert "closure_seq" not in before and "closed_at_ms" not in before
        [after] = inspect_thread(path, owner.thread_id)
        assert after["status"] == "closed / retained"
        assert (after["closure_seq"], after["closed_at_ms"]) == (1, committed.closed_at_ms)
        assert after["checkpoint_rows"] == 1 and after["write_rows"] == 0
        assert after["execution_id"] == owner.execution_id and after["parent_run_id"] == owner.parent_run_id


@pytest.mark.parametrize(
    "damage",
    ["guard", "table", "incarnation", "execution", "parent", "invalid_utf8", "bad_time", "short_revision", "second_address", "ambiguous_metadata", "orphan", "malformed_parent", "missing_parent", "version", "open"],
)
async def test_inventory_refuses_incompatible_or_conflicting_evidence(history, damage):
    config, owner = history
    path = Path(config.database.sqlite_path)
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        head = await saver.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        if damage == "orphan":
            head["configurable"]["checkpoint_id"] = "missing"
        if damage in {"malformed_parent", "missing_parent"}:
            metadata = {"deerflow_subagent_execution_id": owner.execution_id}
            if damage == "malformed_parent":
                metadata["deerflow_parent_run_id"] = ["parent"]
            await saver.aput(_config(owner), empty_checkpoint(), metadata, {})
        await saver.aput_writes(head, [("messages", "evidence")], "task")
        if damage not in {"orphan", "malformed_parent", "missing_parent", "open"}:
            await store.close_writer(owner, expected_revision=2)
    with closing(sqlite3.connect(path)) as db, db:
        if damage == "guard":
            db.execute("DROP TRIGGER df_dcr_v1_writes_insert")
            db.execute("CREATE TRIGGER df_dcr_v1_writes_insert BEFORE INSERT ON writes BEGIN SELECT 1; END")
        elif damage == "table":
            db.execute("ALTER TABLE subagent_checkpoint_writers RENAME COLUMN closed_at_ms TO legacy_time")
        elif damage == "incarnation":
            db.execute("UPDATE threads_meta SET incarnation='replacement'")
        elif damage == "execution":
            db.execute("UPDATE subagent_checkpoint_writers SET execution_id=?", (str(uuid4()),))
        elif damage == "parent":
            db.execute("UPDATE subagent_checkpoint_writers SET parent_run_id=NULL")
        elif damage == "invalid_utf8":
            db.execute("UPDATE subagent_checkpoint_writers SET parent_run_id=CAST(X'80' AS TEXT)")
        elif damage == "bad_time":
            db.execute("UPDATE subagent_checkpoint_writers SET closed_at_ms=0")
        elif damage == "short_revision":
            db.execute("UPDATE subagent_checkpoint_writers SET write_revision=1")
        elif damage == "second_address":
            db.execute("INSERT INTO writes (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel) VALUES (?, ?, 'cp', 'task', 0, 'messages')", (owner.thread_id, owner.checkpoint_ns[:-1] + "2"))
        elif damage == "ambiguous_metadata":
            db.execute(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, metadata) SELECT thread_id, ?, checkpoint_id, metadata FROM checkpoints",
                (owner.checkpoint_ns.replace(owner.execution_id, str(uuid4())),),
            )
        elif damage == "version":
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE subagent_checkpoint_writers SET protocol_version=2")
        elif damage != "open":
            # Construct an inconsistent proof that normal closure would reject.
            db.execute("UPDATE subagent_checkpoint_writers SET closure_seq=1, closed_at_ms=123")
    rows = inspect_thread(path, owner.thread_id)
    assert len(rows) == (2 if damage in {"second_address", "ambiguous_metadata"} else 1)
    assert all(row["status"] == "unknown / retained" and row["reason"] for row in rows)
    assert all("closure_seq" not in row and "closed_at_ms" not in row for row in rows)
    if damage == "bad_time":
        async with make_checkpointer(config) as saver:
            store = await SubagentClosureStore.install(saver, config)
            with pytest.raises(ClosureError):
                await store.close_writer(owner, expected_revision=2)


async def test_cancelled_write_waiter_does_not_let_scope_abandon_sqlite_commit(history):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, owner)
        tracked = writer.wrap(saver)
        head = await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        loop = asyncio.get_running_loop()
        committing = asyncio.Event()
        release = threading.Event()

        def pause_commit(statement):
            if statement == "COMMIT":
                loop.call_soon_threadsafe(committing.set)
                release.wait(10)

        await saver.conn.set_trace_callback(pause_commit)
        put = asyncio.create_task(tracked.aput_writes(head, [("messages", "pending")], "t"))
        closing_task = None
        try:
            await asyncio.wait_for(committing.wait(), 5)
            put.cancel()
            await asyncio.sleep(0)
            writer.seal()
            closing_task = asyncio.create_task(writer.drain_and_close())
            await asyncio.sleep(0)
            for _ in range(2):
                closing_task.cancel()
                await asyncio.sleep(0)
                assert not closing_task.done()
            with closing(sqlite3.connect(config.database.sqlite_path)) as db:
                assert _state(db, owner) == (1, None, None)
        finally:
            release.set()
            await asyncio.gather(put, *([closing_task] if closing_task else []), return_exceptions=True)
            await saver.conn.set_trace_callback(None)
        assert put.cancelled() and closing_task.cancelled()
        assert not saver.lock.locked()
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, owner) == (2, None, None)


@pytest.mark.parametrize("committed", [False, True], ids=["before_commit", "after_commit"])
async def test_process_exit_at_closure_commit(history, tmp_path, committed):
    """Crash a disposable writer process while it owns the transaction, or just after COMMIT."""
    import subprocess
    import sys
    from dataclasses import asdict

    config, owner = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        await saver.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})

    child = """
import asyncio, json, os, sys
from deerflow.config.app_config import AppConfig
from deerflow.runtime.checkpointer.async_provider import make_checkpointer
from deerflow.runtime.checkpointer.subagent_closure import SubagentClosureStore, WriterIdentity

async def crash():
    config = AppConfig.model_validate({
        "database": {"backend": "sqlite", "sqlite_dir": sys.argv[1]},
        "subagent_runtime": {"checkpoint_enabled": True},
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
    })
    owner = WriterIdentity(**json.loads(sys.argv[2]))
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        commit = saver.conn.commit
        async def exit_at_commit():
            assert saver.conn.in_transaction
            if sys.argv[3] == "after":
                await commit()
                os._exit(72)
            os._exit(71)
        saver.conn.commit = exit_at_commit
        await store.close_writer(owner, expected_revision=1)

asyncio.run(crash())
"""
    process = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", child, str(tmp_path), json.dumps(asdict(owner)), "after" if committed else "before"],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert process.returncode == (72 if committed else 71), process.stderr
    path = Path(config.database.sqlite_path)
    [row] = inspect_thread(path, owner.thread_id)
    assert row["status"] == ("closed / retained" if committed else "unknown / retained")
    assert row.get("closure_seq") == (1 if committed else None)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
    async with make_checkpointer(config) as reopened:
        new_store = await SubagentClosureStore.install(reopened, config)
        with pytest.raises(ClosureError):
            await new_store.register(owner)
        if committed:
            with pytest.raises(sqlite3.IntegrityError, match="writer closed"):
                await reopened.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        else:
            assert inspect_thread(path, owner.thread_id) == [row]


@pytest.mark.parametrize("fault", ["rollback", "ambiguous_commit"])
async def test_registration_fallback_requires_fresh_address_and_proven_rollback(history, monkeypatch, fault):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, owner)
        tracked = writer.wrap(saver)
        attempts = []
        if fault == "rollback":
            # A trigger failure after INSERT leaves an uncommitted owner. Only a
            # confirmed rollback permits this fresh address to keep recording.
            await saver.conn.create_function("record_attempt", 0, lambda: attempts.append(1))
            await saver.conn.execute(
                """CREATE TEMP TRIGGER fail_registration AFTER INSERT ON subagent_checkpoint_writers
                   BEGIN SELECT record_attempt(); SELECT RAISE(FAIL, 'registration failed'); END"""
            )
            await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
            await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        else:
            commit = saver.conn.commit

            async def lost_ack():
                attempts.append(1)
                await commit()
                raise sqlite3.OperationalError("lost acknowledgement")

            monkeypatch.setattr(saver.conn, "commit", lost_ack)
            for _ in range(2):
                with pytest.raises(sqlite3.OperationalError, match="lost acknowledgement"):
                    await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})

        assert attempts == [1] and not saver.conn.in_transaction
        writer.producer_finished()
        writer.seal()
        assert await writer.drain_and_close() is None
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == ((2,) if fault == "rollback" else (0,))
            assert _state(db, owner) == (None if fault == "rollback" else (0, None, None))


@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_writer_clone_uses_its_own_strict_serializer_on_the_source_saver(history, mode):
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    config.database.checkpoint_channel_mode = mode
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        source = getattr(saver, "source_saver", saver)
        saver.serde = source.serde = JsonPlusSerializer(allowed_msgpack_modules=None)
        writer = CheckpointWriter(store, owner)
        tracked = writer.wrap(saver)
        clone = tracked.with_allowlist({(WriterIdentity.__module__, WriterIdentity.__name__)})
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"]["identity"] = owner
        head = await clone.aput(_config(owner), checkpoint, _metadata(owner), {})
        restored = (await clone.aget_tuple(head)).checkpoint["channel_values"]["identity"]
        assert restored == owner
        assert not isinstance((await tracked.aget_tuple(head)).checkpoint["channel_values"]["identity"], WriterIdentity)
        if mode == "delta":
            # A permissive clone must not seed objects for stricter readers.
            following = await clone.aput(head, empty_checkpoint(), _metadata(owner), {})
            allowed = await clone.aget_delta_channel_history(config=following, channels=["identity"])
            limited = await tracked.aget_delta_channel_history(config=following, channels=["identity"])
            assert allowed["identity"]["seed"] == owner
            assert not isinstance(limited["identity"]["seed"], WriterIdentity)
        writer.producer_finished()
        writer.seal()
        assert (await writer.drain_and_close()).closure_seq == 1


async def test_close_rejects_nontext_parent_even_if_json_value_matches(history):
    config, owner = history
    owner = replace(owner, parent_run_id='["parent"]')
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        await store.register(owner)
        metadata = _metadata(owner) | {"deerflow_parent_run_id": ["parent"]}
        await saver.aput(_config(owner), empty_checkpoint(), metadata, {})
        with pytest.raises(ClosureError, match="metadata"):
            await store.close_writer(owner, expected_revision=1)


@pytest.mark.parametrize("mode", ["full", "delta"])
async def test_unconfirmed_batch_rollback_fences_untracked_siblings_too(history, monkeypatch, mode):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    config.database.checkpoint_channel_mode = mode
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, owner)
        tracked = writer.wrap(saver)
        head = await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        target = await tracked.aput(head, empty_checkpoint(), _metadata(owner), {})
        await saver.conn.execute("CREATE TEMP TRIGGER fail_batch BEFORE INSERT ON writes WHEN NEW.idx = 1 BEGIN SELECT RAISE(ABORT, 'second item'); END")

        async def unavailable():
            raise sqlite3.OperationalError("rollback unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(saver.conn, "rollback", unavailable)
            with pytest.raises(sqlite3.OperationalError, match="rollback unavailable"):
                await tracked.aput_writes(head, [("first", 1), ("second", 2)], "task")
        assert saver.conn.in_transaction
        sibling = CheckpointWriter(store, None)
        reader = sibling.wrap(saver)
        delta = {"config": target, "channels": ["first"]}
        with pytest.raises(ClosureError, match="restart"):
            await reader.aget_delta_channel_history(**delta)
        with pytest.raises(ClosureError, match="restart"):
            await reader.aget_tuple(head)
        with pytest.raises(ClosureError, match="restart"):
            await anext(reader.alist(_config(owner)))
        with pytest.raises(ClosureError, match="restart"):
            await asyncio.to_thread(reader.get_delta_channel_history, **delta)
        with pytest.raises(ClosureError, match="restart"):
            await asyncio.to_thread(reader.get_tuple, head)
        with pytest.raises(ClosureError, match="restart"):
            await asyncio.to_thread(lambda: next(reader.list(_config(owner))))
        # A later rollback cannot repair a contaminated delta cache.
        await saver.conn.rollback()
        assert (await saver.aget_delta_channel_history(**delta))["first"]["writes"] == []
        with pytest.raises(ClosureError, match="restart"):
            await reader.aput({"configurable": {"thread_id": "thread", "checkpoint_ns": "other"}}, empty_checkpoint(), {}, {})
        for pending in (writer, sibling):
            pending.producer_finished()
            pending.seal()
            assert await pending.drain_and_close() is None
    with closing(sqlite3.connect(config.database.sqlite_path)) as db:
        assert db.execute("SELECT count(*) FROM writes").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM checkpoints").fetchone() == (2,)
        assert _state(db, owner) == (2, None, None)


async def test_closure_waits_for_sync_call_queued_before_seal(history, monkeypatch):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    async with make_checkpointer(config) as saver:
        store = await SubagentClosureStore.install(saver, config)
        writer = CheckpointWriter(store, owner)
        tracked = writer.wrap(saver)
        head = await tracked.aput(_config(owner), empty_checkpoint(), _metadata(owner), {})
        writer.producer_finished()

        events = []
        posted = threading.Event()
        submit = asyncio.run_coroutine_threadsafe
        close = store.close_writer

        def observe(coro, loop):
            future = submit(coro, loop)
            future.add_done_callback(lambda _: events.append("settled"))
            posted.set()
            return future

        async def observe_close(*args, **kwargs):
            events.append("close")
            return await close(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "run_coroutine_threadsafe", observe)
                patch.setattr(store, "close_writer", observe_close)
                call = pool.submit(tracked.put_writes, head, [("messages", "queued")], "task")
                # Admit cannot run before seal while this loop turn is held.
                queued = posted.wait(5)
                writer.seal()
                record = await writer.drain_and_close()
            with pytest.raises(ClosureError, match="sealed"):
                await asyncio.wrap_future(call)
        assert queued and events == ["settled", "close"]
        assert record.closure_seq == 1
        with closing(sqlite3.connect(config.database.sqlite_path)) as db:
            assert _state(db, owner) == (1, 1, record.closed_at_ms)
            assert db.execute("SELECT count(*) FROM writes").fetchone() == (0,)


@pytest.mark.parametrize("method", ["put", "put_writes"])
async def test_sealed_sync_calls_finish_during_final_loop_turn(history, monkeypatch, method):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history
    async with make_checkpointer(config) as saver:
        writer = CheckpointWriter(await SubagentClosureStore.install(saver, config), owner)
        late = writer.wrap(saver)
        writer.seal()
        assert await writer.drain_and_close() is None

        # Hold this loop turn until the call either returns or posts a callback.
        # A stopping loop still reports is_running(), but has no next turn.
        settled_or_posted = threading.Event()
        submit = asyncio.run_coroutine_threadsafe

        def observe(coro, loop):
            handle = submit(coro, loop)
            settled_or_posted.set()
            return handle

        with ThreadPoolExecutor(max_workers=1) as pool:
            with monkeypatch.context() as patch:
                patch.setattr(asyncio, "run_coroutine_threadsafe", observe)
                if method == "put":
                    call = pool.submit(late.put, _config(owner), empty_checkpoint(), _metadata(owner), {})
                else:
                    call = pool.submit(late.put_writes, _config(owner), [("messages", "late")], "task")
                call.add_done_callback(lambda _: settled_or_posted.set())
                observed = settled_or_posted.wait(5)
                finished_without_another_turn = call.done()
            # Let a regressing implementation release its worker before failing.
            with pytest.raises(ClosureError, match="sealed"):
                await asyncio.wrap_future(call)
            assert observed and finished_without_another_turn


async def test_delayed_sync_writes_cannot_submit_to_a_stopped_peer(history):
    from deerflow.runtime.checkpointer.subagent_writer import CheckpointWriter

    config, owner = history

    async def lifetime():
        async with make_checkpointer(config) as saver:
            store = await SubagentClosureStore.install(saver, config)
            writer = CheckpointWriter(store, owner)
            late = writer.wrap(saver).with_allowlist({("builtins", "dict")})
            writer.seal()
            assert await writer.drain_and_close() is None
            return late

    late = await asyncio.to_thread(asyncio.run, lifetime())
    with pytest.raises(ClosureError):
        await asyncio.to_thread(late.put, _config(owner), empty_checkpoint(), _metadata(owner), {})
    with closing(sqlite3.connect(config.database.sqlite_path)) as db:
        assert _state(db, owner) is None
