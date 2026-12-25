"""Classification of metadata-only run-duration checkpoints.

The marker is authoritative on memory/SQLite savers. Postgres strips ``writes``
from persisted metadata, so its surviving run stamps are only a candidate gate:
the head must also clone a readable, non-empty parent channel-version map.
"""

from __future__ import annotations

from typing import Any


def checkpoint_metadata(checkpoint_tuple: Any) -> dict[str, Any]:
    metadata = getattr(checkpoint_tuple, "metadata", None) or {}
    return dict(metadata) if isinstance(metadata, dict) else {}


def _has_postgres_stamps(metadata: dict[str, Any]) -> bool:
    if metadata.get("source") != "update":
        return False
    return "run_durations" in metadata or "run_message_ids" in metadata


def channel_versions_match(versions: dict[str, Any] | None, parent_versions: dict[str, Any] | None) -> bool:
    """Compare channel-for-channel; equal value multisets are insufficient."""

    return isinstance(versions, dict) and isinstance(parent_versions, dict) and versions == parent_versions


def _snapshot_versions(obj: Any) -> dict[str, Any] | None:
    checkpoint = getattr(obj, "checkpoint", None)
    if isinstance(checkpoint, dict):
        versions = checkpoint.get("channel_versions")
        if isinstance(versions, dict):
            return versions
    versions = getattr(obj, "channel_versions", None)
    return versions if isinstance(versions, dict) else None


def _copies_parent_verbatim(
    checkpoint_tuple: Any,
    parent: Any,
    *,
    versions: dict[str, Any] | None = None,
    parent_versions: dict[str, Any] | None = None,
) -> bool:
    versions = versions if isinstance(versions, dict) else _snapshot_versions(checkpoint_tuple)
    parent_versions = parent_versions if isinstance(parent_versions, dict) else _snapshot_versions(parent)
    if not isinstance(versions, dict) or not isinstance(parent_versions, dict) or not versions:
        return False
    return channel_versions_match(versions, parent_versions)


def is_duration_only_checkpoint(
    checkpoint_tuple: Any,
    *,
    parent: Any | None = None,
    stamp_fallback: bool = True,
    versions: dict[str, Any] | None = None,
    parent_versions: dict[str, Any] | None = None,
) -> bool:
    """Return whether a tuple is provably a metadata-only duration write."""

    metadata = checkpoint_metadata(checkpoint_tuple)
    writes = metadata.get("writes")
    if isinstance(writes, dict):
        return "runtime_run_duration" in writes
    if not stamp_fallback or parent is None or not _has_postgres_stamps(metadata):
        return False
    return _copies_parent_verbatim(checkpoint_tuple, parent, versions=versions, parent_versions=parent_versions)


def has_duration_stamps_without_marker(checkpoint_tuple: Any) -> bool:
    metadata = checkpoint_metadata(checkpoint_tuple)
    if isinstance(metadata.get("writes"), dict):
        return False
    return _has_postgres_stamps(metadata)


__all__ = [
    "channel_versions_match",
    "has_duration_stamps_without_marker",
    "is_duration_only_checkpoint",
]
