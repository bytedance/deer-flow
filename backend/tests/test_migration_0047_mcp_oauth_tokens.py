"""Migration 0047: the shared, encrypted ``mcp_oauth_tokens`` table, following the Skill host schema."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.base import Base
from deerflow.persistence.mcp_oauth_tokens import McpOAuthTokenRow
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args

REVISION = "0047_mcp_oauth_tokens"
HEAD = "0074_subagent_checkpoint_writers"
RUN_FINAL_OUTPUT_REVISION = "0073_run_final_output"
CRON_CURSOR_REVISION = "0072_scheduled_cron_cursor"
BATCH_CLAIM_ORDER_REVISION = "0071_batch_claim_order_index"
GROUP_SHARED_AGENTS_REVISION = "0070_group_shared_agents"
BATCH_RECOVERY_REVISION = "0069_batch_recovery"
COORDINATION_PARENT_THREAD_REVISION = "0068_coordination_parent_thread"
PROVIDER_BACKOFF_REVISION = "0067_batch_item_provider_backoff"
COORD_TASK_LIST_INDEX_REVISION = "0066_coord_task_list_index"
BATCH_ITEM_RETRY_REVISION = "0065_batch_item_retry_generation"
COORDINATION_CHANNEL_ORIGIN_REVISION = "0064_coordination_channel_origin"
SCHEDULED_TASK_SUBAGENTS_REVISION = "0063_scheduled_task_subagents"
MCP_AGENT_GRANTS_REVISION = "0062_mcp_agent_grants"
COORDINATOR_REVISION = "0061_coordination_coordinator"
COORDINATION_RUN_SETTINGS_REVISION = "0060_coordination_run_settings"
COORDINATION_GRANTS_REVISION = "0059_coordination_grants"
BROWSER_OAUTH_REVISION = "0058_mcp_browser_oauth"
PREVIOUS = "0046_skill_mutations"
TABLE = "mcp_oauth_tokens"
COLUMNS = {
    "scope",
    "owner_user_id",
    "server_key",
    "config_fingerprint",
    "access_token_enc",
    "token_request_fingerprint",
    "token_type",
    "access_expires_at",
    "refresh_token_enc",
    "version",
    "refresh_lease_owner",
    "refresh_lease_until",
    "rotated_at",
    "updated_at",
}
NULLABLE = {"access_token_enc", "token_request_fingerprint", "token_type", "access_expires_at", "refresh_token_enc", "refresh_lease_owner", "refresh_lease_until", "rotated_at"}
pytestmark = pytest.mark.asyncio


async def test_0047_remains_in_the_single_migration_chain(monkeypatch):
    script = ScriptDirectory(str(bootstrap._MIGRATIONS_DIR))
    assert script.get_heads() == [HEAD]
    assert script.get_current_head() == HEAD
    monkeypatch.setattr(bootstrap, "_HEAD_REVISION", None)
    assert bootstrap._get_head_revision() == HEAD
    assert script.get_revision(HEAD).down_revision == RUN_FINAL_OUTPUT_REVISION
    assert script.get_revision(RUN_FINAL_OUTPUT_REVISION).down_revision == CRON_CURSOR_REVISION
    assert script.get_revision(CRON_CURSOR_REVISION).down_revision == BATCH_CLAIM_ORDER_REVISION
    assert script.get_revision(BATCH_CLAIM_ORDER_REVISION).down_revision == GROUP_SHARED_AGENTS_REVISION
    assert script.get_revision(GROUP_SHARED_AGENTS_REVISION).down_revision == BATCH_RECOVERY_REVISION
    assert script.get_revision(BATCH_RECOVERY_REVISION).down_revision == COORDINATION_PARENT_THREAD_REVISION
    assert script.get_revision(COORDINATION_PARENT_THREAD_REVISION).down_revision == PROVIDER_BACKOFF_REVISION
    assert script.get_revision(PROVIDER_BACKOFF_REVISION).down_revision == COORD_TASK_LIST_INDEX_REVISION
    assert script.get_revision(COORD_TASK_LIST_INDEX_REVISION).down_revision == BATCH_ITEM_RETRY_REVISION
    assert script.get_revision(BATCH_ITEM_RETRY_REVISION).down_revision == COORDINATION_CHANNEL_ORIGIN_REVISION
    assert script.get_revision(COORDINATION_CHANNEL_ORIGIN_REVISION).down_revision == SCHEDULED_TASK_SUBAGENTS_REVISION
    assert script.get_revision(SCHEDULED_TASK_SUBAGENTS_REVISION).down_revision == MCP_AGENT_GRANTS_REVISION
    assert script.get_revision(MCP_AGENT_GRANTS_REVISION).down_revision == COORDINATOR_REVISION
    assert script.get_revision(COORDINATOR_REVISION).down_revision == COORDINATION_RUN_SETTINGS_REVISION
    assert script.get_revision(COORDINATION_RUN_SETTINGS_REVISION).down_revision == COORDINATION_GRANTS_REVISION
    assert script.get_revision(COORDINATION_GRANTS_REVISION).down_revision == BROWSER_OAUTH_REVISION
    assert script.get_revision(BROWSER_OAUTH_REVISION).down_revision == "0057_coordination_workers"
    assert script.get_revision("0057_coordination_workers").down_revision == "0056_coordination_task_state"
    assert script.get_revision("0056_coordination_task_state").down_revision == "0055_thread_shares"
    assert script.get_revision("0055_thread_shares").down_revision == "0054_project_memory"
    assert script.get_revision("0054_project_memory").down_revision == "0053_tool_approvals"
    assert script.get_revision("0053_tool_approvals").down_revision == "0052_batch_continuation"
    assert script.get_revision("0052_batch_continuation").down_revision == "0051_merge_run_inputs_fencing"
    assert set(script.get_revision("0051_merge_run_inputs_fencing").down_revision) == {"0049_run_inputs", "0050_history_seed_authority"}
    assert script.get_revision("0050_history_seed_authority").down_revision == "0049_run_producer_fencing"
    assert script.get_revision("0049_run_producer_fencing").down_revision == "0048_extension_execution_leases"
    assert script.get_revision("0049_run_inputs").down_revision == "0048_extension_execution_leases"
    assert script.get_revision("0048_extension_execution_leases").down_revision == REVISION
    assert script.get_revision(REVISION).down_revision == PREVIOUS
    assert script.get_revision(PREVIOUS).down_revision == "0045_completed_run_evidence"
    # alembic_version.version_num is VARCHAR(32).
    assert len(REVISION) <= 32


def _engine(tmp_path, backend):
    if backend == "sqlite":
        return create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}"), None
    uri = os.environ.get("TEST_POSTGRES_URI")
    if not uri:
        pytest.skip("requires TEST_POSTGRES_URI (real Postgres migration 0047)")
    schema = f"mcp_oauth_tokens_{uuid.uuid4().hex}"
    return create_async_engine(asyncpg_test_url(uri), connect_args=build_asyncpg_connect_args(schema)), schema


async def _shape(engine) -> dict:
    async with engine.connect() as conn:

        def read(sync):
            inspector = sa.inspect(sync)
            tables = set(inspector.get_table_names())
            if TABLE not in tables:
                return {"tables": tables}
            return {
                "tables": tables,
                "columns": {col["name"]: col for col in inspector.get_columns(TABLE)},
                "pk": inspector.get_pk_constraint(TABLE),
            }

        return await conn.run_sync(read)


async def _orm_diff(engine) -> list:
    """Alembic's own drift check, restricted to the table this revision owns."""

    def only_oauth_tokens(obj, name, type_, reflected, compare_to):
        if type_ == "table":
            return name in {TABLE, "mcp_oauth_attempts"}
        return getattr(getattr(obj, "table", None), "name", TABLE) in {TABLE, "mcp_oauth_attempts"}

    async with engine.connect() as conn:

        def diff(sync):
            context = MigrationContext.configure(sync, opts={"include_object": only_oauth_tokens, "compare_type": True, "compare_server_default": True})
            return compare_metadata(context, Base.metadata)

        return await conn.run_sync(diff)


