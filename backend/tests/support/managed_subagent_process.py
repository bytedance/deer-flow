"""Spawn entry points for managed subagent file store tests."""

import errno
import os
from contextlib import nullcontext

from deerflow.persistence.managed_subagents import file as managed_file
from deerflow.persistence.managed_subagents.file import FileManagedSubagentStore


def update_file_mcp_plugins(home, name, first_read, release_lock, pause_after_replace=False):
    os.environ["DEER_FLOW_HOME"] = home

    def pause():
        first_read.set()
        if not release_lock.wait(120):
            raise TimeoutError("First writer was not released")

    if pause_after_replace:
        replace = os.replace

        def publish_then_pause(src, dst):
            replace(src, dst)
            pause()

        os.replace = publish_then_pause

    def update(current):
        if not pause_after_replace:
            pause()
        return current.model_copy(update={"mcp_plugins": ["deployment-id"]})

    FileManagedSubagentStore().update_with(name, update)


def update_file_description(home, name, first_read, progress, lock_enabled=True):
    os.environ["DEER_FLOW_HOME"] = home
    if not lock_enabled:
        managed_file.advisory_file_lock = nullcontext

    # Observe a real rejected nonblocking attempt on the descriptor chosen
    # by the store, then let production acquire the lock as usual.
    if os.name == "nt":
        import msvcrt

        lock = msvcrt.locking

        reported = False

        def observe(fd, mode, count):
            nonlocal reported
            if mode == msvcrt.LK_LOCK:
                try:
                    lock(fd, msvcrt.LK_NBLCK, count)
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    progress.send("contended")
                else:
                    lock(fd, msvcrt.LK_UNLCK, count)
            try:
                lock(fd, mode, count)
            except OSError as error:
                if mode == msvcrt.LK_NBLCK and error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    if not reported:
                        progress.send("contended")
                        reported = True
                raise

        msvcrt.locking = observe
    else:
        import fcntl

        lock = fcntl.flock

        def observe(fd, mode):
            if mode == fcntl.LOCK_EX:
                try:
                    lock(fd, mode | fcntl.LOCK_NB)
                except BlockingIOError:
                    progress.send("contended")
                else:
                    lock(fd, fcntl.LOCK_UN)
            lock(fd, mode)

        fcntl.flock = observe

    with progress:
        progress.send("ready")
        if not first_read.wait(180):
            raise TimeoutError("First writer did not reach its transform")
        FileManagedSubagentStore().update_with(name, lambda current: current.model_copy(update={"description": "Updated by second writer"}))
        progress.send("updated")
