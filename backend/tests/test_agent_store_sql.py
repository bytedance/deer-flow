"""SqlAgentStore — the db agent-storage backend.

Exercises the synchronous SQL store against a real sqlite file: CRUD, the
config-document round trip (name excluded from the JSON, restored on read),
per-user isolation, the UNIQUE(user_id, name) conflict, and the change-token
signature the GitHub registry keys its cache off.
"""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest import mock

import pytest
from sqlalchemy import create_engine, event, func, make_url, select, text
from sqlalchemy.exc import OperationalError

import deerflow.persistence.agents.model as agent_model
from deerflow.config.agents_config import AgentConfig, list_agent_definitions, list_custom_agents, load_agent_config, load_agent_definition, load_agent_soul, shared_agent_owner
from deerflow.persistence.agents.base import AgentExistsError, AgentShare, AgentShareConflictError
from deerflow.persistence.agents.model import AgentRow, AgentShareRow
from deerflow.persistence.agents.sql import SqlAgentStore
from deerflow.persistence.base import Base
from deerflow.persistence.postgres_schema import dsn_with_search_path
from deerflow.persistence.user.model import UserGroupRow, UserRow


@pytest.fixture()
def store(tmp_path):
    # Unique file per test → the store's per-URL engine cache never collides.
    url = f"sqlite:///{tmp_path}/agents.db"
    create_engine(url)  # touch the file
    engine = create_engine(url)
    Base.metadata.create_all(engine, tables=[AgentRow.__table__])
    engine.dispose()
    return SqlAgentStore(url)


@pytest.fixture
def postgres_store():
    uri = os.environ.get("TEST_POSTGRES_URI")
    if not uri:
        pytest.skip("requires TEST_POSTGRES_URI")
    schema = f"agent_store_{uuid.uuid4().hex}"
    admin = create_engine(make_url(uri).set(drivername="postgresql+psycopg"))
    url = make_url(dsn_with_search_path(uri, schema)).set(drivername="postgresql+psycopg")
    store = SqlAgentStore(url.render_as_string(hide_password=False))
    engine = store._Session.kw["bind"]
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        AgentRow.__table__.create(engine)
        yield store
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.mark.parametrize("store_fixture", ["store", "postgres_store"], ids=["sqlite", "postgres"])
def test_update_transform_holds_database_write_lock(request, store_fixture):
    store = request.getfixturevalue(store_fixture)
    store.create("bounded", {"subagent_policy": {"max_concurrent": 4, "max_total": 10}}, "soul", user_id="u1")

    def probe_peer_write():
        with store._Session() as peer:
            if peer.get_bind().dialect.name == "sqlite":
                peer.execute(text("PRAGMA busy_timeout=0"))
                try:
                    peer.execute(text("BEGIN IMMEDIATE"))
                finally:
                    peer.execute(text("PRAGMA busy_timeout=30000"))
            else:
                peer.execute(select(AgentRow).where(AgentRow.user_id == "u1", AgentRow.name == "bounded").with_for_update(nowait=True)).scalar_one()

    def lower_concurrency(current):
        with pytest.raises(OperationalError, match="locked|could not obtain lock"):
            probe_peer_write()
        assert current.subagent_policy.max_total == 10
        return {"subagent_policy": {"max_concurrent": 2, "max_total": 10}}

    store.update("bounded", lower_concurrency, None, user_id="u1", must_exist=True)
    probe_peer_write()  # Both backends must release the lock on commit.
    assert store.get("bounded", user_id="u1").subagent_policy.max_concurrent == 2


def test_create_and_get_round_trips_config_and_soul(store):
    store.create(
        "reviewer",
        {
            "name": "reviewer",
            "description": "reviews code",
            "model": "gpt-x",
            "subagent_policy": {"max_concurrent": 4, "max_total": 12},
        },
        "You review.",
        user_id="u1",
    )

    cfg = store.get("reviewer", user_id="u1")
    assert isinstance(cfg, AgentConfig)
    assert cfg.name == "reviewer"
    assert cfg.description == "reviews code"
    assert cfg.model == "gpt-x"
    assert cfg.subagent_policy.max_concurrent == 4
    assert cfg.subagent_policy.max_total == 12
    assert store.get_soul("reviewer", user_id="u1") == "You review."


