"""Exercise real SQL task transitions on both supported databases."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from io import StringIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import event, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.base import Base
from deerflow.persistence.coordination.model import TaskStatus
from deerflow.persistence.coordination.sql import CoordinationTaskRepository, TaskConflict, TaskNotFound
from deerflow.persistence.coordination.workers import CoordinationWorkerRepository
from deerflow.persistence.notification_deliveries.model import NotificationDeliveryRow
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args
from deerflow.persistence.user.im_notifications import DISABLED_BY_OWNER, ImNotificationPreferencesRepository

_FEISHU_ORIGIN = {"provider": "feishu", "account_id": "ou_owner", "chat_id": "oc_private"}
HEAD = "0074_subagent_checkpoint_writers"
RUN_FINAL_OUTPUT_REVISION = "0073_run_final_output"
CRON_CURSOR_REVISION = "0072_scheduled_cron_cursor"
BATCH_CLAIM_ORDER_REVISION = "0071_batch_claim_order_index"
GROUP_SHARED_AGENTS_REVISION = "0070_group_shared_agents"
BATCH_RECOVERY_REVISION = "0069_batch_recovery"
COORDINATION_REVISION = "0068_coordination_parent_thread"


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def database(tmp_path, request):
    backend = request.param
    schema = ""
    if backend == "sqlite":
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'coord.db'}")
    else:
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = f"coord_test_{uuid4().hex}"
        engine = create_async_engine(asyncpg_test_url(uri), connect_args=build_asyncpg_connect_args(schema))
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        yield engine, backend, schema
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest_asyncio.fixture
async def repo(database):
    engine, backend, schema = database
    await bootstrap.bootstrap_schema(engine, backend=backend, postgres_schema=schema)
    return CoordinationTaskRepository(async_sessionmaker(engine))


async def _assert_task_list_index(engine):
    async with engine.connect() as conn:
        indexes = await conn.run_sync(lambda sync: inspect(sync).get_indexes("coord_tasks"))
    index = next(index for index in indexes if index["name"] == "ix_coord_tasks_owner_created")
    assert index["column_names"] == ["owner_id", "created_at", "id"]
    assert str(index["dialect_options"][f"{engine.dialect.name}_where"]).strip("()") == "parent_id IS NULL"


async def _finish(repo, task, *, covered_input_seq=None, outcome=TaskStatus.SUCCEEDED):
    return await repo.finish(
        "alice",
        task["id"],
        expected_revision=task["revision"],
        execution_epoch=task["execution_epoch"],
        covered_input_seq=task["latest_input_seq"] if covered_input_seq is None else covered_input_seq,
        outcome=outcome,
        result_ref="result-1",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, "worker-error"])
async def test_channel_completion_obeys_preference_at_settlement(repo, outcome):
    workers = CoordinationWorkerRepository(repo._sessions)
    preferences = ImNotificationPreferencesRepository(repo._sessions)
    expected = TaskStatus.FAILED if outcome == "worker-error" else outcome
    # Opted out first: enabling notifications later must not announce that task.
    for enabled in (False, True):
        task = await workers.create("alice", request_id=f"feishu-{enabled}", objective="Review", coordinator=True, channel_origin=_FEISHU_ORIGIN)
        task_id = task["id"]
        await preferences.patch("alice", {"feishu": enabled})
        if outcome == "worker-error":
            _, execution, _ = await workers.prepare("alice", task_id, "lead_agent")
            assert await workers.settle("alice", task_id, execution["id"], None, "error", [])
        elif outcome == TaskStatus.CANCELLED:
            cancelling = await workers.request_cancel("alice", task_id, expected_revision=task["revision"])
            await workers.confirm_cancel("alice", task_id, execution_epoch=cancelling["execution_epoch"])
        else:
            running = await workers.start("alice", task_id, expected_revision=task["revision"])
            await _finish(workers, running, outcome=outcome)
        await preferences.patch("alice", {"feishu": True})

        assert (await workers.get("alice", task_id))["status"] == expected
        async with repo._sessions() as session:
            rows = (await session.scalars(select(NotificationDeliveryRow))).all()
        assert [(row.source_key, row.event, row.status) for row in rows] == ([(task_id, expected, "pending")] if enabled else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["opt-out", "settlement"])
@pytest.mark.parametrize("outcome", [TaskStatus.SUCCEEDED, TaskStatus.CANCELLED])
async def test_channel_completion_serializes_with_opt_out(repo, database, monkeypatch, first, outcome):
    engine, dialect, _ = database
    preferences = ImNotificationPreferencesRepository(repo._sessions)
    task = await repo.create("alice", request_id="feishu", objective="Review", coordinator=True, channel_origin=_FEISHU_ORIGIN)
    if outcome == TaskStatus.CANCELLED:
        task = await repo.request_cancel("alice", task["id"], expected_revision=task["revision"])
    else:
        task = await repo.start("alice", task["id"], expected_revision=task["revision"])

    async def settle():
        if outcome == TaskStatus.CANCELLED:
            return await repo.confirm_cancel("alice", task["id"], execution_epoch=task["execution_epoch"])
        return await _finish(repo, task)

    held = asyncio.Event()
    contending = asyncio.Event()
    read_preferences = ImNotificationPreferencesRepository.get_in_session

    async def pause_after_lock(session, user_id, *, lock_owner=False):
        actor = asyncio.current_task().get_name()
        if actor == "settlement":
            assert lock_owner
        result = await read_preferences(session, user_id, lock_owner=lock_owner)
        if actor == first and lock_owner:
            held.set()
            await contending.wait()
        return result

    def observe_contender(_conn, _cursor, statement, *_):
        actor = asyncio.current_task().get_name()
        if actor == first or actor not in ("opt-out", "settlement"):
            return
        if statement.startswith("INSERT INTO im_notification_preferences") or (dialect == "sqlite" and statement == "BEGIN IMMEDIATE"):
            contending.set()

    monkeypatch.setattr(ImNotificationPreferencesRepository, "get_in_session", staticmethod(pause_after_lock))
    operations = {"opt-out": lambda: preferences.patch("alice", {"feishu": False}), "settlement": settle}
    second = "settlement" if first == "opt-out" else "opt-out"
    event.listen(engine.sync_engine, "before_cursor_execute", observe_contender)
    try:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(operations[first](), name=first)
            await held.wait()
            group.create_task(operations[second](), name=second)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe_contender)

    assert (await repo.get("alice", task["id"]))["status"] == outcome
    await preferences.patch("alice", {"feishu": True})
    async with repo._sessions() as session:
        rows = (await session.scalars(select(NotificationDeliveryRow))).all()
    assert [(row.event, row.status, row.last_error, row.claim_token) for row in rows] == ([(outcome, "failed", DISABLED_BY_OWNER, None)] if first == "settlement" else [])


@pytest.mark.asyncio
async def test_concurrent_replay_and_owner_isolation(repo):
    async with asyncio.TaskGroup() as group:
        submissions = [group.create_task(repo.create("alice", request_id="message", objective="Review")) for _ in range(4)]
    (task_id,) = {job.result()["id"] for job in submissions}
    bob = await repo.create("bob", request_id="message", objective="Review")
    assert bob["id"] != task_id
    with pytest.raises(TaskConflict, match="different task data"):
        await repo.create("alice", request_id="message", objective="Other work")
    with pytest.raises(TaskNotFound):
        await repo.get("bob", task_id)
    with pytest.raises(TaskNotFound):
        await repo.append_input("bob", task_id, request_id="msg", content="wrong owner")

    async with asyncio.TaskGroup() as group:
        repeats = [group.create_task(repo.append_input("alice", task_id, request_id="one", content="Check storage")) for _ in range(3)]
        other = group.create_task(repo.append_input("alice", task_id, request_id="two", content="Check logs"))
    (sequence,) = {job.result()["sequence"] for job in repeats}
    assert {sequence, other.result()["sequence"]} == {1, 2}
    assert await repo.replay_input("alice", task_id, request_id="one", content="Check storage") == repeats[0].result()
    with pytest.raises(TaskNotFound):
        await repo.replay_input("bob", task_id, request_id="one", content="Check storage")
    assert [item["sequence"] for item in await repo.list_inputs("alice", task_id, after=1)] == [2]
    assert await repo.list_inputs("bob", task_id) == []
    with pytest.raises(TaskConflict, match="different input"):
        await repo.append_input("alice", task_id, request_id="one", content="mutated replay")


@pytest.mark.asyncio
async def test_root_task_listing_filters_before_paging_and_breaks_timestamp_ties(repo, database, monkeypatch):
    created_at = datetime(2026, 11, 24, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = created_at
    monkeypatch.setattr("deerflow.persistence.coordination.sql.datetime", clock)
    old = await repo.create("alice", request_id="old", objective="Earlier", project_id="project")
    old = await repo.start("alice", old["id"], expected_revision=old["revision"])

    clock.now.return_value = created_at + timedelta(seconds=1)
    settings = {"recursion_limit": 400, "thinking_enabled": False}
    recent = await repo.create("alice", request_id="recent", objective="Review", project_id="project", run_settings=settings)
    other_project = await repo.create("alice", request_id="other-project", objective="Unassigned")
    await repo.create("alice", request_id="child", objective="Child work", parent_id=old["id"])
    await repo.create("bob", request_id="other-owner", objective="Other owner", project_id="project")

    recent_ids = sorted([recent["id"], other_project["id"]], reverse=True)
    engine, backend, _ = database
    await _assert_task_list_index(engine)
    statements = []

    def record_statement(_conn, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record_statement)
    try:
        first_page = await repo.list_root_tasks("alice", limit=2, offset=0)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record_statement)
    statement, parameters = statements[0]
    if backend == "sqlite":
        async with engine.connect() as conn:
            plan = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
            details = [row[3] for row in plan]
        assert any("ix_coord_tasks_owner_created" in detail for detail in details)
        assert not any("TEMP B-TREE" in detail for detail in details)
    else:
        async with engine.begin() as conn:
            # Tiny fixtures can favor sorting; verify the sort-free index path.
            await conn.execute(text("SET LOCAL enable_sort = off"))
            result = await conn.exec_driver_sql("EXPLAIN (FORMAT JSON) " + statement, parameters)
            plan = result.scalar_one()[0]["Plan"]
        scan = plan["Plans"][0]
        assert scan.get("Index Name") == "ix_coord_tasks_owner_created", plan
        assert scan["Scan Direction"] == "Backward"
    assert [task["id"] for task in first_page] == recent_ids
    assert next(task["run_settings"] for task in first_page if task["id"] == recent["id"]) == settings
    assert [task["id"] for task in await repo.list_root_tasks("alice", limit=2, offset=2)] == [old["id"]]
    assert [task["id"] for task in await repo.list_root_tasks("alice", project_id="project", limit=1, offset=1)] == [old["id"]]
    running = await repo.list_root_tasks("alice", project_id="project", status=TaskStatus.RUNNING, limit=1, offset=0)
    assert [task["id"] for task in running] == [old["id"]]
    assert running[0]["run_settings"] is None
    assert await repo.list_root_tasks("alice", project_id="missing", limit=2, offset=0) == []


@pytest.mark.asyncio
async def test_dependencies_release_in_order_and_completion_covers_current_input(repo):
    root = await repo.create("alice", request_id="root", project_id="project", objective="Release")
    first = await repo.create("alice", request_id="a", parent_id=root["id"], objective="Research")
    second = await repo.create("alice", request_id="b", parent_id=root["id"], depends_on=[first["id"]], objective="Review")
    assert first["project_id"] == second["project_id"] == "project"
    with pytest.raises(TaskConflict, match="Dependencies"):
        await repo.create("alice", request_id="bad", depends_on=[first["id"]], objective="Foreign scope")
    with pytest.raises(TaskConflict, match="Parent task has not started"):
        await repo.start("alice", first["id"], expected_revision=0)
    root = await repo.get("alice", root["id"])
    root = await repo.start("alice", root["id"], expected_revision=root["revision"])
    with pytest.raises(TaskConflict, match="dependencies"):
        await repo.start("alice", second["id"], expected_revision=0)
    with pytest.raises(TaskConflict, match="Child tasks"):
        await _finish(repo, root)
    started = await repo.start("alice", first["id"], expected_revision=0)
    await repo.append_input("alice", first["id"], request_id="new", content="Check another file")
    with pytest.raises(TaskConflict, match="revision changed"):
        await _finish(repo, started)
    latest = await repo.get("alice", first["id"])
    with pytest.raises(TaskConflict, match="current task inputs"):
        await _finish(repo, latest, covered_input_seq=0)
    assert (await _finish(repo, latest))["status"] == TaskStatus.SUCCEEDED
    assert (await repo.start("alice", second["id"], expected_revision=0))["status"] == TaskStatus.RUNNING


@pytest.mark.asyncio
async def test_cancel_tree_fences_running_work_and_leaves_external_dependency(repo):
    prerequisite = await repo.create("alice", request_id="pre", objective="Shared work")
    prerequisite = await repo.start("alice", prerequisite["id"], expected_revision=0)
    await _finish(repo, prerequisite)
    root = await repo.create("alice", request_id="root", objective="Check release", depends_on=[prerequisite["id"]])
    child = await repo.create("alice", request_id="child", parent_id=root["id"], objective="Review")
    nested = await repo.create("alice", request_id="nested", parent_id=child["id"], objective="Test")
    root = await repo.get("alice", root["id"])
    root = await repo.start("alice", root["id"], expected_revision=root["revision"])
    child = await repo.get("alice", child["id"])
    await repo.start("alice", child["id"], expected_revision=child["revision"])
    nested = await repo.start("alice", nested["id"], expected_revision=0)
    cancelling = await repo.request_cancel("alice", root["id"], expected_revision=root["revision"])
    assert cancelling["execution_epoch"] == 1
    assert (await repo.request_cancel("alice", root["id"], expected_revision=root["revision"])) == cancelling
    assert (await repo.get("alice", nested["id"]))["status"] == TaskStatus.CANCELLING
    with pytest.raises(TaskConflict, match="no longer accepts"):
        await _finish(repo, nested)
    with pytest.raises(TaskConflict, match="closed to new input"):
        await repo.append_input("alice", nested["id"], request_id="late", content="Do more")
    with pytest.raises(TaskConflict, match="Parent task is closed"):
        await repo.create("alice", request_id="late-child", parent_id=child["id"], objective="New work")
    with pytest.raises(TaskConflict, match="Cancellation no longer"):
        await repo.confirm_cancel("alice", root["id"], execution_epoch=0)
    await repo.confirm_cancel("alice", root["id"], execution_epoch=1)
    for task in (root, child, nested):
        assert (await repo.get("alice", task["id"]))["status"] == TaskStatus.CANCELLED
    assert (await repo.get("alice", prerequisite["id"]))["status"] == TaskStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_cancel_and_followup_in_separate_transactions(repo):
    task = await repo.create("alice", request_id="root", objective="Check versions")
    task_id = task["id"]

    async def append():
        try:
            return await repo.append_input("alice", task_id, request_id="one", content="Also check dependencies")
        except TaskConflict:
            return None

    async def cancel():
        try:
            return await repo.request_cancel("alice", task_id, expected_revision=0)
        except TaskConflict:
            return None

    appended, cancelled = await asyncio.gather(append(), cancel())
    assert (appended is None) != (cancelled is None)
    current = await repo.get("alice", task_id)
    assert current["revision"] == 1
    assert current["latest_input_seq"] == int(appended is not None)
    assert current["execution_epoch"] == int(cancelled is not None)


@pytest.mark.parametrize("url", ["sqlite://", "postgresql://"])
def test_task_list_index_offline_sql(url):
    output = StringIO()
    config = Config(output_buffer=output)
    config.set_main_option("script_location", str(bootstrap._MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", url)
    previous = "0065_batch_item_retry_generation"
    revision = "0066_coord_task_list_index"
    command.upgrade(config, f"{previous}:{revision}", sql=True)
    assert "CREATE INDEX IF NOT EXISTS ix_coord_tasks_owner_created ON coord_tasks (owner_id, created_at, id) WHERE parent_id IS NULL" in output.getvalue()
    command.downgrade(config, f"{revision}:{previous}", sql=True)
    assert "DROP INDEX IF EXISTS ix_coord_tasks_owner_created" in output.getvalue()


@pytest.mark.asyncio
async def test_sqlite_task_list_upgrade_during_peer_commit(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'coord.db'}")
    config = bootstrap._get_alembic_config(engine)
    revision = "0066_coord_task_list_index"
    writer_started = Event()

    def observe_write(_conn, _cursor, statement, _params, _ctx, _many):
        if statement.startswith(("CREATE INDEX", "BEGIN IMMEDIATE")):
            writer_started.set()

    try:
        await asyncio.to_thread(command.upgrade, config, "0065_batch_item_retry_generation")
        async with engine.begin() as peer:
            await peer.exec_driver_sql("BEGIN IMMEDIATE")
            index = next(index for index in Base.metadata.tables["coord_tasks"].indexes if index.name == "ix_coord_tasks_owner_created")
            await peer.run_sync(index.create)
            await peer.execute(text("UPDATE alembic_version SET version_num = :revision"), {"revision": revision})
            # Hold the peer's uncommitted index and stamp until the Gateway attempts its write.
            event.listen(Engine, "before_cursor_execute", observe_write)
            upgrade = asyncio.create_task(bootstrap.bootstrap_schema(engine, backend="sqlite"))
            try:
                observed = await asyncio.to_thread(writer_started.wait, 10)
            finally:
                event.remove(Engine, "before_cursor_execute", observe_write)
        await upgrade
        assert observed
        await _assert_task_list_index(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == bootstrap._get_head_revision()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_coordination_migration_matches_model_and_downgrades(database):
    engine, _, schema = database
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema)
    previous = "0059_coordination_grants"
    run_settings_revision = "0060_coordination_run_settings"
    scheduled_task_subagents_revision = "0063_scheduled_task_subagents"
    batch_item_retry_revision = "0065_batch_item_retry_generation"
    provider_backoff_revision = "0067_batch_item_provider_backoff"
    task_list_index_revision = "0066_coord_task_list_index"
    script = ScriptDirectory.from_config(config)
    assert script.get_current_head() == HEAD
    assert bootstrap._get_head_revision() == HEAD
    assert script.get_revision(HEAD).down_revision == RUN_FINAL_OUTPUT_REVISION
    assert script.get_revision(RUN_FINAL_OUTPUT_REVISION).down_revision == CRON_CURSOR_REVISION
    assert script.get_revision(CRON_CURSOR_REVISION).down_revision == BATCH_CLAIM_ORDER_REVISION
    assert script.get_revision(BATCH_CLAIM_ORDER_REVISION).down_revision == GROUP_SHARED_AGENTS_REVISION
    assert script.get_revision(GROUP_SHARED_AGENTS_REVISION).down_revision == BATCH_RECOVERY_REVISION
    assert script.get_revision(BATCH_RECOVERY_REVISION).down_revision == COORDINATION_REVISION
    assert script.get_revision(COORDINATION_REVISION).down_revision == provider_backoff_revision
    assert script.get_revision(provider_backoff_revision).down_revision == task_list_index_revision
    assert script.get_revision(task_list_index_revision).down_revision == batch_item_retry_revision
    revision = COORDINATION_REVISION
    await asyncio.to_thread(command.upgrade, config, "0055_thread_shares")
    await asyncio.to_thread(command.upgrade, config, previous)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO coord_tasks (id, owner_id, request_id, root_id, depends_on, objective, status, revision, execution_epoch, latest_input_seq, created_at, updated_at) "
                "VALUES ('legacy', 'alice', 'root', 'legacy', '[]', 'Test the upgraded schema', 'queued', 0, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
    repo = CoordinationTaskRepository(async_sessionmaker(engine))
    await asyncio.to_thread(command.upgrade, config, run_settings_revision)
    await asyncio.to_thread(command.upgrade, config, scheduled_task_subagents_revision)
    await asyncio.to_thread(command.upgrade, config, batch_item_retry_revision)
    await asyncio.to_thread(command.upgrade, config, task_list_index_revision)
    await _assert_task_list_index(engine)
    await asyncio.to_thread(command.upgrade, config, "head")
    await _assert_task_list_index(engine)
    async with engine.connect() as conn:

        def diff(sync):
            context = MigrationContext.configure(
                sync,
                opts={"compare_type": True, "include_object": lambda _, name, kind, *_args: kind != "table" or name in {"coord_tasks", "coord_inputs", "coord_assignments", "coord_executions", "coord_artifacts", "coord_task_grants"}},
            )
            return compare_metadata(context, Base.metadata)

        assert await conn.run_sync(diff) == []
    task = await repo.get("alice", "legacy")
    assert task["status"] == TaskStatus.QUEUED
    assert task["run_settings"] is None
    assert task["coordinator"] is None
    assert await repo.create("alice", request_id="root", objective=task["objective"], run_settings={}) == task
    await repo.append_input("alice", task["id"], request_id="update", content="Record an input")
    settings = {"recursion_limit": 400, "thinking_enabled": False}
    configured = await repo.create("alice", request_id="configured", objective="Review", coordinator=True, run_settings=settings)
    assert configured["coordinator"] is True
    assert (await repo.get("alice", configured["id"]))["run_settings"] == settings

    task_list_index = next(index for index in Base.metadata.tables["coord_tasks"].indexes if index.name == "ix_coord_tasks_owner_created")
    async with engine.connect() as conn:
        tables_before = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
        columns_before = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("coord_tasks")})
        indexes_before = await conn.run_sync(lambda sync: {index["name"] for index in inspect(sync).get_indexes("coord_tasks")})
    assert "mcp_agent_grants" in tables_before
    assert task_list_index.name in indexes_before

    await asyncio.to_thread(command.downgrade, config, task_list_index_revision)
    async with engine.connect() as conn:
        columns_at_0066 = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("coord_tasks")})
        indexes_at_0066 = await conn.run_sync(lambda sync: {index["name"] for index in inspect(sync).get_indexes("coord_tasks")})
        assert columns_at_0066 == columns_before - {"parent_thread_id", "parent_run_id", "title", "wakeup_state"}
        assert indexes_at_0066 == indexes_before - {"ix_coord_tasks_owner_parent_thread"}

    await asyncio.to_thread(command.downgrade, config, batch_item_retry_revision)
    async with engine.begin() as conn:
        tables_after = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
        columns_after = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("coord_tasks")})
        indexes_after = await conn.run_sync(lambda sync: {index["name"] for index in inspect(sync).get_indexes("coord_tasks")})
        assert tables_after == tables_before - {"user_groups", "agent_shares", "subagent_checkpoint_writers"}
        assert columns_after == columns_at_0066
        assert indexes_after == indexes_at_0066 - {task_list_index.name}
        assert "channel_origin" in columns_after
        batch_item_columns = await conn.run_sync(lambda sync: {column["name"] for column in inspect(sync).get_columns("subagent_batch_items")})
        assert "retry_generation" in batch_item_columns
        scheduled_columns = await conn.run_sync(lambda sync: {column["name"] for column in inspect(sync).get_columns("scheduled_tasks")})
        assert "subagent_enabled" in scheduled_columns
        # Retry an upgrade interrupted after creating the index, before stamping.
        await conn.run_sync(task_list_index.create)
    await asyncio.to_thread(command.upgrade, config, revision)
    assert await repo.get("alice", configured["id"]) == configured
    async with engine.begin() as conn:
        # Likewise, a downgrade can be interrupted after dropping the index.
        await conn.run_sync(task_list_index.drop)
    await asyncio.to_thread(command.downgrade, config, batch_item_retry_revision)
    await asyncio.to_thread(command.upgrade, config, revision)
    await _assert_task_list_index(engine)

    await asyncio.to_thread(command.downgrade, config, scheduled_task_subagents_revision)
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("coord_tasks")})
        scheduled_columns = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("scheduled_tasks")})
        assert "channel_origin" not in columns
        assert not {"parent_thread_id", "parent_run_id", "title", "wakeup_state"} & columns
        indexes = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_indexes("coord_tasks")})
        assert "ix_coord_tasks_owner_parent_thread" not in indexes
        assert await conn.run_sync(lambda sync: inspect(sync).has_table("mcp_agent_grants"))
        assert "subagent_enabled" in scheduled_columns
        assert "coordinator" in columns
    await asyncio.to_thread(command.upgrade, config, revision)
    await _assert_task_list_index(engine)
    assert (await repo.get("alice", configured["id"]))["coordinator"] is True

    await asyncio.to_thread(command.downgrade, config, run_settings_revision)
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("coord_tasks")})
        assert "coordinator" not in columns
        assert "run_settings" in columns
        assert await conn.scalar(text("SELECT run_settings IS NOT NULL FROM coord_tasks WHERE id = :id"), {"id": configured["id"]})

    await asyncio.to_thread(command.downgrade, config, previous)
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda sync: {item["name"] for item in inspect(sync).get_columns("coord_tasks")})
        assert "run_settings" not in columns
        assert await conn.scalar(text("SELECT latest_input_seq FROM coord_tasks WHERE id = 'legacy'")) == 1
    await asyncio.to_thread(command.downgrade, config, "0058_mcp_browser_oauth")
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
    assert "mcp_oauth_attempts" in tables
    assert "coord_task_grants" not in tables
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT latest_input_seq FROM coord_tasks WHERE id = 'legacy'")) == 1
    await asyncio.to_thread(command.downgrade, config, "0055_thread_shares")
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync: set(inspect(sync).get_table_names()))
    assert "threads_meta" in tables
    assert not {"coord_tasks", "coord_inputs", "coord_assignments", "coord_executions", "coord_artifacts", "coord_task_grants"} & tables
    await asyncio.to_thread(command.upgrade, config, revision)
    assert (await repo.create("alice", request_id="root", objective="After re-upgrade"))["status"] == TaskStatus.QUEUED


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_input", [False, True], ids=["current", "stale-input"])
async def test_coordinator_decision_is_atomic_idempotent_and_fenced(database, changed_input):
    from time import time

    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX, CoordinationWorkerRepository
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.user.model import UserRow

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers, runs = CoordinationWorkerRepository(sessions), RunRepository(sessions)
    async with sessions.begin() as session:
        session.add(UserRow(id="alice", email="alice@example.com"))
    root = await workers.create("alice", request_id="plan", objective="Research", coordinator=True)
    task_id = root["id"]
    grant = {"id": "grant", "authority": {"token_version": 0, "source": "session", "permissions": ["runs:create"]}, "channel": None, "expires_at": time() + 100}
    worker, execution, _ = await workers.prepare("alice", task_id, "lead_agent", initial_grant=grant)
    await runs.create_thread_operation_atomic(
        "planner-run",
        thread_id=worker["thread_id"],
        user_id="alice",
        owner_worker_id="worker",
        lease_expires_at=None,
        idempotency_key=RUN_KEY_PREFIX + execution["id"],
        metadata={RUN_GRANT_METADATA: "grant"},
    )
    first = {"key": "research", "assistant_id": "lead_agent", "objective": "Find sources", "depends_on": []}
    second = {"key": "brief", "assistant_id": "lead_agent", "objective": "Use sources", "depends_on": ["research"]}
    args = ("alice", task_id, execution["id"], "planner-run", "grant")
    if changed_input:
        await workers.append_input("alice", task_id, request_id="change", content="Use a different source")
        with pytest.raises(TaskConflict, match="stale task inputs"):
            await workers.submit_task_decision(*args, [first, second])
        assert (await workers.view("alice", task_id))["children"] == []
        return
    with pytest.raises(TaskConflict, match="dependencies"):
        await workers.submit_task_decision(*args, [first, {**second, "depends_on": ["missing"]}])
    with pytest.raises(TaskConflict):
        await workers.submit_task_decision(*args, [first, {**second, "artifact_from": "research"}])
    assert (await workers.view("alice", task_id))["children"] == []
    await workers.set_grant("alice", task_id, None)
    with pytest.raises(PermissionError):
        await workers.submit_task_decision(*args, [first, second])
    await workers.set_grant("alice", task_id, grant)
    decision, retry = await asyncio.gather(*(workers.submit_task_decision(*args, [first, second]) for _ in range(2)))
    assert decision == retry
    view = await workers.view("alice", task_id)
    assert len(view["children"]) == 2
    assert (await workers.get("alice", decision["brief"]))["depends_on"] == [decision["research"]]
    assert (await workers.grant("alice", decision["brief"]))["id"] == grant["id"]
    assert await workers.prepare("alice", decision["brief"]) is None
    with pytest.raises(TaskConflict, match="different tasks"):
        await workers.submit_task_decision(*args, [first])
    await workers.request_cancel("alice", task_id, expected_revision=view["task"]["revision"])
    with pytest.raises(TaskConflict, match="no longer current"):
        await workers.submit_task_decision(*args, [first, second])
    assert await workers.prepare("alice", decision["research"]) is None


async def _stage_artifact_handoff(repo, *, files=1, content=b"\xff\x00immutable", wrong_digest=False, enabled=True, selected=True):
    from hashlib import sha256

    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX
    from deerflow.persistence.run import RunRepository

    workers = CoordinationWorkerRepository(repo._sessions)
    runs = RunRepository(repo._sessions)
    grant = {"id": "grant", "authority": {"source": "auth_disabled"}, "channel": None, "expires_at": await workers.now() + 3600}

    async def admit(turn, run_id):
        assignment, execution, _ = turn
        await runs.create_thread_operation_atomic(
            run_id,
            thread_id=assignment["thread_id"],
            user_id="alice",
            owner_worker_id="gateway",
            lease_expires_at=None,
            idempotency_key=RUN_KEY_PREFIX + execution["id"],
            metadata={RUN_GRANT_METADATA: grant["id"]},
        )
        return execution["id"]

    async def start(turn, run_id):
        execution_id = await admit(turn, run_id)
        assert await runs.start_run(run_id)
        return execution_id

    root, turn = await workers.create_and_prepare("alice", "lead_agent", request_id="plan", objective="Review", initial_grant=grant, coordinator=True, run_settings={"allow_artifact_handoff": enabled})
    plan_id = await start(turn, "planner")
    plan_args = ("alice", root["id"], plan_id, "planner", grant["id"])
    source = {"key": "data", "assistant_id": "lead_agent", "objective": "Produce", "depends_on": []}
    consumer = {"key": "answer", "assistant_id": "lead_agent", "objective": "Analyze", "depends_on": ["data"], "artifact_from": "data"}
    with pytest.raises(TaskConflict):
        await workers.submit_task_decision(*plan_args, [source, {**consumer, "depends_on": []}])
    if not selected:
        consumer.pop("artifact_from")
    ids = await workers.submit_task_decision(*plan_args, [source, consumer])
    await runs.update_status("planner", "success")
    delivery = await start(await workers.prepare("alice", ids["data"]), "producer")
    await runs.update_status("producer", "success")
    digest = sha256(b"wrong" if wrong_digest else content).hexdigest()
    await workers.settle("alice", ids["data"], delivery, "producer", "success", [(f"/mnt/user-data/outputs/data-{index}", digest, content) for index in range(files)])
    return SimpleNamespace(workers=workers, runs=runs, admit=admit, start=start, grant=grant, root=root["id"], child=ids["answer"], delivery=delivery, source=ids["data"], content=content, digest=digest)


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "selected"), [(False, False), (True, False), (True, True)])
async def test_new_coordinator_input_blocks_only_selected_artifact_handoffs(repo, enabled, selected):
    plan = await _stage_artifact_handoff(repo, enabled=enabled, selected=selected)
    await plan.workers.append_input("alice", plan.root, request_id="change", content="One more thing")
    turn = await plan.workers.prepare("alice", plan.child)
    if selected:
        assert turn is None
        assert (await plan.workers.view("alice", plan.child))["execution"]["status"] == "admission_failed"
        return
    assert turn is not None
    assignment, frozen, *_ = await plan.workers.admission("alice", plan.child, turn[1]["id"])
    assert "artifact_handoff" not in assignment
    assert frozen == {"messages": [{"role": "user", "content": "Analyze"}], "collect_result": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(("files", "size"), [(0, 0), (2, 1), (1, 8193)], ids=["missing", "multiple", "oversize"])
async def test_artifact_handoff_requires_one_small_file(repo, files, size):
    plan = await _stage_artifact_handoff(repo, files=files, content=b"x" * size)
    assert await plan.workers.prepare("alice", plan.child) is None
    view = await plan.workers.view("alice", plan.child)
    assert view["task"]["status"] == "failed"
    assert view["execution"]["error"] and view["execution"]["run_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["missing", "wrong-id", "extra-field", "wrong-project"])
async def test_artifact_handoff_rejects_lost_or_substituted_binding(repo, cause):
    from deerflow.persistence.coordination.model import CoordinationExecutionRow, CoordinationTaskRow

    plan = await _stage_artifact_handoff(repo)
    _, execution, _ = await plan.workers.prepare("alice", plan.child)
    async with repo._sessions.begin() as session:
        row = await session.get(CoordinationExecutionRow, execution["id"])
        if cause == "wrong-project":
            (await session.get(CoordinationTaskRow, plan.source)).project_id = "another-project"
        elif cause == "missing":
            row.decision = None
        else:
            field = "artifact_id" if cause == "wrong-id" else "content"
            row.decision = {"artifact_handoff": {**row.decision["artifact_handoff"], field: "substituted"}}
    if cause == "extra-field":
        assert "artifact_handoff" not in (await plan.workers.view("alice", plan.child))["execution"]
    with pytest.raises(TaskConflict):
        await plan.workers.admission("alice", plan.child, execution["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["digest", "stale-plan", "cancel", "revoked", "wrong-project", "wrong-run-key"])
async def test_artifact_handoff_rechecks_the_live_plan_on_read(repo, cause):
    from deerflow.persistence.coordination.model import CoordinationTaskRow
    from deerflow.persistence.run.model import RunRow

    plan = await _stage_artifact_handoff(repo, wrong_digest=cause == "digest")
    workers = plan.workers
    execution_id = await plan.start(await workers.prepare("alice", plan.child), "reader")
    if cause == "stale-plan":
        await workers.append_input("alice", plan.root, request_id="change", content="Make a new plan")
    elif cause == "cancel":
        await workers.request_cancel("alice", plan.root, expected_revision=(await workers.get("alice", plan.root))["revision"])
    elif cause == "revoked":
        await workers.set_grant("alice", plan.root, None)
    elif cause == "wrong-project":
        async with repo._sessions.begin() as session:
            (await session.get(CoordinationTaskRow, plan.source)).project_id = "another-project"
    elif cause == "wrong-run-key":
        async with repo._sessions.begin() as session:
            (await session.get(RunRow, "reader")).idempotency_key = "unrelated"
    with pytest.raises((PermissionError, TaskConflict)):
        await workers.read_prerequisite_artifact("alice", plan.child, execution_id, "reader", plan.grant["id"])
    assert (await workers.view("alice", plan.child))["execution"]["artifact_handoff"]["last_read_execution_id"] is None


@pytest.mark.asyncio
async def test_artifact_handoff_survives_shutdown_before_start_with_queued_input(repo):
    from deerflow.persistence.coordination.workers import WORKER_SHUTDOWN

    plan = await _stage_artifact_handoff(repo)
    workers, child, runs = plan.workers, plan.child, plan.runs
    await workers.append_input("alice", child, request_id="before", content="Cover Q2")
    first = await workers.prepare("alice", child)
    original, *_ = await workers.admission("alice", child, first[1]["id"])
    pending = await plan.admit(first, "pending")
    await workers.append_input("alice", child, request_id="later", content="Use Spanish")
    assert await runs.update_status("pending", "interrupted", stop_reason=WORKER_SHUTDOWN)

    assert await workers.recover_checkpoint("alice", child, pending, "pending", None)
    assert await workers.run_for_input("alice", child, 1) is None
    retry = await workers.prepare("alice", child)
    assignment, frozen, *_ = await workers.admission("alice", child, retry[1]["id"])
    assert assignment["artifact_handoff"] == original["artifact_handoff"]
    assert retry[1]["covered_seq"] == 2
    assert frozen["collect_result"] is True
    assert [message["content"] for message in frozen["messages"]] == ["Analyze", "Cover Q2", "Use Spanish"]

    current = await plan.start(retry, "replacement")
    assert await workers.run_for_input("alice", child, 1) == "replacement"
    assert await workers.run_for_input("alice", child, 2) == "replacement"
    assert await workers.read_prerequisite_artifact("alice", child, current, "replacement", plan.grant["id"]) == plan.content
    assert (await workers.view("alice", child))["execution"]["artifact_handoff"]["last_read_execution_id"] == current
    assert await runs.update_status("replacement", "interrupted", stop_reason=WORKER_SHUTDOWN)
    assert not await workers.recover_checkpoint("alice", child, current, "replacement", None)


@pytest.mark.asyncio
async def test_artifact_handoff_follows_checkpoint_and_clarification_turns(repo):
    plan = await _stage_artifact_handoff(repo)
    workers, child, runs, grant = plan.workers, plan.child, plan.runs, plan.grant
    first = await workers.prepare("alice", child)
    assert first == await workers.prepare("alice", child)
    (artifact,) = await workers.list_artifacts("alice", plan.source, limit=1, offset=0)
    ref = {"source_task_id": plan.source, "source_execution_id": plan.delivery, "artifact_id": artifact["id"], "source_path": artifact["source_path"], "sha256": plan.digest, "size": len(plan.content), "last_read_execution_id": None}

    async def handoff():
        return (await workers.view("alice", child))["execution"]["artifact_handoff"]

    assert await handoff() == ref
    _, graph_input, *_ = await workers.admission("alice", child, first[1]["id"])
    assert graph_input == {"messages": [{"role": "user", "content": "Analyze"}], "collect_result": True}
    original = await plan.start(first, "reader")
    read = workers.read_prerequisite_artifact
    assert await read("alice", child, original, "reader", grant["id"]) == plan.content
    ref["last_read_execution_id"] = original
    assert await workers.recover_checkpoint("alice", child, original, "reader", "checkpoint")
    await runs.update_status("reader", "interrupted")
    second = await workers.prepare("alice", child)
    assert await handoff() == ref
    resumed = await plan.start(second, "resumed")
    await workers.settle("alice", child, resumed, "resumed", "waiting_for_clarification", [])
    await runs.update_status("resumed", "success")
    third = await workers.resume("alice", child, key="reply", value="Check again", clarification=True, expected_execution_id=resumed)
    assert await handoff() == ref
    current = await plan.start(third, "answer")

    args = ("alice", child, current, "answer", grant["id"])
    with pytest.raises(TaskNotFound):
        await read("bob", *args[1:])
    for invalid in [(original, "reader", grant["id"]), (current, "producer", grant["id"]), (current, "answer", "stale")]:
        with pytest.raises((PermissionError, TaskConflict)):
            await read("alice", child, *invalid)
    assert await read(*args) == plan.content
    assert await read(*args) == plan.content
    assert await handoff() == {**ref, "last_read_execution_id": current}
    await workers.set_grant("alice", plan.root, {**grant, "id": "rotated"})
    with pytest.raises(PermissionError):
        await read(*args)
    with pytest.raises(PermissionError):
        await read(*args[:-1], "rotated")
    await workers.settle("alice", child, current, "answer", "waiting_for_input", [], pause_kind="clarification")
    await runs.update_status("answer", "success")
    await workers.append_clarification("alice", child, request_id="reply-again", content="Continue", execution_id=current)
    followup = await workers.prepare("alice", child)
    assert (await workers.view("alice", child))["execution"]["pause_kind"] is None
    assert await handoff() == {**ref, "last_read_execution_id": current}
    grant["id"] = "rotated"
    final = await plan.start(followup, "continued")
    assert await read("alice", child, final, "continued", "rotated") == plan.content
    assert await handoff() == {**ref, "last_read_execution_id": final}


@pytest.mark.asyncio
async def test_coordinator_settles_only_the_current_decision(database, monkeypatch):
    from time import time

    from sqlalchemy import select

    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX, CoordinationWorkerRepository
    from deerflow.persistence.notification_deliveries import NotificationDeliveryRepository
    from deerflow.persistence.notification_deliveries.model import NotificationDeliveryRow
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.user.model import UserRow

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers, runs = CoordinationWorkerRepository(sessions), RunRepository(sessions)
    async with sessions.begin() as session:
        session.add(UserRow(id="alice", email="alice@example.com"))
    origin = dict(provider="feishu", account_id="ou_test", chat_id="oc_test", id="connection", updated_at="version")
    root = await workers.create("alice", request_id="plan", objective="Research", coordinator=True, channel_origin=origin)
    task_id = root["id"]
    grant = {"id": "grant", "authority": {"token_version": 0, "source": "session", "permissions": ["runs:create"]}, "channel": None, "expires_at": time() + 100}

    async def admit(task_id, run_id, *, start_root=False):
        assignment, execution, _ = await workers.prepare("alice", task_id, "lead_agent" if start_root else None, initial_grant=grant if start_root else None)
        await runs.create_thread_operation_atomic(
            run_id,
            thread_id=assignment["thread_id"],
            user_id="alice",
            owner_worker_id="gateway",
            lease_expires_at=None,
            idempotency_key=RUN_KEY_PREFIX + execution["id"],
            metadata={RUN_GRANT_METADATA: grant["id"]},
        )
        return execution["id"]

    async def submit(execution_id, run_id, objective):
        plan = [{"key": "research", "assistant_id": "lead_agent", "objective": objective, "depends_on": []}]
        ids = await workers.submit_task_decision("alice", task_id, execution_id, run_id, grant["id"], plan)
        await runs.update_status(run_id, "success")
        return ids["research"]

    first = await admit(task_id, "plan-1", start_root=True)
    old_child = await submit(first, "plan-1", "Original source")
    old_worker = await admit(old_child, "worker-1")
    await workers.append_input("alice", task_id, request_id="follow-up", content="Use the replacement source")
    assert not await workers.settle("alice", task_id, first, "plan-1", "success", [])
    await runs.update_status("worker-1", "error")
    assert await workers.settle("alice", old_child, old_worker, "worker-1", "error", [])
    assert await workers.settle("alice", task_id, first, "plan-1", "success", [])
    assert (await workers.view("alice", task_id))["execution"]["status"] == "superseded"

    second = await admit(task_id, "plan-2")
    new_child = await submit(second, "plan-2", "Replacement source")
    assert not await workers.settle("alice", task_id, second, "plan-2", "success", [])
    new_worker = await admit(new_child, "worker-2")
    await runs.update_status("worker-2", "success")
    assert await workers.settle("alice", new_child, new_worker, "worker-2", "success", [("report.txt", "hash", b"report")], result_text="New result")
    enqueue = NotificationDeliveryRepository.enqueue_in_session

    async def fail_attachment(self, session, **kwargs):
        if "artifact_id" in kwargs["payload"]:
            raise RuntimeError("outbox write failed")
        return await enqueue(self, session, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(NotificationDeliveryRepository, "enqueue_in_session", fail_attachment)
        with pytest.raises(RuntimeError, match="outbox write failed"):
            await workers.settle("alice", task_id, second, "plan-2", "success", [])
    assert (await workers.get("alice", task_id))["status"] == TaskStatus.RUNNING
    async with sessions() as session:
        assert (await session.scalars(select(NotificationDeliveryRow.id))).all() == []
    assert await workers.settle("alice", task_id, second, "plan-2", "success", [])
    view = await workers.view("alice", task_id)
    assert view["task"]["status"] == TaskStatus.SUCCEEDED
    assert {row["id"]: row["status"] for row in view["children"]} == {old_child: TaskStatus.FAILED, new_child: TaskStatus.SUCCEEDED}

    assert await workers.settle("alice", task_id, second, "plan-2", "success", [])
    async with sessions() as session:
        rows = (await session.scalars(select(NotificationDeliveryRow).order_by(NotificationDeliveryRow.source_key))).all()
        card, file = rows
        assert card.payload_json["results"] == ["New result"]
        assert file.payload_json["worker_task_id"] == new_child
        assert card.payload_json["task_id"] == file.payload_json["task_id"] == task_id


@pytest.mark.asyncio
async def test_worker_admission_is_atomic_with_cancellation_and_replay(database):
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX, CoordinationWorkerRepository
    from deerflow.persistence.run import RunRepository
    from deerflow.runtime.runs.manager import ConflictError

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers = CoordinationWorkerRepository(sessions)
    runs = RunRepository(sessions)
    task = await workers.create("alice", request_id="dispatch", objective="Review")
    await workers.append_input("alice", task["id"], request_id="input:follow-up", content="Check the result")
    first, retry = await asyncio.gather(*(workers.prepare("alice", task["id"], "lead_agent") for _ in range(2)))
    assert first == retry
    worker, execution, project = first
    assert project is None
    kwargs = dict(thread_id=worker["thread_id"], owner_worker_id="gateway", user_id="alice", lease_expires_at=None)
    key = RUN_KEY_PREFIX + execution["id"]
    with pytest.raises(ConflictError):
        await runs.create_thread_operation_atomic("unmanaged", **kwargs, idempotency_key="client-key")
    with pytest.raises(TaskNotFound):
        await workers.view("bob", task["id"])
    with pytest.raises(TaskNotFound):
        await workers.list_artifacts("bob", task["id"], limit=1, offset=0)
    with pytest.raises(TaskNotFound):
        await workers.list_worker_inputs("bob", task["id"], after=0, limit=1)
    (pending,) = await workers.list_worker_inputs("alice", task["id"], after=0, limit=1)
    assert (pending["source"], pending["status"], pending["run_id"]) == ("task_api", "pending", None)
    assert await workers.list_artifacts("alice", task["id"], limit=1, offset=0) == []
    current = await workers.get("alice", task["id"])
    admitted, cancelled = await asyncio.gather(
        runs.create_thread_operation_atomic("native", **kwargs, idempotency_key=key),
        workers.request_cancel("alice", task["id"], expected_revision=current["revision"]),
        return_exceptions=True,
    )
    assert cancelled["status"] == TaskStatus.CANCELLING
    with pytest.raises(TaskConflict, match="different worker"):
        await workers.prepare("alice", task["id"], "other_agent")
    stopped = await workers.cancellations("alice", task["id"])
    (receipt,) = await workers.list_worker_inputs("alice", task["id"], after=0, limit=1)
    if isinstance(admitted, ConflictError):
        assert stopped == [] and await runs.get("native", user_id="alice") is None
        assert (receipt["status"], receipt["run_id"]) == ("not_admitted", None)
    else:
        assert not isinstance(admitted, BaseException) and stopped == [(worker["thread_id"], "native")]
        assert (await workers.view("alice", task["id"]))["execution"]["run_id"] == "native"
        assert (receipt["status"], receipt["run_id"]) == ("admitted", "native")
    with pytest.raises(ConflictError):
        await runs.create_thread_operation_atomic("late", **kwargs, idempotency_key=RUN_KEY_PREFIX + uuid4().hex)


@pytest.mark.asyncio
async def test_worker_restart_replays_frozen_inputs_once_before_new_inputs(repo):
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX, WORKER_SHUTDOWN
    from deerflow.persistence.run import RunRepository

    workers, runs = CoordinationWorkerRepository(repo._sessions), RunRepository(repo._sessions)
    dependency = await workers.create("alice", request_id="research", objective="Research")
    _, research, _ = await workers.prepare("alice", dependency["id"], "lead_agent")
    await workers.settle("alice", dependency["id"], research["id"], None, "success", [], result_text="Findings")
    task = await workers.create("alice", request_id="report", objective="Report", depends_on=[dependency["id"]])
    task_id = task["id"]
    await workers.append_input("alice", task_id, request_id="run-input:source:earlier", content="Cover Q2")
    worker, first, _ = await workers.prepare("alice", task_id, "lead_agent")
    admission = dict(thread_id=worker["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None)
    await runs.create_thread_operation_atomic("pending", **admission, idempotency_key=RUN_KEY_PREFIX + first["id"])
    await workers.append_input("alice", task_id, request_id="later", content="Use Spanish")
    assert await runs.update_status("pending", "interrupted", stop_reason=WORKER_SHUTDOWN)

    recovered = await asyncio.gather(*(workers.recover_checkpoint("alice", task_id, first["id"], "pending", None) for _ in range(2)))
    assert sorted(recovered) == [False, True]
    _, retry, _ = await workers.prepare("alice", task_id)
    assert retry["turn"] == 2 and retry["covered_seq"] == 2
    assert await workers.run_for_input("alice", task_id, 1) is None
    assert [message["content"] for message in retry["frozen_input"]["messages"]] == ["Report", f"Result from prerequisite task {dependency['id']} (Research):\nFindings", "Cover Q2", "Use Spanish"]
    await runs.create_thread_operation_atomic("started", **admission, idempotency_key=RUN_KEY_PREFIX + retry["id"])
    assert await runs.start_run("started")
    assert await runs.update_status("started", "interrupted", stop_reason=WORKER_SHUTDOWN)
    assert not await workers.recover_checkpoint("alice", task_id, retry["id"], "started", None)
    receipts, _, _ = await workers.input_receipts("alice", task_id)
    assert [run_id for _, run_id in receipts] == ["started"]
    assert await workers.run_for_input("alice", task_id, 1) == "started"


@pytest.mark.asyncio
async def test_worker_admission_rechecks_grant_generation_and_session_version(database):
    from time import time

    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX, CoordinationWorkerRepository
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.user.model import UserRow
    from deerflow.runtime.runs.manager import ConflictError

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers, runs = CoordinationWorkerRepository(sessions), RunRepository(sessions)
    async with sessions.begin() as session:
        session.add(UserRow(id="alice", email="alice@example.com"))
    task = await workers.create("alice", request_id="grant", objective="Review")
    grant = {"id": "old", "authority": {"token_version": 0, "source": "session", "permissions": ["runs:create"]}, "channel": None, "expires_at": time() + 100}
    worker, execution, _ = await workers.prepare("alice", task["id"], "lead_agent", initial_grant=grant)
    kwargs = dict(thread_id=worker["thread_id"], user_id="alice", owner_worker_id="worker", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + execution["id"])
    async with sessions.begin() as session:
        (await session.get(UserRow, "alice")).token_version = 1
    with pytest.raises(ConflictError, match="authorization"):
        await runs.create_thread_operation_atomic("stale-session", **kwargs, metadata={RUN_GRANT_METADATA: "old"})
    await workers.set_grant("alice", task["id"], {**grant, "id": "new", "authority": {**grant["authority"], "token_version": 1}})
    with pytest.raises(ConflictError, match="authorization"):
        await runs.create_thread_operation_atomic("stale-grant", **kwargs, metadata={RUN_GRANT_METADATA: "old"})
    await runs.create_thread_operation_atomic("authorized", **kwargs, metadata={RUN_GRANT_METADATA: "new"})
    assert (await workers.view("alice", task["id"]))["execution"]["run_id"] == "authorized"
    await workers.append_input("alice", task["id"], request_id="input:next", content="Check the report")
    await workers.settle("alice", task["id"], execution["id"], "authorized", "success", [])
    _, followup, _ = await workers.prepare("alice", task["id"])
    assert followup["turn"] == 2 and followup["run_id"] is None
    assert await workers.prepare("alice", task["id"], "lead_agent") is None
    assert (await workers.prepare("alice", task["id"]))[1] == followup


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [True, False], ids=["detail", "list"])
async def test_worker_view_keeps_revision_and_execution_in_one_snapshot(repo, database, monkeypatch, detail):
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX
    from deerflow.persistence.run import RunRepository

    engine, dialect, _ = database
    if dialect == "sqlite":
        # Allow the worker to commit while the reader is open, as in the Gateway.
        async with engine.connect() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")

    workers = CoordinationWorkerRepository(repo._sessions)
    task, (worker, execution, _) = await workers.create_and_prepare("alice", "lead_agent", request_id="race", objective="Review", initial_grant=None)
    runs = RunRepository(repo._sessions)
    await runs.create_thread_operation_atomic("run", thread_id=worker["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + execution["id"])
    await runs.update_status("run", "success")
    hydrate = workers._hydrate

    async def settle_before_hydration(*args, **kwargs):
        assert await workers.settle("alice", task["id"], execution["id"], "run", "waiting_for_clarification", [])
        return await hydrate(*args, **kwargs)

    # Commit on a second connection after the task read but before the execution read.
    with monkeypatch.context() as patch:
        patch.setattr(workers, "_hydrate", settle_before_hydration)
        if detail:
            before = await workers.view("alice", task["id"])
        else:
            (before,), total = await workers.list_tasks("alice")
            assert total == 1

    after = await workers.view("alice", task["id"])
    assert (after["task"]["revision"], after["execution"]["status"]) == (task["revision"] + 1, "waiting_for_clarification")
    assert (before["task"]["revision"], before["execution"]["status"]) == (task["revision"], "running")
    assert not before["waiting_for_input"] and after["waiting_for_input"]
    with pytest.raises(TaskConflict, match="revision changed"):
        await workers.request_cancel("alice", task["id"], expected_revision=before["task"]["revision"])


@pytest.mark.asyncio
async def test_create_and_prepare_idempotently_commits_first_turn(repo):
    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX
    from deerflow.persistence.run import RunRepository

    workers, runs = CoordinationWorkerRepository(repo._sessions), RunRepository(repo._sessions)
    grant = {"id": "first-grant", "authority": {"source": "auth_disabled"}, "channel": None, "expires_at": await workers.now() + 3600}
    fields = {"request_id": "atomic-dispatch", "objective": "Review", "parent_run_id": "first-parent"}
    async with asyncio.TaskGroup() as group:
        submissions = [group.create_task(workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **fields)) for _ in range(4)]
    task, initial = submissions[0].result()
    assert all(submission.result() == (task, initial) for submission in submissions)
    worker, execution, project = initial
    task_id = task["id"]
    assert task["status"] == TaskStatus.RUNNING and task["parent_run_id"] == "first-parent"
    assert (execution["turn"], execution["epoch"], execution["covered_seq"], execution["status"], project) == (1, 0, 0, "admitting", None)
    assert execution["frozen_input"] == {"messages": [{"role": "user", "content": "Review"}]}
    assert [row.id for row in await workers.recovery_page("")] == [task_id]

    replay = {**fields, "parent_run_id": "replayed-parent"}
    assert await workers.create_and_prepare("alice", "lead_agent", initial_grant={**grant, "id": "unused"}, **replay) == (task, initial)
    assert (await workers.grant("alice", task_id))["id"] == grant["id"]
    with pytest.raises(TaskConflict, match="different worker"):
        await workers.create_and_prepare("alice", "different", initial_grant=grant, **replay)
    with pytest.raises(TaskConflict, match="different task data"):
        await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **{**replay, "objective": "Different"})

    await runs.create_thread_operation_atomic(
        "admitted",
        thread_id=worker["thread_id"],
        user_id="alice",
        owner_worker_id="gateway",
        lease_expires_at=None,
        idempotency_key=RUN_KEY_PREFIX + execution["id"],
        metadata={RUN_GRANT_METADATA: grant["id"]},
    )
    assert await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **replay) == (task, None)
    assert await workers.create("alice", **replay) == task


@pytest.mark.asyncio
@pytest.mark.parametrize("child", [False, True])
async def test_create_and_prepare_replays_after_project_archive(repo, child):
    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX
    from deerflow.persistence.projects.sql import ProjectNotAssignableError, ProjectRepository
    from deerflow.persistence.run import RunRepository

    workers, runs = CoordinationWorkerRepository(repo._sessions), RunRepository(repo._sessions)
    projects = ProjectRepository(repo._sessions)
    project_id = (await projects.create(name="Region", user_id="alice"))["id"]
    fields = {"request_id": "worker", "objective": "Review", "require_active_project": True}
    if child:
        parent = await repo.create("alice", request_id="root", objective="Parent", project_id=project_id)
        await repo.start("alice", parent["id"], expected_revision=parent["revision"])
        fields["parent_id"] = parent["id"]
    else:
        fields["project_id"] = project_id

    grant = {"id": "grant", "authority": {"source": "auth_disabled"}, "channel": None, "expires_at": await workers.now() + 3600}
    task, (worker, execution, project) = await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **fields)
    assert project == project_id
    await runs.create_thread_operation_atomic(
        "saved-run",
        thread_id=worker["thread_id"],
        user_id="alice",
        owner_worker_id="gateway",
        lease_expires_at=None,
        idempotency_key=RUN_KEY_PREFIX + execution["id"],
        metadata={RUN_GRANT_METADATA: grant["id"]},
    )
    view = await workers.view("alice", task["id"])
    await projects.set_status(project_id, "archived", user_id="alice")

    assert await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **fields) == (task, None)
    assert await workers.view("alice", task["id"]) == view
    assert view["assignment"] == worker
    assert view["execution"]["run_id"] == "saved-run"
    with pytest.raises(ProjectNotAssignableError):
        await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **{**fields, "request_id": "new"})
    with pytest.raises(ProjectNotAssignableError):
        await workers.create_and_prepare("bob", "lead_agent", initial_grant=grant, request_id="worker", objective="Review", project_id=project_id, require_active_project=True)
    with pytest.raises(TaskConflict, match="different worker"):
        await workers.create_and_prepare("alice", "different", initial_grant=grant, **fields)
    with pytest.raises(TaskConflict, match="different task data"):
        await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **{**fields, "objective": "Different"})


@pytest.mark.asyncio
async def test_create_detects_replay_committed_before_project_archive(repo, database, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from deerflow.persistence.coordination.model import CoordinationTaskRow
    from deerflow.persistence.projects.sql import ProjectRepository

    if database[1] == "sqlite":
        pytest.skip("SQLite serializes these writers at BEGIN IMMEDIATE")

    projects = ProjectRepository(repo._sessions)
    project_id = (await projects.create(name="Region", user_id="alice"))["id"]
    fields = {"request_id": "worker", "objective": "Review", "project_id": project_id, "require_active_project": True}
    checked, resume = asyncio.Event(), asyncio.Event()
    scalar = AsyncSession.scalar
    replay = None

    async def pause_at_missing_request(session, statement, *args, **kwargs):
        result = await scalar(session, statement, *args, **kwargs)
        if asyncio.current_task() is replay and not checked.is_set() and statement.column_descriptions[0]["entity"] is CoordinationTaskRow:
            assert result is None
            checked.set()
            await resume.wait()
        return result

    monkeypatch.setattr(AsyncSession, "scalar", pause_at_missing_request)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        replay = group.create_task(repo.create("alice", **fields))
        await checked.wait()
        saved = await repo.create("alice", **fields)
        await projects.set_status(project_id, "archived", user_id="alice")
        resume.set()
    assert replay.result() == saved


@pytest.mark.asyncio
async def test_create_and_prepare_refreshes_task_after_concurrent_cancellation(repo, database, monkeypatch):
    if database[1] == "sqlite":
        pytest.skip("SQLite serializes these writers at BEGIN IMMEDIATE")

    workers = CoordinationWorkerRepository(repo._sessions)
    fields = {"request_id": "existing-task", "objective": "Review"}
    task = await workers.create("alice", **fields)
    grant = {"id": "grant", "authority": {"source": "auth_disabled"}, "channel": None, "expires_at": await workers.now() + 3600}
    fetched, cancelled = asyncio.Event(), asyncio.Event()
    create_locked = workers._create_locked

    async def fetch_before_cancellation(*args, **kwargs):
        row = await create_locked(*args, **kwargs)
        fetched.set()
        await cancelled.wait()
        return row

    monkeypatch.setattr(workers, "_create_locked", fetch_before_cancellation)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        retry = group.create_task(workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, **fields))
        await fetched.wait()
        cancelling = await workers.request_cancel("alice", task["id"], expected_revision=task["revision"])
        cancelled.set()
    assert cancelling["status"] == TaskStatus.CANCELLING
    assert retry.result() == (cancelling, None)
    assert (await workers.view("alice", task["id"]))["assignment"] is None


@pytest.mark.asyncio
async def test_create_and_prepare_rolls_back_if_first_turn_cannot_start(repo):
    from deerflow.persistence.coordination.model import CoordinationTaskRow

    workers = CoordinationWorkerRepository(repo._sessions)
    root = await workers.create("alice", request_id="root", objective="Review")
    grant = {"id": "grant", "authority": {"source": "auth_disabled"}, "channel": None, "expires_at": await workers.now() + 3600}
    with pytest.raises(TaskConflict, match="Parent task has not started"):
        await workers.create_and_prepare("alice", "lead_agent", initial_grant=grant, request_id="child", objective="Test", parent_id=root["id"])
    async with repo._sessions() as session:
        assert list(await session.scalars(select(CoordinationTaskRow.id))) == [root["id"]]
    assert await workers.get("alice", root["id"]) == root


@pytest.mark.asyncio
async def test_worker_grant_expiry_follows_the_database_clock(database, monkeypatch):
    """One Gateway mints a grant and any instance may revalidate it later.

    The deadline is judged against the database clock the instances share, so a
    Gateway whose host clock runs behind must not revive a grant that already
    passed, and one running ahead must not hide a live task from recovery. The
    patched ``time`` is what the pre-fix code read; this module no longer
    imports it, so the assertions hold from the stored deadline alone.
    """
    from deerflow.persistence.clock import db_now
    from deerflow.persistence.coordination import workers as coordination_workers
    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, RUN_KEY_PREFIX, CoordinationWorkerRepository
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.user.model import UserRow
    from deerflow.runtime.runs.manager import ConflictError

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers, runs = CoordinationWorkerRepository(sessions), RunRepository(sessions)
    async with sessions.begin() as session:
        session.add(UserRow(id="alice", email="alice@example.com"))
    async with sessions() as session:
        now = (await session.execute(select(db_now(session.get_bind().dialect.name)))).scalar_one()
    authority = {"token_version": 0, "source": "session", "permissions": ["runs:create"]}
    expired = await workers.create("alice", request_id="expired", objective="Review")
    expired_worker, expired_execution, _ = await workers.prepare("alice", expired["id"], "lead_agent", initial_grant={"id": "expired", "authority": authority, "channel": None, "expires_at": now - 60})
    live = await workers.create("alice", request_id="live", objective="Review")
    await workers.prepare("alice", live["id"], "lead_agent", initial_grant={"id": "live", "authority": authority, "channel": None, "expires_at": now + 3600})

    # Behind by an hour: the old comparison would hand back the expired grant.
    monkeypatch.setattr(coordination_workers, "time", lambda: now - 3600, raising=False)
    assert await workers.grant("alice", expired["id"]) is None
    # Ahead by an hour: the old comparison would drop the live grant.
    monkeypatch.setattr(coordination_workers, "time", lambda: now + 3600, raising=False)
    assert (await workers.grant("alice", live["id"]))["id"] == "live"
    assert [row.id for row in await workers.recovery_page("")] == [live["id"]]
    with pytest.raises(ConflictError, match="authorization"):
        await runs.create_thread_operation_atomic(
            "late",
            thread_id=expired_worker["thread_id"],
            user_id="alice",
            owner_worker_id="worker",
            lease_expires_at=None,
            idempotency_key=RUN_KEY_PREFIX + expired_execution["id"],
            metadata={RUN_GRANT_METADATA: "expired"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("followup", ["before_pause", "after_pause", "answer"])
async def test_legacy_clarification_consumes_the_next_inbox_entry(database, followup):
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX
    from deerflow.persistence.run import RunRepository

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers, runs = CoordinationWorkerRepository(sessions), RunRepository(sessions)
    task = await workers.create("alice", request_id="pause", objective="Clarify the objective")
    task_id = task["id"]
    assignment, first, _ = await workers.prepare("alice", task_id, "lead_agent")
    await runs.create_thread_operation_atomic("first", thread_id=assignment["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + first["id"])
    await runs.update_status("first", "success")

    if followup == "before_pause":
        await workers.append_input("alice", task_id, request_id="input:followup", content="Use the draft")
    assert await workers.settle("alice", task_id, first["id"], "first", "waiting_for_input", [], result_text="Which version?", pause_kind="clarification")
    view = await workers.view("alice", task_id)
    assert view["task"]["status"] == TaskStatus.RUNNING
    if followup == "before_pause":
        assert view["execution"]["status"] == "superseded"
    else:
        assert view["execution"]["pause_kind"] == "clarification" and view["waiting_for_input"]
        with pytest.raises(TaskConflict, match="no pending interrupt"):
            await workers.resume("alice", task_id, key="invalid", value="Use the draft")
        if followup == "after_pause":
            await workers.append_input("alice", task_id, request_id="input:followup", content="Use the draft")
        else:
            reply = dict(request_id="resume:reply", content="Use the draft", execution_id=first["id"])
            receipt = await workers.append_clarification("alice", task_id, **reply)
            assert await workers.append_clarification("alice", task_id, **reply) == receipt
        with pytest.raises(TaskConflict, match="queued input"):
            await workers.append_clarification("alice", task_id, request_id="resume:other", content="Use the final", execution_id=first["id"])

    _, second, _ = await workers.prepare("alice", task_id)
    assert second["turn"] == 2 and second["covered_seq"] == 1
    assert second["frozen_input"] == {"messages": [{"role": "user", "content": "Use the draft"}]}


@pytest.mark.asyncio
async def test_task_list_is_project_scoped_and_hydrates_without_artifact_bytes(database):
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX
    from deerflow.persistence.projects.sql import ProjectRepository
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.thread_meta.sql import ThreadMetaRepository

    engine, dialect, schema = database
    await bootstrap.bootstrap_schema(engine, backend=dialect, postgres_schema=schema)
    sessions = async_sessionmaker(engine)
    workers, runs, threads = CoordinationWorkerRepository(sessions), RunRepository(sessions), ThreadMetaRepository(sessions)
    project = await ProjectRepository(sessions).create(name="Research", user_id="alice")
    project_id = project["id"]
    target = await workers.create("alice", request_id="target", objective="Summarize", project_id=project_id)
    unassigned = await workers.create("alice", request_id="untagged", objective="Unassigned")
    await workers.create("bob", request_id="foreign", objective="Hidden")
    task_id = target["id"]
    assignment, execution, _ = await workers.prepare("alice", task_id, "lead_agent")
    await threads.create(assignment["thread_id"], project_id=project_id, user_id="alice")
    await threads.create("coord-worker-user-chosen", project_id=project_id, user_id="alice")
    await runs.create_thread_operation_atomic("target", thread_id=assignment["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + execution["id"])
    await runs.update_status("target", "success")
    result = "Result " * 150
    assert await workers.settle("alice", task_id, execution["id"], "target", "success", [("report.txt", "digest", b"report")], result_text=result)

    queries = []

    def capture(_conn, _cursor, statement, *_args):
        queries.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        items, total = await workers.list_tasks("alice", limit=2)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert total == 2
    # One transaction setup statement, then the same five data reads.
    assert len(queries) == 6
    assert all(sql.startswith("SELECT") for sql in queries[1:])
    assert all("coord_artifacts.content" not in sql and "coord_executions.frozen_input" not in sql and "coord_executions.resume_key" not in sql for sql in queries)
    assert [item["task"]["id"] for item in items] == [task_id, unassigned["id"]]
    assert items[0]["result_summary"] == result[:600] and items[0]["artifact_count"] == 1
    assert items[0]["task"]["updated_at"].endswith("+00:00")
    assert (await workers.view("alice", task_id))["result_summary"] == result
    assert (await workers.list_tasks("alice", project_id=project_id, status=TaskStatus.SUCCEEDED))[1] == 1
    assert (await workers.list_tasks("alice", project_id=project_id, offset=1)) == ([], 1)
    assert (await workers.list_tasks("alice", project_id=None))[0][0]["task"]["id"] == unassigned["id"]
    ordinary = await threads.search(project_id=project_id, exclude_managed_workers=True, user_id="alice", limit=1)
    assert [thread["thread_id"] for thread in ordinary] == ["coord-worker-user-chosen"]
    assert await threads.get(assignment["thread_id"], user_id="alice") is not None


@pytest.mark.asyncio
async def test_parent_delete_fences_new_worker_turns_but_allows_replay(repo):
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX
    from deerflow.persistence.run import RunRepository
    from deerflow.runtime import RunManager, ThreadOperationKind
    from deerflow.runtime.runs.manager import ConflictError

    workers = CoordinationWorkerRepository(repo._sessions)
    runs = RunRepository(repo._sessions)
    manager = RunManager(store=runs)
    fields = dict(request_id="worker", objective="Review", parent_thread_id="parent")
    task = await workers.create("alice", **fields)
    queued = await workers.create("alice", **{**fields, "request_id": "queued"})
    waiting = await workers.create("alice", **{**fields, "request_id": "waiting"})
    task_id = task["id"]
    assignment, first, _ = await workers.prepare("alice", task_id, "lead_agent")
    await runs.create_thread_operation_atomic("first", thread_id=assignment["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + first["id"])
    await runs.update_status("first", "success")
    assert await workers.settle("alice", task_id, first["id"], "first", "waiting_for_input", [], pause_kind="clarification")
    reply = dict(request_id="resume:reply", content="Use the draft", execution_id=first["id"], interrupt_id="question")
    worker, turn, _ = await workers.prepare("alice", waiting["id"], "lead_agent")
    admission = dict(thread_id=worker["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + turn["id"])
    try:
        async with manager.reserve_thread_operation("parent", kind=ThreadOperationKind.delete, user_id="alice"):
            assert await workers.create("alice", **fields) == await workers.get("alice", task_id)
            with pytest.raises(TaskConflict, match="being deleted"):
                await workers.append_clarification("alice", task_id, **reply)
            with pytest.raises(TaskConflict, match="being deleted"):
                await workers.prepare("alice", queued["id"], "lead_agent")
            with pytest.raises(ConflictError, match="being deleted"):
                await runs.create_thread_operation_atomic("late", **admission)
        assert await workers.list_inputs("alice", task_id) == []
        assert await runs.get("late", user_id="alice") is None
        await workers.prepare("alice", queued["id"], "lead_agent")
        await runs.create_thread_operation_atomic("later", **admission)
        receipt = await workers.append_clarification("alice", task_id, **reply)
        async with manager.reserve_thread_operation("parent", kind=ThreadOperationKind.delete, user_id="alice"):
            assert await workers.append_clarification("alice", task_id, **reply) == receipt
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_worker_reopens_with_new_inputs_and_retains_its_thread(repo):
    workers = CoordinationWorkerRepository(repo._sessions)
    first = await workers.create("alice", request_id="first", objective="Original request", parent_thread_id="parent", parent_run_id="run", title="Worker", wakeup_state={"thread_incarnation": "fixture"})
    await workers.create("alice", request_id="second", objective="Other request", parent_thread_id="other")
    tasks, total = await workers.list_tasks("alice", parent_thread_id="parent")
    assert total == 1 and tasks[0]["task"] == first
    assert "wakeup_state" not in first
    assignment, initial, _ = await workers.prepare("alice", first["id"], "lead_agent")
    await workers.settle("alice", first["id"], initial["id"], None, "admission_failed", [])
    final = await workers.get("alice", first["id"])
    assert final["status"] == TaskStatus.FAILED
    assert await workers.wakeup_event("alice", first["id"], f"{initial['id']}:failed")
    with pytest.raises(TaskConflict, match="closed"):
        await workers.append_input("alice", first["id"], request_id="revision", content="Revise")
    receipt = await workers.append_input("alice", first["id"], request_id="revision", content="Revise", allow_reopen=True)
    assert await workers.append_input("alice", first["id"], request_id="revision", content="Revise", allow_reopen=True) == receipt
    reopened = await workers.get("alice", first["id"])
    assert reopened["revision"] == final["revision"] + 1
    assert reopened["result_ref"] is None
    worker, execution, _ = await workers.prepare("alice", first["id"])
    assert worker == assignment
    assert execution["turn"] == 2 and execution["epoch"] == initial["epoch"]
    assert execution["frozen_input"] == {"messages": [{"role": "user", "content": "Original request"}, {"role": "user", "content": "Revise"}]}
    await workers.settle("alice", first["id"], execution["id"], None, "admission_failed", [])
    await workers.append_input("alice", first["id"], request_id="again", content="Again", allow_reopen=True)
    _, third, _ = await workers.prepare("alice", first["id"])
    assert [message["content"] for message in third["frozen_input"]["messages"]] == ["Original request", "Revise", "Again"]
    reopened = await workers.get("alice", first["id"])
    cancelling = await workers.request_cancel("alice", first["id"], expected_revision=reopened["revision"])
    await workers.confirm_cancel("alice", first["id"], execution_epoch=cancelling["execution_epoch"])
    assert await workers.wakeup_event("alice", first["id"], f"{initial['id']}:failed") is None
    with pytest.raises(TaskConflict, match="closed"):
        await workers.append_input("alice", first["id"], request_id="late", content="Late", allow_reopen=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "parent_advanced"),
    [("crash", False), ("crash", True), ("shutdown", False), ("shutdown", True), ("cancel", False), ("shutdown-with-cancel", False), ("remote-cancel", False)],
)
async def test_wakeup_attempt_is_fenced_through_admission_and_start(repo, outcome, parent_advanced):
    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.persistence.coordination.workers import WAKEUP_PARENT_RUN_METADATA, WORKER_SHUTDOWN, wakeup_run_key
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.thread_meta.sql import ThreadMetaRepository
    from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY, make_origin
    from deerflow.runtime.runs.manager import CancelOutcome, ConflictError, RunManager
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    workers = CoordinationWorkerRepository(repo._sessions)
    runs = RunRepository(repo._sessions)
    thread = await ThreadMetaRepository(repo._sessions).create("parent", user_id="alice")
    task = await workers.create("alice", request_id="worker", objective="Review", parent_thread_id="parent", wakeup_state={"thread_incarnation": thread["incarnation"]})
    task_id = task["id"]
    _, execution, _ = await workers.prepare("alice", task_id, "lead_agent")
    await workers.settle("alice", task_id, execution["id"], None, "success", [])
    event_key = f"{execution['id']}:completed"

    async def admit(run_id, attempt, parent_run_id):
        return await runs.create_thread_operation_atomic(
            run_id,
            thread_id="parent",
            user_id="alice",
            owner_worker_id="gateway",
            lease_expires_at=None,
            metadata={DEERFLOW_ORIGIN_KEY: make_origin("coordination_wakeup"), WAKEUP_PARENT_RUN_METADATA: parent_run_id},
            idempotency_key=wakeup_run_key(task_id, event_key, attempt),
        )

    assert await workers.reconcile_wakeup("alice", task_id, event_key) == 0
    await admit("first", 0, None)
    await workers.suppress_wakeup("alice", task_id, event_key, 0)
    assert await workers.wakeup_page("")
    assert await workers.reconcile_wakeup("alice", task_id, event_key) is None
    if outcome == "crash":
        assert await runs.update_status("first", "error", error="Failed to attach run worker")
    elif outcome == "cancel":
        assert await runs.update_status("first", "interrupted")
    elif outcome == "remote-cancel":
        manager = RunManager(store=runs, run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            assert await manager.cancel("first") == CancelOutcome.taken_over
        finally:
            reset_current_user(token)
    else:
        if outcome == "shutdown-with-cancel":
            # A peer can persist cancellation before the owner observes it.
            assert await runs.request_cancel("first", action="interrupt") == "interrupt"
        assert await runs.update_status("first", "interrupted", stop_reason=WORKER_SHUTDOWN)

    if outcome in ("cancel", "shutdown-with-cancel", "remote-cancel"):
        with pytest.raises(ConflictError, match="already has a run"):
            await admit("retry", 1, "first")
        assert await workers.reconcile_wakeup("alice", task_id, event_key) is None
        assert await workers.wakeup_page("") == []
        return

    assert await workers.reconcile_wakeup("alice", task_id, event_key) == 1

    if parent_advanced:
        await runs.create_thread_operation_atomic("new-parent", thread_id="parent", user_id="alice", owner_worker_id="gateway", lease_expires_at=None)
        assert await runs.start_run("new-parent")
        assert await runs.update_status("new-parent", "success")
        for expected in ("first", "new-parent"):
            with pytest.raises(ConflictError):
                await admit("stale", 1, expected)
        assert await workers.reconcile_wakeup("alice", task_id, event_key) is None
    else:
        with pytest.raises(ConflictError, match="attempt changed"):
            await admit("wrong-attempt", 2, "first")
        await admit("retry", 1, "first")
        assert await runs.start_run("retry")
        if outcome == "shutdown":
            assert await runs.update_status("retry", "interrupted", stop_reason=WORKER_SHUTDOWN)
        else:
            assert await runs.update_status("retry", "error", error="Stopped after starting")
        assert await workers.reconcile_wakeup("alice", task_id, event_key) is None
    assert await workers.wakeup_page("") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reopen", "replace_parent", "answer", "rejected_answer", "cancel"])
async def test_wakeup_start_retires_obsolete_update(repo, change):
    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.persistence.coordination.workers import RUN_KEY_PREFIX, WAKEUP_PARENT_RUN_METADATA, wakeup_run_key
    from deerflow.persistence.run import RunRepository
    from deerflow.persistence.thread_meta.sql import ThreadMetaRepository
    from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY, make_origin
    from deerflow.runtime.runs.manager import RunManager, RunStartOutcome

    workers = CoordinationWorkerRepository(repo._sessions)
    runs = RunRepository(repo._sessions)
    threads = ThreadMetaRepository(repo._sessions)
    thread = await threads.create("parent", user_id="alice")
    task = await workers.create("alice", request_id="worker", objective="Review", parent_thread_id="parent", wakeup_state={"thread_incarnation": thread["incarnation"]})
    task_id = task["id"]
    assignment, execution, _ = await workers.prepare("alice", task_id, "lead_agent")
    paused = change in ("answer", "rejected_answer", "cancel")
    status = "waiting_for_input" if paused else "success"
    await runs.create_thread_operation_atomic("worker", thread_id=assignment["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + execution["id"])
    assert await runs.update_status("worker", status)
    await workers.settle("alice", task_id, execution["id"], "worker", status, [])
    event_key = execution["id"] + (":waiting_for_input" if paused else ":completed")
    manager = RunManager(store=runs, run_ownership_config=RunOwnershipConfig(heartbeat_enabled=True))
    try:
        pending = await manager.create_or_reject("parent", user_id="alice", metadata={DEERFLOW_ORIGIN_KEY: make_origin("coordination_wakeup")}, idempotency_key=wakeup_run_key(task_id, event_key, 0))
        if change == "reopen":
            await workers.append_input("alice", task_id, request_id="more", content="More", allow_reopen=True)
        elif change == "replace_parent":
            await threads.delete("parent", user_id="alice")
            await threads.create("parent", user_id="alice")
        elif change in ("answer", "rejected_answer"):
            _, reply, _ = await workers.resume("alice", task_id, key="answer", value="Yes")
            if change == "answer":
                await runs.create_thread_operation_atomic("reply", thread_id=assignment["thread_id"], user_id="alice", owner_worker_id="gateway", lease_expires_at=None, idempotency_key=RUN_KEY_PREFIX + reply["id"])
        else:
            current = await workers.get("alice", task_id)
            await workers.request_cancel("alice", task_id, expected_revision=current["revision"])
        assert await manager.try_start(pending.run_id) == RunStartOutcome.cancelled
        stored = await runs.get(pending.run_id, user_id="alice")
        assert stored["status"] == pending.status == "interrupted"
        assert await manager.persist_current_status(pending.run_id)
        assert not pending.ownership_lost
        if change == "rejected_answer":
            assert await workers.reconcile_wakeup("alice", task_id, event_key) is None
            assert await workers.abort_unadmitted_resume("alice", task_id, reply["id"])
            assert await workers.reconcile_wakeup("alice", task_id, event_key) == 1
            metadata = {DEERFLOW_ORIGIN_KEY: make_origin("coordination_wakeup"), WAKEUP_PARENT_RUN_METADATA: pending.run_id}
            retry = await manager.create_or_reject("parent", user_id="alice", metadata=metadata, idempotency_key=wakeup_run_key(task_id, event_key, 1))
            assert await manager.try_start(retry.run_id) == RunStartOutcome.started
        assert await workers.wakeup_page("") == []
        assert await workers.reconcile_wakeup("alice", task_id, event_key) is None
        assert await runs.start_run(pending.run_id) is False
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "status"), [("completed", "success"), ("failed", "error")])
async def test_stale_terminal_wakeup_is_rejected_at_read_and_admission(repo, kind, status):
    from deerflow.persistence.coordination.model import CoordinationTaskRow
    from deerflow.persistence.coordination.workers import WAKEUP_KEY_PREFIX, bind_admitted_wakeup
    from deerflow.runtime.runs.manager import ConflictError

    workers = CoordinationWorkerRepository(repo._sessions)
    task = await workers.create("alice", request_id="worker", objective="First", parent_thread_id="parent", wakeup_state={"thread_incarnation": "fixture"})
    task_id = task["id"]
    _, first, _ = await workers.prepare("alice", task_id, "lead_agent")
    await workers.settle("alice", task_id, first["id"], None, status, [])
    stale_key = f"{first['id']}:{kind}"
    assert await workers.wakeup_event("alice", task_id, stale_key) is not None
    await workers.append_input("alice", task_id, request_id="reopen", content="Second", allow_reopen=True)
    _, second, _ = await workers.prepare("alice", task_id, "lead_agent")
    await workers.settle("alice", task_id, second["id"], None, status, [])

    async with workers._write() as session:
        row = await session.get(CoordinationTaskRow, task_id)
        state = row.wakeup_state
        row.wakeup_state = {**state, "events": {**state["events"], stale_key: row.execution_epoch}}

    assert await workers.wakeup_event("alice", task_id, stale_key) is None
    assert await workers.wakeup_event("alice", task_id, f"{second['id']}:{kind}") is not None
    async with workers._write() as session:
        with pytest.raises(ConflictError, match="Background task update is no longer current"):
            await bind_admitted_wakeup(session, "parent", "alice", f"{WAKEUP_KEY_PREFIX}{task_id}:{stale_key}", "stale-run")
