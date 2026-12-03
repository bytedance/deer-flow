"""Red/green regression: retire() must survive a peer fencing concurrently.

`retire()` unlinks every record then calls `directory.rmdir()` unguarded.
Between `iterdir()` and `rmdir()`, a concurrent `mark()` — a peer fencing the
same logical sandbox — can create a fresh record, so `rmdir()` fails with
ENOTEMPTY and the exception escapes into `_retire_absent_quarantine`'s
teardown path. Its sibling `retire_replaced_generations()` guards the identical
`rmdir` with `try/except OSError` for exactly this reason; `retire()` does not.

Deterministic: the race is replayed by wrapping `Path.rmdir` so a peer record
lands between the `iterdir()` and the `rmdir()` call.
The `rmdir()` window above is closed. Two windows ahead of it are not, in both
`retire()` and `retire_replaced_generations()`: the `iterdir()` listing and each
`record.unlink()`. A peer running the same teardown one step ahead can remove the
directory, or one record, in exactly those windows, and the `FileNotFoundError`
then escapes the unwrapped `_retire_absent_quarantine()` call at the top of
sandbox creation. The class already reports that interleaving as a normal answer
two methods away: `_exists()` maps it to "no quarantine" and `contains()` catches
it on its own listing. The cases below replay each remaining window by
monkeypatching `Path.iterdir` or `Path.unlink`, so they stay deterministic.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from deerflow.community.aio_sandbox.quarantine import DockerTeardownTarget, SandboxQuarantine
from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo


def test_retire_survives_a_peer_fencing_between_listing_and_rmdir(tmp_path, monkeypatch):
    """A peer's mark() landing after retire()'s iterdir() must not raise out of retire().

    The fence the peer wrote is the live one; the directory must simply be left
    in place (not removed), so the peer's fence survives and teardown does not
    abort with an unhandled OSError.
    """
    store = SandboxQuarantine(tmp_path, "provisioner")
    info = SandboxInfo("thread-sandbox", "http://sandbox", container_id="gen-1")
    store.mark(info)
    directory = tmp_path / store._key("provisioner") / store._key("thread-sandbox")

    real_rmdir = Path.rmdir

    def racing_rmdir(self):
        if self == directory:
            # Peer fences the live generation right after retire() listed the dir.
            (self / store._key("gen-2")).touch()
        return real_rmdir(self)

    monkeypatch.setattr(Path, "rmdir", racing_rmdir)

    store.retire(info)  # must not raise

    assert directory.exists()
    assert (directory / store._key("gen-2")).exists()


@pytest.mark.parametrize("method", ["retire", "retire_replaced_generations"])
def test_teardown_survives_the_directory_disappearing_before_the_listing(tmp_path, monkeypatch, method):
    """A peer finishing its teardown first leaves nothing to remove, and must not raise.

    `_exists()` reported the directory, then the peer unlinked every record and
    removed it, so the listing itself fails with FileNotFoundError. The
    `contains()` listing two methods above already treats this exact
    interleaving as "the fence is gone"; neither teardown loop does.
    """
    store = SandboxQuarantine(tmp_path, "provisioner")
    info = SandboxInfo("thread-sandbox", "http://sandbox", container_id="gen-1")
    store.mark(info)
    directory = tmp_path / store._key("provisioner") / store._key("thread-sandbox")

    real_iterdir = Path.iterdir
    raced = []

    def racing_iterdir(self):
        if self == directory and not raced:
            raced.append(self)
            # The peer's retire() completes inside our own teardown window.
            for record in list(real_iterdir(self)):
                record.unlink()
            Path.rmdir(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", racing_iterdir)

    getattr(store, method)(info)  # must not raise

    assert not directory.exists()


def test_retire_survives_a_record_disappearing_mid_loop(tmp_path, monkeypatch):
    """A peer's unlink landing between the listing and ours must not abort the loop.

    Two generations are fenced. The peer drops the first record after `retire()`
    listed the directory, so `record.unlink()` fails on a name that is already
    gone while the second record and the `rmdir()` still need the loop to finish.
    """
    store = SandboxQuarantine(tmp_path, "provisioner")
    info = SandboxInfo("thread-sandbox", "http://sandbox", container_id="gen-1")
    for container_id in ("gen-1", "gen-2"):
        store.mark(SandboxInfo("thread-sandbox", "http://sandbox", container_id=container_id))
    directory = tmp_path / store._key("provisioner") / store._key("thread-sandbox")
    raced_record = directory / store._key("gen-1")

    real_unlink = Path.unlink
    raced = []

    def racing_unlink(self):
        if self == raced_record and not raced:
            raced.append(self)
            real_unlink(self)
        return real_unlink(self)

    monkeypatch.setattr(Path, "unlink", racing_unlink)

    store.retire(info)  # must not raise

    assert not raced_record.exists()
    # The loop reached the second record, so the emptied directory was removed.
    assert not directory.exists()


def test_retire_replaced_generations_keeps_the_live_fence_when_a_peer_drops_a_stale_one_first(tmp_path, monkeypatch):
    """The prune path must survive losing a stale record mid-loop and still keep the live fence.

    `retire_replaced_generations()` skips the live generation's record by design.
    A peer unlinking the stale record first raises inside the loop, before the
    live record is even reached, so the prune aborts with FileNotFoundError.
    """
    store = SandboxQuarantine(tmp_path, "provisioner")
    stale = SandboxInfo("thread-sandbox", "http://sandbox", container_id="gen-1")
    live = SandboxInfo("thread-sandbox", "http://sandbox", container_id="gen-2")
    store.mark(stale)
    store.mark(live)
    directory = tmp_path / store._key("provisioner") / store._key("thread-sandbox")
    raced_record = directory / store._key("gen-1")

    real_unlink = Path.unlink
    raced = []

    def racing_unlink(self):
        if self == raced_record and not raced:
            raced.append(self)
            real_unlink(self)
        return real_unlink(self)

    monkeypatch.setattr(Path, "unlink", racing_unlink)

    store.retire_replaced_generations(live)  # must not raise

    assert not raced_record.exists()
    assert (directory / store._key("gen-2")).exists()
    assert directory.exists()


def test_docker_teardown_snapshots_survive_restart_and_retire_only_their_generation(tmp_path):
    store = SandboxQuarantine(tmp_path, "local:boxes")
    a = DockerTeardownTarget("same-id", "a" * 64)
    b = DockerTeardownTarget("same-id", "b" * 64)
    unknown = SandboxInfo("same-id", "")
    for target in (a, b):
        store.mark(SandboxInfo(target.sandbox_id, "", container_id=target.container_id))
        assert store.save_teardown(target) == target
    captured = replace(a, proxy_id="1" * 64, network_ids=("2" * 64,), resources_captured=True)
    assert store.save_teardown(captured) == captured

    restarted = SandboxQuarantine(tmp_path, "local:boxes")
    assert restarted.save_teardown(a) == captured
    assert restarted.save_teardown(replace(captured, proxy_id="9" * 64)) == captured
    assert set(restarted.pending_teardowns("same-id")) == {captured, b}
    assert set(restarted.pending_teardowns()) == {captured, b}
    assert not restarted.pending_teardowns("other-id")
    assert not SandboxQuarantine(tmp_path, "local:another-provider").pending_teardowns()

    restarted.retire_teardown(captured)
    assert restarted.pending_teardowns("same-id") == [b]
    assert not restarted.contains(SandboxInfo("same-id", "", container_id=a.container_id))
    assert restarted.contains(SandboxInfo("same-id", "", container_id=b.container_id))
    restarted.mark(unknown)
    restarted.retire_teardown(captured)
    restarted.retire_teardown(b)
    assert not restarted.pending_teardowns()
    assert restarted.contains(unknown)
    assert restarted.contains(SandboxInfo("same-id", "", container_id="future"))


def test_docker_intent_is_not_a_wildcard_quarantine_and_survives_legacy_retire(tmp_path):
    store = SandboxQuarantine(tmp_path, "local")
    a = DockerTeardownTarget("same-id", "a" * 64)
    store.save_teardown(a)
    store.retire(SandboxInfo("same-id", ""))
    store.retire_replaced_generations(SandboxInfo("same-id", "", container_id="b" * 64))
    assert store.pending_teardowns() == [a]
    b = SandboxInfo("same-id", "", container_id="b" * 64)
    assert not store.contains(b)

    # An empty legacy directory can be the surviving part of a crashed mark();
    # an explicit intent that never wrote that marker cannot retire it.
    store._directory(b).mkdir(mode=0o700)
    store.retire_teardown(a)
    assert store.contains(b)


def test_failed_auxiliary_snapshot_publication_leaves_original_teardown_intent(tmp_path, monkeypatch):
    store = SandboxQuarantine(tmp_path, "local")
    target = DockerTeardownTarget("box", "c" * 64)
    captured = replace(target, proxy_id="d" * 64, resources_captured=True)
    store.save_teardown(target)

    def fail_publish(*args):
        raise OSError("simulated publication failure")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", fail_publish)
        with pytest.raises(OSError, match="publication failure"):
            store.save_teardown(captured)
    replay = SandboxQuarantine(tmp_path, "local")
    assert replay.pending_teardowns("box") == [target]
    assert replay.save_teardown(captured) == captured


def test_restored_docker_intent_refuses_auxiliary_resource_names(tmp_path):
    store = SandboxQuarantine(tmp_path, "local")
    target = DockerTeardownTarget("box", "a" * 64, proxy_id="b" * 64, resources_captured=True)
    store.save_teardown(target)
    record = store._teardown_path(target)
    data = json.loads(record.read_text(encoding="utf-8"))
    data["proxy_id"] = "deer-flow-netproxy-box"
    record.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="full physical resource IDs"):
        store.pending_teardowns("box")