def test_display_name_is_config_data_not_storage_identity(store):
    store.create("reviewer", {"name": "reviewer", "display_name": "代码审查助手"}, "Soul", user_id="u1")
    assert store.get("reviewer", user_id="u1").display_name == "代码审查助手"
    assert store.list(user_id="u1")[0].display_name == "代码审查助手"
    assert not store.exists("reviewer", user_id="u2")
    store.update("reviewer", {"name": "reviewer", "display_name": "新名称"}, None, user_id="u1")
    assert store.get("reviewer", user_id="u1").display_name == "新名称"
    assert store.get_soul("reviewer", user_id="u1") == "Soul"


def test_stored_null_description_reads_as_empty(store):
    """One null description must not 500 the owner's whole agent list."""
    store.create("broken", {"name": "broken", "description": None}, "Soul", user_id="u1")
    store.create("healthy", {"name": "healthy", "description": "fine"}, "Soul", user_id="u1")

    assert store.get("broken", user_id="u1").description == ""
    assert {cfg.name: cfg.description for cfg in store.list(user_id="u1")} == {"broken": "", "healthy": "fine"}
    assert {cfg.name: cfg.description for _, cfg in store.list_all()} == {"broken": "", "healthy": "fine"}


def test_name_is_stored_lowercase_and_excluded_from_document(store):
    store.create("Mixed", {"name": "Mixed", "description": "d"}, "s", user_id="u1")
    # Stored lowercase (matches the on-disk layout), and the JSON document does
    # not duplicate the name column.
    with store._Session() as session:
        row = session.query(AgentRow).one()
    assert row.name == "mixed"
    assert "name" not in row.config
    assert store.get("mixed", user_id="u1").name == "mixed"


def test_get_missing_raises_file_not_found(store):
    # The historical contract routers/tools rely on for a 404 / "does not exist".
    with pytest.raises(FileNotFoundError):
        store.get("nope", user_id="u1")
    assert store.get_soul("nope", user_id="u1") is None
    assert store.exists("nope", user_id="u1") is False


def test_create_duplicate_raises_agent_exists(store):
    store.create("dup", {"name": "dup"}, "s", user_id="u1")
    with pytest.raises(AgentExistsError):
        store.create("dup", {"name": "dup"}, "s2", user_id="u1")


def test_update_is_upsert_and_partial(store):
    # Upsert: update on a missing agent creates it.
    store.update("a", {"name": "a", "description": "first"}, "soul1", user_id="u1")
    assert store.get("a", user_id="u1").description == "first"

    # config=None leaves config untouched, only soul changes.
    store.update("a", None, "soul2", user_id="u1")
    assert store.get("a", user_id="u1").description == "first"
    assert store.get_soul("a", user_id="u1") == "soul2"

    # soul=None leaves soul untouched, only config changes.
    store.update("a", {"name": "a", "description": "second"}, None, user_id="u1")
    assert store.get("a", user_id="u1").description == "second"
    assert store.get_soul("a", user_id="u1") == "soul2"


