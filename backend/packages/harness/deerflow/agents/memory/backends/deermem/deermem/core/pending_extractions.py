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


class PendingExtractionStore:
    """Per-scope sidecar persisting pre-compaction snapshots across restarts."""

    def __init__(self, config: DeerMemConfig):
        self._config = config
        self._lock = threading.Lock()

    def persist(
        self,
        *,
        thread_id: str,
        messages: list[Any],
        agent_name: str | None,
        user_id: str | None,
        trace_id: str | None,
        signals: frozenset[str],
    ) -> str | None:
        """Append one snapshot to its scope sidecar before it is queued.

        Returns the snapshot id, or ``None`` when serialization or the durable
        write failed. Persistence is best-effort: compaction must not fail
        because a snapshot could not be written; the in-memory queue still
        receives the snapshot either way.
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
        except Exception:
            logger.warning(
                "Could not serialize pre-compaction memory snapshot for thread %s; keeping it in memory only",
                thread_id,
                exc_info=True,
            )
            return None
        try:
            sidecar, lock_path = self._sidecar(agent_name, user_id)
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                entries = self._read_entries(sidecar, preserve_damage=True)
                entries.append(entry)
                self._write_entries(sidecar, entries)
        except Exception:
            logger.warning(
                "Could not persist pre-compaction memory snapshot for thread %s; keeping it in memory only",
                thread_id,
                exc_info=True,
            )
            return None
        return snapshot_id

    def is_pending(self, snapshot_id: str, *, agent_name: str | None, user_id: str | None) -> bool:
        """Return True while ``snapshot_id`` still belongs to its scope sidecar.

        The check runs under the scope file lock so a concurrent cancellation
        (which removes the entry under the same lock) cannot race a replay.
        """
        sidecar, lock_path = self._sidecar(agent_name, user_id)
        if not sidecar.exists():
            return False
        with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
            return self._entry_present(sidecar, snapshot_id)

    def is_pending_under_scope_lock(self, snapshot_id: str, *, agent_name: str | None, user_id: str | None) -> bool:
        """Return whether ``snapshot_id`` is still present without taking a lock.

        Callers must already hold this scope's ``.memory.lock`` (the same lock
        cancellation uses). The storage commit path uses this guard while its
        lock is held, so it must not re-acquire the file lock or the store
        mutex (a cancellation waiting on the scope lock may hold the mutex).
        """
        sidecar, _ = self._sidecar(agent_name, user_id)
        return self._entry_present(sidecar, snapshot_id)

    @classmethod
    def _entry_present(cls, sidecar: Path, snapshot_id: str) -> bool:
        return any(entry["id"] == snapshot_id for entry in cls._read_entries(sidecar))

    def acknowledge(self, snapshot_id: str, *, agent_name: str | None, user_id: str | None) -> bool:
        """Remove a snapshot after its extraction succeeded."""
        sidecar, lock_path = self._sidecar(agent_name, user_id)
        with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
            entries = self._read_entries(sidecar)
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
            if not sidecar.exists():
                continue
            lock_path = self._lock_path_for(sidecar)
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                entries = self._read_entries(sidecar)
                kept = [entry for entry in entries if not _entry_in_scope(entry, agent_name=agent_name, user_id=user_id, all_agents=all_agents)]
                if len(kept) != len(entries):
                    removed += len(entries) - len(kept)
                    self._write_entries(sidecar, kept)
        return removed

    def clear(self) -> int:
        """Drop every durable pending snapshot."""
        removed = 0
        for sidecar in iter_pending_extractions_paths(self._config):
            lock_path = self._lock_path_for(sidecar)
            with self._lock, _process_file_lock(lock_path, self._lock_timeout()):
                entries = self._read_entries(sidecar)
                removed += len(entries)
                self._write_entries(sidecar, [])
        return removed

    def load_all(self) -> list[PendingExtraction]:
        """Read every durable pending snapshot in arrival order."""
        pending: list[PendingExtraction] = []
        for sidecar in iter_pending_extractions_paths(self._config):
            for entry in self._read_entries(sidecar):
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
    def _read_entries(path: Path, *, preserve_damage: bool = False) -> list[dict[str, Any]]:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = None
        entries = data.get("entries") if isinstance(data, dict) else None
        valid = []
        if isinstance(entries, list):
            valid = [entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
            if len(valid) == len(entries):
                return valid
        logger.warning("Malformed DeerMem pending-extraction sidecar %s", path)
        if preserve_damage:
            # Only the writer holding the scope lock may preserve a damaged file.
            # If this fails, persist falls back to RAM without replacing the original.
            _atomic_write(path.with_name(f"{path.name}.{uuid.uuid4().hex}.corrupt"), raw)
        return valid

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
        return PendingExtraction(
            id=entry["id"],
            thread_id=thread_id,
            messages=messages_from_dict(raw_messages),
            agent_name=agent_name if isinstance(agent_name, str) else None,
            user_id=user_id if isinstance(user_id, str) else None,
            trace_id=trace_id if isinstance(trace_id, str) else None,
            signals=signals,
            timestamp=timestamp,
        )
    except Exception:
        logger.warning("Ignoring malformed pending pre-compaction memory snapshot entry", exc_info=True)
        return None
