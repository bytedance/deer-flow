"""Contention-only retries for non-blocking advisory file locks."""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_RETRY_INTERVAL_SECONDS = 0.2


def open_lock_file(path: Path) -> int:
    """Open or create a sidecar lock file without taking the exclusive lock."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "File lock must be a regular file", path)
    except Exception:
        os.close(fd)
        raise
    return fd


def lock_open_fd(fd: int) -> None:
    """Take the exclusive advisory lock on an already opened sidecar."""
    if os.name == "nt":
        import msvcrt

        # msvcrt locks one byte at the current offset; a retained descriptor
        # must start at 0 so a later unlock hits the same byte.
        os.lseek(fd, 0, os.SEEK_SET)
        retry_until_locked(lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1))
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX)


def unlock_open_fd(fd: int) -> None:
    """Release the exclusive advisory lock without closing the sidecar."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def hold_open_lock_fd(fd: int) -> Iterator[None]:
    """Hold the exclusive lock on *fd* for the duration of the block."""
    lock_open_fd(fd)
    try:
        yield
    finally:
        unlock_open_fd(fd)


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """Hold a stable sidecar lock across threads and processes until the worker exits."""
    fd = open_lock_file(path)
    try:
        with hold_open_lock_fd(fd):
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