def test_update_insert_race_recovers_via_upsert(store):
    """update()'s insert-on-missing branch is a true upsert under a write race.

    Two concurrent first-time writes (e.g. two ``setup_agent`` handshakes) both
    see ``row is None`` and both insert; ``UNIQUE(user_id, name)`` rejects the
    loser. The loser must re-fetch the winner's row and apply its update rather
    than surfacing the raw ``IntegrityError`` as a 500. Simulated deterministically
    by making the first ``_row`` probe (the check-then-insert window) miss the
    already-committed winner, forcing the ``IntegrityError`` recovery path.
    """
    store.create("a", {"name": "a", "description": "winner"}, "winner-soul", user_id="u1")
    real_row = store._row  # bound method captured before patching
    seen = {"n": 0}

    def racing_row(session, name, user_id):
        seen["n"] += 1
        # First call is the pre-insert probe: pretend the winner isn't there yet.
        return None if seen["n"] == 1 else real_row(session, name, user_id)

    with mock.patch.object(store, "_row", side_effect=racing_row):
        # Must not raise: the loser recovers into a true upsert (last write wins).
        store.update("a", {"name": "a", "description": "loser"}, "loser-soul", user_id="u1")

    assert store.get("a", user_id="u1").description == "loser"
    assert store.get_soul("a", user_id="u1") == "loser-soul"


def test_list_and_list_all(store):
    store.create("b-agent", {"name": "b-agent"}, "s", user_id="u1")
    store.create("a-agent", {"name": "a-agent"}, "s", user_id="u1")
    store.create("c-agent", {"name": "c-agent"}, "s", user_id="u2")

    u1 = store.list(user_id="u1")
    assert [c.name for c in u1] == ["a-agent", "b-agent"]  # sorted by name
    assert store.list(user_id="u2") == store.list(user_id="u2")
    assert [c.name for c in store.list(user_id="u2")] == ["c-agent"]

    all_agents = store.list_all()
    assert sorted((uid, cfg.name) for uid, cfg in all_agents) == [
        ("u1", "a-agent"),
        ("u1", "b-agent"),
        ("u2", "c-agent"),
    ]


def test_user_isolation(store):
    store.create("shared-name", {"name": "shared-name", "description": "u1's"}, "s1", user_id="u1")
    # Same name under a different user is a distinct agent (no conflict).
    store.create("shared-name", {"name": "shared-name", "description": "u2's"}, "s2", user_id="u2")

    assert store.get("shared-name", user_id="u1").description == "u1's"
    assert store.get("shared-name", user_id="u2").description == "u2's"
    with pytest.raises(FileNotFoundError):
        store.get("shared-name", user_id="u3")


def test_delete_reports_outcome(store):
    store.create("gone", {"name": "gone"}, "s", user_id="u1")
    assert store.delete("gone", user_id="u1") == "deleted"
    assert store.delete("gone", user_id="u1") == "missing"
    with pytest.raises(FileNotFoundError):
        store.get("gone", user_id="u1")


def test_signature_changes_on_mutation(store):
    empty = store.signature()
    store.create("x", {"name": "x"}, "s", user_id="u1")
    after_create = store.signature()
    assert after_create != empty

    # A no-op read does not change the token.
    assert store.signature() == after_create

    store.update("x", {"name": "x", "description": "changed"}, None, user_id="u1")
    assert store.signature() != after_create


def test_snapshot_returns_the_signature_and_agents_from_the_same_rows(store, monkeypatch):
    """An update landing right after the digest is computed must not leak into the agents.

    The inherited two-call snapshot (signature(), then list_all()) would return
    the old binding's token paired with the updated agent; the single-query
    snapshot keeps both on the rows it read before the update.
    """
    from deerflow.persistence.agents import sql as sql_module

    store.create("x", {"name": "x", "description": "A"}, "soul", user_id="u1")
    expected_signature = store.signature()
    original_digest = sql_module._agents_digest
    updated = False

    def digest_then_update(rows):
        nonlocal updated
        digest = original_digest(rows)
        if not updated:
            updated = True
            store.update("x", {"name": "x", "description": "B"}, None, user_id="u1")
        return digest

    monkeypatch.setattr(sql_module, "_agents_digest", digest_then_update)
    signature, agents = store.snapshot()

    assert updated
    assert signature == expected_signature
    assert [(user_id, agent.description) for user_id, agent in agents] == [("u1", "A")]
    assert store.get("x", user_id="u1").description == "B"


