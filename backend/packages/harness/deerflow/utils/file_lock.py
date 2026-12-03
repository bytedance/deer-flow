"""Contention-only retries for non-blocking advisory file locks."""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from unicodedata import normalize

from deerflow.utils.host_paths import normalized_filename, path_component_length, path_component_limit

LOCK_RETRY_INTERVAL_SECONDS = 0.2


def initialize_windows_lock_byte(fd: int) -> None:
    """Seed a legacy-compatible sidecar even if a peer seeds and locks it first."""
    if os.fstat(fd).st_size == 0:
        try:
            os.write(fd, b"\0")
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or os.fstat(fd).st_size == 0:
                raise
    os.lseek(fd, 0, os.SEEK_SET)


@contextmanager
def exclusive_file_lock(path: Path, *, mode: int = 0o600, initialize_windows_byte: bool = False) -> Iterator[None]:
    """Hold a stable sidecar lock across threads and processes until the worker exits."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "File lock must be a regular file", path)
        if os.name == "nt":
            import msvcrt

            if initialize_windows_byte:
                initialize_windows_lock_byte(fd)
            retry_until_locked(lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1))
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def retry_until_locked(
    acquire: Callable[[], None],
    *,
    interval: float = LOCK_RETRY_INTERVAL_SECONDS,
    deadline: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    check: Callable[[], None] | None = None,
    timeout_message: str = "File lock acquisition timed out",
) -> None:
    """Retry only contention, optionally bounded by an absolute monotonic deadline.

    Windows' blocking ``msvcrt.LK_LOCK`` gives up after about ten seconds.
    Callers instead acquire with ``LK_NBLCK`` and choose their own deadline;
    omitting it preserves an indefinite wait. Sleep/clock injection keeps
    tests local rather than replacing functions on the shared time module.
    """
    while True:
        if check is not None:
            check()
        try:
            acquire()
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            delay = interval
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError(timeout_message) from None
                delay = min(delay, remaining)
            sleep(delay)


def advisory_lock_path(path: Path) -> Path:
    """Return a bounded sidecar name shared by case and normalization aliases."""
    target_path = Path(path).absolute()
    # Some casefold volumes ignore characters such as soft hyphens. Use the
    # same identity for the length decision and the digest so an alias cannot
    # select a different namespace. Extra contention on other volumes is safe.
    name = normalized_filename(target_path)
    lock_name = f".{name}.lock"
    limit = path_component_limit(target_path.parent)
    # A filesystem may store the decomposed spelling even when given NFC.
    if max(path_component_length(lock_name), path_component_length(normalize("NFD", lock_name))) > limit:
        # This namespace is disjoint from legacy names ending in ".lock".
        lock_name = f".lock-{sha256(os.fsencode(name)).hexdigest()}"[:limit]
    return target_path.with_name(lock_name)


def legacy_advisory_lock_path(target: Path, acquired_lock: Path) -> Path | None:
    """Find a separate, writable-length legacy sidecar after acquiring the current lock."""
    legacy = target.with_name(f".{target.name}.lock")
    if os.fspath(legacy) == os.fspath(acquired_lock):
        return None
    if path_component_length(legacy.name) > path_component_limit(legacy.parent):
        return None
    try:
        return None if legacy.samefile(acquired_lock) else legacy
    except FileNotFoundError:
        return legacy
    except OSError as exc:
        # A volume can reject a sidecar after normalizing the component.
        if exc.errno == errno.ENAMETOOLONG:
            return None
        raise


@contextmanager
def advisory_file_lock(path: Path, *, legacy_target: Path | None = None) -> Iterator[None]:
    """Lock the directory entry that the caller will mutate or replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = advisory_lock_path(path)
    # Keep the lock file across replacement, deletion and recreation. Unlinking
    # it would let a new writer lock a different inode while peers still wait.
    with ExitStack() as locks:
        locks.enter_context(exclusive_file_lock(lock_path, mode=0o666, initialize_windows_byte=True))
        if legacy_target is not None and (legacy_lock := legacy_advisory_lock_path(legacy_target, lock_path)) is not None:
            locks.enter_context(exclusive_file_lock(legacy_lock, mode=0o666, initialize_windows_byte=True))
        yield
