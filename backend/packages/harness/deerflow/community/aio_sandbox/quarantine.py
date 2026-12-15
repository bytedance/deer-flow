"""Non-expiring quarantine records outside sandbox-visible mounts.

Like the acquire flock, these records live in the shared Gateway home. A lease
can expire or disappear; uncertainty about a running command cannot. Records
are bound to the runtime instance id, so a replacement can reuse the logical
sandbox id without inheriting the old instance's fence.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from deerflow.utils.atomic_write import publish_bytes_atomically
from deerflow.utils.file_lock import exclusive_file_lock

from .sandbox_info import SandboxInfo


@dataclass(frozen=True)
class DockerTeardownTarget:
    """The immutable Docker resources that one explicit cleanup may remove."""

    sandbox_id: str
    container_id: str
    proxy_id: str | None = None
    network_ids: tuple[str, ...] = ()
    resources_captured: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.network_ids, tuple) or type(self.resources_captured) is not bool:
            raise ValueError("Invalid Docker teardown resource snapshot")
        if not isinstance(self.sandbox_id, str) or not self.sandbox_id.strip():
            raise ValueError("Docker teardown requires a sandbox ID")
        ids = (self.container_id, *self.network_ids)
        if self.proxy_id is not None:
            ids += (self.proxy_id,)
        if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in ids):
            raise ValueError("Docker teardown requires full physical resource IDs")
        if not self.resources_captured and (self.proxy_id or self.network_ids):
            raise ValueError("Uncaptured Docker teardown target contains auxiliary resource IDs")


class SandboxQuarantine:
    def __init__(self, root: Path, scope: str):
        self._root = root / self._key(scope)
        self._docker_intents = self._root / "docker-teardown"

    def _teardown_path(self, target: DockerTeardownTarget) -> Path:
        return self._docker_intents / self._key(target.sandbox_id) / (self._key(target.container_id) + ".json")

    def _read_teardown(self, path: Path) -> DockerTeardownTarget:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data["network_ids"], list):
            raise ValueError("Invalid Docker teardown network IDs")
        data["network_ids"] = tuple(data["network_ids"])
        target = DockerTeardownTarget(**data)
        if self._teardown_path(target) != path:
            raise ValueError(f"Docker teardown target does not match its record: {path.name}")
        return target

    def pending_teardowns(self, sandbox_id: str | None = None) -> list[DockerTeardownTarget]:
        """Read explicit Docker targets, independently of wildcard admission fences."""
        directories = [self._docker_intents / self._key(sandbox_id)] if sandbox_id is not None else self._records(self._docker_intents)
        targets = []
        for directory in directories:
            for path in self._records(directory):
                if path.suffix == ".json":
                    try:
                        target = self._read_teardown(path)
                    except FileNotFoundError:
                        continue  # A peer completed this intent after the listing.
                    if sandbox_id is not None and target.sandbox_id != sandbox_id:
                        raise ValueError("Conflicting Docker teardown scope")
                    targets.append(target)
        return targets

    def save_teardown(self, target: DockerTeardownTarget) -> DockerTeardownTarget:
        """Record the target before Docker I/O; the first complete resource snapshot wins."""
        path = self._teardown_path(target)
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_file_lock(self._root / "docker-teardown.lock"):
            try:
                saved = self._read_teardown(path)
            except FileNotFoundError:
                saved = None
            if saved is not None and (saved.sandbox_id, saved.container_id) != (target.sandbox_id, target.container_id):
                raise ValueError("Conflicting Docker teardown target")
            if saved is None or (target.resources_captured and not saved.resources_captured):
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                publish_bytes_atomically(path, json.dumps(asdict(target)).encode(), temporary_prefix=".intent-")
            else:
                target = saved
            # The data file is fsynced before rename. Commit the directory
            # entries as well before allowing the caller to mutate Docker.
            if os.name != "nt":
                for directory in (path.parent, self._docker_intents, self._root, self._root.parent):
                    fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            return target

    def retire_teardown(self, target: DockerTeardownTarget) -> None:
        """Drop only this proved-absent generation's fence and explicit intent."""
        path = self._teardown_path(target)
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_file_lock(self._root / "docker-teardown.lock"):
            directory = self._root / self._key(target.sandbox_id)
            try:
                (directory / self._key(target.container_id)).unlink()
            except FileNotFoundError:
                pass  # An empty legacy directory can itself be an unknown fence.
            else:
                self._prune_empty_directory(directory)
            self._drop(path)
            self._prune_empty_directory(path.parent)

    @staticmethod
    def _prune_empty_directory(directory: Path) -> None:
        try:
            directory.rmdir()
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                raise

    @staticmethod
    def _key(value: str) -> str:
        # Truncate to 16 hex chars (64 bits). The quarantine nests three hashed
        # components (scope, sandbox id, container id); three full 64-char
        # SHA-256 hexdigests exceed Windows' 260-char MAX_PATH when the root
        # lives under a long path, failing record creation with ENOENT. 64 bits
        # is far beyond what non-adversarial sandbox/container ids need, and
        # matches the sandbox-naming convention elsewhere in this module.
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]

    def _directory(self, info: SandboxInfo) -> Path:
        return self._root / self._key(info.sandbox_id)

    @staticmethod
    def _exists(path: Path) -> bool:
        # Do not collapse storage/permission failures into "no quarantine".
        try:
            path.stat()
        except FileNotFoundError:
            return False
        return True

    @staticmethod
    def _records(directory: Path) -> list[Path]:
        """List the fences a teardown pass is about to drop.

        The teardown exclusion is a TTL lease, not a lock, so a peer's retire()
        can finish between the caller's existence check and this listing. Its
        records are then gone, which is the state both callers were asked to
        produce; ``contains()`` reports the same interleaving as "no fence".
        """
        try:
            return list(directory.iterdir())
        except FileNotFoundError:
            return []

    @staticmethod
    def _drop(record: Path) -> None:
        """Unlink one fence, tolerating a peer that unlinked it first."""
        try:
            record.unlink()
        except FileNotFoundError:
            pass

    def mark(self, info: SandboxInfo) -> None:
        directory = self._directory(info)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        generation = self._key(info.generation) if info.generation else "unknown"
        # Empty records are atomic and idempotent: a process dying during the
        # write still leaves a fence, never partially parsed metadata.
        with (directory / generation).open("ab") as record:
            os.fsync(record.fileno())

    def contains_generation(self, info: SandboxInfo) -> bool:
        """Return true only for an explicit record of this generation."""
        return bool(info.generation and self._exists(self._directory(info) / self._key(info.generation)))

    def contains(self, info: SandboxInfo) -> bool:
        directory = self._directory(info)
        if not self._exists(directory):
            return False
        if not info.generation:
            # Version skew must not allow discovery to forget the generation.
            return True
        if self._exists(directory / "unknown") or self.contains_generation(info):
            return True
        # Older Apple launches recorded the CLI's reusable name as their ID.
        if info.apple_generation and info.container_name and self._exists(directory / self._key(info.container_name)):
            return True
        # Crash residue: mark() died between mkdir and record creation, so the
        # queried generation may be the unrecorded one. Fail closed. A directory
        # already holding other generations proves this is a different one.
        try:
            return not any(directory.iterdir())
        except FileNotFoundError:
            # A concurrent retire() removed the directory between the existence
            # check and the listing: the fence is gone, exactly as _exists reports.
            return False

    def retire_replaced_generations(self, current: SandboxInfo) -> None:
        """Drop fences a live replacement proves absent; never the live one.

        An observed runtime under the same logical ID with a *different*
        generation proves the fenced generations are gone (K8s Pod names and
        Docker container names are unique per logical ID). Their records are
        unreferenced garbage that would otherwise keep every future create on
        the inspect-and-defer path. The live generation's own record — and an
        unversioned ``unknown`` crash fence — are kept: deleting those could
        silently drop a fence a peer has just written.
        """
        directory = self._directory(current)
        if not self._exists(directory):
            return
        keep = self._key(current.generation) if current.generation else None
        legacy_name = self._key(current.container_name) if current.apple_generation and current.container_name else None
        for record in self._records(directory):
            if record.name in ("unknown", keep, legacy_name):
                continue
            self._drop(record)
        try:
            directory.rmdir()
        except OSError:
            # A live or freshly fenced generation still has its record.
            pass

    def retire(self, info: SandboxInfo) -> None:
        """Remove fences only after the caller proves the logical ID is absent.

        The provider must hold its local reservation and the cross-worker
        teardown lease throughout that proof and this removal. A successful
        delete request or failed health check alone does not prove absence.

        A peer may fence the same logical ID between the listing below and the
        ``rmdir``. The teardown lease is keyed by that ID, and a replacement
        shares it, so while the ``del:`` marker is held a peer's claim — and an
        acquire-side ``take()`` for the replacement — are excluded. What is not
        guaranteed is that the exclusion is still held when ``rmdir`` runs: it
        is a TTL lease, not a lock, so the heartbeat can lose it mid-teardown
        (the documented "Lost the teardown exclusion" path stops refreshing
        while the stop continues) and the config schema permits TTLs below a
        normal stop. A record written in that lapse proves the directory holds a
        live generation, so the ``rmdir`` failure is swallowed and the directory
        is kept — exactly as :meth:`retire_replaced_generations` keeps a live
        generation's record: teardown must not abort on a fence a peer just
        wrote.

        This is best-effort, not full fence preservation: it closes the listing
        → ``rmdir`` window only. A peer record landing before the listing is
        still unlinked along with the rest. Both the listing and each unlink
        tolerate a peer that removed the directory or the record first, matching
        the ``FileNotFoundError`` handling in :meth:`contains`, so a teardown
        that finds its work already done returns instead of raising out of
        ``_retire_absent_quarantine``. What stays unclosed on purpose: on Windows
        a peer's ``mark()`` still holding the fresh record open for its
        ``fsync`` raises ``PermissionError``, which is a real storage failure
        rather than an absent fence.
        """
        directory = self._directory(info)
        if not self._exists(directory):
            return
        for record in self._records(directory):
            self._drop(record)
        try:
            directory.rmdir()
        except OSError:
            # A live or freshly fenced generation still has its record.
            pass
