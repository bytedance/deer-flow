"""Memory storage providers.

The file backend stores only project-independent user/history summaries in one
user-level ``memory.json``. Each fact is canonical in one Markdown file below
its required agent name. The
public ``load``/``save`` compatibility surface still exposes the historical
document shape (``facts`` is a list), so updater and gateway callers can move
to the fact repository API incrementally.
"""

from __future__ import annotations

import abc
import copy
import hashlib
import importlib
import itertools
import json
import logging
import math
import os
import shutil
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import yaml

from ..config import DeerMemConfig
from .eviction import FactEvictionDecision
from .paths import (
    DEFAULT_AGENT_BUCKET,
    agent_eviction_audit_path,
    agent_facts_directory,
    agent_metadata_directory,
    agent_usage_path,
    agent_watermark_path,
    fact_file_path,
    is_valid_fact_id,
    memory_file_path,
    safe_user_id,
    validate_agent_name,
)

logger = logging.getLogger(__name__)

DOCUMENT_VERSION = "2.0"
# Parsed documents kept in process, least recently used first out. The cache
# only saves a re-read: an evicted scope is read from its files again. Without
# a cap every (user, agent) scope a process ever touched stayed in memory,
# including scopes named only by a request's agent_name.
MEMORY_CACHE_MAX_SCOPES = 256
CORE_CATEGORIES = frozenset({"preference", "correction", "context", "goal", "behavior", "cognitive", "identity", "constraint", "decision", "other"})


class MemoryStorageError(RuntimeError):
    """Base error for persistent memory failures."""


class MemoryStorageCorruption(MemoryStorageError):
    """The global memory JSON or a canonical fact cannot be parsed safely."""


class MemoryRevisionConflict(MemoryStorageError):
    """A stale writer attempted to overwrite a newer user-memory revision."""


class MemoryManifestRevisionConflict(MemoryRevisionConflict):
    """The shared user-memory revision changed before a transaction committed."""


class MemoryFactRevisionConflict(MemoryRevisionConflict):
    """A fact no longer satisfies its expected absence or revision."""


