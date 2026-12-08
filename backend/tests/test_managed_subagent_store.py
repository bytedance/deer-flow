"""Persistence coverage for administrator-managed subagents."""

from __future__ import annotations

import json
import multiprocessing
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import make_url
from support.managed_subagent_process import update_file_description, update_file_mcp_plugins
from support.symlinks import symlink_or_skip

from deerflow.config.paths import get_paths
from deerflow.config.subagents_config import SubagentsAppConfig
from deerflow.persistence.base import Base
from deerflow.persistence.managed_subagents import (
    ManagedSubagentDefinition,
    ManagedSubagentExistsError,
    make_managed_subagent_store,
)
from deerflow.persistence.managed_subagents.base import normalize_managed_subagent_name
from deerflow.persistence.managed_subagents.file import FileManagedSubagentStore
from deerflow.persistence.managed_subagents.model import ManagedSubagentRow
from deerflow.persistence.managed_subagents.sql import SqlManagedSubagentStore
from deerflow.persistence.postgres_schema import dsn_with_search_path
from deerflow.subagents import registry


def _definition(name: str = "researcher", **changes) -> ManagedSubagentDefinition:
    return ManagedSubagentDefinition(
        name=name,
        description="Researches a bounded topic",
        system_prompt="You are a research specialist.",
        **changes,
    )


@pytest.fixture()
def file_store(tmp_path, monkeypatch):
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    return FileManagedSubagentStore()


@pytest.mark.parametrize(
    ("name", "pause_after_replace", "hold_past_legacy_timeout", "lock_enabled"),
    [
        ("researcher", False, False, True),
        ("researcher", True, False, True),
        ("a" * 249 + "b", False, False, True),
        ("researcher", False, False, False),
        pytest.param("researcher", False, True, True, marks=pytest.mark.skipif(os.name != "nt", reason="Windows CRT lock timeout")),
    ],
    ids=["read-modify-write", "symlink-publication", "long-name", "unlocked-control", "windows-long-contention"],
)
def test_file_partial_updates_are_serialized_across_processes(file_store, tmp_path, name, pause_after_replace, hold_past_legacy_timeout, lock_enabled):
    original = _definition(name).model_copy(update={"description": "Original"})
    file_store.create(original)
    path = get_paths().managed_subagent_file(original.name)
    if pause_after_replace:
        target = tmp_path / "outside-catalog.json"
        path.rename(target)
        symlink_or_skip(path, target)

    ctx = multiprocessing.get_context("spawn")
    first_read, release_lock = ctx.Event(), ctx.Event()
    progress, sender = ctx.Pipe(duplex=False)
    first = ctx.Process(target=update_file_mcp_plugins, args=(str(tmp_path), name, first_read, release_lock, pause_after_replace))
    second = ctx.Process(target=update_file_description, args=(str(tmp_path), name.upper() if os.name == "nt" else name, first_read, sender, lock_enabled))
    try:
        second.start()
        sender.close()
        assert progress.poll(180), f"Second writer did not start (exit code {second.exitcode})"
        assert progress.recv() == "ready"
        first.start()
        assert first_read.wait(180), f"First writer did not reach its transform (exit code {first.exitcode})"
        assert progress.poll(60), "Second writer neither contended nor completed"
        observed = progress.recv()
        if hold_past_legacy_timeout:
            # Start the hold after the OS reports contention, then exceed the CRT's
            # ten-second retry budget. Worker termination wakes the wait early.
            second.join(12)
        release_lock.set()
        for process in (first, second):
            process.join(60)
            assert process.exitcode == 0, f"{process.name} failed (exit code {process.exitcode})"

        expected_description = "Updated by second writer" if lock_enabled else original.description
        expected = original.model_copy(update={"mcp_plugins": ["deployment-id"], "description": expected_description})
        persisted = ManagedSubagentDefinition.model_validate_json(path.read_text(encoding="utf-8"))
        assert persisted.description == expected.description
        assert persisted.mcp_plugins == expected.mcp_plugins
        assert file_store.get(original.name) == expected
        assert file_store.list() == [expected]
        assert observed == ("contended" if lock_enabled else "updated")
    finally:
        release_lock.set()
        sender.close()
        progress.close()
        for process in (first, second):
            if process.pid is not None:
                if process.is_alive():
                    process.kill()
                process.join(10)
            process.close()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="requires POSIX directory permission enforcement")
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_file_symlink_mutation_needs_only_catalog_write_access(file_store, tmp_path, operation):
    original = _definition()
    file_store.create(original)
    entry = get_paths().managed_subagent_file(original.name)
    external = tmp_path / "external"
    external.mkdir()
    target = external / "definition.json"
    entry.rename(target)
    symlink_or_skip(entry, target)

    external.chmod(0o555)
    try:
        if operation == "update":
            updated = original.model_copy(update={"description": "Updated"})
            file_store.update(updated)
            assert file_store.get(original.name) == updated
        else:
            assert file_store.delete(original.name)
            assert file_store.list() == []
        assert not entry.is_symlink()
        assert list(external.iterdir()) == [target]
        assert ManagedSubagentDefinition.model_validate_json(target.read_bytes()) == original
    finally:
        external.chmod(0o755)