async def _drop_schema(engine, schema):
    if schema:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


def _row(**overrides) -> dict:
    values = {"scope": "deployment", "owner_user_id": "", "server_key": "reports", "config_fingerprint": "f" * 64, "version": 0, "updated_at": 1_700_000_000.0}
    values.update(overrides)
    return values


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_0047_creates_the_table_matching_the_orm_and_downgrades_cleanly(tmp_path, backend):
    engine, schema = _engine(tmp_path, backend)
    cfg = bootstrap._get_alembic_config(engine, postgres_schema=schema or "")
    try:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await asyncio.to_thread(command.upgrade, cfg, PREVIOUS)
        assert TABLE not in (await _shape(engine))["tables"]

        await asyncio.to_thread(command.upgrade, cfg, REVISION)
        shape = await _shape(engine)
        assert set(shape["columns"]) == COLUMNS
        assert shape["pk"]["constrained_columns"] == ["scope", "owner_user_id", "server_key"]
        assert shape["pk"]["name"] in ("pk_mcp_oauth_tokens", None)  # SQLite does not report constraint names
        # Token columns are empty while the first refresh is claimed; the key never is.
        assert {name for name, column in shape["columns"].items() if column["nullable"]} == NULLABLE
        async with engine.begin() as conn:
            table = await conn.run_sync(lambda sync: sa.Table(TABLE, sa.MetaData(), autoload_with=sync))
            await conn.execute(sa.insert(table).values(**_row()))
            # A personal connection may reuse a deployment server's name.
            await conn.execute(sa.insert(table).values(**_row(scope="personal", owner_user_id="user-1")))
        with pytest.raises(sa.exc.IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(sa.insert(table).values(**_row(version=3)))

        await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
        assert TABLE not in (await _shape(engine))["tables"]
        await asyncio.to_thread(command.upgrade, cfg, REVISION)
        assert TABLE in (await _shape(engine))["tables"]
    finally:
        await _drop_schema(engine, schema)
        await engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_0047_completes_after_create_all_and_downgrades_after_a_manual_drop(tmp_path, backend):
    """The table already exists (an interrupted earlier attempt): upgrade still lands, and vice versa."""
    engine, schema = _engine(tmp_path, backend)
    cfg = bootstrap._get_alembic_config(engine, postgres_schema=schema or "")
    try:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await asyncio.to_thread(command.upgrade, cfg, PREVIOUS)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[McpOAuthTokenRow.__table__])

        await asyncio.to_thread(command.upgrade, cfg, REVISION)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == REVISION

        async with engine.begin() as conn:
            await conn.execute(sa.text(f"DROP TABLE {TABLE}"))
        await asyncio.to_thread(command.downgrade, cfg, PREVIOUS)
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == PREVIOUS
    finally:
        await _drop_schema(engine, schema)
        await engine.dispose()


