"""Upgrade physical thread directories using the original metadata and volume."""

import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.config.extensions_config import extensions_config_file_lock
from deerflow.config.paths import get_paths, thread_directory_name, thread_id_from_directory
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)
_MARKER = ".user-thread-directories-v1"
_GLOBAL_MARKER = ".global-thread-directories-v1"
_RUNS_MARKER = ".jsonl-thread-directories-v1"
_RECOVERY = ".attachment-recovery"
_HOST_MARKER = ".host-thread-user-data-v1"
_HOST_PENDING = _HOST_MARKER + ".pending"


def _directory(path: Path) -> bool:
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"Cannot migrate linked thread storage at {path}. Mount the backing directory here and retry.")
    return path.is_dir()


def _contains_subtree(entry: Path, name: str | None) -> bool:
    if name is None:
        return True
    child = entry / name
    if _directory(child):
        return True
    if not os.path.lexists(child):
        return False
    if name in {"user-data", "runs"}:
        raise ValueError(f"Expected a directory at {child}")
    return True  # A split legacy workspace may also contain top-level files.


def _thread_directories(bucket: Path) -> Iterator[tuple[str, Path]]:
    if not _directory(bucket):
        return
    for entry in sorted(bucket.iterdir()):
        try:
            thread_id = thread_id_from_directory(entry.name)
        except ValueError:
            continue
        if _directory(entry):
            yield thread_id, entry


def classify_thread_directories(bucket: Path, thread_ids: Iterable[str], *, user_data_only: bool = False, subtree: str | None = None, allow_unrecorded: bool = False) -> Iterator[tuple[str, Path, bool]]:
    """Compare the recorded IDs to a snapshot of the spellings actually present."""
    if user_data_only:
        subtree = "user-data"
    expected = defaultdict(set)
    for thread_id in thread_ids:
        expected[thread_id.lower()].add(thread_id)

    groups = defaultdict(list)
    for thread_id, entry in _thread_directories(bucket):
        if _contains_subtree(entry, subtree):
            groups[thread_id.lower()].append((thread_id, entry))

    # A retry must preserve the rest of a group already moved into recovery.
    recovering = {tid.lower() for tid, _ in _thread_directories(bucket / _RECOVERY)}
    for key, entries in groups.items():
        observed = {tid for tid, _ in entries}
        variants = expected[key]
        accounted = observed.copy()
        if allow_unrecorded and not variants and len(entries) == 1:
            variants = observed  # The legacy import assigns an unrecorded directory to its default owner.
        for missing in variants - observed:
            # A recorded thread may never have created files. Probe its old
            # spelling on this volume: an existing alias could contain mixed data.
            legacy = bucket / missing
            if subtree is not None:
                legacy = legacy / subtree
            if not os.path.lexists(legacy):
                accounted.add(missing)
        ambiguous = key in recovering or variants != accounted or len(observed) != len(entries)
        for thread_id, source in entries:
            yield thread_id, source, ambiguous


def _upgrade_thread_bucket(bucket: Path, thread_ids: Iterable[str], *, subtree: str | None = None) -> None:
    for thread_id, source, ambiguous in classify_thread_directories(bucket, thread_ids, subtree=subtree):
        target = bucket / _RECOVERY / source.name if ambiguous else bucket / thread_directory_name(thread_id)
        if target == source:
            continue
        if ambiguous:
            target.parent.mkdir(mode=0o700, exist_ok=True)
            logger.warning("Preserving thread files with uncertain ownership from %s at %s", source, target)
        if subtree is not None:
            if not _directory(target):
                target.mkdir()
            source, target = source / subtree, target / subtree
        if os.path.lexists(target):
            raise FileExistsError(f"Cannot migrate {source}: {target} already exists")
        source.rename(target)


def is_provisioner_thread_bucket(bucket: Path) -> bool:
    """An interrupted hostPath upgrade also owns this tree until it resumes."""
    return (bucket / _HOST_PENDING).is_file() or (bucket / _HOST_MARKER).is_file()


def upgrade_thread_bucket(bucket: Path, thread_ids: Iterable[str], *, user_data_only: bool = False) -> None:
    """User buckets share their root marker; a standalone hostPath owns its marker."""
    if not user_data_only:
        _upgrade_thread_bucket(bucket, thread_ids)
        return
    if not _directory(bucket):
        raise FileNotFoundError(bucket)
    marker = bucket / _HOST_MARKER
    with extensions_config_file_lock(marker):
        if not marker.is_file():
            pending = bucket / _HOST_PENDING
            pending.touch()
            _upgrade_thread_bucket(bucket, thread_ids, subtree="user-data")
            pending.replace(marker)


