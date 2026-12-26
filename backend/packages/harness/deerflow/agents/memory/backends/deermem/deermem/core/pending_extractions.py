"""Durable sidecar for pre-compaction memory extraction snapshots.

The in-memory update queue can drop a normal update on process exit because the
next conversation turn re-feeds it through the extraction watermark. A
pre-compaction snapshot cannot be re-fed: compaction already removed its
messages from conversation state. Each emergency snapshot is therefore written
to a per-scope sidecar before the handoff returns, and a fresh queue replays
the sidecar on startup without waiting for another user turn.

An entry is removed only after its extraction succeeded or when its scope is
cleared/cancelled. Delivery is at-least-once: a crash after the memory write
but before the acknowledgement replays the snapshot on the next start.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from langchain_core.messages import messages_from_dict, messages_to_dict

from .paths import (
    DEFAULT_AGENT_BUCKET,
    agent_pending_extractions_path,
    iter_pending_extractions_paths,
    iter_scope_pending_extractions_paths,
    memory_file_path,
    pending_extractions_state_path,
)
from .storage import _atomic_write, _process_file_lock

if TYPE_CHECKING:
    from ..config import DeerMemConfig

logger = logging.getLogger(__name__)

_PENDING_EXTRACTIONS_VERSION = 1


@dataclass(frozen=True)
class PendingExtraction:
    """One durable pre-compaction snapshot waiting for extraction."""

    id: str
    thread_id: str
    messages: list[Any]
    agent_name: str | None
    user_id: str | None
    trace_id: str | None
    signals: frozenset[str]
    timestamp: datetime
    epoch: str | None = None
    host_metadata: Any = None


class PendingExtractionStore:
    """Per-scope sidecar persisting pre-compaction snapshots across restarts."""

    def __init__(self, config: DeerMemConfig):
        self._config = config
        self._lock = threading.Lock()

    def begin_handoff(self, *, agent_name: str | None, user_id: str | None) -> str | None:
        """Capture the scope's cancellation epoch before persisting a snapshot.

        The epoch is shared by all scopes/instances through the metadata
        directory. Cancellation advances it under the scope lock so a handoff
        that started before the clear cannot later publish a replayable entry,
        and a failed sidecar write can still carry an epoch for the in-memory
        fallback commit guard.
        """
        sidecar, lock_path = self._sidecar(agent_name, user_id)
        state_path = pending_extractions_state_path(sidecar)
        try:
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                current = self._read_epoch(state_path)
                if current is not None:
                    return current
                epoch = uuid.uuid4().hex
                self._write_epoch(state_path, epoch)
                return epoch
        except Exception:
            logger.warning("Could not record memory snapshot handoff epoch; keeping snapshot in memory only", exc_info=True)
            return None

    def is_epoch_current(self, epoch: str | None, *, agent_name: str | None, user_id: str | None) -> bool:
        """Return whether ``epoch`` is still the scope's active epoch."""
        if epoch is None:
            return True
        sidecar, lock_path = self._sidecar(agent_name, user_id)
        state_path = pending_extractions_state_path(sidecar)
        with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
            return self._read_epoch(state_path) == epoch

    def persist(
        self,
        *,
        thread_id: str,
        messages: list[Any],
        agent_name: str | None,
        user_id: str | None,
        trace_id: str | None,
        signals: frozenset[str],
        expected_epoch: str | None = None,
        host_metadata: Any = None,
    ) -> str | None:
        """Append one snapshot to its scope sidecar before it is queued.

        Returns the snapshot id, or ``None`` when serialization or the durable
        write failed. Persistence is best-effort: compaction must not fail
        because a snapshot could not be written; the in-memory queue still
        receives the snapshot either way. A handoff whose scope epoch moved
        while it was being written is cancelled instead of published.
        """
        snapshot_id = uuid.uuid4().hex
        try:
            entry = {
                "id": snapshot_id,
                "threadId": thread_id,
                "userId": user_id,
                "agentName": agent_name,
                "traceId": trace_id,
                "signals": sorted(signals),
                "timestamp": datetime.now(UTC).isoformat(),
                "messages": messages_to_dict(messages),
            }
            if expected_epoch is not None:
                entry["epoch"] = expected_epoch
            if host_metadata is not None:
                entry["hostMetadata"] = host_metadata
        except Exception:
            logger.warning(
                "Could not serialize pre-compaction memory snapshot for thread %s; keeping it in memory only",
                thread_id,
                exc_info=True,
            )
            return None
        try:
            sidecar, lock_path = self._sidecar(agent_name, user_id)
            state_path = pending_extractions_state_path(sidecar)
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                if expected_epoch is not None and self._read_epoch(state_path) != expected_epoch:
                    logger.info("Skipping cancelled pre-compaction memory snapshot handoff for thread %s", thread_id)
                    return None
                entries = self._read_entries(sidecar, preserve_damage=True)
                entries.append(entry)
                try:
                    self._write_entries(sidecar, entries)
                except Exception:
                    # The atomic replace can succeed and a later directory
                    # fsync can fail. If the entry is already present the
                    # write is durable enough to track normally instead of
                    # leaving an orphan replayable sidecar next to a fallback.
                    if self._entry_present(sidecar, snapshot_id):
                        logger.warning(
                            "Persisted memory snapshot %s despite a post-replace sync failure; tracking it normally",
                            snapshot_id,
                            exc_info=True,
                        )
                        return snapshot_id
                    raise
        except Exception:
            logger.warning(
                "Could not persist pre-compaction memory snapshot for thread %s; keeping it in memory only",
                thread_id,
                exc_info=True,
            )
            return None
        return snapshot_id

    def is_pending(
        self,
        snapshot_id: str | None,
        *,
        epoch: str | None = None,
        agent_name: str | None,
        user_id: str | None,
    ) -> bool:
        """Return True while ``snapshot_id`` and/or ``epoch`` is still live.

        The check runs under the scope file lock so a concurrent cancellation
        (which removes the entry and advances the epoch under the same lock)
        cannot race a replay.
        """
        if snapshot_id is None and epoch is None:
            return True
        sidecar, lock_path = self._sidecar(agent_name, user_id)
        state_path = pending_extractions_state_path(sidecar)
        if not sidecar.exists() and not state_path.exists():
            return False
        with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
            return self._pending_under_lock(snapshot_id, epoch, sidecar, state_path)

    def is_pending_under_scope_lock(
        self,
        snapshot_id: str | None,
        *,
        epoch: str | None = None,
        agent_name: str | None,
        user_id: str | None,
    ) -> bool:
        """Return whether ``snapshot_id``/``epoch`` are live without taking a lock.

        Callers must already hold this scope's ``.memory.lock`` (the same lock
        cancellation uses). The storage commit path uses this guard while its
        lock is held, so it must not re-acquire the file lock or the store
        mutex (a cancellation waiting on the scope lock may hold the mutex).
        """
        if snapshot_id is None and epoch is None:
            return True
        sidecar, _ = self._sidecar(agent_name, user_id)
        state_path = pending_extractions_state_path(sidecar)
        return self._pending_under_lock(snapshot_id, epoch, sidecar, state_path)

    @classmethod
    def _pending_under_lock(
        cls,
        snapshot_id: str | None,
        epoch: str | None,
        sidecar: Path,
        state_path: Path,
    ) -> bool:
        if epoch is not None and cls._read_epoch(state_path) != epoch:
            return False
        if snapshot_id is not None and not cls._entry_present(sidecar, snapshot_id):
            return False
        return True

    @classmethod
    def _entry_present(cls, sidecar: Path, snapshot_id: str) -> bool:
        return any(entry["id"] == snapshot_id for entry in cls._read_entries(sidecar))

    def acknowledge(self, snapshot_id: str, *, agent_name: str | None, user_id: str | None) -> bool:
        """Remove a snapshot after its extraction succeeded."""
        sidecar, lock_path = self._sidecar(agent_name, user_id)
        with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
            entries = self._read_entries(sidecar, preserve_damage=True)
            remaining = [entry for entry in entries if entry["id"] != snapshot_id]
            if len(remaining) == len(entries):
                return False
            self._write_entries(sidecar, remaining)
            return True

    def discard_scope(self, *, agent_name: str | None, user_id: str | None, all_agents: bool) -> int:
        """Drop snapshots for a cleared or deleted scope so replay cannot restore them.

        Only the requested scope's sidecar(s) are visited: a named agent maps
        to one sidecar directly, and ``all_agents`` enumerates only the
        requested user's root. An unrelated scope holding its file lock must
        not delay or fail this cancellation.
        """
        removed = 0
        for sidecar in iter_scope_pending_extractions_paths(
            self._config,
            agent_name=agent_name,
            user_id=user_id,
            all_agents=all_agents,
        ):
            state_path = pending_extractions_state_path(sidecar)
            if not sidecar.exists() and not state_path.exists():
                continue
            lock_path = self._lock_path_for(sidecar)
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                entries = self._read_entries(sidecar)
                kept = [entry for entry in entries if not _entry_in_scope(entry, agent_name=agent_name, user_id=user_id, all_agents=all_agents)]
                if len(kept) != len(entries):
                    removed += len(entries) - len(kept)
                    self._write_entries(sidecar, kept)
                if state_path.exists():
                    self._write_epoch(state_path, uuid.uuid4().hex)
        return removed

    def clear(self) -> int:
        """Drop every durable pending snapshot."""
        removed = 0
        for sidecar in iter_pending_extractions_paths(self._config):
            state_path = pending_extractions_state_path(sidecar)
            if not sidecar.exists() and not state_path.exists():
                continue
            lock_path = self._lock_path_for(sidecar)
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                entries = self._read_entries(sidecar)
                removed += len(entries)
                if entries or sidecar.exists():
                    self._write_entries(sidecar, [])
                if state_path.exists():
                    self._write_epoch(state_path, uuid.uuid4().hex)
        return removed

    def load_all(self) -> list[PendingExtraction]:
        """Read every durable pending snapshot in arrival order.

        One unreadable scope must not discard healthy scopes already loaded;
        leave the unreadable sidecar untouched and continue.
        """
        pending: list[PendingExtraction] = []
        for sidecar in iter_pending_extractions_paths(self._config):
            try:
                entries = self._read_entries(sidecar)
            except OSError:
                logger.warning("Could not read DeerMem pending-extraction sidecar %s; leaving it intact", sidecar, exc_info=True)
                continue
            for entry in entries:
                decoded = _decode_entry(entry)
                if decoded is not None:
                    pending.append(decoded)
        pending.sort(key=lambda item: item.timestamp)
        return pending

    def _lock_timeout(self) -> float:
        return float(getattr(self._config, "file_lock_timeout_seconds", 10))

    def _sidecar(self, agent_name: str | None, user_id: str | None) -> tuple[Path, Path]:
        memory_path = memory_file_path(self._config, agent_name, user_id=user_id)
        sidecar = agent_pending_extractions_path(memory_path, agent_name or DEFAULT_AGENT_BUCKET)
        return sidecar, memory_path.parent / ".memory.lock"

    @staticmethod
    def _lock_path_for(sidecar: Path) -> Path:
        # <scope_root>/agents/<agent>/.metadata/<file> -> <scope_root>/.memory.lock
        return sidecar.parents[3] / ".memory.lock"

    @staticmethod
    def _read_epoch(path: Path) -> str | None:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError):
            logger.warning("Could not read DeerMem pending-extraction state %s", path, exc_info=True)
            return None
        return raw or None

    @staticmethod
    def _write_epoch(path: Path, epoch: str) -> None:
        _atomic_write(path, epoch.encode("utf-8"))

    @classmethod
    def _read_entries(cls, path: Path, *, preserve_damage: bool = False) -> list[dict[str, Any]]:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = None
        entries = data.get("entries") if isinstance(data, dict) else None
        valid: list[dict[str, Any]] = []
        malformed = False
        if isinstance(entries, list):
            valid = [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
            malformed = len(valid) != len(entries)
        else:
            malformed = True
        if malformed:
            logger.warning("Malformed DeerMem pending-extraction sidecar %s", path)
            if preserve_damage:
                cls._preserve_damaged_sidecar(path, raw)
        return valid

    @staticmethod
    def _preserve_damaged_sidecar(path: Path, raw: bytes) -> None:
        digest = hashlib.sha256(raw).hexdigest()[:16]
        backup = path.with_name(f"{path.name}.{digest}.corrupt")
        if backup.exists():
            return
        _atomic_write(backup, raw)

    @staticmethod
    def _write_entries(path: Path, entries: list[dict[str, Any]]) -> None:
        if not entries:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass
            return
        payload = json.dumps(
            {"version": _PENDING_EXTRACTIONS_VERSION, "entries": entries},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        _atomic_write(path, payload)


def _entry_in_scope(
    entry: dict[str, Any],
    *,
    agent_name: str | None,
    user_id: str | None,
    all_agents: bool,
) -> bool:
    # Scope matches storage: user_id=None is the legacy no-user root only
    # (None == None), never every user.
    if entry.get("userId") != user_id:
        return False
    return all_agents or entry.get("agentName") == agent_name


def _decode_entry(entry: dict[str, Any]) -> PendingExtraction | None:
    try:
        thread_id = entry["threadId"]
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("threadId must be a non-empty string")
        raw_messages = entry["messages"]
        if not isinstance(raw_messages, list):
            raise ValueError("messages must be a list")
        timestamp_raw = entry.get("timestamp")
        timestamp = datetime.fromisoformat(timestamp_raw) if isinstance(timestamp_raw, str) else datetime.now(UTC)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        raw_signals = entry.get("signals")
        signals = frozenset(signal for signal in raw_signals if isinstance(signal, str)) if isinstance(raw_signals, list) else frozenset()
        agent_name = entry.get("agentName")
        user_id = entry.get("userId")
        trace_id = entry.get("traceId")
        epoch = entry.get("epoch")
        host_metadata = entry.get("hostMetadata")
        return PendingExtraction(
            id=entry["id"],
            thread_id=thread_id,
            messages=messages_from_dict(raw_messages),
            agent_name=agent_name if isinstance(agent_name, str) else None,
            user_id=user_id if isinstance(user_id, str) else None,
            trace_id=trace_id if isinstance(trace_id, str) else None,
            signals=signals,
            timestamp=timestamp,
            epoch=epoch if isinstance(epoch, str) and epoch else None,
            host_metadata=host_metadata,
        )
    except Exception:
        logger.warning("Ignoring malformed pending pre-compaction memory snapshot entry", exc_info=True)
        return None
