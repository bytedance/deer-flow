"""Regression tests for crash-safe extensions config writes."""

from __future__ import annotations

import errno
import json
import logging
import multiprocessing
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from support.symlinks import symlink_or_skip

from deerflow.config import extensions_config as extensions_config_module
from deerflow.config.extensions_config import atomic_write_extensions_config, extensions_config_file_lock


def _config_temporary_files(path: Path) -> list[Path]:
    return list(path.parent.glob(".extensions-config.*.tmp"))


def _locked_rmw_worker(
    config_path: str,
    key: str,
    entered: multiprocessing.Queue,
    release_first: multiprocessing.Event,
) -> None:
    import fcntl

    if key == "second":
        flock = fcntl.flock

        def observe_contention(fd, operation):
            if operation != fcntl.LOCK_EX:
                return flock(fd, operation)
            try:
                flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                entered.put("contended")
                return flock(fd, operation)

        fcntl.flock = observe_contention

    path = Path(config_path)
    with extensions_config_file_lock(path):
        data = json.loads(path.read_text(encoding="utf-8"))
        entered.put(key)
        if key == "first":
            if not release_first.wait(timeout=30):
                raise TimeoutError("parent did not release first writer")
        data[key] = True
        atomic_write_extensions_config(path, data)


def test_atomic_write_replaces_config_without_leaving_temp_files(tmp_path: Path) -> None:
    config_path = tmp_path / "extensions_config.json"
    config_path.write_text('{"old": true}', encoding="utf-8")

    atomic_write_extensions_config(
        config_path,
        {
            "mcpServers": {"github": {"enabled": False}},
            "skills": {"research": {"enabled": True}},
        },
    )

    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "mcpServers": {"github": {"enabled": False}},
        "skills": {"research": {"enabled": True}},
    }
    assert _config_temporary_files(config_path) == []


@pytest.mark.parametrize("name_length", [243, 255])
def test_locked_atomic_write_supports_long_config_names(tmp_path: Path, name_length: int) -> None:
    config_path = tmp_path / ("a" * (name_length - len(".json")) + ".json")
    config_path.write_text("{}", encoding="utf-8")
    updated = {"skills": {"research": {"enabled": True}}}

    with extensions_config_file_lock(config_path):
        atomic_write_extensions_config(config_path, updated)

    assert json.loads(config_path.read_text(encoding="utf-8")) == updated
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(os.name != "nt", reason="NTFS component length counts UTF-16 code units")
def test_non_ascii_config_keeps_its_legacy_windows_sidecar(tmp_path: Path) -> None:
    config_path = tmp_path / ("配置" * 45 + ".json")
    config_path.write_text("{}", encoding="utf-8")
    legacy_sidecar = tmp_path / f".{config_path.name}.lock"
    legacy_sidecar.write_bytes(b"\0")

    with extensions_config_file_lock(config_path):
        assert set(tmp_path.iterdir()) == {config_path, legacy_sidecar}


def test_config_lock_coordinates_with_a_legacy_decomposed_sidecar(tmp_path: Path) -> None:
    from deerflow.utils.file_lock import exclusive_file_lock

    config = tmp_path / "E\N{COMBINING ACUTE ACCENT}xtensions.json"
    config.write_text("{}", encoding="utf-8")
    legacy = config.with_name(f".{config.name}.lock")
    with extensions_config_file_lock(config):
        program = """
import os, sys
with open(sys.argv[1], 'a+b') as locked:
    locked.seek(0)
    if os.name == 'nt':
        import msvcrt
        acquire = lambda: msvcrt.locking(locked.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        acquire = lambda: fcntl.flock(locked.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        acquire()
    except OSError as exc:
        import errno
        assert exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK), exc
        print('contended')
    else:
        print('entered')
"""
        result = subprocess.run([sys.executable, "-c", program, str(legacy)], check=True, capture_output=True, text=True, timeout=15)
        assert result.stdout.strip() == "contended"
    with exclusive_file_lock(legacy):
        assert config.read_text(encoding="utf-8") == "{}"


