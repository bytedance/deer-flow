"""Upgrade the physical directories that back user-scoped thread files."""

import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.config.extensions_config import extensions_config_file_lock
from deerflow.config.paths import get_paths, thread_directory_name, thread_id_from_directory
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)
_MARKER = ".user-thread-directories-v1"
_RECOVERY = ".attachment-recovery"
_HOST_MARKER = ".host-thread-user-data-v1"
_HOST_PENDING = _HOST_MARKER + ".pending"


def _directory(path: Path) -> bool:
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"Cannot migrate linked thread storage at {path}. Mount the backing directory here and retry.")
    return path.is_dir()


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


def classify_thread_directories(bucket: Path, thread_ids: Iterable[str], *, user_data_only: bool = False, imported_directory: Callable[[str], Path] | None = None) -> Iterator[tuple[str, Path, bool]]:
    """Compare the recorded IDs to a snapshot of the spellings actually present."""
    expected = defaultdict(set)
    for thread_id in thread_ids:
        expected[thread_id.lower()].add(thread_id)

    groups = defaultdict(list)
    for thread_id, entry in _thread_directories(bucket):
        if not user_data_only or _directory(entry / "user-data"):
            groups[thread_id.lower()].append((thread_id, entry))

    # A retry must preserve the rest of a group already moved into recovery.
    recovering = {tid.lower() for tid, _ in _thread_directories(bucket / _RECOVERY)}
    for key, entries in groups.items():
        observed = {tid for tid, _ in entries}
        variants = expected[key]
        accounted = observed.copy()
        if imported_directory is not None and not variants and len(entries) == 1:
            variants = observed  # The legacy import assigns an unrecorded directory to its default owner.
        missing_ids = variants - observed
        destinations = {tid: imported_directory(tid) for tid in variants} if imported_directory is not None and missing_ids else {}
        # Keep exact owner spellings distinct even on case-insensitive platforms.
        multiple_owners = len({str(path.parent) for path in destinations.values()}) > 1
        for missing in missing_ids:
            # A recorded thread may never have created files. Probe its old
            # spelling on this volume: an existing alias could contain mixed data.
            legacy = bucket / missing
            if user_data_only:
                legacy = legacy / "user-data"
            if os.path.lexists(legacy):
                continue
            if not multiple_owners:
                accounted.add(missing)
            else:
                # The global import can span owners. Account for siblings already
                # moved to their owner's destination before resuming a partial batch.
                target = destinations[missing]
                if _directory(target) and any(entry.name == target.name for entry in target.parent.iterdir()):
                    accounted.add(missing)
        ambiguous = key in recovering or variants != accounted or len(observed) != len(entries)
        for thread_id, source in entries:
            yield thread_id, source, ambiguous


def _upgrade_thread_bucket(bucket: Path, thread_ids: Iterable[str], *, user_data_only: bool = False) -> None:
    for thread_id, source, ambiguous in classify_thread_directories(bucket, thread_ids, user_data_only=user_data_only):
        target = bucket / _RECOVERY / source.name if ambiguous else bucket / thread_directory_name(thread_id)
        if target == source:
            continue
        if ambiguous:
            target.parent.mkdir(mode=0o700, exist_ok=True)
            logger.warning("Preserving thread files with uncertain ownership from %s at %s", source, target)
        if user_data_only:
            if not _directory(target):
                target.mkdir()
            source, target = source / "user-data", target / "user-data"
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
            _upgrade_thread_bucket(bucket, thread_ids, user_data_only=True)
            pending.replace(marker)


def upgrade_user_thread_root(root: Path, rows: Iterable[tuple[str, str | None]]) -> None:
    """Run once per data volume, after old writers stop and before new ones start."""
    marker = root / _MARKER
    with extensions_config_file_lock(marker):
        if marker.exists():
            return
        users = root / "users"
        if _directory(users):
            owners = defaultdict(lambda: defaultdict(set))
            for tid, owner in rows:
                owner = owner or "default"
                owners[owner.lower()][owner].add(tid)
            for user in users.iterdir():
                if _directory(user):
                    # Account spellings can alias on this mount and be distinct on another.
                    ids = set()
                    for spelling, tids in owners.get(user.name.lower(), {}).items():
                        candidate = users / spelling
                        if candidate.exists() and candidate.samefile(user):
                            ids.update(tids)
                    _upgrade_thread_bucket(user / "threads", ids)
        marker.touch()


async def upgrade_user_thread_directories(sf: async_sessionmaker[AsyncSession] | None) -> None:
    if sf is None:
        return
    root = get_paths().base_dir
    if await asyncio.to_thread((root / _MARKER).is_file):
        return
    rows = []
    if await asyncio.to_thread((root / "users").exists):
        async with sf() as session:
            rows = (await session.execute(select(ThreadMetaRow.thread_id, ThreadMetaRow.user_id))).tuples().all()
    await await_drained(asyncio.to_thread(upgrade_user_thread_root, root, rows))
