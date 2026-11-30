"""One-time upgrade from raw thread IDs to case-independent directory names."""

import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.config.paths import get_paths
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.utils.file_io import await_drained
from deerflow.utils.file_lock import sidecar_file_lock
from deerflow.utils.thread_id import THREAD_RECOVERY_DIR, thread_directory_name, thread_id_from_directory, validate_thread_id

logger = logging.getLogger(__name__)
DIRECTORY_LAYOUT_MARKER = ".thread-directory-layout-v4"
EVENT_LAYOUT_MARKER = ".jsonl-directory-layout-v4"


def _is_storage_directory(path: Path) -> bool:
    # Skipping a linked bucket leaves its raw IDs reachable through the Gateway.
    # Following it could rename directories outside the data root.
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"Cannot upgrade linked thread storage at {path}. Mount the backing directory here as a regular directory and retry.")
    return path.is_dir()


def thread_directory_entries(bucket: Path) -> list[tuple[str, Path]]:
    entries = []
    if _is_storage_directory(bucket):
        for source in sorted(bucket.iterdir()):
            try:
                thread_id = thread_id_from_directory(source.name) if source.name.startswith("~") else validate_thread_id(source.name)
            except ValueError:
                continue
            if _is_storage_directory(source):
                entries.append((thread_id, source))
    return entries


def group_spellings(thread_ids: Iterable[str]) -> dict[str, set[str]]:
    groups = defaultdict(set)
    for thread_id in thread_ids:
        groups[thread_id.lower()].add(thread_id)
    return groups


@dataclass(frozen=True)
class ThreadDirectoryMove:
    thread_id: str
    source: Path
    target: Path
    rejoin_events: bool = False

    def apply(self) -> None:
        if self.rejoin_events:
            # Assemble the thread in its original directory so its permissions
            # survive. Each rename leaves a layout the next run can finish.
            events = self.target / "runs"
            if _is_storage_directory(events):
                apply_directory_move(events, self.source / "runs")
            self.target.rmdir()
        apply_directory_move(self.source, self.target)


def _event_only_pair(source: Path, target: Path) -> bool:
    children = list(target.iterdir())
    if not children:
        # A previous full migration stopped after moving runs back to source.
        return _is_storage_directory(source / "runs")
    return children == [target / "runs"] and not os.path.lexists(source / "runs") and _is_storage_directory(children[0])


def thread_directory_plan(
    bucket: Path,
    entries: list[tuple[str, Path]],
    expected: dict[str, set[str]],
    *,
    allow_unowned: bool = False,
    recheck: str = "",
    ambiguous_groups: set[str] | None = None,
    runs_only: bool = False,
    event_layout: bool = False,
) -> Iterator[ThreadDirectoryMove]:
    """Plan against one snapshot before renaming any of the observed spellings."""
    observed = group_spellings(thread_id for thread_id, _ in entries)
    recovering = set(ambiguous_groups or ())
    recovery = bucket / THREAD_RECOVERY_DIR
    if _is_storage_directory(recovery):
        for saved in recovery.iterdir():
            spelling = saved.name.removeprefix("jsonl~").removeprefix("v2~").removeprefix("v3~")
            try:
                recovered_id = thread_id_from_directory(spelling) if spelling.startswith("~") else spelling
            except ValueError:
                continue
            recovering.add(recovered_id.lower())

    observed_names = {source.name for _, source in entries}
    rejoined = set()
    for thread_id, source in entries:
        # Entries are sorted: a raw ASCII ID precedes its "~"-encoded name.
        if source in rejoined:
            continue
        key = thread_id.lower()
        variants = expected.get(key, set())
        # A copied backup may have lost the source volume's case folding.
        # Require an actual entry for every spelling before assigning the files.
        ambiguous = variants != observed[key] if variants else not allow_unowned or len(observed[key]) > 1
        if key in recovering:
            ambiguous = True
        target = bucket / thread_directory_name(thread_id)
        if event_layout and not ambiguous and variants == {thread_id} and source != target and target.name in observed_names and _event_only_pair(source, target):
            rejoined.add(target)
            yield ThreadDirectoryMove(thread_id, source, target, rejoin_events=True)
            continue
        if ambiguous or (target != source and os.path.lexists(target / "runs" if runs_only else target)):
            # A later full upgrade may also need to preserve the attachments
            # still under this spelling. Give the event-only copy its own slot.
            prefix = "jsonl~" if runs_only else ""
            target = bucket / THREAD_RECOVERY_DIR / f"{prefix}{recheck}{source.name}"
        yield ThreadDirectoryMove(thread_id, source, target)


def apply_directory_move(source: Path, target: Path) -> None:
    if source == target:
        return
    if target.parent.name == THREAD_RECOVERY_DIR:
        if not _is_storage_directory(target.parent):
            target.parent.mkdir()
        logger.warning("Preserving legacy thread directory %s for manual recovery at %s", source, target)
    if os.path.lexists(target):
        raise FileExistsError(f"Cannot migrate {source}: destination {target} exists")
    source.rename(target)


def previous_layout(root: Path) -> str:
    for version in ("v3", "v2"):
        if (root / f".thread-directory-layout-{version}").exists():
            return version + "~"
    return ""


def _global_event_inventory(bucket: Path, expected: set[str], entries: list[tuple[str, Path]]) -> set[str]:
    # The offline user-isolation migration accounts for every spelling before
    # distributing attachments. Only some spellings may retain global events.
    if (bucket / DIRECTORY_LAYOUT_MARKER).is_file() and all(source.name == thread_directory_name(tid) for tid, source in entries):
        return expected.intersection(tid for tid, _ in entries)
    return expected


