import os
import threading
import weakref

from deerflow.sandbox.sandbox import Sandbox

# Use WeakValueDictionary to prevent memory leak in long-running processes.
# Locks are automatically removed when no longer referenced by any thread.
_LockKey = tuple[str, str]
_FILE_OPERATION_LOCKS: weakref.WeakValueDictionary[_LockKey, threading.Lock] = weakref.WeakValueDictionary()
_FILE_OPERATION_LOCKS_GUARD = threading.Lock()


def _same_entry_case_insensitive(entry_path: str, parent_dir: str, name: str) -> bool | None:
    """Return True/False if ``name`` has a cased swap to probe, else None."""
    swapped = name.swapcase()
    if swapped == name:
        return None
    try:
        return os.path.samefile(entry_path, os.path.join(parent_dir, swapped))
    except OSError:
        return False


def canonicalize_local_lock_path(path: str) -> str:
    """Canonicalize a local filesystem path according to its filesystem's case rules.

    Resolves symlinks via ``os.path.realpath`` and probes ``os.path.samefile``
    against a case-swapped sibling name on the backing directory/device:
    - On case-insensitive volumes (e.g. default macOS APFS / Windows NTFS),
      aliases such as ``shared.txt`` and ``SHARED.TXT`` fold to the same key.
    - On case-sensitive volumes (e.g. Linux ext4 / case-sensitive APFS),
      distinct spellings remain distinct lock keys.
    - On per-directory case-folded directories inside a case-sensitive volume,
      only the case-folded subtree is folded.
    """
    real = os.path.realpath(path)
    probe = real
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return os.path.normcase(real)
        probe = parent

    try:
        target_dev = os.stat(probe).st_dev
    except OSError:
        return os.path.normcase(real)

    case_insensitive: bool | None = None
    tested_dir: str | None = None

    # When ``real`` does not exist yet and ``probe`` is an existing directory,
    # probe a cased entry inside ``probe`` first so per-directory casefold
    # settings are observed before walking upward.
    if probe != real and os.path.isdir(probe):
        try:
            with os.scandir(probe) as entries:
                for entry in entries:
                    result = _same_entry_case_insensitive(entry.path, probe, entry.name)
                    if result is not None:
                        case_insensitive = result
                        tested_dir = probe
                        break
        except OSError:
            pass

    if case_insensitive is None:
        current = probe
        while True:
            parent = os.path.dirname(current)
            name = os.path.basename(current)
            if not name or parent == current:
                break
            try:
                if os.stat(parent).st_dev != target_dev:
                    break
            except OSError:
                break
            result = _same_entry_case_insensitive(current, parent, name)
            if result is not None:
                case_insensitive = result
                tested_dir = parent
                break
            current = parent

    if not case_insensitive:
        return real

    # Check whether the parent of ``tested_dir`` is also case-insensitive on the
    # same device. If so, fold everything below the mount boundary; otherwise
    # only ``tested_dir``'s children are case-folded.
    fold_root = tested_dir or os.path.dirname(probe)
    volume_wide = False
    if tested_dir is not None:
        ancestor = tested_dir
        while True:
            anc_parent = os.path.dirname(ancestor)
            anc_name = os.path.basename(ancestor)
            if not anc_name or anc_parent == ancestor:
                volume_wide = True
                break
            try:
                if os.stat(anc_parent).st_dev != target_dev:
                    volume_wide = True
                    break
            except OSError:
                break
            anc_result = _same_entry_case_insensitive(ancestor, anc_parent, anc_name)
            if anc_result is not None:
                volume_wide = anc_result
                break
            ancestor = anc_parent

    if volume_wide:
        mount_root = probe
        while True:
            parent = os.path.dirname(mount_root)
            if parent == mount_root:
                break
            try:
                if os.stat(parent).st_dev != target_dev:
                    break
            except OSError:
                break
            mount_root = parent
        fold_root = mount_root

    if fold_root == os.path.dirname(fold_root):
        return real.casefold()
    prefix = fold_root.rstrip(os.sep) + os.sep
    if real.startswith(prefix):
        return prefix + real[len(prefix) :].casefold()
    if real == fold_root:
        return real
    return real.casefold()


def get_file_operation_lock_key(sandbox: Sandbox, path: str) -> tuple[str, str]:
    if isinstance(sandbox, Sandbox):
        return sandbox.file_operation_lock_key(path)
    sandbox_id = getattr(sandbox, "id", None)
    if not sandbox_id:
        sandbox_id = f"instance:{id(sandbox)}"
    return sandbox_id, path


def get_file_operation_lock(sandbox: Sandbox, path: str) -> threading.Lock:
    lock_key = get_file_operation_lock_key(sandbox, path)
    with _FILE_OPERATION_LOCKS_GUARD:
        lock = _FILE_OPERATION_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _FILE_OPERATION_LOCKS[lock_key] = lock
        return lock