def test_signature_changes_when_update_reuses_timestamp(store, monkeypatch):
    store.create(
        "x",
        {"name": "x", "description": "before"},
        "s",
        user_id="u1",
    )
    after_create = store.signature()

    with store._Session() as session:
        frozen_timestamp = session.query(AgentRow).one().updated_at

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_timestamp

    monkeypatch.setattr(agent_model, "datetime", FrozenDateTime)

    store.update(
        "x",
        {"name": "x", "description": "changed"},
        None,
        user_id="u1",
    )

    assert store.get("x", user_id="u1").description == "changed"
    assert store.signature() != after_create


def test_sync_engine_mirrors_async_pragmas(tmp_path):
    # The db backend's sync engine must set the same per-connection SQLite PRAGMAs
    # the async engine does (persistence/engine.py), not leave synchronous=FULL
    # and pysqlite's default 5s busy_timeout. WAL is persistent on the file;
    # synchronous / busy_timeout are per-connection and must be re-applied here.
    from sqlalchemy import text

    from deerflow.persistence.agents.sql import _get_sessionmaker

    url = f"sqlite:///{tmp_path}/pragma.db"
    Session = _get_sessionmaker(url)
    with Session() as session:
        busy_timeout = session.execute(text("PRAGMA busy_timeout")).scalar()
        synchronous = session.execute(text("PRAGMA synchronous")).scalar()
        journal_mode = session.execute(text("PRAGMA journal_mode")).scalar()

    assert busy_timeout == 30000
    assert synchronous == 1  # NORMAL
    assert str(journal_mode).lower() == "wal"


def test_engine_cache_is_reused_per_url(tmp_path):
    # Two stores on the same URL share one cached engine (the lock-guarded
    # double-checked cache), so we never build duplicate engines/pools.
    from deerflow.persistence.agents.sql import _get_sessionmaker

    url = f"sqlite:///{tmp_path}/reuse.db"
    first = _get_sessionmaker(url)
    second = _get_sessionmaker(url)
    assert first.kw["bind"] is second.kw["bind"]


def test_delete_preserves_memory_only_dir_when_no_row(store, tmp_path, monkeypatch):
    # #4279 invariant carried into the db backend: with no agent row, a bare
    # on-disk directory holds only memory/facts data (config lives in the row in
    # db mode), so delete must preserve it and report "not-custom-agent" instead
    # of rmtree-ing a user's memory.
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    from deerflow.config import paths as paths_module

    monkeypatch.setattr(paths_module, "_paths", None)

    from deerflow.config.paths import get_paths

    facts_dir = get_paths().user_agent_dir("u1", "ghost") / "facts"
    facts_dir.mkdir(parents=True)
    fact = facts_dir / "fact_keep.md"
    fact.write_text("memory data", encoding="utf-8")

    assert store.delete("ghost", user_id="u1") == "not-custom-agent"
    assert fact.read_text(encoding="utf-8") == "memory data"


def test_delete_removes_memory_dir_when_row_exists(store, tmp_path, monkeypatch):
    # The complement: when the agent row exists, its co-located on-disk memory is
    # cleaned along with the row.
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    from deerflow.config import paths as paths_module

    monkeypatch.setattr(paths_module, "_paths", None)

    from deerflow.config.paths import get_paths

    store.create("real", {"name": "real"}, "s", user_id="u1")
    mem_dir = get_paths().user_agent_dir("u1", "real")
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "memory.json").write_text("{}", encoding="utf-8")

    assert store.delete("real", user_id="u1") == "deleted"
    assert not mem_dir.exists()


def test_knowledge_defaults_round_trip_and_stay_owner_scoped(store):
    from deerflow.knowledge_scope import canonicalize_knowledge_scope

    scope = {"version": 1, "mode": "selected", "dataset_ids": ["policies"]}
    store.create("researcher", {"knowledge_scope": scope}, "Soul", user_id="u1")
    store.create("researcher", {"knowledge_scope": {"version": 1, "mode": "disabled"}}, "Soul", user_id="u2")
    assert canonicalize_knowledge_scope(store.get("researcher", user_id="u1").knowledge_scope) == scope
    assert store.get("researcher", user_id="u2").knowledge_scope.mode == "disabled"