def test_locked_atomic_write_uses_the_same_sidecar_for_config_and_symlink(tmp_path: Path) -> None:
    config_path = tmp_path / "extensions_config.json"
    config_path.write_text("{}", encoding="utf-8")
    alias = tmp_path / "alias.json"
    symlink_or_skip(alias, config_path)
    updated = {"skills": {"research": {"enabled": True}}}

    with extensions_config_file_lock(alias):
        atomic_write_extensions_config(alias, updated)

    with extensions_config_file_lock(config_path):
        assert json.loads(config_path.read_text(encoding="utf-8")) == updated

    assert alias.is_symlink()
    assert {path.name for path in tmp_path.iterdir()} == {config_path.name, alias.name, ".extensions_config.json.lock"}


def test_atomic_write_preserves_original_when_json_dump_fails_mid_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "extensions_config.json"
    original = '{"mcpServers": {"github": {"enabled": true}}, "skills": {}}'
    config_path.write_text(original, encoding="utf-8")

    def fail_after_partial_write(_data, file_handle, **_kwargs) -> None:
        file_handle.write('{"mcpServers":')
        file_handle.flush()
        raise OSError("disk full")

    monkeypatch.setattr(extensions_config_module.json, "dump", fail_after_partial_write)

    with pytest.raises(OSError, match="disk full"):
        atomic_write_extensions_config(
            config_path,
            {"mcpServers": {"github": {"enabled": False}}, "skills": {}},
        )

    assert config_path.read_text(encoding="utf-8") == original
    assert _config_temporary_files(config_path) == []


