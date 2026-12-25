from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
from functools import partial
from pathlib import Path
from typing import Any

from deerflow.config import get_paths

from .diff import OUTPUTS_VIRTUAL_PREFIX, _diff_unavailable_reason, compare_snapshots, get_changed_paths
from .scanner import scan_workspace_roots
from .types import (
    WORKSPACE_CHANGES_EVENT_CATEGORY,
    WORKSPACE_CHANGES_EVENT_TYPE,
    WORKSPACE_CHANGES_METADATA_KEY,
    WorkspaceChangeLimits,
    WorkspaceChangeResult,
    WorkspaceRoot,
    WorkspaceSnapshot,
)

logger = logging.getLogger(__name__)


def build_thread_workspace_roots(thread_id: str, *, user_id: str | None = None) -> list[WorkspaceRoot]:
    paths = get_paths()
    return [
        WorkspaceRoot(
            name="workspace",
            host_path=paths.sandbox_work_dir(thread_id, user_id=user_id),
            virtual_prefix="/mnt/user-data/workspace",
        ),
        WorkspaceRoot(
            name="outputs",
            host_path=paths.sandbox_outputs_dir(thread_id, user_id=user_id),
            virtual_prefix=OUTPUTS_VIRTUAL_PREFIX,
        ),
    ]


def _prepare_capture(thread_id: str, *, user_id: str | None, include_text: bool) -> tuple[list[WorkspaceRoot], Path | None]:
    # Worker thread: resolving the sandbox roots hits the filesystem, and mkdtemp
    # creates the text cache directory — both blocking IO that must stay off the
    # event loop.
    roots = build_thread_workspace_roots(thread_id, user_id=user_id)
    text_cache_dir = Path(tempfile.mkdtemp(prefix="deerflow-workspace-changes-")) if include_text else None
    return roots, text_cache_dir


async def _remove_text_cache_dir(text_cache_dir: str | Path) -> None:
    """Remove a snapshot's text cache off the event loop.

    Best-effort by contract: every caller is a failure or teardown path, so a
    cleanup error must never replace the exception or result already in flight.
    """
    try:
        await asyncio.to_thread(shutil.rmtree, text_cache_dir, ignore_errors=True)
    except Exception:
        logger.warning("Failed to remove workspace text cache %s", text_cache_dir, exc_info=True)


async def _reclaim_prepare_and_cleanup(prepare: asyncio.Future[tuple[list[WorkspaceRoot], Path | None]]) -> None:
    """Await a cancelled prepare handoff and remove any dir it created.

    Owned by its own task so that caller cancellation during reclaim can interrupt
    the *await* but never abandon a just-created text cache dir. Best-effort,
    mirroring `_remove_text_cache_dir`.
    """
    try:
        _, orphaned = await prepare
    except Exception:
        return  # prepare failed before creating a dir; nothing to reclaim
    if orphaned is not None:
        await _remove_text_cache_dir(orphaned)


def _consume_cancelled_scan_outcome(scan: asyncio.Future[WorkspaceSnapshot], *, thread_id: str) -> None:
    """Consume a completed scan and retain diagnostics after caller cancellation."""
    try:
        scan.result()
    except asyncio.CancelledError:
        return
    except Exception:
        logger.warning(
            "Workspace scan failed after snapshot cancellation for thread %s",
            thread_id,
            exc_info=True,
        )


async def _drain_scan_and_cleanup(
    scan: asyncio.Future[WorkspaceSnapshot],
    text_cache_dir: Path,
    *,
    thread_id: str,
) -> None:
    """Let a cancelled scan finish before removing the cache it may still use."""
    if not scan.done():
        logger.info(
            "Waiting for cancelled workspace snapshot scan to finish before text-cache cleanup for thread %s",
            thread_id,
        )

    while not scan.done():
        try:
            await asyncio.shield(scan)
        except asyncio.CancelledError:
            pass
        except Exception:
            break

    # Cancellation remains the caller-visible outcome, but consume any late scan
    # failure so the drained task cannot emit an un-retrieved exception warning.
    _consume_cancelled_scan_outcome(scan, thread_id=thread_id)

    cleanup = asyncio.create_task(_remove_text_cache_dir(text_cache_dir))
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            pass


async def _drain_cancelled_comparison(comparison: asyncio.Future[WorkspaceChangeResult], *, thread_id: str) -> None:
    """Let a cancelled diff finish reading the baseline text cache before cleanup."""
    if not comparison.done():
        logger.info(
            "Waiting for cancelled workspace diff to finish before text-cache cleanup for thread %s",
            thread_id,
        )

    while not comparison.done():
        try:
            await asyncio.shield(comparison)
        except asyncio.CancelledError:
            pass
        except Exception:
            break

    if not comparison.cancelled() and comparison.exception() is not None:
        logger.warning(
            "Workspace diff failed after recording cancellation for thread %s",
            thread_id,
            exc_info=comparison.exception(),
        )