def upgrade_thread_root(root: Path, rows: Iterable[tuple[str, str | None]]) -> None:
    """Upgrade a quiescent data root using the application's (thread ID, owner) inventory."""
    marker = root / DIRECTORY_LAYOUT_MARKER
    with sidecar_file_lock(marker):
        if marker.exists():
            return
        inventory = defaultdict(set)
        for thread_id, owner in rows:
            inventory[None].add(thread_id)
            inventory[owner or "default"].add(thread_id)
        all_groups = group_spellings(inventory[None])
        recheck = previous_layout(root)
        collisions = {key for key, ids in all_groups.items() if len(ids) > 1}
        previous_conflicts = collisions if recheck else set()

        global_bucket = root / "threads"
        snapshots = [(global_bucket, inventory[None], thread_directory_entries(global_bucket))]
        users = root / "users"
        if _is_storage_directory(users):
            owner_spellings = group_spellings(owner for owner in inventory if owner is not None)
            for user in users.iterdir():
                if not _is_storage_directory(user):
                    continue
                expected = set()
                for owner in owner_spellings.get(user.name.lower(), ()):
                    # The same spelling pair can be distinct directories on Linux
                    # or aliases on macOS. Let this volume resolve the owner.
                    candidate = users / owner
                    if owner == user.name or (candidate.exists() and candidate.samefile(user)):
                        expected.update(inventory[owner])
                bucket = user / "threads"
                snapshots.append((bucket, expected, thread_directory_entries(bucket)))

        # An earlier user-isolation run may already have placed a global
        # directory under one owner. Check every recorded spelling's location.
        accounted = {thread_id for _, expected, entries in snapshots for thread_id, _ in entries if thread_id in expected}
        incomplete = {key for key in collisions if not all_groups[key] <= accounted}

        for bucket, expected, entries in snapshots:
            if bucket == global_bucket:
                expected = _global_event_inventory(bucket, expected, entries)
            groups = group_spellings(expected)
            ambiguous = previous_conflicts | incomplete
            event_layout = bucket == global_bucket and (root / EVENT_LAYOUT_MARKER).is_file()
            if event_layout:
                # An encoded directory may have been created for JSONL alone.
                # It cannot establish ownership of files in the old shared tree.
                ambiguous |= collisions
            for move in thread_directory_plan(bucket, entries, groups, recheck=recheck, ambiguous_groups=ambiguous, event_layout=event_layout):
                move.apply()
        marker.touch()


def _upgrade_jsonl_root(root: Path, rows: Iterable[tuple[str, str | None]]) -> None:
    # The working directory can also be another installation's data home.
    # Coordinate with a full upgrade there, but own only the runs subtree.
    with sidecar_file_lock(root / DIRECTORY_LAYOUT_MARKER):
        marker = root / EVENT_LAYOUT_MARKER
        if marker.exists() or (root / DIRECTORY_LAYOUT_MARKER).exists():
            return
        bucket = root / "threads"
        entries = [(tid, source) for tid, source in thread_directory_entries(bucket) if _is_storage_directory(source / "runs")]
        expected = {tid for tid, _ in rows}
        recheck = previous_layout(root)
        conflicts = {key for key, variants in group_spellings(expected).items() if len(variants) > 1} if recheck else set()
        groups = group_spellings(_global_event_inventory(bucket, expected, entries))
        for move in thread_directory_plan(bucket, entries, groups, recheck=recheck, ambiguous_groups=conflicts, runs_only=True):
            source, target = move.source, move.target
            if source == target:
                continue
            if target.parent.name == THREAD_RECOVERY_DIR:
                if not _is_storage_directory(target.parent):
                    target.parent.mkdir()
                logger.warning("Preserving ambiguous JSONL history from %s at %s", source, target / "runs")
            if not _is_storage_directory(target):
                target.mkdir()
            apply_directory_move(source / "runs", target / "runs")
        marker.touch()


def _pending_upgrades(jsonl: bool) -> tuple[Path | None, Path | None, bool]:
    home = get_paths().base_dir
    pending_home = None if (home / DIRECTORY_LAYOUT_MARKER).exists() else home
    pending_events = None
    if jsonl:
        events = Path(".deer-flow").resolve()
        if events != home and not any((events / marker).exists() for marker in (EVENT_LAYOUT_MARKER, DIRECTORY_LAYOUT_MARKER)):
            pending_events = events
    has_thread_buckets = pending_home is not None and ((home / "threads").exists() or any(home.glob("users/*/threads")))
    has_event_bucket = pending_events is not None and (pending_events / "threads").exists()
    return pending_home, pending_events, has_thread_buckets or has_event_bucket


async def upgrade_thread_directories(sf: async_sessionmaker[AsyncSession] | None, *, jsonl: bool) -> None:
    home, events, needs_inventory = await asyncio.to_thread(_pending_upgrades, jsonl)
    rows = []
    if sf is not None and needs_inventory:
        async with sf() as session:
            rows = (await session.execute(select(ThreadMetaRow.thread_id, ThreadMetaRow.user_id))).tuples().all()
    if home is not None:
        await await_drained(asyncio.to_thread(upgrade_thread_root, home, rows))
    if events is not None:
        await await_drained(asyncio.to_thread(_upgrade_jsonl_root, events, rows))