@pytest.mark.parametrize("name", ["NUL", "nul", "CON", "COM1"])
def test_sql_store_rejects_reserved_names_on_create_and_upsert(store, name):
    with pytest.raises(ValueError, match="reserved Windows device name"):
        store.create(name, {"name": name}, "soul", user_id="u1")
    with pytest.raises(ValueError, match="reserved Windows device name"):
        store.update(name, {"name": name}, "soul", user_id="u1")
    assert store.list(user_id="u1") == []


def test_sql_store_keeps_an_existing_reserved_name_editable(store):
    """A row stored before the reserved-name rule must stay readable and editable.

    The name lives in a column, so this case runs on every platform.
    """
    now = datetime.now(UTC)
    with store._Session() as session:
        session.add(
            AgentRow(
                id=uuid.uuid4().hex,
                user_id="u1",
                name="nul",
                config={"description": "legacy"},
                soul="old soul",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()

    assert store.get("nul", user_id="u1").description == "legacy"
    store.update("NUL", {"description": "edited"}, "new soul", user_id="u1")
    assert store.get("nul", user_id="u1").description == "edited"
    assert store.get_soul("nul", user_id="u1") == "new soul"
    assert store.delete("nul", user_id="u1") == "deleted"


# --- Agents shared with groups ----------------------------------------------

_TEAM = AgentShare("keycloak", "/team")


@pytest.fixture(params=["sqlite", "postgres"])
def sharing(tmp_path, request, monkeypatch):
    """A store where admin ``owner`` holds ``reviewer`` and ``member`` belongs to ``/team``."""
    schema = None
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path}/sharing.db"
    else:
        base = os.environ.get("TEST_POSTGRES_URI")
        if not base:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = "agent_shares_" + uuid.uuid4().hex
        with create_engine(make_url(base).set(drivername="postgresql+psycopg")).begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        url = make_url(dsn_with_search_path(base, schema)).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)
    engine = create_engine(url)
    Base.metadata.create_all(engine, tables=[UserRow.__table__, UserGroupRow.__table__, AgentRow.__table__, AgentShareRow.__table__])
    engine.dispose()
    store = SqlAgentStore(url)
    with store._Session.begin() as session:
        session.add_all(UserRow(id=name, email=f"{name}@example.com", system_role=role) for name, role in (("owner", "admin"), ("owner2", "admin"), ("member", "user"), ("outsider", "user")))
        session.flush()
        session.add_all([UserGroupRow(user_id="member", provider="keycloak", group_name="/team"), UserGroupRow(user_id="outsider", provider="other-idp", group_name="/team")])
    store.create("reviewer", {"description": "shared"}, "Shared soul", user_id="owner")
    monkeypatch.setattr("deerflow.persistence.agents.get_agent_store", lambda: store)
    yield store
    if schema:
        store._Session.kw["bind"].dispose()
        with create_engine(url).begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def _names(user_id):
    return [agent.name for agent in list_custom_agents(user_id=user_id)]


def test_shared_agent_loads_for_group_members_only(sharing):
    assert _names("member") == []
    with pytest.raises(FileNotFoundError):
        load_agent_config("reviewer", user_id="member")

    sharing.create("a-own", {}, "", user_id="member")
    sharing.create("z-own", {}, "", user_id="member")
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")

    assert _names("member") == ["a-own", "reviewer", "z-own"]
    assert load_agent_config("Reviewer", user_id="member").description == "shared"
    assert load_agent_soul("reviewer", user_id="member") == "Shared soul"
    assert shared_agent_owner("reviewer", user_id="member") == "owner"
    # Later edits by the owner reach members without another step.
    sharing.update("reviewer", {"description": "v2"}, "Soul v2", user_id="owner")
    assert load_agent_config("reviewer", user_id="member").description == "v2"
    assert load_agent_soul("reviewer", user_id="member") == "Soul v2"
    # The same group name from another identity provider is another group.
    assert _names("outsider") == []
    assert load_agent_soul("reviewer", user_id="outsider") is None
    assert shared_agent_owner("reviewer", user_id="owner") is None

    sharing.set_shares("reviewer", [], user_id="owner")
    assert _names("member") == ["a-own", "z-own"]


