"""Runtime channel config saves must merge with peer Gateway workers' saves.

Every Gateway worker builds its own ``ChannelRuntimeConfigStore`` over the same
``runtime-config.json``. Two store instances on one path stand in for two
workers here; the advisory file lock is per open file, so it also excludes the
two instances inside one test process.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager

import pytest
from support.symlinks import symlink_or_skip

from app.channels import runtime_config_store
from app.channels.runtime_config_store import ChannelRuntimeConfigStore

TELEGRAM = {"enabled": True, "bot_token": "tg-token"}
SLACK = {"enabled": True, "bot_token": "xoxb-ui", "app_token": "xapp-ui"}


def _path(tmp_path):
    return tmp_path / "channels" / "runtime-config.json"


def test_save_keeps_a_provider_a_peer_saved_after_this_store_loaded(tmp_path):
    worker_a = ChannelRuntimeConfigStore(_path(tmp_path))
    worker_b = ChannelRuntimeConfigStore(_path(tmp_path))

    worker_a.set_provider_config("telegram", TELEGRAM)
    worker_b.set_provider_config("slack", SLACK)

    assert ChannelRuntimeConfigStore(_path(tmp_path)).load_all() == {"telegram": TELEGRAM, "slack": SLACK}
    # The saving worker's own snapshot also picks up the peer's provider.
    assert worker_b.get_provider_config("telegram") == TELEGRAM


def test_disconnect_survives_a_later_peer_save(tmp_path):
    ChannelRuntimeConfigStore(_path(tmp_path)).set_provider_config("slack", SLACK)
    worker_a = ChannelRuntimeConfigStore(_path(tmp_path))
    worker_b = ChannelRuntimeConfigStore(_path(tmp_path))

    worker_a.set_provider_disconnected("slack")
    worker_b.set_provider_config("telegram", TELEGRAM)

    assert ChannelRuntimeConfigStore(_path(tmp_path)).load_all() == {
        "slack": {"enabled": False, "_runtime_disabled": True},
        "telegram": TELEGRAM,
    }


def test_remove_sees_a_provider_a_peer_saved_after_this_store_loaded(tmp_path):
    worker_a = ChannelRuntimeConfigStore(_path(tmp_path))
    worker_b = ChannelRuntimeConfigStore(_path(tmp_path))
    worker_b.set_provider_config("slack", SLACK)

    assert worker_a.remove_provider_config("slack") is True
    assert ChannelRuntimeConfigStore(_path(tmp_path)).load_all() == {}


@pytest.mark.parametrize("corrupt_content", ["{not json", "[]"])
def test_save_over_a_corrupt_file_keeps_this_process_copy(tmp_path, corrupt_content):
    store = ChannelRuntimeConfigStore(_path(tmp_path))
    store.set_provider_config("telegram", TELEGRAM)
    _path(tmp_path).write_text(corrupt_content, encoding="utf-8")

    store.set_provider_config("slack", SLACK)

    assert ChannelRuntimeConfigStore(_path(tmp_path)).load_all() == {"telegram": TELEGRAM, "slack": SLACK}


def test_failed_save_leaves_the_served_snapshot_and_file_unchanged(tmp_path, monkeypatch):
    store = ChannelRuntimeConfigStore(_path(tmp_path))
    store.set_provider_config("telegram", TELEGRAM)

    def failing_save(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_save", failing_save)
    with pytest.raises(OSError, match="disk full"):
        store.set_provider_config("slack", SLACK)

    assert store.load_all() == {"telegram": TELEGRAM}
    assert ChannelRuntimeConfigStore(_path(tmp_path)).load_all() == {"telegram": TELEGRAM}


@pytest.mark.parametrize("change", ["peer", "rotation"])
def test_failed_live_update_does_not_undo_a_newer_destination(tmp_path, change):
    configured = tmp_path / "runtime-config.json"
    target = tmp_path / "first.json"
    symlink_or_skip(configured, target)
    store = ChannelRuntimeConfigStore(configured)
    store.set_provider_config("telegram", TELEGRAM)
    publication = store.publish_for_live_update("slack", lambda _: SLACK)

    newer = {"enabled": True, "bot_token": "peer-update"}
    if change == "peer":
        ChannelRuntimeConfigStore(configured).set_provider_config("slack", newer)
    else:
        new_target = tmp_path / "new.json"
        ChannelRuntimeConfigStore(new_target).set_provider_config("slack", newer)
        configured.unlink()
        symlink_or_skip(configured, new_target)

    recovery = publication.restore()
    assert recovery.all_restored == (change == "rotation")
    assert recovery.active == ("restored" if change == "rotation" else "superseded")
    assert ChannelRuntimeConfigStore(configured).get_provider_config("slack") == store.get_provider_config("slack") == newer
    assert ChannelRuntimeConfigStore(target).get_provider_config("telegram") == TELEGRAM


@pytest.mark.parametrize("rotation", ["once", "back", "second-write-fails"])
def test_failed_live_update_restores_all_untouched_publications_after_link_rotation(tmp_path, monkeypatch, rotation):
    configured = tmp_path / "runtime-config.json"
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    symlink_or_skip(configured, first)
    store = ChannelRuntimeConfigStore(configured)
    store.set_provider_config("telegram", TELEGRAM)
    ChannelRuntimeConfigStore(second).set_provider_config("telegram", TELEGRAM)
    save = store._save
    attempts = []

    def rotate_after_save(target, data):
        attempts.append(target)
        if target == second and rotation == "second-write-fails":
            raise OSError("fixture second destination unavailable")
        revision = save(target, data)
        if len(attempts) == 1:
            configured.unlink()
            symlink_or_skip(configured, second)
        elif len(attempts) == 2 and rotation == "back":
            configured.unlink()
            symlink_or_skip(configured, first)
        return revision

    monkeypatch.setattr(store, "_save", rotate_after_save)
    if rotation == "second-write-fails":
        with pytest.raises(OSError, match="second destination unavailable"):
            store.publish_for_live_update("slack", lambda _: SLACK)
    else:
        publication = store.publish_for_live_update("slack", lambda _: SLACK)
        recovery = publication.restore()
        assert recovery.all_restored and recovery.active == "restored"
    assert attempts[:2] == [first, second]
    assert configured.readlink() == (first if rotation == "back" else second)
    assert store.load_all() == {"telegram": TELEGRAM}
    for target in (first, second):
        assert ChannelRuntimeConfigStore(target).load_all() == {"telegram": TELEGRAM}


def test_peer_mutation_waits_for_the_file_lock_before_reading(tmp_path):
    """The reload must sit inside the cross-process lock, not just before the write.

    Worker A stalls between reading and saving. Worker B's mutation must not
    read the file until A has saved; reading earlier would let A's save
    overwrite B's provider, or B's overwrite A's.
    """
    worker_a = ChannelRuntimeConfigStore(_path(tmp_path))
    worker_b = ChannelRuntimeConfigStore(_path(tmp_path))
    a_saving = threading.Event()
    release_a = threading.Event()
    b_loaded = threading.Event()

    real_save_a = worker_a._save

    def stalled_save(path, data):
        a_saving.set()
        assert release_a.wait(timeout=5)
        real_save_a(path, data)

    real_load_b = worker_b._load

    def observed_load(*args, **kwargs):
        b_loaded.set()
        return real_load_b(*args, **kwargs)

    worker_a._save = stalled_save
    worker_b._load = observed_load

    thread_a = threading.Thread(target=worker_a.set_provider_config, args=("telegram", TELEGRAM))
    thread_b = threading.Thread(target=worker_b.set_provider_config, args=("slack", SLACK))
    thread_a.start()
    try:
        assert a_saving.wait(timeout=5)
        thread_b.start()
        assert not b_loaded.wait(timeout=0.5)
    finally:
        release_a.set()
        thread_a.join(timeout=5)
        if thread_b.ident is not None:
            thread_b.join(timeout=5)

    assert b_loaded.is_set()
    assert ChannelRuntimeConfigStore(_path(tmp_path)).load_all() == {"telegram": TELEGRAM, "slack": SLACK}


def test_symlinked_store_path_shares_the_lock_of_its_target(tmp_path):
    """A worker configured with a symlinked spelling of the file must still exclude peers."""
    target = _path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    link = target.parent / "runtime-config-link.json"
    symlink_or_skip(link, target)
    via_link = ChannelRuntimeConfigStore(link)
    via_target = ChannelRuntimeConfigStore(target)
    link_saving = threading.Event()
    release_link = threading.Event()
    target_loaded = threading.Event()

    real_save = via_link._save

    def stalled_save(path, data):
        link_saving.set()
        assert release_link.wait(timeout=5)
        real_save(path, data)

    real_load = via_target._load

    def observed_load(*args, **kwargs):
        target_loaded.set()
        return real_load(*args, **kwargs)

    via_link._save = stalled_save
    via_target._load = observed_load

    thread_link = threading.Thread(target=via_link.set_provider_config, args=("telegram", TELEGRAM))
    thread_target = threading.Thread(target=via_target.set_provider_config, args=("slack", SLACK))
    thread_link.start()
    try:
        assert link_saving.wait(timeout=5)
        thread_target.start()
        assert not target_loaded.wait(timeout=0.5)
    finally:
        release_link.set()
        thread_link.join(timeout=5)
        if thread_target.ident is not None:
            thread_target.join(timeout=5)

    assert target_loaded.is_set()
    assert link.is_symlink()
    assert ChannelRuntimeConfigStore(link).load_all() == {"telegram": TELEGRAM, "slack": SLACK}
    assert ChannelRuntimeConfigStore(target).load_all() == {"telegram": TELEGRAM, "slack": SLACK}


def _rotate_link(link, target, *, target_is_directory=False):
    replacement = link.with_name("next-link")
    symlink_or_skip(replacement, target, target_is_directory=target_is_directory)
    replacement.replace(link)


@pytest.mark.parametrize("operation", ["save", "disconnect", "remove"])
def test_mutation_after_symlink_rotation_uses_new_destination(tmp_path, operation):
    path = _path(tmp_path)
    old = path.with_name("old.json")
    new = path.with_name("new.json")
    ChannelRuntimeConfigStore(old).set_provider_config("telegram", TELEGRAM)
    ChannelRuntimeConfigStore(new).set_provider_config("slack", SLACK)
    symlink_or_skip(path, old)
    store = ChannelRuntimeConfigStore(path)

    _rotate_link(path, new)
    if operation == "save":
        store.set_provider_config("telegram", TELEGRAM)
        expected = {"slack": SLACK, "telegram": TELEGRAM}
    elif operation == "disconnect":
        store.set_provider_disconnected("slack")
        expected = {"slack": {"enabled": False, "_runtime_disabled": True}}
    else:
        assert store.remove_provider_config("slack") is True
        expected = {}

    assert path.is_symlink()
    assert ChannelRuntimeConfigStore(old).load_all() == {"telegram": TELEGRAM}
    assert ChannelRuntimeConfigStore(path).load_all() == expected
    assert store.load_all() == expected


@pytest.mark.parametrize("corrupt_content", ["{not json", "[]"])
def test_mutation_after_symlink_rotation_keeps_unreadable_new_destination(tmp_path, corrupt_content):
    path = _path(tmp_path)
    old = path.with_name("old.json")
    new = path.with_name("new.json")
    ChannelRuntimeConfigStore(old).set_provider_config("telegram", TELEGRAM)
    symlink_or_skip(path, old)
    store = ChannelRuntimeConfigStore(path)
    new.write_text(corrupt_content, encoding="utf-8")
    _rotate_link(path, new)

    with pytest.raises(ValueError):
        store.set_provider_config("slack", SLACK)

    assert new.read_text(encoding="utf-8") == corrupt_content
    assert ChannelRuntimeConfigStore(old).load_all() == {"telegram": TELEGRAM}
    assert store.load_all() == {"telegram": TELEGRAM}

    # An operator can repair the destination and retry on the same store.
    new.write_text("{}", encoding="utf-8")
    store.set_provider_config("slack", SLACK)
    assert ChannelRuntimeConfigStore(path).load_all() == {"slack": SLACK}


@pytest.mark.parametrize("operation", ["save", "disconnect", "remove"])
@pytest.mark.parametrize("rotate", [False, True])
def test_malformed_provider_entry_rejects_all_mutations(tmp_path, operation, rotate):
    path = _path(tmp_path)
    old = path.with_name("old.json") if rotate else path
    ChannelRuntimeConfigStore(old).set_provider_config("slack", SLACK)
    if rotate:
        symlink_or_skip(path, old)
    store = ChannelRuntimeConfigStore(path)
    target = path.with_name("new.json") if rotate else path
    raw = b'{"slack": {"enabled": true}, "telegram": []}\n'
    target.write_bytes(raw)
    if rotate:
        _rotate_link(path, target)

    with pytest.raises(ValueError, match="provider entries"):
        if operation == "save":
            store.set_provider_config("wecom", {"enabled": True})
        elif operation == "disconnect":
            store.set_provider_disconnected("slack")
        else:
            store.remove_provider_config("slack")

    assert target.read_bytes() == raw
    assert store.load_all() == {"slack": SLACK}
    target.write_text(json.dumps({"slack": SLACK}), encoding="utf-8")
    store.set_provider_config("telegram", TELEGRAM)
    assert store.load_all() == {"slack": SLACK, "telegram": TELEGRAM}


@pytest.mark.parametrize(
    "link_parent",
    [False, pytest.param(True, marks=pytest.mark.skipif(os.name == "nt", reason="Windows cannot replace a directory symlink with os.replace"))],
)
def test_symlink_rotation_while_acquiring_lock_reloads_the_live_destination(tmp_path, monkeypatch, link_parent):
    if link_parent:
        old = tmp_path / "old" / "runtime-config.json"
        new = tmp_path / "new" / "runtime-config.json"
        link = tmp_path / "current"
        path = link / old.name
        old_target, new_target = old.parent, new.parent
    else:
        old = tmp_path / "old.json"
        new = tmp_path / "new.json"
        link = path = tmp_path / "runtime-config.json"
        old_target, new_target = old, new
    ChannelRuntimeConfigStore(old).set_provider_config("telegram", TELEGRAM)
    ChannelRuntimeConfigStore(new).set_provider_config("slack", SLACK)
    symlink_or_skip(link, old_target, target_is_directory=link_parent)
    store = ChannelRuntimeConfigStore(path)
    real_lock = runtime_config_store._runtime_config_file_lock

    @contextmanager
    def rotate_after_lock(target):
        with real_lock(target):
            if target == old:
                _rotate_link(link, new_target, target_is_directory=link_parent)
            yield

    with monkeypatch.context() as patch:
        patch.setattr(runtime_config_store, "_runtime_config_file_lock", rotate_after_lock)
        store.set_provider_disconnected("telegram")

    assert link.is_symlink()
    assert json.loads(old.read_text(encoding="utf-8")) == {"telegram": TELEGRAM}
    assert ChannelRuntimeConfigStore(path).load_all() == {
        "slack": SLACK,
        "telegram": {"enabled": False, "_runtime_disabled": True},
    }


def test_symlink_rotation_during_publication_replays_only_the_provider_change(tmp_path, monkeypatch):
    path = _path(tmp_path)
    old = path.with_name("old.json")
    new = path.with_name("new.json")
    ChannelRuntimeConfigStore(old).set_provider_config("telegram", TELEGRAM)
    ChannelRuntimeConfigStore(new).set_provider_config("slack", SLACK)
    symlink_or_skip(path, old)
    store = ChannelRuntimeConfigStore(path)
    real_save = store._save
    published = []

    def rotate_during_save(target, data):
        if target == old:
            _rotate_link(path, new)
        real_save(target, data)
        published.append(target)

    monkeypatch.setattr(store, "_save", rotate_during_save)
    store.set_provider_config("wecom", {"enabled": True})

    assert published == [old, new]
    expected = {"slack": SLACK, "wecom": {"enabled": True}}
    assert ChannelRuntimeConfigStore(path).load_all() == expected
    assert store.load_all() == expected


@pytest.mark.parametrize("phase", ["lock", "publication"])
def test_runtime_publication_stops_when_destination_keeps_rotating(tmp_path, monkeypatch, phase):
    path = _path(tmp_path)
    old = path.with_name("old.json")
    new = path.with_name("new.json")
    ChannelRuntimeConfigStore(old).set_provider_config("telegram", TELEGRAM)
    ChannelRuntimeConfigStore(new).set_provider_config("slack", SLACK)
    symlink_or_skip(path, old)
    store = ChannelRuntimeConfigStore(path)
    seen = []

    def rotate(target):
        seen.append(target)
        if len(seen) > 8:
            pytest.fail("Publication attempted a ninth destination")
        _rotate_link(path, new if target == old else old)

    real_lock = runtime_config_store._runtime_config_file_lock
    real_save = store._save

    @contextmanager
    def rotate_after_lock(target):
        with real_lock(target):
            rotate(target)
            yield

    def rotate_after_save(target, data):
        revision = real_save(target, data)
        if "wecom" in data:
            rotate(target)
        return revision

    if phase == "lock":
        monkeypatch.setattr(runtime_config_store, "_runtime_config_file_lock", rotate_after_lock)
    else:
        monkeypatch.setattr(store, "_save", rotate_after_save)

    with pytest.raises(OSError, match="Channel runtime config destination kept changing"):
        store.publish_for_live_update("wecom", lambda _: {"enabled": True})

    assert seen == [old, new] * 4
    assert path.resolve() == old
    assert ChannelRuntimeConfigStore(old).load_all() == {"telegram": TELEGRAM}
    assert ChannelRuntimeConfigStore(new).load_all() == {"slack": SLACK}