def test_atomic_write_preserves_original_when_replace_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "extensions_config.json"
    original = '{"mcpServers": {}, "skills": {}}'
    config_path.write_text(original, encoding="utf-8")

    def fail_replace(_source, _destination) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(extensions_config_module.os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        atomic_write_extensions_config(
            config_path,
            {"mcpServers": {"github": {"enabled": True}}, "skills": {}},
        )

    assert config_path.read_text(encoding="utf-8") == original
    assert _config_temporary_files(config_path) == []


def test_atomic_write_preserves_original_when_file_fsync_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "extensions_config.json"
    original = '{"mcpServers": {}, "skills": {}}'
    config_path.write_text(original, encoding="utf-8")

    def fail_fsync(_file_descriptor) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(extensions_config_module.os, "fsync", fail_fsync)

    with pytest.raises(OSError, match="fsync failed"):
        atomic_write_extensions_config(
            config_path,
            {"mcpServers": {"github": {"enabled": True}}, "skills": {}},
        )

    assert config_path.read_text(encoding="utf-8") == original
    assert _config_temporary_files(config_path) == []


def test_atomic_write_falls_back_in_place_when_destination_is_a_mount_point(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Docker mounts extensions_config.json as its own mount point, and the kernel
    answers rename-over-a-mount-point with EBUSY. The write must still land."""
    config_path = tmp_path / "extensions_config.json"
    config_path.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    original_inode = config_path.stat().st_ino

    def refuse_replace(_source, _destination) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(extensions_config_module.os, "replace", refuse_replace)

    atomic_write_extensions_config(
        config_path,
        {"mcpServers": {"github": {"enabled": True}}, "skills": {}},
    )

    assert json.loads(config_path.read_text(encoding="utf-8")) == {
        "mcpServers": {"github": {"enabled": True}},
        "skills": {},
    }
    # The destination inode must survive: replacing it is exactly what the
    # kernel refused, and a mount point that got unlinked would break the mount.
    assert config_path.stat().st_ino == original_inode
    assert _config_temporary_files(config_path) == []


def test_atomic_write_fallback_warns_once_per_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config_path = tmp_path / "extensions_config.json"
    config_path.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")

    def refuse_replace(_source, _destination) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(extensions_config_module.os, "replace", refuse_replace)
    caplog.set_level(logging.DEBUG, logger=extensions_config_module.__name__)

    atomic_write_extensions_config(config_path, {"mcpServers": {"one": {}}, "skills": {}})
    atomic_write_extensions_config(config_path, {"mcpServers": {"two": {}}, "skills": {}})

    fallback_records = [record for record in caplog.records if "Cannot atomically replace" in record.message]
    assert [record.levelno for record in fallback_records] == [logging.WARNING, logging.DEBUG]


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="requires POSIX fork and advisory file locks")
@pytest.mark.parametrize(
    ("first_name", "second_name"),
    [
        ("extensions_config.json", "extensions_config.json"),
        pytest.param("Ⱥ" * 82 + ".json", "ⱥ" * 82 + ".json", id="case-aliases"),
    ],
)
def test_extensions_config_file_lock_serializes_cross_process_read_modify_write(tmp_path: Path, first_name: str, second_name: str) -> None:
    config_path = tmp_path / first_name
    peer_path = tmp_path / second_name
    config_path.write_text("{}", encoding="utf-8")
    if not peer_path.exists() or not peer_path.samefile(config_path):
        pytest.skip("temporary directory does not fold these Unicode case aliases")
    context = multiprocessing.get_context("fork")
    entered = context.Queue()
    release_first = context.Event()

    first = context.Process(target=_locked_rmw_worker, args=(str(config_path), "first", entered, release_first))
    second = context.Process(target=_locked_rmw_worker, args=(str(peer_path), "second", entered, release_first))
    first.start()
    try:
        assert entered.get(timeout=30) == "first"
        second.start()
        result = entered.get(timeout=30)
        if result == "second":
            # Without a shared lock, finish the peer write before the first
            # process publishes its stale snapshot.
            second.join(timeout=10)
            assert second.exitcode == 0
    finally:
        release_first.set()
        for process in (first, second):
            if process.pid is not None:
                process.join(timeout=10)
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=10)
    assert first.exitcode == 0
    assert second.exitcode == 0
    assert json.loads(config_path.read_text(encoding="utf-8")) == {"first": True, "second": True}
    assert result == "contended"
    assert entered.get(timeout=5) == "second"


def test_atomic_write_propagates_non_ebusy_replace_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Only EBUSY means "rename is impossible here"; other errors are real failures."""
    config_path = tmp_path / "extensions_config.json"
    original = '{"mcpServers": {}, "skills": {}}'
    config_path.write_text(original, encoding="utf-8")

    def fail_replace(_source, _destination) -> None:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(extensions_config_module.os, "replace", fail_replace)

    with pytest.raises(OSError, match="Permission denied"):
        atomic_write_extensions_config(
            config_path,
            {"mcpServers": {"github": {"enabled": True}}, "skills": {}},
        )

    assert config_path.read_text(encoding="utf-8") == original
    assert _config_temporary_files(config_path) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits unavailable")
def test_atomic_write_preserves_existing_file_mode(tmp_path: Path) -> None:
    config_path = tmp_path / "extensions_config.json"
    config_path.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    config_path.chmod(0o640)

    atomic_write_extensions_config(
        config_path,
        {"mcpServers": {}, "skills": {"research": {"enabled": False}}},
    )

    assert stat.S_IMODE(config_path.stat().st_mode) == 0o640


def test_atomic_write_updates_symlink_target_without_replacing_symlink(
    tmp_path: Path,
) -> None:
    target_path = tmp_path / "actual-extensions-config.json"
    target_path.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    config_path = tmp_path / "extensions_config.json"
    try:
        config_path.symlink_to(target_path)
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")

    atomic_write_extensions_config(
        config_path,
        {"mcpServers": {"github": {"enabled": False}}, "skills": {}},
    )

    assert config_path.is_symlink()
    assert json.loads(target_path.read_text(encoding="utf-8")) == {
        "mcpServers": {"github": {"enabled": False}},
        "skills": {},
    }