@pytest.mark.parametrize("name_length", [245, 250])
def test_file_long_names_support_full_and_partial_mutations(file_store, name_length):
    first, second = (_definition("a" * (name_length - 1) + suffix) for suffix in ("b", "c"))
    for definition in (first, second):
        file_store.create(definition)
        assert file_store.get(definition.name) == definition

    for definition in (first, second):
        updated = definition.model_copy(update={"description": "Updated"})
        file_store.update(updated)
        patched = file_store.update_with(definition.name, lambda current: current.model_copy(update={"mcp_plugins": []}))
        assert patched == updated.model_copy(update={"mcp_plugins": []})
        assert file_store.get(definition.name) == patched
        assert file_store.delete(definition.name)

    sidecars = list(get_paths().managed_subagents_dir.iterdir())
    assert len(sidecars) == 2
    assert all(len(os.fsencode(path.name)) <= 255 for path in sidecars)
    file_store.create(first)
    assert file_store.delete(first.name)
    assert set(get_paths().managed_subagents_dir.iterdir()) == set(sidecars)


def test_file_signature_detects_replacement_with_the_same_size_and_mtime(file_store):
    definition = _definition(mcp_plugins=["plugin-a"])
    file_store.create(definition)
    path = get_paths().managed_subagent_file(definition.name)
    before = path.stat()
    signature = file_store.signature()

    updated = definition.model_copy(update={"mcp_plugins": ["plugin-b"]})
    file_store.update(updated)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()

    assert file_store.get(definition.name) == updated
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert file_store.signature() != signature


@pytest.fixture()
def sql_store(tmp_path, request):
    if getattr(request, "param", "sqlite") == "sqlite":
        store = SqlManagedSubagentStore(f"sqlite:///{tmp_path}/managed.db")
        engine = store._Session.kw["bind"]
        try:
            Base.metadata.create_all(engine, tables=[ManagedSubagentRow.__table__])
            yield store
        finally:
            engine.dispose()
        return

    uri = os.environ.get("TEST_POSTGRES_URI")
    if not uri:
        pytest.skip("requires TEST_POSTGRES_URI (managed subagents on PostgreSQL)")
    schema = f"managed_subagents_{uuid.uuid4().hex}"
    admin = create_engine(make_url(uri).set(drivername="postgresql+psycopg"))
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    url = make_url(dsn_with_search_path(uri, schema)).set(drivername="postgresql+psycopg")
    store = SqlManagedSubagentStore(url.render_as_string(hide_password=False))
    engine = store._Session.kw["bind"]
    try:
        Base.metadata.create_all(engine, tables=[ManagedSubagentRow.__table__])
        yield store
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.mark.parametrize("store_fixture", ["file_store", "sql_store"])
def test_crud_and_signature(request, store_fixture):
    store = request.getfixturevalue(store_fixture)
    empty_signature = store.signature()
    definition = _definition(thinking_enabled=True, reasoning_effort="xhigh", mcp_plugins=["deployment-id"])

    store.create(definition)
    assert store.get("RESEARCHER") == definition
    assert [item.name for item in store.list()] == ["researcher"]
    created_signature = store.signature()
    assert created_signature != empty_signature

    updated = definition.model_copy(update={"enabled": False, "max_turns": 75, "mcp_plugins": []})
    store.update(updated)
    assert store.get("researcher").enabled is False
    assert store.get("researcher").max_turns == 75
    assert store.get("researcher").thinking_enabled is True
    assert store.get("researcher").reasoning_effort == "xhigh"
    assert store.get("researcher").mcp_plugins == []
    store.update(updated.model_copy(update={"mcp_plugins": None}))
    assert store.get("researcher").mcp_plugins is None
    updated_signature = store.signature()
    assert updated_signature != created_signature

    assert store.delete("researcher") is True
    assert store.signature() != updated_signature
    assert store.delete("researcher") is False
    with pytest.raises(FileNotFoundError):
        store.get("researcher")