class RetrievalPort(Protocol):
    """Storage-facing adapter implemented by the independent retrieval module.

    Contract for ``search``: return ``[]`` only when the query genuinely has no
    matches. When the derived index cannot answer -- locked, corrupt, or its
    schema drifted from this adapter -- raise ``sqlite3.DatabaseError`` so
    the caller can log the outage and fall back to canonical Markdown facts.
    Locked or drifted indexes raise the ``sqlite3.OperationalError`` subtype;
    a corrupt file ("file is not a database") raises the broader base class.
    An index failure must never be reported as "no matching memory".
    """

    def upsert(self, fact: dict[str, Any], *, scope: dict[str, str | None], path: str) -> None: ...

    def remove(self, fact_id: str, *, scope: dict[str, str | None]) -> None: ...

    def search(self, query: str, *, scopes: list[dict[str, str | None]], top_k: int, mode: str, filters: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Return matches, or raise ``sqlite3.DatabaseError`` if the index is unavailable."""
        ...

    def clear(self, *, scopes: list[dict[str, str | None]] | None = None) -> None: ...

    def rebuild(self, records: list[tuple[dict[str, Any], dict[str, str | None], str]], *, scopes: list[dict[str, str | None]] | None) -> None: ...


RetrievalNotification = tuple[str, dict[str, Any] | str, str | None]
ScopedRetrievalNotifications = tuple[str, list[RetrievalNotification]]


def utc_now_iso_z() -> str:
    return datetime.now(UTC).isoformat().removesuffix("+00:00") + "Z"


def create_empty_memory() -> dict[str, Any]:
    """Return the compatibility document shape used by updater/injection."""
    return {
        "version": "1.0",
        "revision": 0,
        "lastUpdated": utc_now_iso_z(),
        "user": {
            "workContext": {"summary": "", "updatedAt": ""},
            "personalContext": {"summary": "", "updatedAt": ""},
            "topOfMind": {"summary": "", "updatedAt": ""},
            "cognitiveStyle": {"summary": "", "updatedAt": ""},
        },
        "history": {
            "recentMonths": {"summary": "", "updatedAt": ""},
            "earlierContext": {"summary": "", "updatedAt": ""},
            "longTermBackground": {"summary": "", "updatedAt": ""},
        },
        "facts": [],
    }


def _normalize_context_section(value: Any) -> dict[str, Any]:
    """Return a canonical summary section while preserving extension fields."""
    if not isinstance(value, dict):
        return {"summary": "", "updatedAt": ""}
    section = copy.deepcopy(value)
    section["summary"] = value.get("summary") if isinstance(value.get("summary"), str) else ""
    section["updatedAt"] = value.get("updatedAt") if isinstance(value.get("updatedAt"), str) else ""
    return section


def _normalize_legacy_import_fact(value: Any) -> dict[str, Any] | None:
    """Canonicalize recoverable public/legacy fact fields before repository writes."""
    if not isinstance(value, dict):
        return None
    content = value.get("content")
    if not isinstance(content, str) or not content.strip():
        return None

    fact = copy.deepcopy(value)
    fact["content"] = content.strip()
    fact_id = fact.get("id")
    fact["id"] = fact_id.strip() if isinstance(fact_id, str) and fact_id.strip() else f"fact_{uuid.uuid4().hex[:8]}"
    category = fact.get("category")
    fact["category"] = category.strip() if isinstance(category, str) and category.strip() else "context"

    confidence = fact.get("confidence", 0.5)
    if isinstance(confidence, bool):
        numeric_confidence = 0.5
    else:
        try:
            numeric_confidence = float(confidence)
        except (TypeError, ValueError, OverflowError):
            numeric_confidence = 0.5
    fact["confidence"] = min(1.0, max(0.0, numeric_confidence)) if math.isfinite(numeric_confidence) else 0.5

    created_at = fact.get("createdAt")
    fact["createdAt"] = created_at.strip() if isinstance(created_at, str) else ""
    source = fact.get("source")
    fact["source"] = source.strip() if isinstance(source, str) and source.strip() else "unknown"
    if "sourceError" in fact and fact["sourceError"] is not None and not isinstance(fact["sourceError"], str):
        fact.pop("sourceError")
    return fact


def _normalize_memory_summaries(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize additive summary fields without relaxing fact validation."""
    empty = create_empty_memory()
    summaries: dict[str, Any] = {}
    for section_name, section_keys in (
        ("user", ("workContext", "personalContext", "topOfMind", "cognitiveStyle")),
        ("history", ("recentMonths", "earlierContext", "longTermBackground")),
    ):
        incoming = data.get(section_name)
        incoming = incoming if isinstance(incoming, dict) else {}
        complete = copy.deepcopy(empty[section_name])
        for key, value in incoming.items():
            complete[key] = _normalize_context_section(value) if key in section_keys else copy.deepcopy(value)
        for key in section_keys:
            complete[key] = _normalize_context_section(complete.get(key))
        summaries[section_name] = complete

    return summaries


def normalize_memory_data(data: dict[str, Any]) -> dict[str, Any]:
    """Return a canonical compatibility document without mutating the caller."""
    normalized = copy.deepcopy(data) if isinstance(data, dict) else {}
    normalized.update(_normalize_memory_summaries(normalized))

    facts = normalized.get("facts")
    normalized["facts"] = [fact for value in facts if (fact := _normalize_legacy_import_fact(value)) is not None] if isinstance(facts, list) else []
    if not isinstance(normalized.get("version"), str):
        normalized["version"] = "1.0"
    if not isinstance(normalized.get("lastUpdated"), str):
        normalized["lastUpdated"] = ""
    return normalized


def _has_meaningful_data(value: Any) -> bool:
    """Return whether a legacy summary value contains anything worth preserving."""
    if isinstance(value, dict):
        return any(_has_meaningful_data(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_has_meaningful_data(item) for item in value)
    return value not in (None, "", False)


def _merge_legacy_summary_section(*, canonical: Any, legacy: Any, section: str, legacy_path: Path) -> Any:
    """Adopt a legacy section only when doing so cannot overwrite live data."""
    if canonical == legacy or not _has_meaningful_data(legacy):
        return copy.deepcopy(canonical)
    if not _has_meaningful_data(canonical):
        return copy.deepcopy(legacy)
    raise MemoryStorageCorruption(f"Legacy {section} summary migration conflict in {legacy_path}; the legacy file was kept")


def _scope_dict(user_id: str | None, agent_name: str | None) -> dict[str, str | None]:
    return {"userId": user_id, "agentName": agent_name}


def _content_hash(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _file_signature(path: Path) -> tuple[int, int] | None:
    """Use nanosecond mtime plus size so cache validation is not mtime-only."""
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _ensure_migration_backup(source_path: Path) -> Path:
    """Durably preserve one immutable pre-migration JSON source beside it."""
    backup_path = source_path.with_name(f"{source_path.name}.v1.bak")
    try:
        source_bytes = source_path.read_bytes()
        if backup_path.exists():
            if backup_path.read_bytes() != source_bytes:
                raise MemoryStorageCorruption(f"Existing migration backup {backup_path} differs from source {source_path}; the original backup was kept and migration was stopped")
            return backup_path
        _atomic_write(backup_path, source_bytes)
        return backup_path
    except MemoryStorageCorruption:
        raise
    except OSError as exc:
        raise OSError(f"Failed to create durable migration backup {backup_path}: {exc}") from exc


def _normalize_category(fact: dict[str, Any]) -> None:
    raw_category = fact.get("category", "context")
    if not isinstance(raw_category, str):
        raise ValueError("fact.category must be a string")
    fact["category"] = raw_category or "context"
    # ``categoryExtension`` is only meaningful while ``category`` is "other"
    # (pre-native-category builds parked non-core labels there).  Once a label
    # is stored natively -- including a legacy "other"+extension fact updated
    # to a real category -- the leftover field would contradict the Gateway's
    # documented meaning, so drop it.
    if fact["category"] != "other":
        fact.pop("categoryExtension", None)


def _category_comparison_key(fact: dict[str, Any]) -> tuple[Any, ...]:
    """Category pair with the legacy ``other`` alias folded into the label.

    Pre-native-category builds persisted a label outside CORE_CATEGORIES as
    ``category="other"`` plus ``categoryExtension=<label>``; this build stores
    the label natively.  A migration interrupted after its Markdown commit but
    before the legacy JSON delete must still recognize its own result on retry,
    so ``"other"``/<label> compares equal to <label>/no-extension here, while
    genuinely different labels or extensions stay different.
    """
    category = fact.get("category")
    extension = fact.get("categoryExtension")
    if category == "other" and isinstance(extension, str) and extension:
        return extension, None
    return category, extension


def _require_string_list(fact: dict[str, Any], field: str) -> None:
    value = fact.get(field, [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"fact.{field} must be a list of strings")
    fact[field] = value


def _normalize_fact(
    fact: dict[str, Any],
    *,
    scope: dict[str, str | None],
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one fact and derive its per-item revision.

    The shared JSON revision protects the multi-file transaction.  The fact's
    own revision protects one Markdown object when a disjoint transaction is
    safely rebased after that shared revision changed.
    """
    if not isinstance(fact, dict):
        raise ValueError("fact must be an object")
    normalized = copy.deepcopy(fact)
    normalized["id"] = str(normalized.get("id") or f"fact_{uuid.uuid4().hex}")
    # Validate the id through the canonical path builder's public contract.
    if not normalized["id"] or any(character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for character in normalized["id"]):
        raise ValueError("fact.id may contain only letters, numbers, '_' and '-'")
    normalized["schemaVersion"] = 2
    if not isinstance(normalized.get("content"), str):
        raise ValueError("fact.content must be a string")
    normalized["content"] = normalized["content"].strip()
    if not normalized["content"]:
        raise ValueError("fact.content must not be empty")
    _normalize_category(normalized)
    confidence = normalized.get("confidence", 0.5)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise ValueError("fact.confidence must be a number between 0 and 1")
    normalized["confidence"] = float(confidence)
    status = normalized.get("status", "active")
    if status != "active":
        raise ValueError("fact.status must be 'active'; deletion is physical")
    normalized["status"] = "active"
    normalized["scope"] = copy.deepcopy(scope)
    _require_string_list(normalized, "topics")
    _require_string_list(normalized, "consolidatedFrom")
    last_confirmed_at = normalized.get("lastConfirmedAt")
    if last_confirmed_at is not None and not isinstance(last_confirmed_at, str):
        raise ValueError("fact.lastConfirmedAt must be a string when present")
    confirmation_count = normalized.get("confirmationCount")
    if confirmation_count is not None and (isinstance(confirmation_count, bool) or not isinstance(confirmation_count, int) or confirmation_count < 1):
        raise ValueError("fact.confirmationCount must be an integer >= 1 when present")
    revision = normalized.get("revision", 1)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("fact.revision must be an integer >= 1")
    source = normalized.get("source")
    if isinstance(source, str):
        if source in {"manual", "consolidation", "import", "unknown"}:
            normalized["source"] = {"type": source, "threadId": None}
        else:
            normalized["source"] = {"type": "conversation", "threadId": source}
    elif not isinstance(source, dict):
        normalized["source"] = {"type": "unknown", "threadId": None}
    else:
        normalized["source"].setdefault("type", "unknown")
        if not isinstance(normalized["source"].get("type"), str):
            raise ValueError("fact.source.type must be a string")
        if normalized["source"].get("threadId") is not None and not isinstance(normalized["source"].get("threadId"), str):
            raise ValueError("fact.source.threadId must be a string or null")
    normalized["title"] = _fact_title(normalized)
    now = utc_now_iso_z()
    if existing is None:
        normalized.setdefault("createdAt", now)
        normalized.setdefault("updatedAt", normalized["createdAt"])
        normalized["revision"] = revision
    else:
        existing_revision = existing.get("revision")
        if not isinstance(existing_revision, int) or existing_revision < 1:
            raise MemoryStorageCorruption(f"Stored fact {normalized['id']!r} has an invalid revision")
        if revision != existing_revision:
            raise MemoryFactRevisionConflict(f"Expected fact {normalized['id']!r} revision {revision}, found {existing_revision}")
        normalized["createdAt"] = existing.get("createdAt") or normalized.get("createdAt") or now
        comparison_keys = {"revision", "updatedAt"}
        incoming_material = {key: value for key, value in normalized.items() if key not in comparison_keys}
        existing_material = {key: value for key, value in existing.items() if key not in comparison_keys}
        if incoming_material == existing_material:
            normalized["revision"] = existing_revision
            normalized["updatedAt"] = existing.get("updatedAt") or normalized["createdAt"]
        else:
            normalized["revision"] = existing_revision + 1
            normalized["updatedAt"] = now
    if not isinstance(normalized.get("createdAt"), str) or not isinstance(normalized.get("updatedAt"), str):
        raise ValueError("fact.createdAt and fact.updatedAt must be strings")
    if normalized["consolidatedFrom"]:
        normalized.setdefault("consolidatedAt", normalized["updatedAt"])
    return normalized


def _safe_relative_path(root: Path, relative: str, *, label: str) -> Path:
    """Resolve an untrusted persisted relative path without leaving root."""
    candidate = Path(relative)
    if candidate.is_absolute():
        raise MemoryStorageCorruption(f"{label} path escapes the user memory directory: {relative!r}")
    root_resolved = root.resolve()
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise MemoryStorageCorruption(f"{label} path escapes the user memory directory: {relative!r}") from exc
    return resolved


def _fact_title(fact: dict[str, Any]) -> str:
    explicit = str(fact.get("title") or "").strip()
    if explicit:
        return explicit.replace("\n", " ")[:160]
    first = str(fact.get("content") or "Memory fact").splitlines()[0].strip()
    return (first or "Memory fact")[:160]


def _render_fact_markdown(fact: dict[str, Any]) -> bytes:
    metadata = {key: copy.deepcopy(value) for key, value in fact.items() if key not in {"content", "title"}}
    scope = metadata.pop("scope", {})
    if isinstance(scope, dict):
        metadata["user_id"] = scope.get("userId")
        metadata["agent_name"] = scope.get("agentName")
    front_matter = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).strip()
    text = f"---\n{front_matter}\n---\n\n# {_fact_title(fact)}\n\n{fact['content'].rstrip()}\n"
    return text.encode("utf-8")


def _parse_fact_markdown(path: Path) -> dict[str, Any]:
    try:
        # ``utf-8-sig`` drops a leading BOM, matching ``_load_memory_file``.
        # Facts are hand-editable ``.md`` files, so a Windows editor can add one;
        # the ``startswith("---\n")`` check below would then read a valid fact as
        # "missing YAML front matter" and raise MemoryStorageCorruption over an
        # encoding artifact.
        text = path.read_text(encoding="utf-8-sig")
        if not text.startswith("---\n"):
            raise ValueError("missing YAML front matter")
        front, body = text[4:].split("\n---\n", 1)
        metadata = yaml.safe_load(front) or {}
        if not isinstance(metadata, dict):
            raise ValueError("front matter is not a mapping")
        body = body.lstrip("\n")
        lines = body.splitlines()
        title = ""
        if lines and lines[0].startswith("# "):
            title = lines.pop(0)[2:].strip()
            if lines and not lines[0].strip():
                lines.pop(0)
        metadata["title"] = title
        metadata["content"] = "\n".join(lines).rstrip("\n")
        metadata["scope"] = {
            "userId": metadata.pop("user_id", None),
            "agentName": metadata.pop("agent_name", None),
        }
        return metadata
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
        raise MemoryStorageCorruption(f"Failed to parse canonical fact {path}: {exc}") from exc


def _parse_listed_fact(path: Path) -> dict[str, Any] | None:
    """Parse a fact found by a directory scan that ran without the scope locks.

    A commit can delete a listed fact before it is opened; that vanished entry
    returns ``None``. An entry that is still present but unreadable (such as a
    dangling symlink) remains corruption.

    The ``lexists`` re-check is a best-effort heuristic, not an exact test: a
    delete followed by a recreate of the same id before the check still raises
    (the conservative side), and an ``lstat`` failure on a parent directory
    (such as ``EACCES``) reads as vanished, so that entry is skipped.
    """
    try:
        return _parse_fact_markdown(path)
    except MemoryStorageCorruption:
        if os.path.lexists(path):
            raise
        return None


def _is_extraction_watermark(value: Any) -> bool:
    """A persisted watermark is a non-empty list of strings (a message identity)."""
    return isinstance(value, list) and bool(value) and all(isinstance(part, str) for part in value)


def _fsync_parent_directory(directory: Path) -> None:
    """Make a completed rename durable on POSIX filesystems."""
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temp, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
        _fsync_parent_directory(path.parent)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def _process_file_lock(lock_path: Path, timeout_seconds: float) -> Iterator[None]:
    """Cross-process advisory lock for one scope, using only the stdlib."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    acquired = False
    handle: Any = None
    try:
        while not acquired:
            try:
                # (Re)open inside the retry loop: on Windows two threads/processes
                # racing to create a not-yet-existing lock file with an append
                # open transiently raise PermissionError (EACCES) on ``open()``
                # itself, before the byte-range lock below is ever attempted.
                handle = open(lock_path, "a+b")
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                if handle is not None:
                    handle.close()
                    handle = None
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring memory scope lock {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                logger.warning("Failed to release memory scope lock %s", lock_path)
        if handle is not None:
            handle.close()


class MemoryStorage(abc.ABC):
    @abc.abstractmethod
    def load(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict[str, Any]: ...

    @abc.abstractmethod
    def reload(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict[str, Any]: ...

    @abc.abstractmethod
    def save(
        self,
        memory_data: dict[str, Any],
        agent_name: str | None = None,
        *,
        user_id: str | None = None,
        expected_revision: int | None = None,
    ) -> bool: ...

    def apply_changes(self, change_set: dict[str, Any], **scope: Any) -> dict[str, Any]:
        """Apply one repository change set; providers may override atomically."""
        raise NotImplementedError

    def clear_all(self, *, user_id: str | None = None) -> dict[str, Any]:
        """Clear global summaries and every agent fact bucket for one user."""
        raise NotImplementedError

    def get_fact_usage(
        self,
        *,
        agent_name: str,
        user_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return optional query-usage sidecar data for capacity scoring."""
        return {}

    def record_fact_accesses(
        self,
        fact_ids: list[str],
        *,
        agent_name: str,
        user_id: str | None = None,
        accessed_at: datetime | None = None,
    ) -> None:
        """Record actual query hits; alternative providers may override."""

    def record_capacity_eviction(
        self,
        decision: FactEvictionDecision,
        *,
        max_facts: int,
        agent_name: str,
        user_id: str | None = None,
        occurred_at: datetime | None = None,
        shadow_decision: FactEvictionDecision | None = None,
    ) -> None:
        """Persist optional metadata-only eviction evidence."""

    def clear_fact_metadata(
        self,
        *,
        agent_name: str,
        user_id: str | None = None,
        fact_ids: list[str] | None = None,
    ) -> None:
        """Remove sidecar data for selected facts, or the whole scope."""

    def get_extraction_watermark(
        self,
        thread_id: str,
        *,
        agent_name: str,
        user_id: str | None = None,
    ) -> list[str] | None:
        """Return one thread's persisted extraction watermark; None = none kept."""
        return None

    def set_extraction_watermark(
        self,
        thread_id: str,
        watermark: list[str] | None,
        *,
        agent_name: str,
        user_id: str | None = None,
    ) -> None:
        """Persist one thread's extraction watermark (None drops it); optional."""

    def close(self) -> None:
        """Release optional storage resources."""


@dataclass(frozen=True)
class _PreparedChanges:
    current_memory: dict[str, Any] | None
    current_revision: int
    base: dict[str, Any]
    user_section: dict[str, Any]
    history_section: dict[str, Any]
    prepared: dict[str, tuple[dict[str, Any], dict[str, Any] | None, Path]]
    removals: dict[str, tuple[dict[str, Any], Path]]
    summaries_changed: bool
    has_invalid_deletes: bool
    needs_manifest_cleanup: bool


class FileMemoryStorage(MemoryStorage):
    def __init__(self, config: DeerMemConfig, retrieval: RetrievalPort | None = None):
        self._config = config
        self._retrieval = retrieval
        self._memory_cache: OrderedDict[tuple[str | None, str | None], tuple[dict[str, Any], tuple[Any, ...]]] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._scope_locks: weakref.WeakValueDictionary[tuple[str | None, str | None], threading.RLock] = weakref.WeakValueDictionary()
        self._retrieval_dirty_scopes: set[tuple[str | None, str | None]] = set()
        # Manifest signature at which this process last brought each agent scope's
        # index in sync. A different live signature means another process wrote
        # the user's memory, so the scope is rebuilt before it is searched.
        self._retrieval_synced_signatures: dict[tuple[str | None, str | None], tuple[Any, ...]] = {}
        # Generations (under _cache_lock) fence signature promotion and search
        # results against overlapping index mutations: per scope for notifications
        # and scoped rebuilds, storage-wide for a full rebuild.
        self._retrieval_index_generation = 0
        self._retrieval_scope_generations: dict[tuple[str | None, str | None], int] = {}
        self._retrieval_pending_notifications: dict[tuple[str | None, str | None], int] = {}
        # Serializes rebuild installation/publication and result validation. The
        # adapter lock alone ends before the generation or signature is updated.
        self._retrieval_publish_lock = threading.Lock()

    def close(self) -> None:
        """Release the retrieval adapter owned by this storage instance."""
        if self._retrieval is not None:
            self._retrieval.close()

    @staticmethod
    def _read_json_sidecar(path: Path, *, expected_type: type[dict] | type[list]) -> dict[str, Any] | list[Any]:
        if not path.exists():
            return expected_type()
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Ignoring malformed DeerMem sidecar %s", path, exc_info=True)
            return expected_type()
        if not isinstance(value, expected_type):
            logger.warning("Ignoring DeerMem sidecar with invalid root type: %s", path)
            return expected_type()
        return value

    @staticmethod
    def _read_watermark_sidecar(path: Path) -> dict[str, Any]:
        """Read the watermark sidecar, raising when the file cannot be read.

        Unlike ``_read_json_sidecar`` an ``OSError`` other than a missing file
        propagates: the writer rewrites the whole file, and treating an
        unreadable one as empty would replace every other thread's watermark.
        Content that is not a JSON object holds no usable watermark, so it reads
        as empty and the next write repairs it.
        """
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed DeerMem watermark sidecar %s", path)
            return {}
        if not isinstance(value, dict):
            logger.warning("Ignoring DeerMem watermark sidecar with invalid root type: %s", path)
            return {}
        return value

    def get_fact_usage(
        self,
        *,
        agent_name: str,
        user_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            raw = self._read_json_sidecar(
                agent_usage_path(path, agent_name),
                expected_type=dict,
            )
        return {str(fact_id): copy.deepcopy(entry) for fact_id, entry in raw.items() if isinstance(fact_id, str) and isinstance(entry, dict)}

    def record_fact_accesses(
        self,
        fact_ids: list[str],
        *,
        agent_name: str,
        user_id: str | None = None,
        accessed_at: datetime | None = None,
    ) -> None:
        unique_ids = list(dict.fromkeys(fact_id for fact_id in fact_ids if fact_id))
        if not unique_ids:
            return
        now = (accessed_at or datetime.now(UTC)).astimezone(UTC)
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        sidecar_path = agent_usage_path(path, agent_name)
        key = self._cache_key(agent_name, user_id=user_id)
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            # Coordinate with deletion under the same lock. If a search raced
            # with an explicit delete, never recreate usage metadata for a fact
            # whose canonical file is already gone.
            existing_ids = [fact_id for fact_id in unique_ids if is_valid_fact_id(fact_id) and fact_file_path(path, fact_id, agent_name=agent_name).exists()]
            if not existing_ids:
                return
            raw = self._read_json_sidecar(sidecar_path, expected_type=dict)
            usage = raw if isinstance(raw, dict) else {}
            for fact_id in existing_ids:
                previous = usage.get(fact_id)
                previous = previous if isinstance(previous, dict) else {}
                previous_heat = previous.get("accessHeat", 0.0)
                try:
                    heat = float(previous_heat)
                except (TypeError, ValueError):
                    heat = 0.0
                if not math.isfinite(heat) or heat < 0:
                    heat = 0.0
                last_accessed = previous.get("lastAccessedAt")
                try:
                    parsed = datetime.fromisoformat(str(last_accessed).replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=UTC)
                    elapsed_days = max(0.0, (now - parsed.astimezone(UTC)).total_seconds() / 86400)
                    heat *= 2 ** (-elapsed_days / self._config.eviction_access_half_life_days)
                except (TypeError, ValueError):
                    heat = 0.0
                raw_count = previous.get("accessCount", 0)
                count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0 else 0
                usage[fact_id] = {
                    "accessHeat": heat + 1.0,
                    "accessCount": count + 1,
                    "lastAccessedAt": now.isoformat().removesuffix("+00:00") + "Z",
                }
            _atomic_write(
                sidecar_path,
                json.dumps(usage, ensure_ascii=False, indent=2).encode("utf-8"),
            )

    def record_capacity_eviction(
        self,
        decision: FactEvictionDecision,
        *,
        max_facts: int,
        agent_name: str,
        user_id: str | None = None,
        occurred_at: datetime | None = None,
        shadow_decision: FactEvictionDecision | None = None,
    ) -> None:
        if not decision.evicted or self._config.eviction_audit_max_entries == 0:
            return
        now = (occurred_at or datetime.now(UTC)).astimezone(UTC)
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        sidecar_path = agent_eviction_audit_path(path, agent_name)
        event: dict[str, Any] = {
            "occurredAt": now.isoformat().removesuffix("+00:00") + "Z",
            "reason": "capacity",
            "policyVersion": decision.policy,
            "maxFacts": max_facts,
            "reservedCorrectionSlots": decision.reserved_correction_slots,
            "evicted": [
                {
                    "factId": item.fact_id,
                    "category": item.category,
                    "score": item.score,
                    "components": copy.deepcopy(item.components),
                }
                for item in decision.evicted
            ],
        }
        if shadow_decision is not None:
            actual_ids = {item.fact_id for item in decision.evicted}
            shadow_ids = {item.fact_id for item in shadow_decision.evicted}
            event["shadow"] = {
                "policyVersion": shadow_decision.policy,
                "wouldEvict": sorted(shadow_ids),
                "disagrees": actual_ids != shadow_ids,
            }
        key = self._cache_key(agent_name, user_id=user_id)
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            raw = self._read_json_sidecar(sidecar_path, expected_type=list)
            events = raw if isinstance(raw, list) else []
            events.append(event)
            events = events[-self._config.eviction_audit_max_entries :]
            _atomic_write(
                sidecar_path,
                json.dumps(events, ensure_ascii=False, indent=2).encode("utf-8"),
            )

    def clear_fact_metadata(
        self,
        *,
        agent_name: str,
        user_id: str | None = None,
        fact_ids: list[str] | None = None,
    ) -> None:
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        metadata_path = agent_metadata_directory(path, agent_name)
        key = self._cache_key(agent_name, user_id=user_id)
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            if fact_ids is None:
                if metadata_path.exists():
                    shutil.rmtree(metadata_path)
                return
            removed_ids = set(fact_ids)
            if not removed_ids:
                return
            usage_path = agent_usage_path(path, agent_name)
            raw_usage = self._read_json_sidecar(usage_path, expected_type=dict)
            usage = raw_usage if isinstance(raw_usage, dict) else {}
            filtered_usage = {fact_id: value for fact_id, value in usage.items() if fact_id not in removed_ids}
            if filtered_usage:
                _atomic_write(
                    usage_path,
                    json.dumps(filtered_usage, ensure_ascii=False, indent=2).encode("utf-8"),
                )
            else:
                usage_path.unlink(missing_ok=True)

            audit_path = agent_eviction_audit_path(path, agent_name)
            raw_events = self._read_json_sidecar(audit_path, expected_type=list)
            events = raw_events if isinstance(raw_events, list) else []
            filtered_events: list[dict[str, Any]] = []
            for raw_event in events:
                if not isinstance(raw_event, dict):
                    continue
                event = copy.deepcopy(raw_event)
                evicted = event.get("evicted")
                if not isinstance(evicted, list):
                    continue
                event["evicted"] = [item for item in evicted if isinstance(item, dict) and isinstance(item.get("factId"), str) and item["factId"] not in removed_ids]
                shadow = event.get("shadow")
                if isinstance(shadow, dict):
                    would_evict = shadow.get("wouldEvict")
                    if not isinstance(would_evict, list):
                        event.pop("shadow", None)
                    else:
                        shadow["wouldEvict"] = [fact_id for fact_id in would_evict if isinstance(fact_id, str) and fact_id not in removed_ids]
                elif "shadow" in event:
                    event.pop("shadow")
                if isinstance(event.get("shadow"), dict):
                    shadow = event["shadow"]
                    actual_ids = {item.get("factId") for item in event.get("evicted", []) if isinstance(item, dict) and isinstance(item.get("factId"), str)}
                    shadow_ids = {fact_id for fact_id in shadow["wouldEvict"] if isinstance(fact_id, str)}
                    shadow["disagrees"] = actual_ids != shadow_ids
                if event.get("evicted"):
                    filtered_events.append(event)
            if filtered_events:
                _atomic_write(
                    audit_path,
                    json.dumps(filtered_events, ensure_ascii=False, indent=2).encode("utf-8"),
                )
            else:
                audit_path.unlink(missing_ok=True)
            try:
                metadata_path.rmdir()
            except OSError:
                pass

    def get_extraction_watermark(
        self,
        thread_id: str,
        *,
        agent_name: str,
        user_id: str | None = None,
    ) -> list[str] | None:
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            raw = self._read_watermark_sidecar(agent_watermark_path(path, agent_name))
        value = raw.get(thread_id)
        return list(value) if _is_extraction_watermark(value) else None

    def set_extraction_watermark(
        self,
        thread_id: str,
        watermark: list[str] | None,
        *,
        agent_name: str,
        user_id: str | None = None,
    ) -> None:
        """Write through one thread's watermark without touching the manifest.

        The sidecar is keyed by thread id and bounded by
        ``watermark_max_keys`` (0 = unbounded). The advanced thread is
        re-inserted last, so the cap drops the least-recently-advanced threads;
        a dropped thread re-extracts one batch on its next turn. A sidecar that
        cannot be read raises before anything is written, so the other threads'
        watermarks survive.
        """
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        sidecar_path = agent_watermark_path(path, agent_name)
        key = self._cache_key(agent_name, user_id=user_id)
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            raw = self._read_watermark_sidecar(sidecar_path)
            watermarks = {other: value for other, value in raw.items() if other != thread_id and _is_extraction_watermark(value)}
            if watermark is not None:
                watermarks[thread_id] = list(watermark)
            cap = self._config.watermark_max_keys
            if cap > 0 and len(watermarks) > cap:
                watermarks = dict(list(watermarks.items())[-cap:])
            if watermarks:
                _atomic_write(
                    sidecar_path,
                    json.dumps(watermarks, ensure_ascii=False, indent=2).encode("utf-8"),
                )
            else:
                sidecar_path.unlink(missing_ok=True)

    @staticmethod
    def _cache_key(agent_name: str | None = None, *, user_id: str | None = None) -> tuple[str | None, str | None]:
        return (user_id, agent_name)

    def _cache_document_locked(self, key: tuple[str | None, str | None], document: dict[str, Any], signature: tuple[Any, ...]) -> None:
        """Store a scope's document as the most recent entry; the caller holds ``_cache_lock``."""
        self._memory_cache[key] = (copy.deepcopy(document), signature)
        self._memory_cache.move_to_end(key)
        while len(self._memory_cache) > MEMORY_CACHE_MAX_SCOPES:
            self._memory_cache.popitem(last=False)

    def _scope_lock(self, key: tuple[str | None, str | None]) -> threading.RLock:
        with self._cache_lock:
            return self._scope_locks.setdefault(key, threading.RLock())

    def _get_memory_file_path(self, agent_name: str | None = None, *, user_id: str | None = None) -> Path:
        return memory_file_path(self._config, agent_name, user_id=user_id)

    def _scope_signature(self, path: Path, agent_name: str | None) -> tuple[Any, ...]:
        """Track supported writes without scanning the agent's fact files.

        Every storage-managed fact mutation advances and atomically replaces
        the user-level JSON revision. Including that revision prevents stale
        cache hits when a coarse-mtime filesystem reports identical metadata
        for two same-size writes. Direct out-of-band Markdown edits require
        ``reload()``.
        """
        file_signature = _file_signature(path)
        if file_signature is None:
            return (None, None, None)
        memory_file = self._load_memory_file(path)
        revision = int((memory_file or {}).get("revision") or 0)
        return (*file_signature, revision)

    def _dispatch_retrieval_notifications(
        self,
        notifications: list[RetrievalNotification],
        *,
        user_id: str | None,
        agent_name: str | None,
        committed: tuple[int, tuple[Any, ...]] | None = None,
    ) -> None:
        """Fence searches across both the adapter mutation and its signature update."""
        if self._retrieval is None:
            return
        key = self._cache_key(agent_name, user_id=user_id)
        if notifications:
            with self._cache_lock:
                self._retrieval_pending_notifications[key] = self._retrieval_pending_notifications.get(key, 0) + 1
                self._retrieval_scope_generations[key] = self._retrieval_scope_generations.get(key, 0) + 1
        try:
            self._apply_retrieval_notifications(notifications, user_id=user_id, agent_name=agent_name, committed=committed)
        finally:
            if notifications:
                with self._cache_lock:
                    pending = self._retrieval_pending_notifications[key] - 1
                    if pending:
                        self._retrieval_pending_notifications[key] = pending
                    else:
                        del self._retrieval_pending_notifications[key]
                    self._retrieval_scope_generations[key] = self._retrieval_scope_generations.get(key, 0) + 1

    def _apply_retrieval_notifications(
        self,
        notifications: list[RetrievalNotification],
        *,
        user_id: str | None,
        agent_name: str | None,
        committed: tuple[int, tuple[Any, ...]] | None = None,
    ) -> None:
        """Notify the optional index only after durable storage locks are released.

        ``committed`` is ``(previous_revision, signature)`` of a manifest this
        process just replaced, with ``previous_revision`` read under the user lock
        right before the commit; a commit that changed nothing passes ``None``.
        Once every notification lands, the user's scopes whose index was in sync
        at ``previous_revision`` are in sync at ``signature`` too: the write was
        the only change in between and the index carries its delta, so the next
        search does not rebuild them. A scope synced at an older revision keeps
        that older signature and is rebuilt, because a peer wrote the manifest
        in between; a no-op commit leaves every recorded signature as it was.

        A scope is promoted only when the delta is provably compatible with the
        published snapshot: it is synced at exactly ``previous_revision`` and no
        rebuild published rows for it (or storage-wide) since the generation
        snapshot taken before the first adapter call. The SQLite lock covers
        single adapter calls only, so ``rebuild_index`` may replace the scope's
        rows at any point around the notifications below, and a rebuild may
        have read its facts before this commit (resurrecting a fact this write
        deleted) or after it (so that an older delta replayed on top reinserts
        a fact a peer has since deleted). The scope this delta mutated therefore
        forgets its recorded signature whenever compatibility cannot be proved,
        so the next search's comparison rebuilds it; the user's other scopes
        were not mutated here and are promoted when provable, else left alone.
        """
        if self._retrieval is None:
            return
        scope = _scope_dict(user_id, agent_name)
        key = self._cache_key(agent_name, user_id=user_id)
        fence: tuple[int, dict[tuple[str | None, str | None], int]] | None = None
        if committed is not None:
            with self._cache_lock:
                fence = (self._retrieval_index_generation, dict(self._retrieval_scope_generations))
        failed = False
        for action, value, fact_path in notifications:
            try:
                if action == "upsert":
                    self._retrieval.upsert(copy.deepcopy(value), scope=scope, path=fact_path or "")
                else:
                    self._retrieval.remove(str(value), scope=scope)
            except Exception:
                failed = True
                logger.exception("Retrieval notification failed for %s", value)
        # Decided under _cache_lock together with the generation reads, so a
        # rebuild publishing concurrently is either seen here or sees the result.
        with self._cache_lock:
            if failed:
                self._retrieval_dirty_scopes.add(key)
                self._retrieval_synced_signatures.pop(key, None)
                return
            publication_moved = fence is None or fence[0] != self._retrieval_index_generation

            def provably_compatible(synced_key: tuple[str | None, str | None]) -> bool:
                if committed is None or fence is None or publication_moved:
                    return False
                synced = self._retrieval_synced_signatures.get(synced_key)
                if synced is None or (synced[2] or 0) != committed[0]:
                    return False
                return self._retrieval_scope_generations.get(synced_key, 0) == fence[1].get(synced_key, 0)

            if notifications and not provably_compatible(key):
                # Rows of this scope were mutated by a delta that may be older than
                # the published snapshot: drop the signature so the next search rebuilds.
                self._retrieval_synced_signatures.pop(key, None)
            if committed is None or publication_moved:
                return
            signature = committed[1]
            for synced_key in [synced_key for synced_key in self._retrieval_synced_signatures if synced_key[0] == user_id]:
                if provably_compatible(synced_key):
                    self._retrieval_synced_signatures[synced_key] = signature

    @staticmethod
    def _validate_loaded_fact(
        fact: dict[str, Any],
        fact_path: Path,
        *,
        user_id: str | None,
        agent_name: str,
    ) -> dict[str, Any]:
        if str(fact.get("id")) != fact_path.stem:
            raise MemoryStorageCorruption(f"Fact id mismatch for {fact_path}")
        expected_scope = _scope_dict(user_id, agent_name)
        actual_scope = fact.get("scope")
        scope_matches = isinstance(actual_scope, dict) and actual_scope.get("userId") == user_id and isinstance(actual_scope.get("agentName"), str) and actual_scope["agentName"].lower() == agent_name.lower()
        if not scope_matches:
            raise MemoryStorageCorruption(f"Fact scope mismatch for {fact_path}: expected {expected_scope!r}, found {fact.get('scope')!r}")
        try:
            return _normalize_fact(fact, scope=copy.deepcopy(actual_scope))
        except ValueError as exc:
            raise MemoryStorageCorruption(f"Invalid canonical fact {fact_path}: {exc}") from exc

    def _load_agent_facts(self, path: Path, agent_name: str | None, *, user_id: str | None) -> list[dict[str, Any]]:
        if agent_name is None:
            return []
        facts: list[dict[str, Any]] = []
        for fact_path in sorted(agent_facts_directory(path, agent_name).glob("**/*.md")):
            # Reached both unlocked (load()/reload()) and under the scope locks
            # (save(), clear_all(), default-bucket migration); the vanished-entry
            # skip only ever fires on the unlocked paths.
            fact = _parse_listed_fact(fact_path)
            if fact is None:
                continue
            facts.append(self._validate_loaded_fact(fact, fact_path, user_id=user_id, agent_name=agent_name))
        # Shard directories are an internal layout detail and must not change
        # the stable fact order observed by callers.
        return sorted(facts, key=lambda fact: str(fact["id"]))

    def _read_fact(self, path: Path, fact_id: str, *, user_id: str | None, agent_name: str) -> tuple[dict[str, Any] | None, Path]:
        fact_path = fact_file_path(path, fact_id, agent_name=agent_name)
        if not fact_path.exists():
            return None, fact_path
        fact = _parse_fact_markdown(fact_path)
        return self._validate_loaded_fact(fact, fact_path, user_id=user_id, agent_name=agent_name), fact_path

    def _agent_entries(self, path: Path, agent_name: str | None, *, user_id: str | None) -> dict[str, dict[str, str]]:
        if agent_name is None:
            return {}
        entries: dict[str, dict[str, str]] = {}
        for fact_path in sorted(agent_facts_directory(path, agent_name).glob("**/*.md")):
            fact = _parse_fact_markdown(fact_path)
            self._validate_loaded_fact(fact, fact_path, user_id=user_id, agent_name=agent_name)
            fact_id = str(fact.get("id") or "")
            if not fact_id or fact_id != fact_path.stem:
                raise MemoryStorageCorruption(f"Fact id mismatch for {fact_path}")
            entries[fact_id] = {"path": fact_path.relative_to(path.parent).as_posix()}
        return entries

    def _legacy_agent_memory_path(self, path: Path, agent_name: str) -> Path:
        return path.parent / "agents" / agent_name.lower() / path.name

    def _global_json_needs_migration(self, path: Path) -> bool:
        memory_file = self._load_memory_file(path)
        return memory_file is not None and ("facts" in memory_file or memory_file.get("version") != DOCUMENT_VERSION)

    def _has_previous_default_bucket_locked(self, path: Path) -> bool:
        legacy_agent_dir = path.parent / "agents" / "lead-agent"
        return legacy_agent_dir.exists() and not (legacy_agent_dir / "config.yaml").is_file()

    def _has_pending_migrations_locked(
        self,
        path: Path,
        agent_name: str | None,
        *,
        user_id: str | None,
    ) -> bool:
        if self._global_json_needs_migration(path):
            return True
        if agent_name is not None and self._legacy_agent_memory_path(path, agent_name).exists():
            return True
        if agent_name == DEFAULT_AGENT_BUCKET and self._has_previous_default_bucket_locked(path):
            return True
        return False

    def _pending_legacy_facts_locked(
        self,
        path: Path,
        agent_name: str | None,
        *,
        user_id: str | None,
        global_memory: dict[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
        """Collect unmigrated inline facts in memory without writing to disk."""
        if agent_name is None:
            return {}
        pending: dict[str, dict[str, Any]] = {}
        if agent_name == DEFAULT_AGENT_BUCKET and global_memory is not None and ("facts" in global_memory or global_memory.get("version") != DOCUMENT_VERSION):
            source_document = self._document_from_memory_file(
                global_memory,
                path,
                DEFAULT_AGENT_BUCKET,
                user_id=user_id,
                allow_legacy_facts=True,
            )
            scope = _scope_dict(user_id, DEFAULT_AGENT_BUCKET)
            for raw_fact in source_document.get("facts", []):
                if not isinstance(raw_fact, dict):
                    raise MemoryStorageCorruption(f"Legacy fact in {path} is not an object")
                candidate = _normalize_fact(raw_fact, scope=scope)
                pending.setdefault(candidate["id"], candidate)

        legacy_path = self._legacy_agent_memory_path(path, agent_name)
        if legacy_path.exists():
            legacy_memory = self._load_memory_file(legacy_path)
            if legacy_memory is not None:
                source_document = self._document_from_memory_file(
                    legacy_memory,
                    legacy_path,
                    agent_name,
                    user_id=user_id,
                    allow_legacy_facts=True,
                )
                scope = _scope_dict(user_id, agent_name)
                for raw_fact in source_document.get("facts", []):
                    if not isinstance(raw_fact, dict):
                        raise MemoryStorageCorruption(f"Legacy fact in {legacy_path} is not an object")
                    candidate = _normalize_fact(raw_fact, scope=scope)
                    pending.setdefault(candidate["id"], candidate)

        if agent_name == DEFAULT_AGENT_BUCKET and self._has_previous_default_bucket_locked(path):
            scope = _scope_dict(user_id, DEFAULT_AGENT_BUCKET)
            for legacy_fact in self._load_agent_facts(path, "lead-agent", user_id=user_id):
                candidate = _normalize_fact(legacy_fact, scope=scope)
                pending.setdefault(candidate["id"], candidate)

        return pending

    def _migrate_previous_default_bucket_locked(
        self,
        path: Path,
        *,
        user_id: str | None,
    ) -> tuple[bool, list[RetrievalNotification]]:
        """Move facts written by the earlier ``lead-agent`` default mapping.

        A real custom ``lead-agent`` owns a ``config.yaml`` and is never
        touched.  A directory with any other unexpected file is also preserved
        and rejected instead of being guessed at or recursively deleted.
        """
        legacy_agent_name = "lead-agent"
        legacy_agent_dir = path.parent / "agents" / legacy_agent_name
        if not legacy_agent_dir.exists() or (legacy_agent_dir / "config.yaml").is_file():
            return False, []
        unexpected = [child for child in legacy_agent_dir.iterdir() if child.name != "facts"]
        legacy_facts_dir = legacy_agent_dir / "facts"
        if legacy_facts_dir.exists():
            unexpected.extend(child for child in legacy_facts_dir.glob("**/*") if child.is_file() and child.suffix.lower() != ".md")
        if unexpected:
            names = ", ".join(sorted(child.name for child in unexpected))
            raise MemoryStorageCorruption(f"Cannot migrate previous default bucket {legacy_agent_dir}: unexpected entries {names}")

        legacy_facts = self._load_agent_facts(path, legacy_agent_name, user_id=user_id)
        upserts: list[dict[str, Any]] = []
        for legacy_fact in legacy_facts:
            candidate = _normalize_fact(legacy_fact, scope=_scope_dict(user_id, DEFAULT_AGENT_BUCKET))
            existing, _ = self._read_fact(
                path,
                candidate["id"],
                user_id=user_id,
                agent_name=DEFAULT_AGENT_BUCKET,
            )
            if existing is not None:
                if not self._migration_equivalent(candidate, existing):
                    raise MemoryStorageCorruption(f"Fact migration conflict for {candidate['id']!r}")
                continue
            upserts.append(candidate)

        current_memory = self._load_memory_file(path)
        _, notifications = self._commit_changes_locked(
            path,
            user_id=user_id,
            agent_name=DEFAULT_AGENT_BUCKET,
            upserts=upserts,
            deletes=[],
            summaries=None,
            expected_revision=int((current_memory or {}).get("revision") or 0),
        )
        # Delete only the source Markdown files that were parsed above. Never
        # recursively remove this directory: if an unexpected file appears
        # concurrently, the final rmdir simply leaves it in place.
        for fact_path in legacy_facts_dir.glob("**/*.md"):
            fact_path.unlink(missing_ok=True)
        directories = sorted(
            (child for child in legacy_agent_dir.glob("**/*") if child.is_dir()),
            key=lambda child: len(child.parts),
            reverse=True,
        )
        for directory in directories:
            try:
                directory.rmdir()
            except OSError:
                pass
        try:
            legacy_agent_dir.rmdir()
        except OSError:
            pass
        return True, notifications

    def _run_read_migrations_locked(
        self,
        path: Path,
        agent_name: str | None,
        *,
        user_id: str | None,
    ) -> list[ScopedRetrievalNotifications]:
        """Finish journal recovery and all migrations reachable from reads."""
        notifications_by_agent: list[ScopedRetrievalNotifications] = []
        self._recover_if_needed(path)
        if self._global_json_needs_migration(path):
            _, _, notifications = self._migrate_locked(
                path,
                DEFAULT_AGENT_BUCKET,
                user_id=user_id,
                include_global=True,
            )
            if notifications:
                notifications_by_agent.append((DEFAULT_AGENT_BUCKET, notifications))
        if agent_name is not None:
            legacy_path = self._legacy_agent_memory_path(path, agent_name)
            if legacy_path.exists():
                _, _, notifications = self._migrate_locked(path, agent_name, user_id=user_id, include_global=False)
                if notifications:
                    notifications_by_agent.append((agent_name, notifications))
        if agent_name == DEFAULT_AGENT_BUCKET:
            _, notifications = self._migrate_previous_default_bucket_locked(path, user_id=user_id)
            if notifications:
                notifications_by_agent.append((DEFAULT_AGENT_BUCKET, notifications))
        return notifications_by_agent

    @staticmethod
    def _migration_equivalent(left: dict[str, Any], right: dict[str, Any]) -> bool:
        ignored = {"revision", "createdAt", "updatedAt", "scope", "title", "schemaVersion", "category", "categoryExtension"}
        left_material = {key: value for key, value in left.items() if key not in ignored}
        right_material = {key: value for key, value in right.items() if key not in ignored}
        return left_material == right_material and _category_comparison_key(left) == _category_comparison_key(right)

    def _load_memory_file(self, path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        try:
            # utf-8-sig: a summary hand-edited on Windows may carry a BOM. The
            # payload is still valid JSON, so raising MemoryStorageCorruption
            # here would brick the backend (and the opt-in Markdown loader
            # would quarantine recoverable state) over an encoding artifact.
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, OSError, UnicodeError) as exc:
            raise MemoryStorageCorruption(f"Failed to load global memory JSON {path}: {exc}") from exc
        if not isinstance(value, dict):
            raise MemoryStorageCorruption(f"Global memory JSON {path} is not an object")
        return value

    def _recover_if_needed(self, path: Path) -> None:
        """Recover or clean a previously journaled multi-file operation.

        Callers hold the scope's in-process and cross-process locks.
        """
        journal_path = path.parent / ".memory.journal.json"
        if not journal_path.exists():
            return
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            operation_id = str(journal["operationId"])
            if not operation_id or Path(operation_id).name != operation_id:
                raise TypeError("operationId must be a plain path component")
            state = journal.get("state")
            old_entries = journal.get("oldEntries", {})
            agent_name = journal.get("agentName")
            if agent_name is not None and not isinstance(agent_name, str):
                raise TypeError("agentName must be a string or null")
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise MemoryStorageCorruption(f"Invalid memory operation journal {journal_path}: {exc}") from exc
        recovery_dir = path.parent / ".recovery" / operation_id
        if state == "prepared":
            backup_manifest = recovery_dir / "memory.json"
            if backup_manifest.exists():
                _atomic_write(path, backup_manifest.read_bytes())
            elif int(journal.get("expectedRevision") or 0) == 0:
                path.unlink(missing_ok=True)
            if isinstance(old_entries, dict):
                old_ids = set(old_entries)
                for fact_id in journal.get("factIds", []):
                    if fact_id not in old_ids:
                        if agent_name is None:
                            raise MemoryStorageCorruption(f"Journal {journal_path} contains facts without agentName")
                        fact_file_path(path, str(fact_id), agent_name=agent_name).unlink(missing_ok=True)
                for fact_id, entry in old_entries.items():
                    if not isinstance(fact_id, str) or not fact_id or any(character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for character in fact_id):
                        raise MemoryStorageCorruption(f"Journal {journal_path} contains an invalid fact id")
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        continue
                    backup = recovery_dir / f"{fact_id}.md"
                    if backup.exists():
                        _atomic_write(_safe_relative_path(path.parent, entry["path"], label="journal"), backup.read_bytes())
        elif state != "committed":
            raise MemoryStorageCorruption(f"Unknown journal state {state!r} in {journal_path}")
        if recovery_dir.exists():
            shutil.rmtree(recovery_dir)
        journal_path.unlink(missing_ok=True)

    def _prepare_changes_locked(
        self,
        path: Path,
        *,
        current_memory: dict[str, Any] | None,
        user_id: str | None,
        agent_name: str | None,
        upserts: list[dict[str, Any]],
        deletes: list[str],
        summaries: dict[str, Any] | None,
        expected_revision: int | None,
        delete_revisions: dict[str, int] | None = None,
        upsert_revisions: dict[str, int | None] | None = None,
        pending_legacy_facts: dict[str, dict[str, Any]] | None = None,
    ) -> _PreparedChanges:
        """Validate and plan one change set without mutating the filesystem."""
        current_revision = int((current_memory or {}).get("revision") or 0)
        if expected_revision is not None and expected_revision != current_revision:
            raise MemoryManifestRevisionConflict(f"Expected user-memory revision {expected_revision}, found {current_revision}")
        if (upserts or deletes) and agent_name is None:
            raise ValueError("agent_name is required for fact repository changes")

        scope = _scope_dict(user_id, agent_name)
        prepared: dict[str, tuple[dict[str, Any], dict[str, Any] | None, Path]] = {}
        seen_ids: set[str] = set()
        for incoming in upserts:
            if not isinstance(incoming, dict):
                raise ValueError("change_set.upserts must contain fact objects")
            candidate = copy.deepcopy(incoming)
            candidate["id"] = str(candidate.get("id") or f"fact_{uuid.uuid4().hex}")
            fact_id = candidate["id"]
            # Duplicate detection must consider every incoming id, not just the
            # ones scheduled for a write: an unchanged entry (existing equals the
            # normalized candidate) is skipped from `prepared`, so a duplicate
            # after it would otherwise pass and the import outcome would depend
            # on the order of the two entries.
            if fact_id in seen_ids:
                raise ValueError(f"Duplicate fact id {fact_id!r} in upserts")
            seen_ids.add(fact_id)
            if agent_name is None:  # guarded above
                raise ValueError("agent_name is required for fact repository changes")
            existing, fact_path = self._read_fact(path, fact_id, user_id=user_id, agent_name=agent_name)
            if existing is None and pending_legacy_facts is not None and fact_id in pending_legacy_facts:
                existing = copy.deepcopy(pending_legacy_facts[fact_id])
            if upsert_revisions is not None and fact_id in upsert_revisions:
                expected_fact_revision = upsert_revisions[fact_id]
                if expected_fact_revision is None and existing is not None:
                    raise MemoryFactRevisionConflict(f"Fact {fact_id!r} must not already exist")
                if expected_fact_revision is not None:
                    actual_fact_revision = None if existing is None else existing.get("revision")
                    if actual_fact_revision != expected_fact_revision:
                        raise MemoryFactRevisionConflict(f"Expected fact {fact_id!r} revision {expected_fact_revision}, found {actual_fact_revision}")
            normalized = _normalize_fact(candidate, scope=scope, existing=existing)
            if existing != normalized:
                prepared[fact_id] = (normalized, existing, fact_path)

        delete_ids = [str(fact_id) for fact_id in deletes]
        if len(delete_ids) != len(set(delete_ids)):
            raise ValueError("Duplicate fact ids are not allowed in deletes")
        has_invalid_deletes = False
        removals: dict[str, tuple[dict[str, Any], Path]] = {}
        for fact_id in delete_ids:
            if fact_id in prepared:
                raise ValueError(f"Fact {fact_id!r} cannot be upserted and deleted together")
            if agent_name is None:  # guarded above
                raise ValueError("agent_name is required for fact repository changes")
            if not is_valid_fact_id(fact_id):
                has_invalid_deletes = True
                continue
            existing, fact_path = self._read_fact(path, fact_id, user_id=user_id, agent_name=agent_name)
            if existing is None and pending_legacy_facts is not None and fact_id in pending_legacy_facts:
                existing = copy.deepcopy(pending_legacy_facts[fact_id])
            if existing is None:
                continue
            if delete_revisions and fact_id in delete_revisions and delete_revisions[fact_id] != existing.get("revision"):
                raise MemoryFactRevisionConflict(f"Expected fact {fact_id!r} revision {delete_revisions[fact_id]}, found {existing.get('revision')}")
            removals[fact_id] = (existing, fact_path)

        base = current_memory or create_empty_memory()
        user_section = copy.deepcopy(base.get("user", {}))
        history_section = copy.deepcopy(base.get("history", {}))
        if summaries is not None:
            if not isinstance(summaries, dict):
                raise ValueError("change_set.summaries must be an object")
            if "user" in summaries:
                if not isinstance(summaries["user"], dict):
                    raise ValueError("change_set.summaries.user must be an object")
                user_section.update(copy.deepcopy(summaries["user"]))
            if "history" in summaries:
                if not isinstance(summaries["history"], dict):
                    raise ValueError("change_set.summaries.history must be an object")
                history_section.update(copy.deepcopy(summaries["history"]))
        summaries_changed = user_section != base.get("user", {}) or history_section != base.get("history", {})
        needs_manifest_cleanup = current_memory is None or current_memory.get("version") != DOCUMENT_VERSION or "facts" in current_memory
        return _PreparedChanges(
            current_memory=current_memory,
            current_revision=current_revision,
            base=base,
            user_section=user_section,
            history_section=history_section,
            prepared=prepared,
            removals=removals,
            summaries_changed=summaries_changed,
            has_invalid_deletes=has_invalid_deletes,
            needs_manifest_cleanup=needs_manifest_cleanup,
        )

    def _commit_changes_locked(
        self,
        path: Path,
        *,
        user_id: str | None,
        agent_name: str | None,
        upserts: list[dict[str, Any]],
        deletes: list[str],
        summaries: dict[str, Any] | None,
        expected_revision: int | None,
        delete_revisions: dict[str, int] | None = None,
        upsert_revisions: dict[str, int | None] | None = None,
    ) -> tuple[dict[str, Any], list[RetrievalNotification]]:
        """Commit only the addressed fact files plus the shared summary JSON.

        Callers hold both locks and have already run journal recovery.  This is
        deliberately not implemented as load-all/replace-all: unchanged fact
        files are neither opened for backup nor rewritten nor re-indexed.
        """
        current_memory = self._load_memory_file(path)
        plan = self._prepare_changes_locked(
            path,
            current_memory=current_memory,
            user_id=user_id,
            agent_name=agent_name,
            upserts=upserts,
            deletes=deletes,
            summaries=summaries,
            expected_revision=expected_revision,
            delete_revisions=delete_revisions,
            upsert_revisions=upsert_revisions,
        )
        current_revision = plan.current_revision
        base = plan.base
        user_section = plan.user_section
        history_section = plan.history_section
        prepared = plan.prepared
        removals = plan.removals
        summaries_changed = plan.summaries_changed
        has_invalid_deletes = plan.has_invalid_deletes
        needs_manifest_cleanup = plan.needs_manifest_cleanup
        if not prepared and not removals and not summaries_changed and (has_invalid_deletes or not needs_manifest_cleanup):
            memory_file = current_memory or {
                "version": DOCUMENT_VERSION,
                "revision": 0,
                "lastUpdated": base.get("lastUpdated", utc_now_iso_z()),
                "user": user_section,
                "history": history_section,
            }
            return memory_file, []

        next_revision = current_revision + 1
        old_entries: dict[str, dict[str, str]] = {}
        for fact_id, (_, existing, fact_path) in prepared.items():
            if existing is not None:
                old_entries[fact_id] = {"path": fact_path.relative_to(path.parent).as_posix()}
        for fact_id, (_, fact_path) in removals.items():
            old_entries[fact_id] = {"path": fact_path.relative_to(path.parent).as_posix()}
        fact_ids = list(prepared) + list(removals)
        journal = {
            "operationId": uuid.uuid4().hex,
            "state": "prepared",
            "agentName": agent_name,
            "expectedRevision": current_revision,
            "nextRevision": next_revision,
            "factIds": fact_ids,
            "oldEntries": old_entries,
        }
        journal_path = path.parent / ".memory.journal.json"
        recovery_dir = path.parent / ".recovery" / journal["operationId"]
        recovery_dir.mkdir(parents=True, exist_ok=True)
        if current_memory is not None:
            shutil.copy2(path, recovery_dir / "memory.json")
        for fact_id, entry in old_entries.items():
            old_path = _safe_relative_path(path.parent, entry["path"], label="journal")
            if old_path.exists():
                shutil.copy2(old_path, recovery_dir / f"{fact_id}.md")
        _atomic_write(journal_path, json.dumps(journal, ensure_ascii=False, indent=2).encode("utf-8"))

        notifications: list[RetrievalNotification] = []
        for fact_id, (fact, _, fact_path) in prepared.items():
            _atomic_write(fact_path, _render_fact_markdown(fact))
            notifications.append(("upsert", fact, str(fact_path)))
        for fact_id, (_, fact_path) in removals.items():
            fact_path.unlink(missing_ok=True)
            notifications.append(("remove", fact_id, None))

        memory_file = {
            "version": DOCUMENT_VERSION,
            "revision": next_revision,
            "lastUpdated": utc_now_iso_z(),
            "user": user_section,
            "history": history_section,
        }
        _atomic_write(path, json.dumps(memory_file, ensure_ascii=False, indent=2).encode("utf-8"))
        journal["state"] = "committed"
        _atomic_write(journal_path, json.dumps(journal, ensure_ascii=False, indent=2).encode("utf-8"))
        shutil.rmtree(recovery_dir, ignore_errors=True)
        journal_path.unlink(missing_ok=True)
        with self._cache_lock:
            for cache_key in [cache_key for cache_key in self._memory_cache if cache_key[0] == user_id]:
                self._memory_cache.pop(cache_key, None)
        return memory_file, notifications

    def _migrate_locked(
        self,
        path: Path,
        agent_name: str,
        *,
        user_id: str | None,
        include_global: bool,
        adopt_legacy_summaries: bool = True,
    ) -> tuple[bool, str | None, list[RetrievalNotification]]:
        """Merge legacy facts without overwriting an existing canonical fact."""
        sources: list[tuple[Path, dict[str, Any]]] = []
        legacy_path = self._legacy_agent_memory_path(path, agent_name)
        legacy_memory = self._load_memory_file(legacy_path)
        if legacy_memory is not None:
            sources.append((legacy_path, legacy_memory))
        global_memory = self._load_memory_file(path)
        from_version = None if global_memory is None else global_memory.get("version")
        if include_global and global_memory is not None and ("facts" in global_memory or global_memory.get("version") != DOCUMENT_VERSION):
            sources.append((path, global_memory))
        if not sources:
            return False, from_version, []

        migrated_summaries = _normalize_memory_summaries(global_memory or {})
        if legacy_memory is not None and adopt_legacy_summaries:
            legacy_summaries = _normalize_memory_summaries(legacy_memory)
            for section in ("user", "history"):
                migrated_summaries[section] = _merge_legacy_summary_section(
                    canonical=migrated_summaries[section],
                    legacy=legacy_summaries[section],
                    section=section,
                    legacy_path=legacy_path,
                )

        upserts: list[dict[str, Any]] = []
        pending: dict[str, dict[str, Any]] = {}
        for source_path, source_memory in sources:
            source_document = self._document_from_memory_file(
                source_memory,
                source_path,
                agent_name,
                user_id=user_id,
                allow_legacy_facts=True,
            )
            for raw_fact in source_document.get("facts", []):
                if not isinstance(raw_fact, dict):
                    raise MemoryStorageCorruption(f"Legacy fact in {source_path} is not an object")
                candidate = _normalize_fact(raw_fact, scope=_scope_dict(user_id, agent_name))
                existing, _ = self._read_fact(path, candidate["id"], user_id=user_id, agent_name=agent_name)
                if existing is not None:
                    if not self._migration_equivalent(candidate, existing):
                        raise MemoryStorageCorruption(f"Fact migration conflict for {candidate['id']!r}")
                    continue
                previous = pending.get(candidate["id"])
                if previous is not None:
                    if not self._migration_equivalent(candidate, previous):
                        raise MemoryStorageCorruption(f"Fact migration conflict for {candidate['id']!r}")
                    continue
                pending[candidate["id"]] = candidate
                upserts.append(candidate)

        # Migration is intentionally one-way for the running application.
        # Preserve every destructive v1 JSON source before the first v2 write;
        # a failed/mismatched backup aborts while all source data is untouched.
        for source_path, _ in sources:
            _ensure_migration_backup(source_path)

        current_revision = int((global_memory or {}).get("revision") or 0)
        _, notifications = self._commit_changes_locked(
            path,
            user_id=user_id,
            agent_name=agent_name,
            upserts=upserts,
            deletes=[],
            summaries=migrated_summaries,
            expected_revision=current_revision,
        )
        if legacy_memory is not None:
            legacy_path.unlink(missing_ok=True)
        return True, from_version, notifications

    def _document_from_memory_file(
        self,
        memory_file: dict[str, Any],
        path: Path,
        agent_name: str | None,
        *,
        user_id: str | None,
        allow_legacy_facts: bool = False,
    ) -> dict[str, Any]:
        """Build the compatibility document without persisting facts in JSON."""
        legacy_facts = memory_file.get("facts")
        contains_owned_legacy_facts = isinstance(legacy_facts, dict) or (isinstance(legacy_facts, list) and bool(legacy_facts))
        if contains_owned_legacy_facts and not allow_legacy_facts:
            raise MemoryStorageCorruption(f"Legacy facts in {path} require explicit migrate(user_id=..., agent_name=...)")
        if isinstance(legacy_facts, list):
            facts = copy.deepcopy(legacy_facts) if agent_name is not None else []
        elif isinstance(legacy_facts, dict):
            facts = []
            if agent_name is not None:
                for fact_id, entry in legacy_facts.items():
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        raise MemoryStorageCorruption(f"Invalid legacy manifest entry for fact {fact_id!r}")
                    fact_path = _safe_relative_path(path.parent, entry["path"], label="legacy fact")
                    fact = _parse_fact_markdown(fact_path)
                    if str(fact.get("id")) != str(fact_id):
                        raise MemoryStorageCorruption(f"Legacy manifest id mismatch for fact {fact_id!r}")
                    if entry.get("contentHash") and entry.get("contentHash") != _content_hash(fact_path.read_bytes()):
                        raise MemoryStorageCorruption(f"Hash mismatch for canonical fact {fact_id!r}")
                    facts.append(fact)
        elif legacy_facts is None:
            facts = self._load_agent_facts(path, agent_name, user_id=user_id)
        else:
            raise MemoryStorageCorruption(f"Legacy facts in {path} must be a list or mapping")
        result = {key: copy.deepcopy(value) for key, value in memory_file.items() if key != "facts"}
        result.setdefault("revision", 0)
        summary_view = normalize_memory_data(
            {
                "version": result.get("version"),
                "lastUpdated": result.get("lastUpdated"),
                "user": result.get("user"),
                "history": result.get("history"),
                "facts": [],
            }
        )
        result["user"] = summary_view["user"]
        result["history"] = summary_view["history"]
        result["facts"] = facts
        return result

    def _read_document(self, path: Path, agent_name: str | None, *, user_id: str | None) -> dict[str, Any]:
        memory_file = self._load_memory_file(path)
        if memory_file is None:
            result = create_empty_memory()
            result["facts"] = self._load_agent_facts(path, agent_name, user_id=user_id)
            return result
        return self._document_from_memory_file(memory_file, path, agent_name, user_id=user_id)

    def load(self, agent_name: str | None = None, *, user_id: str | None = None) -> dict[str, Any]:
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        journal_path = path.parent / ".memory.journal.json"
        legacy_path = self._legacy_agent_memory_path(path, agent_name) if agent_name is not None else None
        previous_default_dir = path.parent / "agents" / "lead-agent"
        needs_migration = (
            journal_path.exists()
            or (legacy_path is not None and legacy_path.exists())
            or self._global_json_needs_migration(path)
            or (agent_name == DEFAULT_AGENT_BUCKET and previous_default_dir.exists() and not (previous_default_dir / "config.yaml").is_file())
        )
        migration_notifications: list[ScopedRetrievalNotifications] = []
        if needs_migration:
            with self._scope_lock(key), _process_file_lock(path.parent / ".memory.lock", float(getattr(self._config, "file_lock_timeout_seconds", 10))):
                migration_notifications = self._run_read_migrations_locked(path, agent_name, user_id=user_id)
        for notification_agent, notifications in migration_notifications:
            self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=notification_agent)
        signature = self._scope_signature(path, agent_name)
        with self._cache_lock:
            cached = self._memory_cache.get(key)
            if cached is not None and cached[1] == signature:
                self._memory_cache.move_to_end(key)
                return copy.deepcopy(cached[0])
        document = self._read_document(path, agent_name, user_id=user_id)
        with self._cache_lock:
            self._cache_document_locked(key, document, signature)
        return copy.deepcopy(document)

    def reload(self, agent_name: str | None = None, *, user_id: str | None = None, _rebuild_retrieval: bool = True) -> dict[str, Any]:
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        legacy_path = self._legacy_agent_memory_path(path, agent_name) if agent_name is not None else None
        previous_default_dir = path.parent / "agents" / "lead-agent"
        needs_migration = (
            (path.parent / ".memory.journal.json").exists()
            or (legacy_path is not None and legacy_path.exists())
            or self._global_json_needs_migration(path)
            or (agent_name == DEFAULT_AGENT_BUCKET and previous_default_dir.exists() and not (previous_default_dir / "config.yaml").is_file())
        )
        migration_notifications: list[ScopedRetrievalNotifications] = []
        if needs_migration:
            with self._scope_lock(key), _process_file_lock(path.parent / ".memory.lock", float(getattr(self._config, "file_lock_timeout_seconds", 10))):
                migration_notifications = self._run_read_migrations_locked(path, agent_name, user_id=user_id)
        for notification_agent, notifications in migration_notifications:
            self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=notification_agent)
        # Sign before reading, as load() does: a write landing in between then
        # leaves a stale signature that forces a re-read, never a stale
        # document cached under the new signature.
        signature = self._scope_signature(path, agent_name)
        document = self._read_document(path, agent_name, user_id=user_id)
        with self._cache_lock:
            self._cache_document_locked(key, document, signature)
        if _rebuild_retrieval and agent_name is not None and self._retrieval is not None:
            self.rebuild_index([{"userId": user_id, "agentName": agent_name}])
        return copy.deepcopy(document)

    def migrate(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        """Run the idempotent version-driven migration for one exact scope."""
        if agent_name is None:
            raise ValueError("agent_name is required to migrate legacy facts")
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        with self._scope_lock(key), _process_file_lock(path.parent / ".memory.lock", float(getattr(self._config, "file_lock_timeout_seconds", 10))):
            self._recover_if_needed(path)
            migrated, from_version, notifications = self._migrate_locked(path, agent_name, user_id=user_id, include_global=True)
        self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=agent_name)
        document = self.reload(agent_name, user_id=user_id, _rebuild_retrieval=False)
        return {
            "migrated": migrated,
            "fromVersion": from_version,
            "toVersion": document.get("version"),
            "revision": document.get("revision", 0),
        }

    def save(
        self,
        memory_data: dict[str, Any],
        agent_name: str | None = None,
        *,
        user_id: str | None = None,
        expected_revision: int | None = None,
    ) -> bool:
        """Compatibility full replacement, diffed into per-fact operations.

        This API must scan the selected agent to determine which omitted facts
        are deletions, but the commit writes only new/changed/deleted facts.
        Repository callers should prefer ``apply_changes`` to avoid even that
        full comparison scan.
        """
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        lock_path = path.parent / ".memory.lock"
        notifications: list[RetrievalNotification] = []
        deleted_metadata_ids: list[str] = []
        committed: tuple[int, tuple[Any, ...]] | None = None
        try:
            if not isinstance(memory_data, dict):
                raise ValueError("memory_data must be an object")
            if agent_name is not None and "facts" not in memory_data:
                raise ValueError("memory_data.facts is required for an agent full save")
            facts_raw = memory_data.get("facts", [])
            if not isinstance(facts_raw, list):
                raise ValueError("memory_data.facts must be a list")
            if any(not isinstance(fact, dict) for fact in facts_raw):
                raise ValueError("memory_data.facts must contain only fact objects")
            if agent_name is None and facts_raw:
                raise ValueError("agent_name is required to persist facts")
            with self._scope_lock(key), _process_file_lock(lock_path, float(getattr(self._config, "file_lock_timeout_seconds", 10))):
                self._recover_if_needed(path)
                ids = [str(fact.get("id") or "") for fact in facts_raw]
                if len(ids) != len(set(ids)):
                    raise ValueError("Duplicate fact ids are not allowed")
                old_ids = set(self._agent_entries(path, agent_name, user_id=user_id)) if agent_name is not None else set()
                deleted_metadata_ids = sorted(old_ids - set(ids))
                summaries = None
                if agent_name is None:
                    summaries = {"user": memory_data.get("user", {}), "history": memory_data.get("history", {})}
                pre_revision = int((self._load_memory_file(path) or {}).get("revision") or 0)
                memory_file, notifications = self._commit_changes_locked(
                    path,
                    user_id=user_id,
                    agent_name=agent_name,
                    upserts=copy.deepcopy(facts_raw),
                    deletes=deleted_metadata_ids,
                    summaries=summaries,
                    expected_revision=expected_revision,
                )
                document = self._read_document(path, agent_name, user_id=user_id)
                signature = self._scope_signature(path, agent_name)
                # A no-op commit hands back the unchanged manifest: nothing was
                # replaced, so no recorded index signature may move.
                if int(memory_file.get("revision") or 0) != pre_revision:
                    committed = (pre_revision, signature)
                with self._cache_lock:
                    self._cache_document_locked(key, document, signature)
        except MemoryRevisionConflict:
            raise
        except (OSError, ValueError, MemoryStorageCorruption) as exc:
            logger.error("Failed to save memory scope %s: %s", key, exc)
            return False

        self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=agent_name, committed=committed)
        if agent_name is not None and deleted_metadata_ids:
            self.clear_fact_metadata(
                agent_name=agent_name,
                user_id=user_id,
                fact_ids=deleted_metadata_ids,
            )
        return True

    def clear_all(self, *, user_id: str | None = None) -> dict[str, Any]:
        """Clear one user's summaries and all agent facts, preserving agent configs."""
        path = self._get_memory_file_path(user_id=user_id)
        key = self._cache_key(user_id=user_id)
        notifications_by_agent: list[ScopedRetrievalNotifications] = []
        metadata_agents: list[str] = []
        with (
            self._scope_lock(key),
            _process_file_lock(
                path.parent / ".memory.lock",
                float(getattr(self._config, "file_lock_timeout_seconds", 10)),
            ),
        ):
            self._recover_if_needed(path)
            agents_root = path.parent / "agents"
            if agents_root.exists():
                for agent_dir in sorted(child for child in agents_root.iterdir() if child.is_dir()):
                    agent_name = agent_dir.name
                    validate_agent_name(agent_name)
                    metadata_agents.append(agent_name)
                    legacy_path = self._legacy_agent_memory_path(path, agent_name)
                    if legacy_path.exists():
                        _, _, migration_notifications = self._migrate_locked(
                            path,
                            agent_name,
                            user_id=user_id,
                            include_global=False,
                            adopt_legacy_summaries=False,
                        )
                        if migration_notifications:
                            notifications_by_agent.append((agent_name, migration_notifications))
                    facts = self._load_agent_facts(path, agent_name, user_id=user_id)
                    if not facts:
                        continue
                    current_memory = self._load_memory_file(path)
                    _, notifications = self._commit_changes_locked(
                        path,
                        user_id=user_id,
                        agent_name=agent_name,
                        upserts=[],
                        deletes=[str(fact["id"]) for fact in facts],
                        summaries=None,
                        expected_revision=int((current_memory or {}).get("revision") or 0),
                        delete_revisions={str(fact["id"]): int(fact.get("revision") or 1) for fact in facts},
                    )
                    notifications_by_agent.append((agent_name, notifications))

            empty = create_empty_memory()
            current_memory = self._load_memory_file(path)
            self._commit_changes_locked(
                path,
                user_id=user_id,
                agent_name=None,
                upserts=[],
                deletes=[],
                summaries={"user": empty["user"], "history": empty["history"]},
                expected_revision=int((current_memory or {}).get("revision") or 0),
            )

        for agent_name, notifications in notifications_by_agent:
            self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=agent_name)
        for agent_name in metadata_agents:
            self.clear_fact_metadata(agent_name=agent_name, user_id=user_id)
        return self.reload(DEFAULT_AGENT_BUCKET, user_id=user_id)

    @staticmethod
    def _scope_kwargs(scope: dict[str, str | None]) -> dict[str, str]:
        kwargs: dict[str, str] = {}
        if scope.get("userId") is not None:
            kwargs["user_id"] = str(scope["userId"])
        if scope.get("agentName") is not None:
            kwargs["agent_name"] = str(scope["agentName"])
        return kwargs

    def get_fact(
        self,
        fact_id: str,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any] | None:
        if agent_name is None:
            raise ValueError("agent_name is required to get a fact")
        path = self._get_memory_file_path(agent_name, user_id=user_id)
        if not is_valid_fact_id(fact_id):
            return None
        key = self._cache_key(agent_name, user_id=user_id)
        with self._scope_lock(key), _process_file_lock(path.parent / ".memory.lock", float(getattr(self._config, "file_lock_timeout_seconds", 10))):
            # Migrating an agent rewrites the shared manifest, so migrate its global facts first.
            migration_notifications = self._run_read_migrations_locked(path, agent_name, user_id=user_id)
            fact, _ = self._read_fact(path, fact_id, user_id=user_id, agent_name=agent_name)
        for notification_agent, notifications in migration_notifications:
            self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=notification_agent)
        return copy.deepcopy(fact)

    def list_facts(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        filters: dict[str, Any] | None = None,
        cursor: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if cursor < 0 or limit < 1:
            raise ValueError("cursor must be >= 0 and limit must be >= 1")
        facts = self.load(agent_name, user_id=user_id).get("facts", [])
        filters = filters or {}
        matched = [fact for fact in facts if all(key in fact and fact.get(key) == value for key, value in filters.items())]
        return copy.deepcopy(matched[cursor : cursor + limit])

    def apply_changes(
        self,
        change_set: dict[str, Any],
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        expected_manifest_revision: int | None = None,
        allow_manifest_rebase: bool = False,
    ) -> dict[str, Any]:
        """Commit an incremental change set and return only the applied delta.

        ``complete`` is deliberately false: callers that require the historical
        full document must explicitly call ``load``.  This prevents a fresh
        process from presenting a one-fact cache snapshot as the whole agent
        memory while keeping the mutation path free of full fact scans.
        """
        has_fact_changes = bool(change_set.get("upserts") or change_set.get("deletes"))
        if has_fact_changes and agent_name is None:
            raise ValueError("agent_name is required for fact repository changes")
        summaries = change_set.get("summaries")
        upserts = copy.deepcopy(change_set.get("upserts", []))
        deletes = change_set.get("deletes", [])
        delete_revisions = change_set.get("deleteRevisions")
        upsert_revisions = change_set.get("upsertRevisions")
        if not isinstance(upserts, list) or not isinstance(deletes, list):
            raise ValueError("change_set.upserts and change_set.deletes must be lists")
        if delete_revisions is not None and not isinstance(delete_revisions, dict):
            raise ValueError("change_set.deleteRevisions must be an object")
        if upsert_revisions is not None and not isinstance(upsert_revisions, dict):
            raise ValueError("change_set.upsertRevisions must be an object")

        normalized_upsert_revisions: dict[str, int | None] = {}
        for incoming in upserts:
            if not isinstance(incoming, dict):
                raise ValueError("change_set.upserts must contain fact objects")
            incoming["id"] = str(incoming.get("id") or f"fact_{uuid.uuid4().hex}")
            fact_id = incoming["id"]
            if isinstance(upsert_revisions, dict) and fact_id in upsert_revisions:
                expected_fact_revision = upsert_revisions[fact_id]
            else:
                expected_fact_revision = incoming.get("revision") if "revision" in incoming else None
            if expected_fact_revision is not None and (isinstance(expected_fact_revision, bool) or not isinstance(expected_fact_revision, int) or expected_fact_revision < 1):
                raise ValueError("change_set.upsertRevisions values must be null or integers >= 1")
            normalized_upsert_revisions[fact_id] = expected_fact_revision

        path = self._get_memory_file_path(agent_name, user_id=user_id)
        key = self._cache_key(agent_name, user_id=user_id)
        expected = expected_manifest_revision
        notifications: list[RetrievalNotification] = []
        migration_notifications_by_agent: list[ScopedRetrievalNotifications] = []
        memory_file: dict[str, Any] | None = None
        committed: tuple[int, tuple[Any, ...]] | None = None
        safe_delete_rebase = not deletes or (isinstance(delete_revisions, dict) and all(str(fact_id) in delete_revisions for fact_id in deletes))
        safe_upsert_rebase = all(str(incoming["id"]) in normalized_upsert_revisions for incoming in upserts)
        for attempt in range(3):
            try:
                with self._scope_lock(key), _process_file_lock(path.parent / ".memory.lock", float(getattr(self._config, "file_lock_timeout_seconds", 10))):
                    self._recover_if_needed(path)
                    current_memory = self._load_memory_file(path)
                    pre_revision = int((current_memory or {}).get("revision") or 0)
                    pending_migrations = self._has_pending_migrations_locked(path, agent_name, user_id=user_id)
                    if pending_migrations:
                        pending_legacy_facts = self._pending_legacy_facts_locked(
                            path,
                            agent_name,
                            user_id=user_id,
                            global_memory=current_memory,
                        )
                        plan = self._prepare_changes_locked(
                            path,
                            current_memory=current_memory,
                            user_id=user_id,
                            agent_name=agent_name,
                            upserts=upserts,
                            deletes=[str(fact_id) for fact_id in deletes],
                            summaries=copy.deepcopy(summaries),
                            expected_revision=expected,
                            delete_revisions=copy.deepcopy(delete_revisions),
                            upsert_revisions=normalized_upsert_revisions,
                            pending_legacy_facts=pending_legacy_facts,
                        )
                        if not plan.prepared and not plan.removals and not plan.summaries_changed:
                            memory_file = current_memory or {
                                "version": DOCUMENT_VERSION,
                                "revision": 0,
                                "lastUpdated": plan.base.get("lastUpdated", utc_now_iso_z()),
                                "user": plan.user_section,
                                "history": plan.history_section,
                            }
                        else:
                            migration_notifications_by_agent = self._run_read_migrations_locked(
                                path,
                                agent_name,
                                user_id=user_id,
                            )
                            post_migration_revision = int((self._load_memory_file(path) or {}).get("revision") or 0)
                            memory_file, notifications = self._commit_changes_locked(
                                path,
                                user_id=user_id,
                                agent_name=agent_name,
                                upserts=upserts,
                                deletes=[str(fact_id) for fact_id in deletes],
                                summaries=copy.deepcopy(summaries),
                                expected_revision=post_migration_revision,
                                delete_revisions=copy.deepcopy(delete_revisions),
                                upsert_revisions=normalized_upsert_revisions,
                            )
                    else:
                        memory_file, notifications = self._commit_changes_locked(
                            path,
                            user_id=user_id,
                            agent_name=agent_name,
                            upserts=upserts,
                            deletes=[str(fact_id) for fact_id in deletes],
                            summaries=copy.deepcopy(summaries),
                            expected_revision=expected,
                            delete_revisions=copy.deepcopy(delete_revisions),
                            upsert_revisions=normalized_upsert_revisions,
                        )
                        # A no-op commit (unchanged values, empty change set) hands back
                        # the unchanged manifest; only a real replacement may advance
                        # the recorded index signatures.
                        committed = (pre_revision, self._scope_signature(path, agent_name)) if int(memory_file.get("revision") or 0) != pre_revision else None
                break
            except MemoryManifestRevisionConflict as exc:
                can_rebase = allow_manifest_rebase and has_fact_changes and summaries is None and safe_delete_rebase and safe_upsert_rebase and attempt < 2
                if not can_rebase:
                    raise
                current = self._load_memory_file(path)
                expected = int((current or {}).get("revision") or 0)
                logger.info("Rebasing disjoint memory fact change after revision conflict: %s", exc)
        for migrated_agent, migrated_notifications in migration_notifications_by_agent:
            self._dispatch_retrieval_notifications(migrated_notifications, user_id=user_id, agent_name=migrated_agent)
        self._dispatch_retrieval_notifications(notifications, user_id=user_id, agent_name=agent_name, committed=committed)
        if memory_file is None:  # defensive: the bounded loop either commits or raises
            raise MemoryStorageError("Memory repository change did not produce a result")
        deleted_fact_ids = [str(value) for action, value, _ in notifications if action == "remove"]
        if agent_name is not None and deleted_fact_ids:
            self.clear_fact_metadata(
                agent_name=agent_name,
                user_id=user_id,
                fact_ids=deleted_fact_ids,
            )
        return {
            "complete": False,
            "version": memory_file.get("version", DOCUMENT_VERSION),
            "revision": memory_file.get("revision", 0),
            "lastUpdated": memory_file.get("lastUpdated", ""),
            "upsertedFacts": [copy.deepcopy(value) for action, value, _ in notifications if action == "upsert" and isinstance(value, dict)],
            "deletedFactIds": deleted_fact_ids,
        }

    def upsert_fact(
        self,
        fact: dict[str, Any],
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        expected_manifest_revision: int | None = None,
        expected_fact_revision: int | None = None,
    ) -> dict[str, Any]:
        if agent_name is None:
            raise ValueError("agent_name is required to upsert a fact")
        incoming = copy.deepcopy(fact)
        incoming["id"] = str(incoming.get("id") or f"fact_{uuid.uuid4().hex}")
        fact_id = incoming["id"]
        return self.apply_changes(
            {"upserts": [incoming], "upsertRevisions": {fact_id: expected_fact_revision}},
            user_id=user_id,
            agent_name=agent_name,
            expected_manifest_revision=expected_manifest_revision,
            allow_manifest_rebase=True,
        )

    def delete_fact(
        self,
        fact_id: str,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        expected_manifest_revision: int | None = None,
        expected_fact_revision: int | None = None,
    ) -> dict[str, Any]:
        if agent_name is None:
            raise ValueError("agent_name is required to delete a fact")
        return self.apply_changes(
            {
                "deletes": [fact_id],
                "deleteRevisions": ({fact_id: expected_fact_revision} if expected_fact_revision is not None else None),
            },
            user_id=user_id,
            agent_name=agent_name,
            expected_manifest_revision=expected_manifest_revision,
            allow_manifest_rebase=True,
        )

    def get_summaries(
        self,
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
    ) -> dict[str, Any]:
        document = self.load(agent_name, user_id=user_id)
        return {"user": copy.deepcopy(document.get("user", {})), "history": copy.deepcopy(document.get("history", {})), "revision": document.get("revision", 0)}

    def update_summaries(
        self,
        summaries: dict[str, Any],
        *,
        user_id: str | None = None,
        agent_name: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        # Summaries are always user-global, never agent-specific.
        document = self.load(user_id=user_id)
        document.update({key: copy.deepcopy(value) for key, value in summaries.items() if key in {"user", "history"}})
        expected = int(document.get("revision") or 0) if expected_revision is None else expected_revision
        if not self.save(document, user_id=user_id, expected_revision=expected):
            raise MemoryStorageError("Failed to update global memory summaries")
        return self.reload(user_id=user_id)

    def notify_fact_upsert(self, fact: dict[str, Any], *, path: str = "") -> bool:
        if self._retrieval is None:
            return False
        scope = fact.get("scope") if isinstance(fact.get("scope"), dict) else {}
        self._retrieval.upsert(copy.deepcopy(fact), scope=copy.deepcopy(scope), path=path)
        return True

    def notify_fact_remove(self, fact_id: str, *, scope: dict[str, str | None]) -> bool:
        if self._retrieval is None:
            return False
        self._retrieval.remove(fact_id, scope=copy.deepcopy(scope))
        return True

    def search_facts(
        self,
        query: str,
        *,
        scopes: list[dict[str, str | None]],
        top_k: int = 10,
        mode: str = "hybrid",
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if self._retrieval is not None:
            requested_keys = {self._cache_key(self._scope_kwargs(scope).get("agent_name"), user_id=self._scope_kwargs(scope).get("user_id")) for scope in scopes}
            # Allow one post-rebuild FTS query after an overlapping publication,
            # then use the canonical fallback under sustained contention.
            max_attempts = 3
            for attempt in range(max_attempts):
                with self._cache_lock:
                    if any(self._retrieval_pending_notifications.get(key) for key in requested_keys):
                        break
                    dirty = requested_keys & self._retrieval_dirty_scopes
                    synced = {key: self._retrieval_synced_signatures.get(key) for key in requested_keys}
                    generation = self._retrieval_index_generation
                    scope_generations = {key: self._retrieval_scope_generations.get(key, 0) for key in requested_keys}
                for key in requested_keys - dirty:
                    user_id, agent_name = key
                    if agent_name is None:
                        continue
                    # Another process wrote this user's memory since this process last
                    # indexed the scope: the live manifest signature no longer matches.
                    try:
                        live_signature = self._scope_signature(self._get_memory_file_path(agent_name, user_id=user_id), agent_name)
                    except (OSError, ValueError, MemoryStorageCorruption) as exc:
                        # A transient shared-volume failure must not fail a search
                        # the local index can answer. Leave the signature unchanged
                        # so the next search compares again without forcing a rebuild
                        # into the same failing read.
                        logger.warning("Memory retrieval freshness check skipped for user %r agent %r; serving the local index: %s", user_id, agent_name, exc)
                        logger.debug("Memory retrieval freshness check failure", exc_info=exc)
                        continue
                    if synced[key] != live_signature:
                        dirty.add(key)
                if not dirty:
                    results = self._retrieval.search(query, scopes=scopes, top_k=top_k, mode=mode, filters=filters)
                    # Wait for any in-flight rebuild to publish its generation
                    # before certifying the queried rows. Notifications stay
                    # unlocked, so also reject their unfinished metadata publication.
                    with self._retrieval_publish_lock, self._cache_lock:
                        if generation == self._retrieval_index_generation and all(scope_generations[key] == self._retrieval_scope_generations.get(key, 0) and not self._retrieval_pending_notifications.get(key) for key in requested_keys):
                            return results
                    continue
                if attempt == max_attempts - 1:
                    break
                dirty_scopes = [{"userId": user_id, "agentName": agent_name} for user_id, agent_name in dirty]
                rebuild_result = self.rebuild_index(dirty_scopes)
                if rebuild_result.get("failed"):
                    return self._search_substring(query, scopes=scopes, top_k=top_k, filters=filters)
        return self._search_substring(query, scopes=scopes, top_k=top_k, filters=filters)

    def _search_substring(
        self,
        query: str,
        *,
        scopes: list[dict[str, str | None]],
        top_k: int,
        filters: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        query_lower = query.strip().lower()
        if not query_lower or top_k <= 0:
            return []
        results: list[dict[str, Any]] = []
        for scope in scopes:
            # The ranking covers the whole scope, so read the complete scope
            # rather than a list_facts page.
            for fact in self.load(**self._scope_kwargs(scope)).get("facts", []):
                if filters and not all(key in fact and fact.get(key) == value for key, value in filters.items()):
                    continue
                content = fact.get("content")
                if isinstance(content, str) and query_lower in content.lower():
                    # 0.0 is a persisted confidence _normalize_fact accepts; only unset/null defaults.
                    confidence = fact.get("confidence")
                    score = 0.5 if confidence is None else float(confidence)
                    results.append({"fact": fact, "score": score, "matchType": "substring"})
        results.sort(key=lambda result: result["score"], reverse=True)
        return results[:top_k]

    def rebuild_index(self, scopes: list[dict[str, str | None]] | None = None) -> dict[str, Any]:
        if self._retrieval is None:
            return {"supported": False, "indexed": 0, "failed": 0, "reason": "retrieval_not_configured"}
        records: list[tuple[dict[str, Any], dict[str, str | None], str]] = []
        indexed = 0
        failed = 0
        # Manifest signatures taken before each scope's facts are read. A write that
        # races the rebuild leaves a newer live signature, so the scope is re-synced on
        # its next search instead of hiding behind a signature taken after a stale read.
        synced_signatures: dict[tuple[str | None, str | None], tuple[Any, ...]] = {}
        if scopes is None:
            root = Path(self._config.storage_path) if self._config.storage_path else memory_file_path(self._config).parent
            # Only the fact directories the scoped readers use: the legacy root
            # bucket and each user's bucket. The host's default root is the
            # runtime home, which also holds every thread's sandbox-writable
            # workspace (users/{id}/threads/...), so a wider walk would index
            # files a sandbox wrote as that user's memory.
            candidates = itertools.chain(root.glob("agents/*/facts/**/*.md"), root.glob("users/*/agents/*/facts/**/*.md"))
            # One signature per manifest: every agent bucket of a user shares its
            # memory.json, and _scope_signature reads only that file.
            manifest_signatures: dict[Path, tuple[Any, ...]] = {}
            for path in candidates:
                try:
                    relative_parts = path.relative_to(root).parts
                    manifest_path: Path | None = None
                    if "agents" in relative_parts[:-1]:
                        agents_index = relative_parts.index("agents")
                        manifest_path = root.joinpath(*relative_parts[:agents_index]) / self._config.manifest_filename
                        if manifest_path not in manifest_signatures:
                            manifest_signatures[manifest_path] = self._scope_signature(manifest_path, relative_parts[agents_index + 1])
                    fact = _parse_listed_fact(path)
                    if fact is None:
                        continue
                    agents_index = relative_parts.index("agents")
                    expected_agent = relative_parts[agents_index + 1]
                    expected_user_bucket = relative_parts[1] if len(relative_parts) > 1 and relative_parts[0] == "users" else None
                    fact_scope = fact.get("scope") if isinstance(fact.get("scope"), dict) else {}
                    original_user = fact_scope.get("userId")
                    if original_user is not None and not isinstance(original_user, str):
                        raise MemoryStorageCorruption(f"Fact scope userId is invalid for {path}")
                    if expected_user_bucket is not None and (original_user is None or safe_user_id(original_user) != expected_user_bucket):
                        raise MemoryStorageCorruption(f"Fact user scope does not match directory for {path}")
                    validate_agent_name(expected_agent)
                    self._validate_loaded_fact(fact, path, user_id=original_user, agent_name=expected_agent)
                    if manifest_path is not None:
                        synced_signatures.setdefault(self._cache_key(expected_agent, user_id=original_user), manifest_signatures[manifest_path])
                    records.append((fact, _scope_dict(original_user, expected_agent), str(path)))
                except Exception:
                    logger.exception("Failed to rebuild retrieval index for %s", path)
                    failed += 1
        else:
            for scope in scopes:
                kwargs = self._scope_kwargs(scope)
                memory_path = self._get_memory_file_path(**kwargs)
                agent_name = kwargs.get("agent_name")
                if agent_name is None:
                    continue
                synced_signatures[self._cache_key(agent_name, user_id=kwargs.get("user_id"))] = self._scope_signature(memory_path, agent_name)
                # The bulk replace below drops every row this rebuild does not
                # supply, so read the complete scope rather than a list_facts page.
                for fact in self.load(**kwargs).get("facts", []):
                    try:
                        records.append((fact, _scope_dict(kwargs.get("user_id"), agent_name), str(fact_file_path(memory_path, fact["id"], agent_name=agent_name))))
                    except Exception:
                        logger.exception("Failed to rebuild retrieval index for fact %s", fact.get("id"))
                        failed += 1

        requested_keys = None if scopes is None else {self._cache_key(self._scope_kwargs(scope).get("agent_name"), user_id=self._scope_kwargs(scope).get("user_id")) for scope in scopes}

        def bump_generations() -> None:
            """Fence in-flight signature promotions off the scopes published here (caller holds _cache_lock)."""
            if requested_keys is None:
                self._retrieval_index_generation += 1
            else:
                for key in requested_keys:
                    self._retrieval_scope_generations[key] = self._retrieval_scope_generations.get(key, 0) + 1

        def mark_synced() -> None:
            with self._cache_lock:
                bump_generations()
                if requested_keys is None:
                    self._retrieval_dirty_scopes.clear()
                    self._retrieval_synced_signatures = synced_signatures
                else:
                    self._retrieval_dirty_scopes.difference_update(requested_keys)
                    self._retrieval_synced_signatures.update(synced_signatures)

        def forget_synced() -> None:
            with self._cache_lock:
                bump_generations()
                if requested_keys is None:
                    self._retrieval_synced_signatures.clear()
                else:
                    for key in requested_keys:
                        self._retrieval_synced_signatures.pop(key, None)

        # Row replacement and signature publication form one unit under
        # _retrieval_publish_lock. The adapter lock ends when the install
        # returns, so two overlapping refreshes of one scope could otherwise
        # install in one order and publish in the other, and the later (live)
        # signature would certify the earlier refresh's stale rows. Serialized,
        # whichever installs last also publishes last, and a stale captured
        # signature published last is caught by the next search's compare.
        # Fact reading above stays outside the lock so a slow read never blocks
        # refreshes of other scopes. The startup full rebuild holds it for its
        # single bulk install; scoped refreshes wait for that, which is fine
        # because before warm-up completes a search would be rebuilding its
        # scope anyway. Lock order: callers hold no storage lock here
        # (search_facts releases _cache_lock first; reload() leaves its
        # scope/file-lock block before rebuilding; DeerMem's warm-up lock is an
        # outer RLock that nothing inside acquires), and only the adapter's own
        # lock and _cache_lock are taken inside, both leaf locks.
        with self._retrieval_publish_lock:
            bulk_rebuild = getattr(self._retrieval, "rebuild", None)
            if callable(bulk_rebuild):
                try:
                    bulk_rebuild(records, scopes=scopes)
                    indexed = len(records)
                    mark_synced()
                except Exception:
                    logger.exception("Failed to atomically rebuild retrieval index")
                    failed += len(records) or 1
                    forget_synced()
                    return {"supported": True, "indexed": indexed, "failed": failed, "fatal": True}
            else:
                clear = getattr(self._retrieval, "clear", None)
                if callable(clear):
                    clear(scopes=scopes)
                for fact, scope, path in records:
                    try:
                        self.notify_fact_upsert(fact, path=path)
                        indexed += 1
                    except Exception:
                        logger.exception("Failed to rebuild retrieval index for fact %s", fact.get("id"))
                        failed += 1
                if failed == 0:
                    mark_synced()
                else:
                    forget_synced()
        return {"supported": True, "indexed": indexed, "failed": failed}

    def retrieval_status(self) -> dict[str, Any]:
        return {
            "configured": self._retrieval is not None,
            "mode": "external" if self._retrieval is not None else "substring_fallback",
        }

    def capabilities(self) -> set[str]:
        capabilities = {"file", "markdown-facts", "global-summary-json", "revision", "journal", "fact-repository", "substring-fallback"}
        if self._retrieval is not None:
            capabilities.add("retrieval")
        return capabilities


def create_storage(config: DeerMemConfig, retrieval: RetrievalPort | None = None) -> MemoryStorage:
    if retrieval is None and config.retrieval_adapter:
        try:
            if config.retrieval_adapter == "fts5":
                from .retrieval import create_fts5_retrieval

                factory = create_fts5_retrieval
            else:
                module_path, factory_name = config.retrieval_adapter.rsplit(".", 1)
                factory = getattr(importlib.import_module(module_path), factory_name)
            retrieval = factory(config)
        except Exception as exc:
            raise ValueError(f"backend_config.retrieval_adapter={config.retrieval_adapter!r} failed to load: {exc}") from exc
    storage_class_path = config.storage_class
    if not storage_class_path or storage_class_path == "file":
        return FileMemoryStorage(config, retrieval=retrieval)
    if storage_class_path == "markdown":
        from .markdown_storage import MarkdownMemoryStorage

        return MarkdownMemoryStorage(config, retrieval=retrieval)
    try:
        module_path, class_name = storage_class_path.rsplit(".", 1)
        storage_class = getattr(importlib.import_module(module_path), class_name)
        if not isinstance(storage_class, type) or not issubclass(storage_class, MemoryStorage):
            raise TypeError(f"Configured memory storage '{storage_class_path}' is not a MemoryStorage class")
        return storage_class(config)
    except Exception as exc:
        raise ValueError(f"backend_config.storage_class={storage_class_path!r} failed to load: {exc}. Refusing to silently fall back because memory is persistent state.") from exc