def test_own_agent_hides_a_shared_one_even_without_a_soul(sharing):
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")
    sharing.create("reviewer", {"description": "mine"}, "", user_id="member")

    assert load_agent_config("reviewer", user_id="member").description == "mine"
    assert load_agent_soul("reviewer", user_id="member") is None
    assert shared_agent_owner("reviewer", user_id="member") is None
    assert [agent.description for agent in list_custom_agents(user_id="member")] == ["mine"]


@pytest.mark.parametrize("change", [{"system_role": "user"}, {"disabled": True}])
def test_share_needs_an_enabled_admin_owner(sharing, change):
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")
    with sharing._Session.begin() as session:
        for column, value in change.items():
            setattr(session.get(UserRow, "owner"), column, value)

    assert _names("member") == []
    assert shared_agent_owner("reviewer", user_id="member") is None

    # The share no longer counts, so another admin can take the name over for good.
    sharing.create("reviewer", {"description": "second"}, "", user_id="owner2")
    sharing.set_shares("reviewer", [_TEAM], user_id="owner2")
    with sharing._Session.begin() as session:
        owner = session.get(UserRow, "owner")
        owner.system_role, owner.disabled = "admin", False
    assert shared_agent_owner("reviewer", user_id="member") == "owner2"
    assert sharing.get_shares("reviewer", user_id="owner") == []


def test_one_group_gets_one_agent_per_name(sharing):
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")
    sharing.create("reviewer", {"description": "second"}, "", user_id="owner2")
    with pytest.raises(AgentShareConflictError):
        sharing.set_shares("reviewer", [_TEAM], user_id="owner2")

    # Through two groups a user can still reach both: the older agent wins.
    with sharing._Session.begin() as session:
        session.add(UserGroupRow(user_id="member", provider="keycloak", group_name="/all"))
    sharing.set_shares("reviewer", [AgentShare("keycloak", "/all")], user_id="owner2")
    assert shared_agent_owner("reviewer", user_id="member") == "owner"
    assert [agent.description for agent in list_custom_agents(user_id="member")] == ["shared"]


@pytest.mark.parametrize("held_by_former_admin", [False, True])
def test_parallel_shares_of_two_owners_give_a_group_one_agent_per_name(sharing, held_by_former_admin):
    sharing.create("reviewer", {"description": "second"}, "", user_id="owner2")
    if held_by_former_admin:
        sharing.create("reviewer", {}, "", user_id="outsider")
        sharing.set_shares("reviewer", [_TEAM], user_id="outsider")
    engine = sharing._Session.kw["bind"]
    first_ready, second_started = threading.Event(), threading.Event()
    first_thread = threading.get_ident()

    # The first owner stops before the commit until the second one is about to
    # wait: for the writer on SQLite, for a row or the unique key on PostgreSQL.
    def pause_first(_session):
        if threading.get_ident() == first_thread:
            _session.flush()
            first_ready.set()
            second_started.wait(5)

    def watch_second(_conn, _cursor, statement, *_):
        if threading.get_ident() != first_thread and statement.startswith(("BEGIN IMMEDIATE", "DELETE FROM agent_shares")):
            second_started.set()

    def share_second():
        assert first_ready.wait(10)
        sharing.set_shares("reviewer", [_TEAM], user_id="owner2")

    event.listen(sharing._Session, "before_commit", pause_first)
    event.listen(engine, "before_cursor_execute", watch_second)
    with ThreadPoolExecutor(1) as pool:
        second = pool.submit(share_second)
        sharing.set_shares("reviewer", [_TEAM], user_id="owner")
        with pytest.raises(AgentShareConflictError):
            second.result(timeout=20)

    assert sharing.get_shares("reviewer", user_id="owner") == [_TEAM]
    assert sharing.get_shares("reviewer", user_id="owner2") == []


