"""Contention-only retries for non-blocking advisory file locks."""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from unicodedata import normalize

from deerflow.utils.host_paths import path_component_length

LOCK_RETRY_INTERVAL_SECONDS = 0.2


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

            if initialize_windows_byte and os.fstat(fd).st_size == 0:
                # Legacy writers seed empty files before locking. Seed while the
                # byte is still unlocked so they can wait on the same sidecar.
                try:
                    os.write(fd, b"\0")
                except OSError as error:
                    # A peer may have seeded and locked it since our fstat.
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or os.fstat(fd).st_size == 0:
                        raise
                os.lseek(fd, 0, os.SEEK_SET)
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
    """Return the sidecar for a directory entry, keeping legacy names when they fit."""
    target_path = Path(path).absolute()
    lock_name = f".{target_path.name}.lock"
    # Size the decomposed spelling so normalization aliases choose the same
    # namespace even when only one supplied spelling fits as a legacy sidecar.
    decomposed = normalize("NFD", lock_name)
    if path_component_length(decomposed) > 255:
        # Keep short names compatible with already-running writers. The hashed
        # namespace cannot collide with a legacy name ending in ".lock".
        # Make aliases agree on case-insensitive and normalization-insensitive
        # volumes. On case-sensitive volumes such aliases may share a lock.
        name = normalize("NFC", normalize("NFD", target_path.name).casefold())
        lock_name = f".lock-{sha256(os.fsencode(name)).hexdigest()}"
    elif path_component_length(lock_name) > 255:
        # A canonically equivalent spelling can be shorter (for example, K).
        lock_name = decomposed

    return target_path.with_name(lock_name)


@contextmanager
def advisory_file_lock(path: Path) -> Iterator[None]:
    """Lock the directory entry that the caller will mutate or replace."""
    lock_path = advisory_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock file across replacement, deletion and recreation. Unlinking
    # it would let a new writer lock a different inode while peers still wait.
    with exclusive_file_lock(lock_path, mode=0o666, initialize_windows_byte=True):
        yield
