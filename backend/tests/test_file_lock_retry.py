"""Portable contention/error/deadline semantics for advisory lock retries."""

import asyncio
import errno
import os
import subprocess
import sys
from unicodedata import normalize

import pytest

from deerflow.utils.file_lock import advisory_file_lock, advisory_lock_path, retry_until_locked
from deerflow.utils.host_paths import path_component_length, path_component_limit


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EAGAIN, errno.EDEADLK])
def test_contention_retries_until_acquisition_succeeds(error_number):
    attempts = 0
    sleeps = []

    def acquire():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError(error_number, "Contended")

    retry_until_locked(acquire, sleep=sleeps.append)

    assert attempts == 3
    assert sleeps == [0.2, 0.2]


@pytest.mark.parametrize("error_number", [errno.EBADF, errno.EINVAL, errno.EIO, errno.EPERM, None])
def test_permanent_error_is_propagated_without_retry(error_number):
    error = OSError(error_number, "Permanent error")
    sleeps = []

    def acquire():
        raise error

    with pytest.raises(OSError) as caught:
        retry_until_locked(acquire, sleep=sleeps.append)

    assert caught.value is error
    assert sleeps == []


def test_deadline_caps_the_final_sleep_and_reports_timeout():
    now = 10.0
    sleeps = []

    def acquire():
        raise OSError(errno.EAGAIN, "Contended")

    def sleep(delay):
        nonlocal now
        sleeps.append(delay)
        now += delay

    with pytest.raises(TimeoutError, match="test deadline"):
        retry_until_locked(acquire, deadline=10.45, sleep=sleep, monotonic=lambda: now, timeout_message="test deadline")

    assert sleeps == pytest.approx([0.2, 0.2, 0.05])
    assert now == pytest.approx(10.45)


def test_check_can_cancel_between_contended_attempts():
    attempts = 0
    checks = 0
    sleeps = []

    def check():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise asyncio.CancelledError

    def acquire():
        nonlocal attempts
        attempts += 1
        raise OSError(errno.EAGAIN, "Contended")

    with pytest.raises(asyncio.CancelledError):
        retry_until_locked(acquire, check=check, sleep=sleeps.append)

    assert attempts == 1
    assert sleeps == [0.2]


def test_check_errors_are_not_treated_as_lock_contention():
    error = OSError(errno.EACCES, "Denied by check")
    attempts = []
    sleeps = []

    def check():
        raise error

    with pytest.raises(OSError) as caught:
        retry_until_locked(lambda: attempts.append(True), check=check, sleep=sleeps.append)

    assert caught.value is error
    assert attempts == sleeps == []


def test_normalization_aliases_share_a_sidecar_at_the_component_limit(tmp_path):
    limit = path_component_limit(tmp_path)
    repetitions = (limit - len(".json")) // path_component_length("e\N{COMBINING ACUTE ACCENT}")
    composed = "é" * repetitions + ".json"
    decomposed = normalize("NFD", composed)
    assert path_component_length(decomposed) <= limit
    assert path_component_length(f".{composed}.lock") <= limit < path_component_length(f".{decomposed}.lock")

    assert advisory_lock_path(tmp_path / composed) == advisory_lock_path(tmp_path / decomposed)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("Ⱥ" * 82 + ".json", "ⱥ" * 82 + ".json", id="case-crosses-byte-limit"),
        pytest.param("É" * 82 + ".json", "e\N{COMBINING ACUTE ACCENT}" * 82 + ".json", id="case-and-decomposition-long"),
        pytest.param("Écho.json", "e\N{COMBINING ACUTE ACCENT}cho.json", id="case-and-decomposition-short"),
        pytest.param("Config.JSON", "config.json", id="ascii"),
    ],
)
def test_case_and_normalization_aliases_choose_the_same_lock(tmp_path, first, second):
    assert advisory_lock_path(tmp_path / first).name == advisory_lock_path(tmp_path / second).name


@pytest.mark.skipif(os.name == "nt", reason="ext4 casefold uses UTF-8 filename lengths")
@pytest.mark.parametrize(
    ("repetitions", "ignorable"),
    [(82, "\N{SOFT HYPHEN}"), (81, "\N{VARIATION SELECTOR-17}")],
    ids=["both-hashed", "alias-crosses-length-limit"],
)
def test_casefold_ignorable_aliases_choose_the_same_lock(tmp_path, repetitions, ignorable):
    target = tmp_path / ("é" * repetitions + ".json")
    alias = target.with_name(ignorable + target.name)

    assert advisory_lock_path(target) == advisory_lock_path(alias)


@pytest.mark.skipif(os.name == "nt", reason="POSIX NAME_MAX override")
def test_sidecar_respects_small_component_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "pathconf", lambda directory, key: 14)
    upper = tmp_path / "ABCDEFgh.json"
    lower = tmp_path / "abcdefgh.json"
    sidecar = advisory_lock_path(upper)
    assert sidecar == advisory_lock_path(lower)
    assert path_component_length(sidecar.name) <= 14
    assert sidecar.name.startswith(".lock-")


@pytest.mark.skipif(os.name != "nt", reason="requires ordinary Win32 path aliases")
@pytest.mark.parametrize("alias", ["config.json.", "config.json ", "Config.JSON", "ⱥ.json"])
def test_win32_file_aliases_contend_on_the_same_sidecar(tmp_path, alias):
    target = tmp_path / ("Ⱥ.json" if alias == "ⱥ.json" else "config.json")
    target.write_text("{}", encoding="utf-8")
    alias_path = tmp_path / alias
    if not alias_path.exists() or not alias_path.samefile(target):
        pytest.skip("volume does not treat these names as aliases")

    probe_alias_lock = """
import errno
import msvcrt
import sys
from pathlib import Path

from deerflow.utils.file_lock import advisory_lock_path

with advisory_lock_path(Path(sys.argv[1])).open("a+b") as handle:
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as error:
        assert error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        print("contended")
    else:
        print("acquired")
"""
    with advisory_file_lock(target):
        peer = subprocess.run([sys.executable, "-c", probe_alias_lock, str(alias_path)], check=True, capture_output=True, text=True, timeout=30)
    assert peer.stdout.strip() == "contended"


@pytest.mark.skipif(os.name != "nt", reason="Windows CRT sidecar initialization")
@pytest.mark.parametrize("preexisting", [False, True])
def test_legacy_windows_writer_can_open_a_sidecar_held_by_a_new_writer(tmp_path, preexisting):
    target = tmp_path / "config.json"
    sidecar = tmp_path / ".config.json.lock"
    if preexisting:
        sidecar.touch()

    legacy_probe = """
import errno
import msvcrt
import os
import sys

with open(sys.argv[1], "a+b") as handle:
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(bytes(1))
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as error:
        assert error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
        print("contended")
    else:
        print("acquired")
"""
    command = [sys.executable, "-c", legacy_probe, str(sidecar)]
    with advisory_file_lock(target):
        locked = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)
        assert locked.stdout.strip() == "contended"
    unlocked = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)
    assert unlocked.stdout.strip() == "acquired"