def _share_a_second_reviewer(sharing):
    """``member`` also gets ``owner2``'s ``reviewer``, which takes over once ``owner`` stops sharing."""
    sharing.create("reviewer", {"description": "second", "tool_groups": ["second-tools"]}, "Second soul", user_id="owner2")
    with sharing._Session.begin() as session:
        session.add(UserGroupRow(user_id="member", provider="keycloak", group_name="/all"))
    sharing.set_shares("reviewer", [AgentShare("keycloak", "/all")], user_id="owner2")


@pytest.mark.parametrize(
    "load",
    [
        lambda: load_agent_config("reviewer", user_id="member").description,
        lambda: load_agent_soul("reviewer", user_id="member"),
        lambda: load_agent_definition("reviewer", user_id="member"),
        lambda: list_agent_definitions(user_id="member"),
    ],
)
def test_loaders_never_return_a_revision_that_was_not_shared(sharing, load):
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")
    _share_a_second_reviewer(sharing)
    shared = load()
    pending = [True]

    # Right after the share query ran, the owner stops sharing and edits.
    def unshare_and_edit(_conn, _cursor, statement, *_):
        if pending and "agent_shares" in statement:
            pending.clear()
            sharing.set_shares("reviewer", [], user_id="owner")
            sharing.update("reviewer", {"description": "private"}, "Private soul", user_id="owner")

    event.listen(sharing._Session.kw["bind"], "after_cursor_execute", unshare_and_edit)
    assert load() == shared
    assert not pending
    assert sharing.get("reviewer", user_id="owner").description == "private"


def test_a_run_takes_tools_and_soul_from_the_same_shared_agent(sharing, monkeypatch):
    import deerflow.tools
    from deerflow.agents.lead_agent import agent as lead_agent_module
    from deerflow.config.app_config import AppConfig

    sharing.update("reviewer", {"description": "shared", "tool_groups": ["shared-tools"]}, None, user_id="owner")
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")
    _share_a_second_reviewer(sharing)
    app_config = AppConfig.model_validate({"models": [{"name": "m", "use": "langchain_openai:ChatOpenAI", "model": "m"}], "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    seen = []

    def select_tools(**kwargs):
        seen.append(kwargs["groups"])
        sharing.set_shares("reviewer", [], user_id="owner")  # the owner stops sharing before the prompt is rendered
        return []

    monkeypatch.setattr(deerflow.tools, "get_available_tools", select_tools)
    monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(lead_agent_module, "build_middlewares", lambda *args, **kwargs: [])
    monkeypatch.setattr(lead_agent_module, "create_agent", lambda **kwargs: seen.append(kwargs["system_prompt"]))

    for tools, soul in (["shared-tools"], "Shared soul"), (["second-tools"], "Second soul"):
        lead_agent_module._make_lead_agent({"configurable": {"agent_name": "reviewer", "user_id": "member"}}, app_config=app_config)
        assert seen[-2] == tools
        assert f"<soul>\n{soul}\n</soul>" in seen[-1]


def test_shares_are_replaced_and_end_with_the_agent(sharing):
    other = AgentShare("keycloak", "/other")
    sharing.set_shares("reviewer", [_TEAM, other, _TEAM], user_id="owner")
    assert sharing.get_shares("reviewer", user_id="owner") == [other, _TEAM]
    sharing.set_shares("reviewer", [_TEAM], user_id="owner")
    assert sharing.get_shares("reviewer", user_id="owner") == [_TEAM]
    for call in (lambda: sharing.get_shares("reviewer", user_id="member"), lambda: sharing.set_shares("reviewer", [], user_id="member")):
        with pytest.raises(FileNotFoundError):
            call()

    sharing.delete("reviewer", user_id="owner")
    with sharing._Session() as session:
        assert session.scalar(select(func.count()).select_from(AgentShareRow)) == 0