def upgrade_user_thread_root(root: Path, rows: Iterable[tuple[str, str | None]] | None) -> None:
    """Run once per data volume, after old writers stop and before new ones start."""
    marker = root / _MARKER
    with extensions_config_file_lock(marker):
        if marker.exists():
            return
        users = root / "users"
        if _directory(users):
            owners = defaultdict(lambda: defaultdict(set))
            for tid, owner in rows or ():
                owner = owner or "default"
                owners[owner.lower()][owner].add(tid)
            for user in users.iterdir():
                if _directory(user):
                    if rows is None and next(_thread_directories(user / "threads"), None) is not None:
                        raise RuntimeError(f"Existing user workspaces at {users} need an offline upgrade_user_thread_root with the original thread owners")
                    # Account spellings can alias on this mount and be distinct on another.
                    ids = set()
                    for spelling, tids in owners.get(user.name.lower(), {}).items():
                        candidate = users / spelling
                        if candidate.exists() and candidate.samefile(user):
                            ids.update(tids)
                    _upgrade_thread_bucket(user / "threads", ids)
        marker.touch()


def upgrade_global_thread_root(root: Path, thread_ids: Iterable[str] | None, *, runs_only: bool = False) -> None:
    """Upgrade a legacy data root, or just the JSONL runs on a separate volume."""
    marker = root / (_RUNS_MARKER if runs_only else _GLOBAL_MARKER)
    bucket = root / "threads"
    with extensions_config_file_lock(root / _GLOBAL_MARKER):
        if marker.is_file() or (root / _GLOBAL_MARKER).is_file():
            return
        if (bucket / _HOST_PENDING).exists():
            raise RuntimeError(f"Finish the interrupted provisioner upgrade at {bucket} before upgrading thread storage")
        # Separate volumes may later be mounted as the main data root. Keep
        # already-upgraded subtrees in place when rejoining a split directory.
        protected = set()
        if is_provisioner_thread_bucket(bucket):
            protected.add("user-data")
        if (root / _RUNS_MARKER).is_file():
            protected.add("runs")
        if runs_only:
            subtrees = ["runs"]
        elif protected:
            subtrees = sorted({child.name for _, entry in _thread_directories(bucket) for child in entry.iterdir()} - protected)
        else:
            subtrees = [None]
        ids = tuple(thread_ids) if thread_ids is not None else None
        for subtree in subtrees:
            if ids is None:
                if any(_contains_subtree(entry, subtree) for _, entry in _thread_directories(bucket)):
                    raise RuntimeError(f"Existing thread files at {bucket} need an offline upgrade_global_thread_root with the original thread IDs")
            else:
                _upgrade_thread_bucket(bucket, ids, subtree=subtree)
        if protected and not runs_only:
            # A prior subtree upgrade may have left the old shell beside its
            # canonical sibling. The legacy importer inventories both names.
            for tid, entry in _thread_directories(bucket):
                canonical = bucket / thread_directory_name(tid)
                if entry != canonical and canonical.is_dir() and not any(entry.iterdir()):
                    entry.rmdir()
        marker.touch()


async def upgrade_user_thread_directories(sf: async_sessionmaker[AsyncSession] | None, *, jsonl_root: Path | None = None) -> None:
    def pending():
        root = get_paths().base_dir
        global_roots = [(root, False)]
        if jsonl_root is not None and jsonl_root.resolve() != root.resolve():
            global_roots.append((jsonl_root, True))
        users = not (root / _MARKER).is_file()
        roots = [(path, runs_only) for path, runs_only in global_roots if not (path / _GLOBAL_MARKER).is_file() and not (runs_only and (path / _RUNS_MARKER).is_file())]
        needs_rows = (users and (root / "users").is_dir()) or any((path / "threads").is_dir() for path, _ in roots)
        return root, users, roots, needs_rows

    root, users, roots, needs_rows = await asyncio.to_thread(pending)
    rows = []
    if sf is not None and needs_rows:
        async with sf() as session:
            rows = (await session.execute(select(ThreadMetaRow.thread_id, ThreadMetaRow.user_id))).tuples().all()
    if users:
        await await_drained(asyncio.to_thread(upgrade_user_thread_root, root, rows if sf is not None else None))
    for path, runs_only in roots:
        thread_ids = [tid for tid, _ in rows] if sf is not None else None
        await await_drained(asyncio.to_thread(upgrade_global_thread_root, path, thread_ids, runs_only=runs_only))
