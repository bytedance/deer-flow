"""Shared, encrypted IM channel runtime configuration (``channel_runtime_configs``).

``SqlChannelRuntimeConfigStore`` replaces ``{base_dir}/channels/runtime-config.json``
for a sqlite/postgres database: every Gateway instance reads the same rows, the
UI-entered credentials are stored as ``DEER_FLOW_CREDENTIALS_KEY`` ciphertext,
a disconnect is a plaintext tombstone with no secrets, and every save bumps the
provider's ``version`` so a peer notices it. The old JSON file is imported once
and then deleted, because a plaintext copy left on disk is the leak the table
closes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import selectors
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from support.symlinks import symlink_or_skip

from app.channels import runtime_config_store
from app.channels.credential_staging import credential_staging_prefix
from app.channels.runtime_config_store import (
    RUNTIME_CHANNEL_DISABLED_FLAG,
    ChannelRuntimeConfigEncryptionUnavailable,
    ChannelRuntimeConfigStore,
    SqlChannelRuntimeConfigStore,
    resolve_runtime_config_store,
)
from app.channels.service import ChannelService, _prepare_runtime_config
from deerflow.config import paths
from deerflow.config.app_config import AppConfig
from deerflow.config.credentials_key import CredentialsCipher
from deerflow.persistence.base import Base
from deerflow.persistence.channel_runtime_configs import ChannelRuntimeConfigRow, SqlChannelRuntimeConfigRepository
from deerflow.persistence.engine import close_engine, init_engine_from_config
from deerflow.persistence.postgres_schema import dsn_with_search_path
from deerflow.utils.file_lock import advisory_lock_path, legacy_advisory_lock_path

SLACK = {"enabled": True, "bot_token": "xoxb-secret-token", "app_token": "xapp-secret-token"}
TOMBSTONE = {"enabled": False, RUNTIME_CHANNEL_DISABLED_FLAG: True}


@pytest.fixture(params=["sqlite", "postgres"])
def session_factory(request, tmp_path) -> sessionmaker[Session]:
    """The synchronous session factory the Gateway builds from ``app_sync_sqlalchemy_url``, on each dialect."""
    schema = None
    if request.param == "sqlite":
        engine = sa.create_engine(f"sqlite:///{(tmp_path / 'runtime.db').as_posix()}")
    else:
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI (real Postgres channel_runtime_configs)")
        schema = f"channel_runtime_configs_{uuid.uuid4().hex}"
        admin = sa.create_engine(make_url(uri).set(drivername="postgresql+psycopg"))
        with admin.begin() as conn:
            conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        admin.dispose()
        engine = sa.create_engine(make_url(dsn_with_search_path(uri, schema)).set(drivername="postgresql+psycopg"))
    Base.metadata.create_all(engine, tables=[ChannelRuntimeConfigRow.__table__])
    yield sessionmaker(engine, expire_on_commit=False)
    if schema is not None:
        with engine.begin() as conn:
            conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
    engine.dispose()


def _cipher(*keys: bytes) -> CredentialsCipher:
    return CredentialsCipher.from_keys(list(keys) or [Fernet.generate_key()])


def _store(session_factory, *, cipher: CredentialsCipher | None = None, legacy_path: Path | None = None) -> SqlChannelRuntimeConfigStore:
    return SqlChannelRuntimeConfigStore(SqlChannelRuntimeConfigRepository(session_factory), cipher=cipher, legacy_path=legacy_path)


def _row(session_factory, provider: str) -> ChannelRuntimeConfigRow | None:
    with session_factory() as session:
        return session.get(ChannelRuntimeConfigRow, provider)


def _write_legacy(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


# -- storage ---------------------------------------------------------------


def test_saved_config_round_trips_and_is_encrypted_at_rest(session_factory):
    store = _store(session_factory, cipher=_cipher())

    store.set_provider_config("slack", SLACK)

    assert store.get_provider_config("slack") == SLACK
    assert store.load_all() == {"slack": SLACK}
    row = _row(session_factory, "slack")
    assert row.disconnected is False
    assert row.config_ciphertext.startswith("fernet:v2:")
    assert "xoxb-secret-token" not in row.config_ciphertext


def test_every_save_bumps_the_provider_version(session_factory):
    store = _store(session_factory, cipher=_cipher())
    assert store.versions() == {}

    store.set_provider_config("slack", SLACK)
    store.set_provider_config("telegram", {"enabled": True, "bot_token": "t"})
    store.set_provider_config("slack", {**SLACK, "bot_token": "xoxb-rotated"})
    store.set_provider_disconnected("slack")

    assert store.versions() == {"slack": 3, "telegram": 1}


def test_concurrent_saves_from_two_instances_each_get_their_own_version(session_factory):
    from concurrent.futures import ThreadPoolExecutor

    repo = SqlChannelRuntimeConfigRepository(session_factory)

    def save_many(instance: str) -> list[int]:
        return [repo.save("slack", config_ciphertext=f"{instance}-{n}", disconnected=False, now=float(n)) for n in range(10)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = [version for batch in pool.map(save_many, ["a", "b"]) for version in batch]

    # The upsert serializes on the row: no save is lost and no version is handed out twice.
    assert sorted(versions) == list(range(1, 21))
    assert repo.versions() == {"slack": 20}


def test_disconnect_is_a_plaintext_tombstone_without_secrets(session_factory):
    cipher = _cipher()
    _store(session_factory, cipher=cipher).set_provider_config("feishu", {"enabled": True, "app_id": "a", "app_secret": "s"})

    _store(session_factory, cipher=cipher).set_provider_disconnected("feishu")

    row = _row(session_factory, "feishu")
    assert (row.disconnected, row.config_ciphertext) == (True, None)
    # The tombstone needs no key: it still suppresses a config.yaml block when the key is unavailable.
    assert _store(session_factory, cipher=None).load_all() == {"feishu": TOMBSTONE}


def test_a_peer_store_reads_a_save_without_restarting(session_factory):
    cipher = _cipher()
    replica_a, replica_b = _store(session_factory, cipher=cipher), _store(session_factory, cipher=cipher)
    assert replica_b.load_all() == {}

    replica_a.set_provider_config("slack", SLACK)

    assert replica_b.get_provider_config("slack") == SLACK
    replica_b.set_provider_disconnected("slack")
    assert replica_a.load_all() == {"slack": TOMBSTONE}


def test_a_row_the_configured_key_cannot_decrypt_reads_as_not_configured(session_factory, caplog):
    _store(session_factory, cipher=_cipher()).set_provider_config("slack", SLACK)
    _store(session_factory, cipher=_cipher()).set_provider_disconnected("discord")

    with caplog.at_level(logging.ERROR, logger="app.channels.runtime_config_store"):
        configs = _store(session_factory, cipher=_cipher()).load_all()

    assert configs == {"discord": TOMBSTONE}
    assert "slack" in caplog.text and "DEER_FLOW_CREDENTIALS_KEY" in caplog.text
    assert "xoxb" not in caplog.text


def test_a_rotated_key_list_still_reads_rows_written_with_the_old_key(session_factory):
    old, new = Fernet.generate_key(), Fernet.generate_key()
    _store(session_factory, cipher=_cipher(old)).set_provider_config("slack", SLACK)

    assert _store(session_factory, cipher=_cipher(new, old)).load_all() == {"slack": SLACK}


def test_without_a_cipher_credentials_are_refused_not_stored_in_plaintext(session_factory):
    store = _store(session_factory, cipher=None)
    assert store.can_store_credentials is False

    with pytest.raises(ChannelRuntimeConfigEncryptionUnavailable):
        store.set_provider_config("slack", SLACK)

    assert _row(session_factory, "slack") is None
    assert _store(session_factory, cipher=_cipher()).can_store_credentials is True


# -- one-time import of runtime-config.json --------------------------------


def test_import_moves_the_plaintext_file_into_the_table_and_deletes_it(session_factory, tmp_path):
    legacy = tmp_path / "channels" / "runtime-config.json"
    _write_legacy(legacy, {"slack": SLACK, "feishu": TOMBSTONE})
    store = _store(session_factory, cipher=_cipher(), legacy_path=legacy)

    assert store.import_legacy_json() == 2

    assert not legacy.exists()
    assert store.load_all() == {"slack": SLACK, "feishu": TOMBSTONE}
    assert "xoxb-secret-token" not in _row(session_factory, "slack").config_ciphertext
    assert _row(session_factory, "feishu").disconnected is True


def test_import_keeps_rows_already_in_the_table(session_factory, tmp_path):
    cipher = _cipher()
    _store(session_factory, cipher=cipher).set_provider_config("slack", SLACK)
    legacy = tmp_path / "runtime-config.json"
    _write_legacy(legacy, {"slack": {"enabled": True, "bot_token": "stale", "app_token": "stale"}, "telegram": {"enabled": True, "bot_token": "t"}})
    store = _store(session_factory, cipher=cipher, legacy_path=legacy)

    assert store.import_legacy_json() == 1

    # The table is newer than the file for every provider it already has; the rest is imported.
    assert store.load_all() == {"slack": SLACK, "telegram": {"enabled": True, "bot_token": "t"}}
    assert store.versions() == {"slack": 1, "telegram": 1}
    assert not legacy.exists()


def test_replicas_importing_the_same_file_neither_duplicate_nor_fail(session_factory, tmp_path):
    cipher = _cipher()
    legacy = tmp_path / "runtime-config.json"
    _write_legacy(legacy, {"slack": SLACK})

    assert _store(session_factory, cipher=cipher, legacy_path=legacy).import_legacy_json() == 1
    # The peer finds the file gone (and would find the row present).
    assert _store(session_factory, cipher=cipher, legacy_path=legacy).import_legacy_json() == 0
    _write_legacy(legacy, {"slack": SLACK})
    assert _store(session_factory, cipher=cipher, legacy_path=legacy).import_legacy_json() == 0

    assert _store(session_factory, cipher=cipher).versions() == {"slack": 1}


def test_import_removes_the_plaintext_target_of_a_symlink(session_factory, tmp_path):
    from support.symlinks import symlink_or_skip

    from app.channels.runtime_config_store import ChannelRuntimeConfigStore

    configured = tmp_path / "runtime-config.json"
    target = tmp_path / "current.json"
    symlink_or_skip(configured, target)
    config = {"enabled": True, "bot_token": "fixture-token"}
    ChannelRuntimeConfigStore(configured).set_provider_config("telegram", config)
    assert target.is_file()

    store = _store(session_factory, cipher=_cipher(), legacy_path=configured)
    assert store.import_legacy_json() == 1
    assert store.get_provider_config("telegram") == config
    assert configured.is_symlink()
    assert not target.exists()
    assert store.import_legacy_json() == 0


@pytest.mark.parametrize("import_to_sql", [False, True], ids=["json-startup", "sql-import"])
def test_symlinked_legacy_store_cleans_both_credential_staging_locations(session_factory, tmp_path, import_to_sql):
    import os
    import time

    from support.symlinks import symlink_or_skip

    from app.channels.credential_staging import credential_staging_prefix
    from app.channels.runtime_config_store import ChannelRuntimeConfigStore

    configured = tmp_path / "runtime-config.json"
    target = tmp_path / "active" / "current.json"
    target.parent.mkdir()
    _write_legacy(target, {"telegram": {"enabled": True, "bot_token": "fixture-token"}})
    symlink_or_skip(configured, target)
    expected_removed = []
    expected_preserved = []
    stale = time.time() - 48 * 60 * 60
    for path in (configured, target):
        prefix = credential_staging_prefix(path)
        orphan = path.with_name(f"{prefix}orphan.tmp")
        orphan.write_bytes(path.read_bytes())
        os.utime(orphan, (stale, stale))
        expected_removed.append(orphan)
        fresh = path.with_name(f"{prefix}fresh.tmp")
        fresh.write_bytes(path.read_bytes())
        expected_preserved.append(fresh)

    if import_to_sql:
        assert _store(session_factory, cipher=_cipher(), legacy_path=configured).import_legacy_json() == 1
    else:
        assert ChannelRuntimeConfigStore(configured).get_provider_config("telegram")["bot_token"] == "fixture-token"

    assert all(path.is_file() for path in expected_preserved)
    assert not any(path.exists() for path in expected_removed)


@pytest.mark.parametrize("backend", ["json", "sql"])
def test_runtime_config_startup_cleans_stale_staging_before_resolving_link(session_factory, tmp_path, backend):
    configured = tmp_path / "runtime-config.json"
    symlink_or_skip(configured, configured)
    prefix = credential_staging_prefix(configured)
    stale = tmp_path / (prefix + "stale.tmp")
    fresh = tmp_path / (prefix + "fresh.tmp")
    for staging in (stale, fresh):
        staging.write_text("fixture data", encoding="utf-8", newline="\n")
    old_time = time.time() - 48 * 60 * 60
    os.utime(stale, (old_time, old_time))

    if backend == "json":
        assert ChannelRuntimeConfigStore(configured).load_all() == {}
    else:
        store = _store(session_factory, cipher=_cipher(), legacy_path=configured)
        assert store.import_legacy_json() == 0
        assert store.load_all() == {}

    assert not stale.exists()
    assert fresh.read_text(encoding="utf-8") == "fixture data"
    assert configured.readlink() == configured


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("same_contents", [False, True], ids=["changed-content", "same-content-new-file"])
def test_import_does_not_remove_a_new_revision_after_sql_commit(session_factory, tmp_path, monkeypatch, linked, same_contents):
    entry = tmp_path / "runtime-config.json"
    target = tmp_path / "actual-config.json" if linked else entry
    _write_legacy(target, {"slack": SLACK})
    if linked:
        symlink_or_skip(entry, target)
    telegram = {"enabled": True, "bot_token": "fixture-telegram"}
    pending = tmp_path / "replacement.json"
    replacement_data = {"slack": SLACK} if same_contents else {"telegram": telegram}
    _write_legacy(pending, replacement_data)
    if same_contents:
        timestamp = target.stat().st_mtime_ns
        os.utime(pending, ns=(timestamp, timestamp))
        assert pending.read_bytes() == target.read_bytes()
        assert not target.samefile(pending)
    store = _store(session_factory, cipher=_cipher(), legacy_path=entry)
    insert = store._repo.insert_missing

    def publish_after_commit(*args, **kwargs):
        count = insert(*args, **kwargs)
        pending.replace(target)
        return count

    with monkeypatch.context() as patch:
        patch.setattr(store._repo, "insert_missing", publish_after_commit)
        assert store.import_legacy_json() == 1
    assert not pending.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == replacement_data
    assert store.load_all() == {"slack": SLACK}

    assert store.import_legacy_json() == (0 if same_contents else 1)
    assert store.load_all() == {"slack": SLACK, **replacement_data}
    assert not target.exists()
    if linked:
        assert entry.readlink() == target


def test_empty_legacy_import_rechecks_the_selected_source(session_factory, tmp_path, monkeypatch):
    entry = tmp_path / "runtime-config.json"
    retired = tmp_path / "retired.json"
    selected = tmp_path / "selected.json"
    replacement = tmp_path / "replacement.json"
    _write_legacy(retired, {})
    _write_legacy(selected, {"slack": SLACK})
    symlink_or_skip(entry, retired)
    symlink_or_skip(replacement, selected)
    store = _store(session_factory, cipher=_cipher(), legacy_path=entry)
    insert = store._repo.insert_missing

    def rotate_before_insert(rows, **kwargs):
        if not rows:
            replacement.replace(entry)
        return insert(rows, **kwargs)

    monkeypatch.setattr(store._repo, "insert_missing", rotate_before_insert)
    assert store.import_legacy_json() == 1
    assert store.load_all() == {"slack": SLACK}
    assert retired.read_text(encoding="utf-8") == "{}"
    assert entry.readlink() == selected
    assert not selected.exists()


def test_import_rechecks_destination_after_waiting_for_database_write(session_factory, tmp_path):
    entry = tmp_path / "runtime-config.json"
    first, selected = tmp_path / "first.json", tmp_path / "selected.json"
    _write_legacy(first, {"slack": {**SLACK, "bot_token": "retired"}})
    _write_legacy(selected, {"slack": SLACK})
    original = first.read_bytes()
    symlink_or_skip(entry, first)
    replacement = tmp_path / "replacement"
    symlink_or_skip(replacement, selected)
    store = _store(session_factory, cipher=_cipher(), legacy_path=entry)
    engine = session_factory.kw["bind"]
    writing = Event()

    def observe_insert(_connection, _cursor, statement, _params, _context, _many):
        if statement.startswith("INSERT INTO channel_runtime_configs"):
            writing.set()

    sa.event.listen(engine, "before_cursor_execute", observe_insert)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, engine.begin() as blocker:
            if engine.dialect.name == "sqlite":
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                blocker.exec_driver_sql("LOCK TABLE channel_runtime_configs IN SHARE MODE")
            migration = pool.submit(store.import_legacy_json)
            assert writing.wait(timeout=5)
            assert not migration.done()
            replacement.replace(entry)
            blocker.commit()
            assert migration.result(timeout=10) == 1
    finally:
        sa.event.remove(engine, "before_cursor_execute", observe_insert)

    assert store.get_provider_config("slack") == SLACK
    assert store.versions() == {"slack": 1}
    assert first.read_bytes() == original
    assert entry.readlink() == selected
    assert not selected.exists()
    assert store.import_legacy_json() == 0
    assert store.get_provider_config("slack") == SLACK


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="requires POSIX file permission enforcement")
def test_readonly_legacy_file_can_seed_sql_without_being_removed(session_factory, tmp_path):
    parent = tmp_path / "readonly"
    parent.mkdir()
    path = parent / "runtime-config.json"
    _write_legacy(path, {"slack": SLACK})
    original = path.read_bytes()
    parent.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            (parent / "write-probe").touch()
        store = _store(session_factory, cipher=_cipher(), legacy_path=path)
        assert store.import_legacy_json() == 1
        assert store.load_all() == {"slack": SLACK}
        assert path.read_bytes() == original
    finally:
        parent.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="exercises actual POSIX lock ownership")
def test_sql_migration_holds_the_legacy_writer_lock_until_cleanup(session_factory, tmp_path, monkeypatch):
    import fcntl

    from deerflow.utils.file_lock import advisory_lock_path

    path = tmp_path / "runtime-config.json"
    _write_legacy(path, {"slack": SLACK})
    store = _store(session_factory, cipher=_cipher(), legacy_path=path)
    insert = store._repo.insert_missing
    checked = False

    def check_migration_lock(*args, **kwargs):
        nonlocal checked
        with advisory_lock_path(path).open("a+b") as peer:
            with pytest.raises(BlockingIOError):
                fcntl.flock(peer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked = True
        return insert(*args, **kwargs)

    monkeypatch.setattr(store._repo, "insert_missing", check_migration_lock)
    assert store.import_legacy_json() == 1
    assert checked
    assert store.load_all() == {"slack": SLACK}
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("rotation", ["current-lock", "legacy-lock", "lock-error", "after-read", "after-commit"])
async def test_channel_startup_import_respects_legacy_destination_rotation(tmp_path, monkeypatch, rotation):
    monkeypatch.setattr(paths, "_paths", paths.Paths(base_dir=tmp_path / "home"))
    config = _app_config(tmp_path, "sqlite")
    config.channel_connections.enabled = True
    config.channel_connections.slack.enabled = True
    config.channel_connections.telegram.enabled = True
    configured = tmp_path / "home" / "channels" / "runtime-config.json"
    first, second = configured.with_name("First.json"), configured.with_name("second.json")
    stale = {**SLACK, "bot_token": "from-retired-file"}
    telegram = {"enabled": True, "bot_token": "second-file-only"}
    _write_legacy(first, {"slack": stale})
    _write_legacy(second, {"slack": SLACK, "telegram": telegram})
    original = first.read_bytes()
    symlink_or_skip(configured, first)
    replacement = configured.with_suffix(".next")
    symlink_or_skip(replacement, second)
    rotated = False

    def rotate():
        nonlocal rotated
        replacement.replace(configured)
        rotated = True

    lock_holder = None
    cipher = _cipher()
    await init_engine_from_config(config.database)
    try:
        if rotation in {"current-lock", "legacy-lock"}:
            if os.name != "posix":
                pytest.skip("exercises POSIX locking across processes")
            import fcntl

            lock = advisory_lock_path(first)
            if rotation == "legacy-lock":
                lock = legacy_advisory_lock_path(first, lock)
                if lock is None:
                    pytest.skip("requires a distinct legacy sidecar")
            lock_holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import fcntl, sys\nwith open(sys.argv[1], 'a+b') as lock:\n    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)\n    print('locked', flush=True)\n    sys.stdin.readline()\n",
                    str(lock),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            with selectors.DefaultSelector() as selector:
                selector.register(lock_holder.stdout, selectors.EVENT_READ)
                assert selector.select(timeout=10)
                assert lock_holder.stdout.readline() == "locked\n"
            flock = fcntl.flock

            def observe_contention(fd, operation):
                if operation == fcntl.LOCK_EX and not rotated and os.path.samestat(os.fstat(fd), lock.stat()):
                    with pytest.raises(BlockingIOError):
                        flock(fd, operation | fcntl.LOCK_NB)
                    rotate()
                    lock_holder.communicate(input="\n", timeout=10)
                    assert lock_holder.returncode == 0
                return flock(fd, operation)

            monkeypatch.setattr(fcntl, "flock", observe_contention)
        elif rotation == "lock-error":
            lock_store = runtime_config_store._runtime_config_file_lock

            def deny_retired_lock(target):
                if target == first:
                    rotate()
                    raise PermissionError("fixture cannot open retired sidecar")
                return lock_store(target)

            monkeypatch.setattr(runtime_config_store, "_runtime_config_file_lock", deny_retired_lock)
        elif rotation == "after-read":
            read = runtime_config_store._read_legacy_file

            def rotate_after_read(target):
                snapshot = read(target)
                if target == first:
                    assert snapshot[0] == {"slack": stale}
                    rotate()
                return snapshot

            monkeypatch.setattr(runtime_config_store, "_read_legacy_file", rotate_after_read)
        else:
            insert_missing = SqlChannelRuntimeConfigRepository.insert_missing

            def rotate_after_commit(repo, *args, **kwargs):
                inserted = insert_missing(repo, *args, **kwargs)
                if not rotated:
                    assert inserted == 1
                    rotate()
                return inserted

            monkeypatch.setattr(SqlChannelRuntimeConfigRepository, "insert_missing", rotate_after_commit)

        expected = {"slack": stale} if rotation == "after-commit" else {"slack": SLACK, "telegram": telegram}
        service = await asyncio.to_thread(ChannelService.from_app_config, config, credentials_cipher=cipher)
        assert rotated and configured.readlink() == second
        assert service.get_channel_config("slack") == expected["slack"]
        assert service.runtime_config_store.load_all() == expected
        assert first.read_bytes() == original
        assert second.exists() == (rotation == "after-commit")

        await close_engine()
        await init_engine_from_config(config.database)
        restarted = await asyncio.to_thread(ChannelService.from_app_config, config, credentials_cipher=cipher)
        assert restarted.runtime_config_store.load_all() == {**expected, "telegram": telegram}
        assert restarted.get_channel_config("slack") == expected["slack"]
        assert restarted.runtime_config_store.versions() == {"slack": 1, "telegram": 1}
        assert first.read_bytes() == original and not second.exists()
        assert configured.is_symlink() and configured.readlink() == second
    finally:
        if lock_holder is not None:
            if lock_holder.poll() is None:
                lock_holder.kill()
            lock_holder.communicate(timeout=10)
        await close_engine()


def test_a_corrupt_legacy_file_is_kept(session_factory, tmp_path):
    legacy = tmp_path / "runtime-config.json"
    legacy.write_text("{not json", encoding="utf-8")

    assert _store(session_factory, cipher=_cipher(), legacy_path=legacy).import_legacy_json() == 0

    assert legacy.read_text(encoding="utf-8") == "{not json"


def test_an_undecodable_legacy_file_is_kept(session_factory, tmp_path, caplog):
    """A file whose bytes are not UTF-8 is corrupt, not a crash: the import skips and keeps it."""
    legacy = tmp_path / "runtime-config.json"
    legacy.write_bytes(b'{"slack": {"enabled": "\xff"}}')

    with caplog.at_level(logging.WARNING, logger="app.channels.runtime_config_store"):
        assert _store(session_factory, cipher=_cipher(), legacy_path=legacy).import_legacy_json() == 0

    assert legacy.read_bytes() == b'{"slack": {"enabled": "\xff"}}'
    assert "Corrupt channel runtime config" in caplog.text


def test_without_a_cipher_the_import_keeps_the_file(session_factory, tmp_path):
    legacy = tmp_path / "runtime-config.json"
    _write_legacy(legacy, {"slack": SLACK})

    assert _store(session_factory, cipher=None, legacy_path=legacy).import_legacy_json() == 0

    assert legacy.exists()
    assert _row(session_factory, "slack") is None


def test_import_skips_malformed_entries(session_factory, tmp_path):
    legacy = tmp_path / "runtime-config.json"
    _write_legacy(legacy, {"slack": SLACK, "discord": "not an object", "x" * 65: {"enabled": True}})
    store = _store(session_factory, cipher=_cipher(), legacy_path=legacy)

    assert store.import_legacy_json() == 1

    assert store.load_all() == {"slack": SLACK}


def test_no_legacy_file_is_a_no_op(session_factory, tmp_path):
    assert _store(session_factory, cipher=_cipher(), legacy_path=tmp_path / "missing.json").import_legacy_json() == 0
    assert _store(session_factory, cipher=_cipher()).import_legacy_json() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_kind", ["loop", "directory", "missing", "file", "symlink"])
async def test_channel_preparation_preserves_sql_config_during_legacy_import(tmp_path, monkeypatch, caplog, legacy_kind):
    monkeypatch.setattr(paths, "_paths", paths.Paths(base_dir=tmp_path / "home"))
    app_config = _app_config(tmp_path, "sqlite")
    app_config.channel_connections.enabled = True
    app_config.channel_connections.slack.enabled = True
    app_config.channel_connections.telegram.enabled = True
    legacy = tmp_path / "home" / "channels" / "runtime-config.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    target = legacy.with_name("target.json")
    telegram = {"enabled": True, "bot_token": "fixture-telegram"}
    if legacy_kind == "loop":
        symlink_or_skip(legacy, target)
        symlink_or_skip(target, legacy)
    elif legacy_kind == "directory":
        legacy.mkdir()
    elif legacy_kind == "file":
        _write_legacy(legacy, {"telegram": telegram})
    elif legacy_kind == "symlink":
        _write_legacy(target, {"telegram": telegram})
        symlink_or_skip(legacy, target)

    cipher = _cipher()
    await init_engine_from_config(app_config.database)
    try:
        store = resolve_runtime_config_store(app_config, cipher=cipher)
        store.set_provider_config("slack", SLACK)
        channels_config = {}
        prepared = await asyncio.to_thread(_prepare_runtime_config, channels_config, app_config, credentials_cipher=cipher)
        assert channels_config["slack"]["bot_token"] == SLACK["bot_token"]
        expected = {"slack": SLACK}
        versions = {"slack": 1}
        if legacy_kind in {"file", "symlink"}:
            expected["telegram"] = telegram
            versions["telegram"] = 1
            assert channels_config["telegram"]["bot_token"] == telegram["bot_token"]
        assert prepared.load_all() == expected
        service = await asyncio.to_thread(ChannelService.from_app_config, app_config, credentials_cipher=cipher)
        assert service._runtime_config_store.load_all() == expected
        assert service._runtime_config_store.versions() == versions
        if legacy_kind in {"loop", "symlink"}:
            assert legacy.is_symlink() and legacy.readlink() == target
        if legacy_kind == "loop":
            assert target.is_symlink() and target.readlink() == legacy
        elif legacy_kind == "directory":
            assert legacy.is_dir()
        else:
            assert not legacy.exists() and not target.exists()
        warnings = [record.getMessage() for record in caplog.records if record.name == "app.channels.runtime_config_store" and record.levelno >= logging.WARNING]
        if legacy_kind in {"loop", "directory"}:
            assert any(str(legacy) in message and "skipping the import" in message for message in warnings)
        else:
            assert not warnings
    finally:
        await close_engine()


# -- selection -------------------------------------------------------------


def _app_config(tmp_path, backend: str) -> AppConfig:
    database = {"backend": backend, "sqlite_dir": str(tmp_path)} if backend != "memory" else {"backend": "memory"}
    return AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "database": database})


@pytest.mark.parametrize("loop_length", [1, 2])
def test_json_channel_preparation_keeps_an_unresolved_entry_for_repair(tmp_path, monkeypatch, caplog, loop_length):
    monkeypatch.setattr(paths, "_paths", paths.Paths(base_dir=tmp_path))
    config = _app_config(tmp_path, "memory")
    config.channel_connections.enabled = True
    config.channel_connections.slack.enabled = True
    configured = tmp_path / "channels" / "runtime-config.json"
    configured.parent.mkdir()
    target = configured if loop_length == 1 else configured.with_name("target.json")
    symlink_or_skip(configured, target)
    if loop_length == 2:
        symlink_or_skip(target, configured)

    service = ChannelService.from_app_config(config)
    store = service._runtime_config_store
    assert isinstance(store, ChannelRuntimeConfigStore)
    assert store.load_all() == {}
    assert any(record.levelno == logging.WARNING and str(configured) in record.getMessage() for record in caplog.records)
    for update in (
        lambda: store.set_provider_config("slack", SLACK),
        lambda: store.set_provider_disconnected("slack"),
        lambda: store.remove_provider_config("slack"),
    ):
        with pytest.raises((OSError, RuntimeError)):
            update()
        assert configured.readlink() == target and target.readlink() == configured
        assert store.load_all() == {}
        assert set(configured.parent.iterdir()) == {configured, target}

    target.unlink()
    _write_legacy(target, {"telegram": {"enabled": True}})
    store.set_provider_config("slack", SLACK)
    expected = {"telegram": {"enabled": True}, "slack": SLACK}
    if loop_length == 2:
        assert configured.readlink() == target
    assert store.load_all() == json.loads(target.read_text(encoding="utf-8")) == expected


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("destination", ["missing", "readonly", "file"])
def test_channel_preparation_defers_creating_the_runtime_config_destination(tmp_path, monkeypatch, backend, destination):
    if destination == "readonly" and (os.name != "posix" or os.geteuid() == 0):
        pytest.skip("requires POSIX file permission enforcement")

    monkeypatch.setattr(paths, "_paths", paths.Paths(base_dir=tmp_path))
    config = _app_config(tmp_path, backend)
    config.channel_connections.enabled = True
    config.channel_connections.slack.enabled = True
    yaml_config = {"enabled": True, "bot_token": "from-yaml"}
    config.model_extra["channels"] = {"slack": yaml_config}
    configured = tmp_path / "channels" / "runtime-config.json"
    configured.parent.mkdir()
    parent = tmp_path / "destination"
    target = parent / "missing" / "runtime-config.json"
    symlink_or_skip(configured, target)
    if destination == "file":
        parent.touch()
    else:
        parent.mkdir()
    if destination == "readonly":
        parent.chmod(0o500)
    try:
        if destination == "readonly":
            assert configured.resolve() == target
            with pytest.raises(PermissionError):
                target.parent.mkdir()
        # No engine is initialized, so the SQL configuration falls back to JSON.
        service = ChannelService.from_app_config(config)
        store = service._runtime_config_store
        assert isinstance(store, ChannelRuntimeConfigStore)
        assert store.load_all() == {}
        assert service._config["slack"] == yaml_config
        assert configured.readlink() == target
        if destination != "file":
            assert not target.parent.exists()
        if destination != "missing":
            with pytest.raises(OSError):
                store.set_provider_config("slack", SLACK)
            assert store.load_all() == {}
            assert configured.readlink() == target
    finally:
        if destination == "readonly":
            parent.chmod(0o700)
    if destination == "file":
        parent.unlink()
    store.set_provider_config("slack", SLACK)
    assert configured.readlink() == target
    assert json.loads(target.read_bytes()) == store.load_all() == {"slack": SLACK}
    assert ChannelService.from_app_config(config)._config["slack"] == SLACK


def test_json_store_can_write_after_link_is_repaired_to_new_directory(tmp_path):
    configured = tmp_path / "runtime-config.json"
    symlink_or_skip(configured, configured)
    store = ChannelRuntimeConfigStore(configured)
    target = tmp_path / "restored" / "runtime-config.json"
    configured.unlink()
    symlink_or_skip(configured, target)

    store.set_provider_config("slack", SLACK)

    assert configured.readlink() == target
    assert json.loads(target.read_text(encoding="utf-8")) == store.load_all() == {"slack": SLACK}


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="requires POSIX file permission enforcement")
def test_json_store_keeps_unreadable_target_until_permissions_are_restored(tmp_path):
    configured = tmp_path / "runtime-config.json"
    target = configured.with_name("committed.json")
    telegram = {"enabled": True, "bot_token": "fixture-telegram"}
    original = {"telegram": telegram}
    _write_legacy(target, original)
    symlink_or_skip(configured, target)
    target.chmod(0)
    try:
        with pytest.raises(PermissionError):
            target.read_bytes()
        store = ChannelRuntimeConfigStore(configured)
        assert store.load_all() == {}
        with pytest.raises(PermissionError):
            store.set_provider_config("slack", SLACK)
        assert configured.readlink() == target
        assert store.load_all() == {}
    finally:
        target.chmod(0o600)

    assert json.loads(target.read_text(encoding="utf-8")) == original
    store.set_provider_config("slack", SLACK)
    assert json.loads(target.read_text(encoding="utf-8")) == store.load_all() == {**original, "slack": SLACK}


def test_a_memory_database_keeps_the_json_file(tmp_path):
    store = resolve_runtime_config_store(_app_config(tmp_path, "memory"), cipher=_cipher(), path=tmp_path / "runtime-config.json")

    assert isinstance(store, ChannelRuntimeConfigStore)


def test_a_sql_database_uses_the_shared_table(tmp_path, monkeypatch):
    import deerflow.persistence.engine as engine_module

    monkeypatch.setattr(engine_module, "get_session_factory", lambda: object())
    legacy = tmp_path / "runtime-config.json"

    store = resolve_runtime_config_store(_app_config(tmp_path, "sqlite"), cipher=_cipher(), path=legacy)

    assert isinstance(store, SqlChannelRuntimeConfigStore)
    assert store.legacy_path == legacy


def test_a_sql_database_without_an_initialised_engine_falls_back_to_the_file(tmp_path, monkeypatch, caplog):
    import deerflow.persistence.engine as engine_module

    monkeypatch.setattr(engine_module, "get_session_factory", lambda: None)

    with caplog.at_level(logging.WARNING, logger="app.channels.runtime_config_store"):
        store = resolve_runtime_config_store(_app_config(tmp_path, "sqlite"), cipher=_cipher(), path=tmp_path / "runtime-config.json")

    assert isinstance(store, ChannelRuntimeConfigStore)
    assert "runtime-config.json" in caplog.text