@pytest.mark.parametrize("store_fixture", ["file_store", "sql_store"])
def test_managed_update_cannot_change_the_catalog_key(request, store_fixture):
    store = request.getfixturevalue(store_fixture)
    definition = _definition()
    store.create(definition)
    original_signature = store.signature()

    with pytest.raises(ValueError, match="Managed subagent name cannot change"):
        store.update_with("RESEARCHER", lambda _current: _definition("renamed"))

    assert store.signature() == original_signature
    assert store.get(definition.name) == definition
    assert store.list() == [definition]
    with pytest.raises(FileNotFoundError):
        store.get("renamed")


@pytest.mark.parametrize("store_fixture", ["file_store", "sql_store"])
def test_legacy_definition_without_reasoning_fields_keeps_defaults(request, store_fixture, tmp_path):
    store = request.getfixturevalue(store_fixture)
    legacy = {"name": "researcher", "description": "Research", "system_prompt": "Research the task."}
    if store_fixture == "file_store":
        root = tmp_path / "managed-subagents"
        root.mkdir()
        (root / "researcher.json").write_text(json.dumps(legacy), encoding="utf-8")
    else:
        with store._Session() as session:
            session.add(ManagedSubagentRow(id="legacy", name="researcher", definition=legacy))
            session.commit()
    definition = store.get("researcher")
    assert definition.thinking_enabled is None
    assert definition.reasoning_effort is None
    assert definition.mcp_plugins is None
    assert store.list() == [definition]


def test_sql_signature_detects_update_behind_existing_max_timestamp(sql_store):
    sql_store.create(_definition("ahead"))
    sql_store.create(_definition("writer"))

    with sql_store._Session() as session:
        ahead = session.execute(select(ManagedSubagentRow).where(ManagedSubagentRow.name == "ahead")).scalar_one()
        ahead.updated_at = datetime.now(UTC) + timedelta(minutes=5)
        session.commit()

    before = sql_store.signature()
    writer = sql_store.get("writer").model_copy(update={"description": "Updated by a trailing node"})
    sql_store.update(writer)

    assert sql_store.get("writer").description == "Updated by a trailing node"
    assert sql_store.signature() != before


def test_sql_signature_changes_when_the_clock_does_not_advance(sql_store, monkeypatch):
    """An update inside one clock tick must still invalidate peer snapshots."""
    sql_store.create(_definition())
    fixed = datetime.now(UTC)

    # Pin the stored timestamp, then freeze the wall clock at exactly that
    # value. The ORM onupdate callback writes the very same timestamp back,
    # so without the fix the row's (id, updated_at) pair never moves.
    with sql_store._Session() as session:
        row = session.execute(select(ManagedSubagentRow).where(ManagedSubagentRow.name == "researcher")).scalar_one()
        row.updated_at = fixed.replace(tzinfo=None)  # SQLite persists naive datetimes
        session.commit()

    before = sql_store.signature()

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr("deerflow.persistence.managed_subagents.model.datetime", FrozenDatetime)
    # The store's own clock only exists once the fix is in place; raising=False
    # keeps this test a behavioural check against unpatched code too.
    monkeypatch.setattr("deerflow.persistence.managed_subagents.sql.datetime", FrozenDatetime, raising=False)

    sql_store.update(_definition().model_copy(update={"description": "second"}))

    assert sql_store.get("researcher").description == "second"
    assert sql_store.signature() != before