async def capture_workspace_snapshot(
    thread_id: str,
    *,
    user_id: str | None = None,
    limits: WorkspaceChangeLimits | None = None,
    include_text: bool = True,
    extra_excluded_dir_names: frozenset[str] | None = None,
) -> WorkspaceSnapshot:
    # `_prepare_capture` creates the text cache dir inside the worker, so the
    # handoff must be cancellation-safe: if the run is cancelled after mkdtemp
    # but before we receive the path, the shielded worker still finishes and we
    # reclaim its result to remove the orphaned dir before re-raising.
    prepare = asyncio.ensure_future(asyncio.to_thread(_prepare_capture, thread_id, user_id=user_id, include_text=include_text))
    try:
        roots, text_cache_dir = await asyncio.shield(prepare)
    except asyncio.CancelledError:
        # `prepare` is shielded, so it keeps running and may still create the dir
        # after this cancel. Own the reclaim+remove in a task the caller cannot
        # abandon: a repeat cancel can interrupt our await but not the task, so we
        # drain repeated cancellation until cleanup finishes, then restore it. A
        # second `shield()` on the await alone would let a re-cancel skip the
        # reclaim and orphan the dir.
        cleanup = asyncio.ensure_future(_reclaim_prepare_and_cleanup(prepare))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                pass
        raise

    scan = asyncio.ensure_future(
        asyncio.to_thread(
            scan_workspace_roots,
            roots,
            limits=limits,
            include_text=include_text,
            text_cache_dir=text_cache_dir,
            extra_excluded_dir_names=extra_excluded_dir_names,
        )
    )
    try:
        return await asyncio.shield(scan)
    except asyncio.CancelledError:
        # A metadata-only scan has no cache resource to protect. It still runs in
        # the worker after caller cancellation, so retain ownership only long
        # enough to consume/log its eventual outcome instead of delaying the
        # cancellation until a full workspace scan finishes.
        if text_cache_dir is None:
            scan.add_done_callback(partial(_consume_cancelled_scan_outcome, thread_id=thread_id))
            raise

        # Text capture is different: the worker may still read/write the cache,
        # so deleting it immediately would race the scan. Keep the cache alive
        # until the worker drains, then remove it before propagating cancellation.
        # Repeated cancellation must not abandon either phase.
        await _drain_scan_and_cleanup(scan, text_cache_dir, thread_id=thread_id)
        raise
    except Exception:
        if text_cache_dir is not None:
            await _remove_text_cache_dir(text_cache_dir)
        raise


def _missing_after_text_paths(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> set[str]:
    """Changed after paths whose diff needs text the scan did not load.

    Eligibility is the same two-sided check compare_snapshots uses, so a path
    whose baseline or after side cannot produce a diff never triggers a rescan.
    """
    missing: set[str] = set()
    for path in get_changed_paths(before, after):
        after_file = after.files.get(path)
        if after_file is None or after_file.text is not None or after_file.text_path is not None:
            continue
        if _diff_unavailable_reason(before.files.get(path), after_file) is not None:
            continue
        missing.add(path)
    return missing


async def record_workspace_changes(
    event_store: Any,
    thread_id: str,
    run_id: str,
    before: WorkspaceSnapshot,
    *,
    user_id: str | None = None,
    limits: WorkspaceChangeLimits | None = None,
    extra_excluded_dir_names: frozenset[str] | None = None,
) -> dict | None:
    try:
        roots = await asyncio.to_thread(build_thread_workspace_roots, thread_id, user_id=user_id)
        after_metadata = await asyncio.to_thread(
            scan_workspace_roots,
            roots,
            limits=limits,
            include_text=False,
            extra_excluded_dir_names=extra_excluded_dir_names,
        )
        changed_paths = get_changed_paths(before, after_metadata)
        # An edit between scans can add a path that was not selected for text.
        # Retry only paths that still need after-text, then bound continuous
        # writers with one final scan. Drop each discarded snapshot before the
        # next scan builds another copy of the workspace text.
        for _ in range(2):
            after = await asyncio.to_thread(
                scan_workspace_roots,
                roots,
                limits=limits,
                include_text=True,
                text_paths=changed_paths,
                extra_excluded_dir_names=extra_excluded_dir_names,
            )
            missing_text_paths = _missing_after_text_paths(before, after)
            if not missing_text_paths:
                break
            changed_paths |= missing_text_paths
            del after
        else:
            # Reusing the previous round's path set would miss a path altered
            # as this scan starts, so the explicit selection is empty and the
            # scan selects changed text against the baseline instead.
            after = await asyncio.to_thread(
                scan_workspace_roots,
                roots,
                limits=limits,
                include_text=True,
                text_paths=set(),
                changed_since=before,
                extra_excluded_dir_names=extra_excluded_dir_names,
            )
        # The diff reads cached baseline texts and runs difflib over every
        # changed file, so it runs in a worker. That worker reads the cache the
        # finally below removes: a cancelled diff drains first.
        comparison = asyncio.ensure_future(asyncio.to_thread(compare_snapshots, before, after, limits=limits))
        try:
            result = await asyncio.shield(comparison)
        except asyncio.CancelledError:
            await _drain_cancelled_comparison(comparison, thread_id=thread_id)
            raise
        if not result.has_changes():
            return None

        payload = result.to_dict()
        summary = result.summary
        changed_file_count = summary.created + summary.modified + summary.deleted + summary.symlink_created
        content = f"{changed_file_count} file{'s' if changed_file_count != 1 else ''} changed +{summary.additions} -{summary.deletions}"
        return await event_store.put(
            thread_id=thread_id,
            run_id=run_id,
            event_type=WORKSPACE_CHANGES_EVENT_TYPE,
            category=WORKSPACE_CHANGES_EVENT_CATEGORY,
            content=content,
            metadata={WORKSPACE_CHANGES_METADATA_KEY: payload},
        )
    finally:
        await _cleanup_snapshot_text_cache(before)


async def _cleanup_snapshot_text_cache(snapshot: WorkspaceSnapshot) -> None:
    if snapshot.text_cache_dir:
        await _remove_text_cache_dir(snapshot.text_cache_dir)
