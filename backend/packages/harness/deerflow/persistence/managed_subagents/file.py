"""File-backed managed subagent store."""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from collections.abc import Callable, Hashable
from pathlib import Path

from deerflow.config.paths import get_paths
from deerflow.persistence.managed_subagents.base import (
    ManagedSubagentDefinition,
    ManagedSubagentExistsError,
    ManagedSubagentStore,
    normalize_managed_subagent_name,
)
from deerflow.utils.atomic_write import cleanup_failed_atomic_write
from deerflow.utils.file_lock import exclusive_file_lock

logger = logging.getLogger(__name__)
_write_lock = threading.RLock()


def _normalized_name(name: str) -> str:
    return normalize_managed_subagent_name(name)


class FileManagedSubagentStore(ManagedSubagentStore):
    def cache_identity(self) -> Hashable:
        return ("file", str(get_paths().managed_subagents_dir))

    def get(self, name: str) -> ManagedSubagentDefinition:
        path = get_paths().managed_subagent_file(_normalized_name(name))
        if not path.is_file():
            raise FileNotFoundError(f"Managed subagent not found: {name}")
        return ManagedSubagentDefinition.model_validate_json(path.read_text(encoding="utf-8"))

    def list(self) -> list[ManagedSubagentDefinition]:
        root = get_paths().managed_subagents_dir
        if not root.exists():
            return []
        definitions: list[ManagedSubagentDefinition] = []
        for path in sorted(root.glob("*.json")):
            try:
                definitions.append(ManagedSubagentDefinition.model_validate_json(path.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001 — one corrupt definition must not hide the catalog
                logger.warning("Skipping invalid managed subagent definition %s", path, exc_info=True)
        return sorted(definitions, key=lambda item: item.name)

    def create(self, definition: ManagedSubagentDefinition) -> None:
        normalize_managed_subagent_name(definition.name, for_creation=True)
        path = get_paths().managed_subagent_file(definition.name)
        with _write_lock:
            if path.exists():
                raise ManagedSubagentExistsError(f"Managed subagent '{definition.name}' already exists")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._atomic_write(path, definition, overwrite=False)
            except FileExistsError as exc:
                raise ManagedSubagentExistsError(f"Managed subagent '{definition.name}' already exists") from exc

    def update(self, definition: ManagedSubagentDefinition) -> None:
        path = get_paths().managed_subagent_file(definition.name)
        if not path.parent.is_dir():
            raise FileNotFoundError(f"Managed subagent not found: {definition.name}")
        with _write_lock, exclusive_file_lock(path.parent / ".managed-subagents.lock"):
            if not path.is_file():
                raise FileNotFoundError(f"Managed subagent not found: {definition.name}")
            self._atomic_write(path, definition)

    def update_with(self, name: str, change: Callable[[ManagedSubagentDefinition], ManagedSubagentDefinition]) -> ManagedSubagentDefinition:
        normalized = _normalized_name(name)
        path = get_paths().managed_subagent_file(normalized)
        if not path.parent.is_dir():
            raise FileNotFoundError(f"Managed subagent not found: {name}")
        with _write_lock, exclusive_file_lock(path.parent / ".managed-subagents.lock"):
            updated = change(self.get(normalized))
            if updated.name != normalized:
                raise ValueError("Cannot rename a managed subagent")
            self._atomic_write(path, updated)
            return updated

    def delete(self, name: str) -> bool:
        path = get_paths().managed_subagent_file(_normalized_name(name))
        if not path.parent.exists():
            return False
        with _write_lock, exclusive_file_lock(path.parent / ".managed-subagents.lock"):
            if not path.is_file():
                return False
            path.unlink()
            return True

    def signature(self) -> Hashable:
        root = get_paths().managed_subagents_dir
        if not root.exists():
            return ()
        signature: list[tuple[str, int, int, int]] = []
        for path in sorted(root.glob("*.json")):
            try:
                stat = path.stat()
            except OSError:
                continue
            signature.append((path.name, stat.st_mtime_ns, stat.st_size, stat.st_ino))
        return tuple(signature)

    @staticmethod
    def _atomic_write(path: Path, definition: ManagedSubagentDefinition, *, overwrite: bool = True) -> None:
        payload = definition.model_dump_json(indent=2) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent, suffix=".tmp", delete=False) as handle:
                # Record the staged path before writing: a failing ``write``/``fsync``
                # must still reach the cleanup below, or the temp file leaks silently.
                tmp_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if overwrite:
                os.replace(tmp_path, path)
                tmp_path = None
            else:
                # Claim the name without replacing a peer's complete definition.
                # The process-local RLock cannot serialize independent workers.
                os.link(tmp_path, path)
        finally:
            if tmp_path is not None:
                cleanup_failed_atomic_write(tmp_path)