@pytest.mark.parametrize("sql_store", ["sqlite", "postgresql"], indirect=True)
def test_concurrent_sql_updates_invalidate_the_registry_after_each_commit(sql_store, monkeypatch):
    fixed = datetime(2026, 1, 1, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr("deerflow.persistence.managed_subagents.model.datetime", FrozenDatetime)
    monkeypatch.setattr("deerflow.persistence.managed_subagents.sql.datetime", FrozenDatetime)
    definition = _definition()
    sql_store.create(definition)
    original_signature = sql_store.signature()
    first = definition.model_copy(update={"description": "First commit"})
    second = definition.model_copy(update={"description": "Second commit"})

    observer = SqlManagedSubagentStore(sql_store._url)
    monkeypatch.setattr(registry, "get_managed_subagent_store", lambda *_: observer)
    monkeypatch.setattr(registry, "_managed_definitions_cache", {})
    registry_clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(registry, "time", registry_clock)
    config = SubagentsAppConfig()

    writer_ready = Event()
    resume_writer = Event()
    reader_thread = get_ident()

    def pause_before_write(_conn, _cursor, statement, _params, _context, _executemany):
        if get_ident() == reader_thread:
            return
        if statement.startswith(("BEGIN IMMEDIATE", "UPDATE ")) or " FOR UPDATE" in statement:
            writer_ready.set()
            if not resume_writer.wait(timeout=10):
                raise TimeoutError("Second writer was not released")

    # Pause the second writer just before it takes a lock or issues its UPDATE.
    # The old code has already read the timestamp when it reaches this point.
    engine = sql_store._Session.kw["bind"]
    event.listen(engine, "before_cursor_execute", pause_before_write)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(sql_store.update, second)
            try:
                assert writer_ready.wait(timeout=10)
                sql_store.update(first)
                first_signature = observer.signature()
                assert first_signature[0][1] == original_signature[0][1] + timedelta(microseconds=1)
                assert registry.get_subagent_config(definition.name, app_config=config).description == first.description
            finally:
                resume_writer.set()
            pending.result(timeout=10)
    finally:
        event.remove(engine, "before_cursor_execute", pause_before_write)

    assert observer.get(definition.name).description == second.description
    registry_clock.monotonic = lambda: registry._MANAGED_SIGNATURE_TTL_SECONDS
    assert registry.get_subagent_config(definition.name, app_config=config).description == second.description
    assert observer.signature()[0][1] == first_signature[0][1] + timedelta(microseconds=1)


@pytest.mark.parametrize("store_fixture", ["file_store", "sql_store"])
def test_duplicate_create_is_a_conflict(request, store_fixture):
    store = request.getfixturevalue(store_fixture)
    store.create(_definition())
    with pytest.raises(ManagedSubagentExistsError):
        store.create(_definition())


def test_worker_boundary_is_always_enforced():
    definition = _definition(disallowed_tools=[])
    assert {"task", "ask_clarification", "present_files"}.issubset(definition.disallowed_tools)


def test_file_store_uses_one_atomic_file_per_definition(file_store, tmp_path):
    file_store.create(_definition("planner"))
    file_store.create(_definition("writer"))
    root = tmp_path / "managed-subagents"
    assert sorted(path.name for path in root.iterdir()) == ["planner.json", "writer.json"]
    assert not list(root.glob("*.tmp"))


def test_file_store_skips_one_corrupt_definition_without_hiding_valid_entries(file_store, tmp_path):
    file_store.create(_definition("planner"))
    root = tmp_path / "managed-subagents"
    (root / "broken.json").write_text("{not-json", encoding="utf-8")

    assert [item.name for item in file_store.list()] == ["planner"]


def test_store_factory_follows_agent_storage_backend(tmp_path):
    file_config = SimpleNamespace(agent_storage=SimpleNamespace(backend="file"))
    assert isinstance(make_managed_subagent_store(file_config), FileManagedSubagentStore)

    db_config = SimpleNamespace(
        agent_storage=SimpleNamespace(backend="db"),
        database=SimpleNamespace(
            backend="sqlite",
            app_sync_sqlalchemy_url=f"sqlite:///{tmp_path}/factory.db",
        ),
    )
    assert isinstance(make_managed_subagent_store(db_config), SqlManagedSubagentStore)


def test_store_factory_rejects_memory_database():
    config = SimpleNamespace(
        agent_storage=SimpleNamespace(backend="db"),
        database=SimpleNamespace(backend="memory"),
    )
    with pytest.raises(ValueError, match="sqlite.*postgres"):
        make_managed_subagent_store(config)


@pytest.mark.parametrize("name", ["nul", "NUL", "Nul", "con", "prn", "aux", "com1", "lpt9"])
def test_normalize_managed_subagent_name_rejects_windows_reserved_names(name: str):
    with pytest.raises(ValueError, match="reserved Windows device name"):
        normalize_managed_subagent_name(name, for_creation=True)


@pytest.mark.parametrize("name", ["nul", "con", "com1"])
def test_normalize_managed_subagent_name_allows_reserved_names_on_read(name: str):
    assert normalize_managed_subagent_name(name) == name.lower()


@pytest.mark.parametrize("name", ["planner", "code-reviewer-2", "researcher"])
def test_normalize_managed_subagent_name_accepts_valid_names(name: str):
    assert normalize_managed_subagent_name(name, for_creation=True) == name


@pytest.mark.parametrize("store_fixture", ["file_store", "sql_store"])
def test_store_rejects_windows_reserved_device_names(request, store_fixture):
    store = request.getfixturevalue(store_fixture)
    with pytest.raises(ValueError, match="reserved Windows device name"):
        store.create(_definition("nul"))


@pytest.mark.parametrize("store_fixture", ["file_store", "sql_store"])
@pytest.mark.parametrize(
    ("selection", "personal_bindings"),
    [
        (None, {}),
        ([], {}),
        (["deployment-id"], {}),
        (["deployment-id", "personal-id"], {"personal-id": "owner"}),
    ],
)
def test_persisted_mcp_selection_preserves_legacy_fields(request, store_fixture, selection, personal_bindings):
    store = request.getfixturevalue(store_fixture)
    definition = _definition(mcp_plugins=selection, mcp_personal_bindings=personal_bindings)

    def stored_document():
        if store_fixture == "file_store":
            from deerflow.config.paths import get_paths

            return json.loads(get_paths().managed_subagent_file(definition.name).read_text(encoding="utf-8"))
        with store._Session() as session:
            return session.execute(select(ManagedSubagentRow.definition)).scalar_one()

    store.create(definition)
    for description in (definition.description, "Updated description"):
        assert store.get(definition.name).description == description
        document = stored_document()
        assert document["tools"] is None
        assert document["skills"] is None
        if selection is None:
            assert "mcp_plugins" not in document
        else:
            assert document["mcp_plugins"] == selection
        if personal_bindings:
            assert document["mcp_personal_bindings"] == personal_bindings
        else:
            assert "mcp_personal_bindings" not in document
        assert store.list()[0].mcp_plugins == selection
        assert store.list()[0].mcp_personal_bindings == personal_bindings
        if description == definition.description:
            store.update(store.get(definition.name).model_copy(update={"description": "Updated description"}))


@pytest.mark.parametrize("sql_store", ["sqlite", "postgresql"], indirect=True)
def test_sql_managed_personal_binding_survives_update_and_clear(sql_store):
    selection = ["deployment-id", "personal-id"]
    bindings = {"personal-id": "owner"}
    definition = _definition(mcp_plugins=selection, mcp_personal_bindings=bindings)
    sql_store.create(definition)
    sql_store.update_with(definition.name, lambda current: current.model_copy(update={"description": "New description"}))
    restored = sql_store.get(definition.name)
    assert (restored.mcp_plugins, restored.mcp_personal_bindings, restored.description) == (selection, bindings, "New description")

    sql_store.update_with(definition.name, lambda current: current.model_copy(update={"mcp_plugins": None, "mcp_personal_bindings": {}}))
    with sql_store._Session() as session:
        document = session.execute(select(ManagedSubagentRow.definition)).scalar_one()
    assert {"mcp_plugins", "mcp_personal_bindings"}.isdisjoint(document)


@pytest.mark.parametrize("sql_store", ["sqlite", "postgresql"], indirect=True)
def test_invalid_managed_definition_does_not_hide_sql_catalog(sql_store, caplog):
    from pydantic import ValidationError

    valid = _definition(mcp_plugins=[])
    sql_store.create(valid)
    sql_store.create(_definition("broken"))
    with sql_store._Session() as session:
        row = session.execute(select(ManagedSubagentRow).where(ManagedSubagentRow.name == "broken")).scalar_one()
        row.definition = {**row.definition, "unknown_field": True}
        session.commit()

    assert sql_store.list() == [valid]
    assert "Skipping invalid managed subagent definition broken" in caplog.text
    with pytest.raises(ValidationError):
        sql_store.get("broken")


@pytest.mark.parametrize("sql_store", ["sqlite", "postgresql"], indirect=True)
def test_sql_partial_updates_merge_after_acquiring_writer_lock(sql_store):
    sql_store.create(_definition())
    binding_locked = Event()
    release_binding = Event()
    contender_reached_lock = Event()
    engine = sql_store._Session.kw["bind"]

    def choose_no_plugins(definition):
        binding_locked.set()
        assert release_binding.wait(timeout=10)
        return definition.model_copy(update={"mcp_plugins": []})

    def rename(definition):
        assert definition.mcp_plugins == []
        return definition.model_copy(update={"description": "Updated"})

    def observe_lock(_conn, _cursor, statement, _params, _context, _executemany):
        if binding_locked.is_set() and (statement.startswith("BEGIN IMMEDIATE") or " FOR UPDATE" in statement):
            contender_reached_lock.set()

    event.listen(engine, "before_cursor_execute", observe_lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            binding = pool.submit(sql_store.update_with, "researcher", choose_no_plugins)
            try:
                assert binding_locked.wait(timeout=10)
                description = pool.submit(sql_store.update_with, "researcher", rename)
                assert contender_reached_lock.wait(timeout=10)
            finally:
                release_binding.set()
            assert binding.result(timeout=10).mcp_plugins == []
            assert description.result(timeout=10).description == "Updated"
    finally:
        event.remove(engine, "before_cursor_execute", observe_lock)

    stored = sql_store.get("researcher")
    assert (stored.description, stored.mcp_plugins) == ("Updated", [])
