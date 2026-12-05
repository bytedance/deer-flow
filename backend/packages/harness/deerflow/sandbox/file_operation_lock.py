import posixpath
import threading
import weakref

from deerflow.sandbox.sandbox import Sandbox
from deerflow.sandbox.search import collapse_sandbox_path_segments

# Use WeakValueDictionary to prevent memory leak in long-running processes.
# Locks are automatically removed when no longer referenced by any thread.
_LockKey = tuple[str, str]
_FILE_OPERATION_LOCKS: weakref.WeakValueDictionary[_LockKey, threading.Lock] = weakref.WeakValueDictionary()
_FILE_OPERATION_LOCKS_GUARD = threading.Lock()


def _normalize_lock_path(path: str) -> str:
    if not path:
        return ""
    collapsed = collapse_sandbox_path_segments(path)
    normalized = posixpath.normpath(collapsed)
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    return normalized


def get_file_operation_lock_key(sandbox: Sandbox, path: str) -> tuple[str, str]:
    sandbox_id = getattr(sandbox, "id", None)
    if not sandbox_id:
        sandbox_id = f"instance:{id(sandbox)}"
    return sandbox_id, _normalize_lock_path(path)


def get_file_operation_lock(sandbox: Sandbox, path: str) -> threading.Lock:
    lock_key = get_file_operation_lock_key(sandbox, path)
    with _FILE_OPERATION_LOCKS_GUARD:
        lock = _FILE_OPERATION_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _FILE_OPERATION_LOCKS[lock_key] = lock
        return lock