async def test_bootstrap_provisions_the_table_on_an_empty_database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bootstrap.db'}")
    try:
        await bootstrap.bootstrap_schema(engine, backend="sqlite")
        await bootstrap.bootstrap_schema(engine, backend="sqlite")
        assert set((await _shape(engine))["columns"]) == COLUMNS | {"grant_epoch", "grant_context"}
        assert "mcp_oauth_attempts" in (await _shape(engine))["tables"]
        async with engine.connect() as conn:
            assert (await conn.execute(sa.text("SELECT version_num FROM alembic_version"))).scalar_one() == bootstrap._get_head_revision()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_browser_oauth_migration_preserves_legacy_tokens_and_drops_delegated_grants_on_downgrade(tmp_path, backend):
    engine, schema = _engine(tmp_path, backend)
    cfg = bootstrap._get_alembic_config(engine, postgres_schema=schema or "")
    try:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await asyncio.to_thread(command.upgrade, cfg, "0057_coordination_workers")
        async with engine.begin() as conn:
            table = await conn.run_sync(lambda sync: sa.Table(TABLE, sa.MetaData(), autoload_with=sync))
            await conn.execute(sa.insert(table).values(**_row(refresh_token_enc="legacy ciphertext")))
        await asyncio.to_thread(command.upgrade, cfg, BROWSER_OAUTH_REVISION)
        assert await _orm_diff(engine) == []
        async with engine.begin() as conn:
            assert (await conn.execute(sa.select(McpOAuthTokenRow.grant_epoch))).scalar_one() is None
            await conn.execute(sa.insert(McpOAuthTokenRow).values(**_row(scope="delegated", owner_user_id="alice", grant_epoch=1)))
        await asyncio.to_thread(command.downgrade, cfg, "0057_coordination_workers")
        shape = await _shape(engine)
        assert set(shape["columns"]) == COLUMNS
        assert "mcp_oauth_attempts" not in shape["tables"]
        async with engine.begin() as conn:
            table = await conn.run_sync(lambda sync: sa.Table(TABLE, sa.MetaData(), autoload_with=sync))
            assert (await conn.execute(sa.select(table.c.scope, table.c.refresh_token_enc))).one() == ("deployment", "legacy ciphertext")
    finally:
        await _drop_schema(engine, schema)
        await engine.dispose()
