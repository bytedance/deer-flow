"""Persistence for IM channel configuration entered from the web UI ("runtime config").

An admin can connect a provider from the browser instead of editing
``config.yaml``: the credentials it enters, and a later disconnect, are stored
per provider and overlaid on the ``channels.*`` blocks by
:func:`merge_runtime_channel_configs`. Two stores share the
:class:`RuntimeConfigStore` protocol:

- :class:`SqlChannelRuntimeConfigStore` keeps them in the
  ``channel_runtime_configs`` table of the application database (SQLite or
  PostgreSQL), so every Gateway instance reads the same rows. Each provider's
  config is stored as ``DEER_FLOW_CREDENTIALS_KEY`` ciphertext
  (``deerflow.config.credentials_key``); a disconnect is a plaintext tombstone
  with no secret. Every save bumps the provider's ``version``, which the leader
  lease supervisor in ``ChannelService`` polls to apply a save made on a peer.
- :class:`ChannelRuntimeConfigStore` is the historical JSON file
  ``{base_dir}/channels/runtime-config.json`` (plaintext, mode 0600). It stays
  for ``database.backend: memory`` (one process, nothing to share) and as the
  source of the SQL store's one-time import, which deletes the file afterwards.

:func:`resolve_runtime_config_store` picks one. Every store call may block (a
file or a database round trip), so async callers run it in a worker thread.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from app.channels.catalog import get_channel_definition
from app.channels.credential_staging import cleanup_stale_credential_staging, credential_staging_prefix
from deerflow.config.channel_connections_config import ChannelConnectionsConfig
from deerflow.utils.file_lock import advisory_lock_path, initialize_windows_lock_byte, legacy_advisory_lock_path, retry_until_locked

if TYPE_CHECKING:
    from deerflow.config.credentials_key import CredentialsCipher
    from deerflow.persistence.channel_runtime_configs import SqlChannelRuntimeConfigRepository, StoredChannelRuntimeConfig

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]
    import msvcrt

logger = logging.getLogger(__name__)

RUNTIME_CHANNEL_DISABLED_FLAG = "_runtime_disabled"

# About ten seconds at the shared helper's 0.2-second retry cadence.
_LOCK_WAIT_WARNING_ATTEMPTS = 50
_MAX_RUNTIME_CONFIG_DESTINATION_ATTEMPTS = 8


def _resolve_runtime_config_target(path: Path) -> Path:
    # Distinguish a loop (an error) from a missing file (a valid new store).
    # Non-strict resolution alone suppresses symlink loops on Python 3.13+.
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        target = path.resolve()
        # The link could have changed since the strict lookup. Reject an
        # unresolved loop rather than using its spelling as a write target.
        with suppress(FileNotFoundError):
            target.stat()
        return target


def _resolve_legacy_import_target(configured: Path) -> str | None:
    try:
        # Use the exact spelling: Path equality on Windows folds case even
        # when a case-sensitive directory has two separate entries.
        return os.fspath(_resolve_runtime_config_target(configured))
    except (OSError, RuntimeError):
        logger.warning("Cannot resolve channel runtime config %s; skipping the import (entry kept)", configured, exc_info=True)
        return None


def _cleanup_runtime_config_staging(configured: Path, target: Path) -> None:
    cleanup_stale_credential_staging(target)
    if os.fspath(configured.absolute()) != os.fspath(target):
        # Older writers staged beside the configured entry before replacing it.
        cleanup_stale_credential_staging(configured)


class ChannelRuntimeConfigEncryptionUnavailable(RuntimeError):
    """The database store has no credentials key, so it refuses to persist credentials."""


class ChannelRuntimeConfigRecoveryRequired(RuntimeError):
    """A failed publication left a file or its active snapshot unresolved."""


class RuntimeConfigStore(Protocol):
    """Provider -> runtime config block, as entered from the web UI. Calls may block."""

    @property
    def can_store_credentials(self) -> bool:
        """False when :meth:`set_provider_config` would refuse (no encryption key for the database)."""
        ...

    def load_all(self) -> dict[str, dict[str, Any]]: ...

    def get_provider_config(self, provider: str) -> dict[str, Any] | None: ...

    def set_provider_config(self, provider: str, config: dict[str, Any]) -> None: ...

    def set_provider_disconnected(self, provider: str) -> None: ...

    def versions(self) -> dict[str, int]:
        """``provider -> version`` that changes on every save, for noticing saves made by another instance."""
        ...


@contextmanager
def _runtime_config_file_lock(path: Path) -> Iterator[None]:
    """Exclude read-modify-write cycles of this file in other Gateway processes.

    The lock is an advisory sidecar next to the store file, so it covers every
    worker and embedded client that resolves to the same destination. The
    caller passes the resolved path used for the entire mutation.
    """
    lock_path = advisory_lock_path(path)
    with ExitStack() as locks:
        locks.enter_context(_runtime_config_sidecar_lock(lock_path))
        if (legacy := legacy_advisory_lock_path(path, lock_path)) is not None:
            locks.enter_context(_runtime_config_sidecar_lock(legacy))
        yield


@contextmanager
def _runtime_config_sidecar_lock(lock_path: Path) -> Iterator[None]:
    with open(lock_path, "a+b") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        else:  # pragma: no cover - Windows fallback
            initialize_windows_lock_byte(lock_file.fileno())
            # LK_LOCK gives up after roughly ten seconds. Share the
            # contention-only retry policy, retaining an indefinite wait.
            retries = 0

            def wait_for_lock(delay: float) -> None:
                nonlocal retries
                retries += 1
                if retries == _LOCK_WAIT_WARNING_ATTEMPTS:
                    # Diagnostics must not abort acquisition or flood the log.
                    with suppress(Exception):
                        logger.warning("Still waiting for channel runtime config lock %s after %d contention retries", lock_path, retries)
                time.sleep(delay)

            retry_until_locked(
                lambda: msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1),
                sleep=wait_for_lock,
            )

        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows fallback
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


@dataclass(frozen=True)
class _RuntimeConfigPublication:
    revision: os.stat_result
    data: dict[str, dict[str, Any]]
    previous: dict[str, Any] | None

    def matches(self, target: Path, data: dict[str, dict[str, Any]]) -> bool:
        try:
            current = target.lstat()
        except FileNotFoundError:
            return False
        return os.path.samestat(current, self.revision) and current.st_mtime_ns == self.revision.st_mtime_ns and data == self.data


@dataclass(frozen=True)
class RuntimeConfigRecovery:
    """File restoration and whether recovery can use the selected snapshot."""

    all_restored: bool
    active: Literal["restored", "superseded", "unconfirmed"]


RuntimeConfigEdit = Callable[[dict[str, Any] | None], dict[str, Any]]


@dataclass(frozen=True)
class LiveRuntimeConfigPublication:
    config: dict[str, Any] | None
    restore: Callable[[], RuntimeConfigRecovery]


class ChannelRuntimeConfigStore:
    """JSON-backed store for channel credentials entered from the UI.

    This intentionally mirrors ``JsonChannelStore``: local/private deployments get
    durable runtime configuration without needing a public callback URL or a
    config.yaml edit. It serves ``database.backend: memory`` (a single process);
    a sqlite/postgres database uses :class:`SqlChannelRuntimeConfigStore`.
    """

    #: The file is plaintext (mode 0600), as it always was; there is no key to miss.
    can_store_credentials = True

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = (Path(path) if path is not None else default_runtime_config_path()).absolute()
        self._data: dict[str, dict[str, Any]] = {}
        self._data_path: Path | None = None
        self._lock = threading.Lock()
        try:
            target = _resolve_runtime_config_target(self._path)
        except (OSError, RuntimeError):
            cleanup_stale_credential_staging(self._path)
            logger.warning("Cannot resolve channel runtime config %s; starting with no runtime overrides (entry kept)", self._path, exc_info=True)
        else:
            _cleanup_runtime_config_staging(self._path, target)
            try:
                self._data = self._load(target, fallback={}, allow_malformed_providers=True)
            except OSError:
                logger.warning("Cannot read channel runtime config %s; starting with no runtime overrides (file kept)", target, exc_info=True)
            else:
                self._data_path = target

    @staticmethod
    def _load(
        path: Path,
        *,
        fallback: dict[str, dict[str, Any]] | None,
        allow_malformed_providers: bool = False,
    ) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Channel runtime config must contain a JSON object")
        except FileNotFoundError:
            return {}
        except ValueError:
            if fallback is None:
                raise
            if fallback:
                logger.warning("Corrupt channel runtime config store at %s, rewriting it from this process's copy", path)
            else:
                logger.warning("Corrupt channel runtime config store at %s, starting fresh", path)
            return {name: dict(config) for name, config in fallback.items()}
        configs = {name: value for name, value in raw.items() if isinstance(value, dict)}
        if len(configs) != len(raw) and not allow_malformed_providers:
            raise ValueError("Channel runtime config provider entries must be JSON objects")
        return configs

    def _refresh_active(self) -> Path:
        """Refresh the selected snapshot while the caller holds the store lock."""
        target = _resolve_runtime_config_target(self._path)
        data = self._load(target, fallback=None)
        if os.fspath(_resolve_runtime_config_target(self._path)) != os.fspath(target):
            raise RuntimeError("Channel runtime config destination changed while refreshing")
        self._data, self._data_path = data, target
        return target

    def refresh_after_live_update(self, provider: str, config: dict[str, Any] | None) -> bool:
        """Refresh after the transport operation and check that its settings are still selected."""
        applied = _TOMBSTONE if config is None else config
        with self._lock:
            try:
                self._refresh_active()
            except (OSError, RuntimeError, ValueError):
                # The live operation already completed. Readiness must not
                # restart the old transport from a stale cache after DELETE.
                self._data[provider] = dict(applied)
                self._data_path = None
                raise
            return self._data.get(provider) == applied

    def publish_for_live_update(self, provider: str, edit: RuntimeConfigEdit | None) -> LiveRuntimeConfigPublication:
        """Publish before touching a transport, with revision-guarded recovery."""
        publications: dict[str, _RuntimeConfigPublication] = {}

        def restore() -> RuntimeConfigRecovery:
            conflicts = set()
            for target, publication in publications.items():
                try:
                    if self._restore_provider(Path(target), provider, publication):
                        continue
                except (OSError, RuntimeError, ValueError):
                    logger.warning("Cannot restore a channel runtime config publication", exc_info=True)
                conflicts.add(target)
            try:
                with self._lock:
                    target = os.fspath(self._refresh_active())
                    active_config = self._data.get(provider)
            except (OSError, RuntimeError, ValueError):
                logger.warning("Cannot refresh channel runtime config after publication failure", exc_info=True)
                return RuntimeConfigRecovery(all_restored=not conflicts, active="unconfirmed")
            if target not in conflicts:
                return RuntimeConfigRecovery(all_restored=not conflicts, active="restored")
            # A newer provider block supersedes the attempted edit. A change
            # elsewhere in the file can still leave the attempted edit in place.
            active = "superseded" if active_config != publications[target].data.get(provider) else "unconfirmed"
            return RuntimeConfigRecovery(all_restored=False, active=active)

        try:
            _, published = self._update_provider(provider, _TOMBSTONE if edit is None else edit, publications=publications)
        except Exception as exc:
            if publications:
                recovery = restore()
                if not (recovery.all_restored and recovery.active == "restored"):
                    raise ChannelRuntimeConfigRecoveryRequired("Cannot fully recover the failed channel runtime config publication") from exc
            raise
        return LiveRuntimeConfigPublication(published if edit is not None else None, restore)

    def _update_provider(
        self,
        provider: str,
        config: dict[str, Any] | RuntimeConfigEdit | None,
        *,
        publications: dict[str, _RuntimeConfigPublication] | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Apply one provider change to the destination still backing the configured path."""
        with self._lock:
            for _ in range(_MAX_RUNTIME_CONFIG_DESTINATION_ATTEMPTS):
                target = _resolve_runtime_config_target(self._path)
                if not target.parent.is_dir():
                    target.parent.mkdir(parents=True, exist_ok=True)
                with _runtime_config_file_lock(target):
                    # Legacy writers can replace the symlink while we wait.
                    if os.fspath(_resolve_runtime_config_target(self._path)) != os.fspath(target):
                        continue
                    fallback = self._data if self._data_path is not None and os.fspath(target) == os.fspath(self._data_path) else None
                    data = self._load(target, fallback=fallback)
                    previous = data.get(provider)
                    target_key = os.fspath(target)
                    last = publications.get(target_key) if publications is not None else None
                    if last is not None and previous == last.data.get(provider):
                        if data == last.data and not last.matches(target, data):
                            # A replacement with identical contents has no
                            # evidence that this publication still owns it.
                            raise ChannelRuntimeConfigRecoveryRequired("Channel runtime config revision changed during publication")
                        # Replaying this edit must retain the original provider
                        # values even when a peer edited a different provider.
                        previous = last.previous
                    # Build an edit from this destination's input, even when
                    # a rotation makes us apply the same operation again.
                    updated = config(previous) if callable(config) else config
                    if updated is None:
                        changed = data.pop(provider, None) is not None
                    else:
                        data[provider] = dict(updated)
                        changed = True
                    if changed:
                        revision = self._save(target, data)
                        if publications is not None:
                            publications[target_key] = _RuntimeConfigPublication(revision, dict(data), previous)
                    # If an operator switched the link during publication, apply
                    # only this provider change to the newly selected snapshot.
                    if os.fspath(_resolve_runtime_config_target(self._path)) != os.fspath(target):
                        continue
                    # A live publication remains provisional until the caller
                    # finishes the transport operation or restores the files.
                    if publications is None:
                        self._data, self._data_path = data, target
                    return changed, data.get(provider)
        raise OSError("Channel runtime config destination kept changing during publication")

    def _restore_provider(self, target: Path, provider: str, publication: _RuntimeConfigPublication) -> bool:
        """Restore an active or retired destination while its publication is still ours."""
        with _runtime_config_file_lock(target):
            data = self._load(target, fallback=None)
            if not publication.matches(target, data):
                return False
            if publication.previous is None:
                data.pop(provider, None)
            else:
                data[provider] = publication.previous
            self._save(target, data)
            return True

    @staticmethod
    def _save(path: Path, data: dict[str, dict[str, Any]]) -> os.stat_result:
        fd = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=credential_staging_prefix(path),
            suffix=".tmp",
            delete=False,
        )
        try:
            try:
                Path(fd.name).chmod(0o600)
            except OSError:
                logger.debug("Unable to chmod temporary channel runtime config store at %s", fd.name, exc_info=True)
            json.dump(data, fd, indent=2, ensure_ascii=False)
            fd.close()
            revision = Path(fd.name).stat()
            Path(fd.name).replace(path)
            try:
                path.chmod(0o600)
            except OSError:
                logger.debug("Unable to chmod channel runtime config store at %s", path, exc_info=True)
        except BaseException:
            # Cleanup is best-effort: a failing close or unlink must not take the
            # original save error with it, and the unlink is still attempted after
            # a failed close.
            try:
                fd.close()
            except OSError:
                with suppress(Exception):
                    logger.warning("Failed to close temporary channel runtime config file %s", fd.name, exc_info=True)
            try:
                Path(fd.name).unlink(missing_ok=True)
            except OSError:
                with suppress(Exception):
                    logger.warning("Failed to remove temporary channel runtime config file %s", fd.name, exc_info=True)
            raise
        return revision

    def load_all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {name: dict(config) for name, config in self._data.items()}

    def get_provider_config(self, provider: str) -> dict[str, Any] | None:
        with self._lock:
            config = self._data.get(provider)
            return dict(config) if isinstance(config, dict) else None

    def set_provider_config(self, provider: str, config: dict[str, Any]) -> None:
        self._update_provider(provider, config)

    def set_provider_disconnected(self, provider: str) -> None:
        self._update_provider(provider, _TOMBSTONE)

    def remove_provider_config(self, provider: str) -> bool:
        changed, _ = self._update_provider(provider, None)
        return changed

    def versions(self) -> dict[str, int]:
        # One process owns the file (a ``memory`` database cannot be shared), so
        # every save already went through this process: there is no peer save
        # to notice.
        return {}


_TOMBSTONE: dict[str, Any] = {"enabled": False, RUNTIME_CHANNEL_DISABLED_FLAG: True}


class SqlChannelRuntimeConfigStore:
    """Database-backed store over ``channel_runtime_configs``, shared by every instance using the database.

    ``cipher`` is the deployment ``CredentialsCipher``. Without one a
    credential save raises :class:`ChannelRuntimeConfigEncryptionUnavailable`
    rather than storing plaintext, and stored credentials read as not
    configured; disconnect tombstones need no key either way. A row the key
    cannot decrypt (lost or replaced key) also reads as not configured, with
    one error per row version.
    """

    def __init__(self, repo: SqlChannelRuntimeConfigRepository, *, cipher: CredentialsCipher | None, legacy_path: str | Path | None = None) -> None:
        self._repo = repo
        self._cipher = cipher
        self._legacy_path = Path(legacy_path) if legacy_path is not None else None
        self._reported: set[tuple[str, int]] = set()

    @property
    def legacy_path(self) -> Path | None:
        """The ``runtime-config.json`` that :meth:`import_legacy_json` moves into the table."""
        return self._legacy_path

    @property
    def can_store_credentials(self) -> bool:
        return self._cipher is not None

    def load_all(self) -> dict[str, dict[str, Any]]:
        configs: dict[str, dict[str, Any]] = {}
        for row in self._repo.list_all():
            config = self._decode(row)
            if config is not None:
                configs[row.provider] = config
        return configs

    def get_provider_config(self, provider: str) -> dict[str, Any] | None:
        row = self._repo.get(provider)
        return self._decode(row) if row is not None else None

    def set_provider_config(self, provider: str, config: dict[str, Any]) -> None:
        self._repo.save(provider, config_ciphertext=self._encrypt(config), disconnected=False, now=time.time())

    def set_provider_disconnected(self, provider: str) -> None:
        self._repo.save(provider, config_ciphertext=None, disconnected=True, now=time.time())

    def versions(self) -> dict[str, int]:
        return self._repo.versions()

    def import_legacy_json(self) -> int:
        """Move ``runtime-config.json`` into the table once, then delete it; returns how many rows this call inserted.

        Every well-formed entry is inserted with ``ON CONFLICT DO NOTHING``: a
        provider already in the table keeps its row (it was saved after the
        table took over, so it is newer than the file), any other provider is
        imported, and two instances importing the same file at once neither
        duplicate nor clobber a row. The file is then deleted, not renamed: a
        plaintext copy left on disk would keep the credentials the table
        encrypts. No file is a no-op; a corrupt file is kept and reported, and
        so is a file with credentials while there is no key to encrypt them.
        """
        configured = self._legacy_path
        if configured is None:
            return 0
        # Import and remove the same file the JSON store wrote. Keep the
        # configured symlink so it can be used again after a rollback.
        for _ in range(_MAX_RUNTIME_CONFIG_DESTINATION_ATTEMPTS):
            selected = _resolve_legacy_import_target(configured)
            if selected is None:
                cleanup_stale_credential_staging(configured)
                return 0
            path = Path(selected)
            # Sweep orphaned credential copies even after the JSON was imported.
            _cleanup_runtime_config_staging(configured, path)
            try:
                # A missing legacy file needs neither a lock nor a sidecar.
                path.stat()
            except OSError as exc:
                if _resolve_legacy_import_target(configured) != selected:
                    continue
                if not isinstance(exc, FileNotFoundError):
                    logger.warning("Cannot access channel runtime config %s; skipping the import (entry kept)", path, exc_info=True)
                return 0

            with ExitStack() as locks:
                try:
                    locks.enter_context(_runtime_config_file_lock(path))
                except OSError:
                    # Read-only legacy storage can still seed SQL. Without the
                    # writer lock, leave the source for the operator to remove.
                    logger.warning("Cannot lock legacy channel runtime config %s; source will be kept if imported", path, exc_info=True)
                    remove = False
                else:
                    remove = True
                inserted = self._import_legacy_snapshot(configured, path, remove=remove)
            if inserted is not None:
                return inserted

        logger.warning("Channel runtime config %s kept changing destinations; skipping the import (entry kept)", configured)
        return 0

    def _import_legacy_snapshot(self, configured: Path, path: Path, *, remove: bool) -> int | None:
        """Return None when selection changed before any SQL write."""
        from deerflow.persistence.channel_runtime_configs import CHANNEL_RUNTIME_CONFIG_PROVIDER_LENGTH, StoredChannelRuntimeConfig

        def still_selected() -> bool:
            return _resolve_legacy_import_target(configured) == os.fspath(path)

        # The writer lock may have waited on both current and legacy sidecars.
        if not still_selected():
            return None
        snapshot = _read_legacy_file(path)
        if not still_selected():
            return None
        if snapshot is None:
            return 0
        entries, revision = snapshot
        rows: list[StoredChannelRuntimeConfig] = []
        skipped = 0
        for provider, config in entries.items():
            if not isinstance(config, dict) or not provider or len(provider) > CHANNEL_RUNTIME_CONFIG_PROVIDER_LENGTH:
                skipped += 1
                continue
            if runtime_channel_disconnected(config):
                rows.append(StoredChannelRuntimeConfig(provider=provider, config_ciphertext=None, disconnected=True, version=1))
                continue
            if self._cipher is None:
                logger.error("Channel runtime config %s holds credentials but no credentials key is available to encrypt them; keeping the file and not importing it", path)
                return 0
            rows.append(StoredChannelRuntimeConfig(provider=provider, config_ciphertext=self._encrypt(config), disconnected=False, version=1))
        if skipped:
            logger.warning("Skipping %d malformed entries in channel runtime config %s (not an object, or an empty or oversized provider name)", skipped, path)
        if not still_selected():
            return None
        inserted = self._repo.insert_missing(rows, now=time.time(), should_commit=still_selected)
        if inserted is None:
            return None
        # The SQL insert already happened. A late rotation only affects cleanup.
        removed = remove and _remove_legacy_file(path, revision, still_selected=still_selected)
        logger.info(
            "Imported %d of %d channel runtime configs from %s into channel_runtime_configs%s",
            inserted,
            len(rows),
            path,
            "; deleted the plaintext file" if removed else "",
        )
        return inserted

    def _encrypt(self, config: dict[str, Any]) -> str:
        if self._cipher is None:
            raise ChannelRuntimeConfigEncryptionUnavailable("channel credentials cannot be stored: the DEER_FLOW_CREDENTIALS_KEY credentials key is unavailable")
        return self._cipher.encrypt_text(json.dumps(config, ensure_ascii=False))

    def _decode(self, row: StoredChannelRuntimeConfig) -> dict[str, Any] | None:
        if row.disconnected:
            return dict(_TOMBSTONE)
        if row.config_ciphertext is None:
            return None
        if self._cipher is None:
            self._report(row, "Channel runtime config for %s is stored encrypted but no DEER_FLOW_CREDENTIALS_KEY credentials key is available; treating the provider as not configured")
            return None
        from deerflow.config.credentials_key import CredentialsDecryptError

        try:
            value = json.loads(self._cipher.decrypt_text(row.config_ciphertext))
        except (CredentialsDecryptError, json.JSONDecodeError):
            self._report(
                row, "Channel runtime config for %s cannot be decrypted with the configured DEER_FLOW_CREDENTIALS_KEY; treating the provider as not configured until the key that wrote it is restored or its credentials are saved again"
            )
            return None
        return dict(value) if isinstance(value, dict) else None

    def _report(self, row: StoredChannelRuntimeConfig, message: str) -> None:
        key = (row.provider, row.version)
        if key not in self._reported:
            self._reported.add(key)
            logger.error(message, row.provider)


@dataclass(frozen=True)
class _LegacyConfigRevision:
    content: bytes
    stat: os.stat_result

    @classmethod
    def read(cls, path: Path) -> _LegacyConfigRevision:
        with path.open("rb") as stream:
            return cls(stream.read(), os.fstat(stream.fileno()))

    def matches(self, other: _LegacyConfigRevision) -> bool:
        return os.path.samestat(self.stat, other.stat) and self.stat.st_mtime_ns == other.stat.st_mtime_ns and self.content == other.content


def _read_legacy_file(path: Path) -> tuple[dict[str, Any], _LegacyConfigRevision] | None:
    """Parse ``runtime-config.json``; ``None`` when it is missing, unreadable or not an object (kept in place)."""
    try:
        revision = _LegacyConfigRevision.read(path)
        raw = revision.content.decode("utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        logger.warning("Corrupt channel runtime config %s; skipping the import (file kept)", path)
        return None
    except OSError:
        logger.warning("Cannot read channel runtime config %s; skipping the import (file kept)", path, exc_info=True)
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        logger.warning("Corrupt channel runtime config %s; skipping the import (file kept)", path)
        return None
    return data, revision


def _remove_legacy_file(path: Path, imported_revision: _LegacyConfigRevision, *, still_selected: Callable[[], bool]) -> bool:
    """Delete the imported revision while the caller still holds the writer lock."""
    try:
        if not imported_revision.matches(_LegacyConfigRevision.read(path)):
            logger.warning("Channel runtime config %s changed during import; keeping the new file for review", path)
            return False
        if not still_selected():
            logger.warning("Channel runtime config %s was retired during import; keeping the source file for review", path)
            return False
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("Imported channel runtime config %s but could not delete it; it still holds plaintext credentials, remove it by hand", path, exc_info=True)
        return False
    return True


def default_runtime_config_path() -> Path:
    """``{base_dir}/channels/runtime-config.json`` (resolves ``base_dir`` through realpath: call off the loop)."""
    from deerflow.config.paths import get_paths

    return Path(get_paths().base_dir) / "channels" / "runtime-config.json"


def resolve_runtime_config_store(app_config: Any, *, cipher: CredentialsCipher | None, path: str | Path | None = None) -> RuntimeConfigStore:
    """Pick the store for ``database.backend``: the JSON file for ``memory`` (or no config), the table for a database.

    The table needs the persistence engine the Gateway lifespan initialises
    (its Alembic bootstrap creates the table); without it a configured
    database falls back to the JSON file with a warning, so a bare
    ``ChannelService`` keeps working. ``path`` is the JSON file (default
    :func:`default_runtime_config_path`), also the table's import source.
    Blocks (path resolution, the JSON file's first read): call off the loop.
    """
    database = getattr(app_config, "database", None)
    backend = getattr(database, "backend", None)
    store_path = Path(path) if path is not None else default_runtime_config_path()
    if backend in ("sqlite", "postgres"):
        from deerflow.persistence.engine import get_session_factory

        if get_session_factory() is not None:
            from deerflow.persistence.agents.sql import get_sync_sessionmaker
            from deerflow.persistence.channel_runtime_configs import SqlChannelRuntimeConfigRepository

            repo = SqlChannelRuntimeConfigRepository(get_sync_sessionmaker(database.app_sync_sqlalchemy_url))
            return SqlChannelRuntimeConfigStore(repo, cipher=cipher, legacy_path=store_path)
        logger.warning("database.backend=%s but no persistence engine is initialised; IM channel runtime config falls back to %s for this process", backend, store_path)
    return ChannelRuntimeConfigStore(store_path)


def provider_binding_enabled(channel_connections_config: Any, provider: str) -> bool:
    definition = get_channel_definition(provider)
    if definition is None or definition.bind_mode is None:
        return False
    if isinstance(channel_connections_config, ChannelConnectionsConfig):
        return channel_connections_config.provider_config(provider).enabled
    provider_config = getattr(channel_connections_config, provider, None)
    return bool(getattr(provider_config, "enabled", False))


def runtime_channel_disconnected(runtime_config: dict[str, Any]) -> bool:
    return runtime_config.get(RUNTIME_CHANNEL_DISABLED_FLAG) is True and runtime_config.get("enabled") is False


def overlay_runtime_channel_configs(
    channels_config: dict[str, Any],
    channel_connections_config: Any,
    runtime_configs: dict[str, dict[str, Any]],
    *,
    keep_disconnected: bool = False,
) -> None:
    """Overlay already-loaded runtime configs onto ``channels_config`` in place.

    The runtime block wins key by key over the ``config.yaml`` block. A
    disconnect removes the provider, or with ``keep_disconnected`` leaves the
    tombstone in its place (a disabled block), so a single-provider reload can
    tell "disconnected" from "absent".
    """
    if channel_connections_config is None or not getattr(channel_connections_config, "enabled", False):
        return

    for provider, runtime_config in runtime_configs.items():
        if not provider_binding_enabled(channel_connections_config, provider):
            continue
        if runtime_channel_disconnected(runtime_config):
            if keep_disconnected:
                channels_config[provider] = dict(runtime_config)
            else:
                channels_config.pop(provider, None)
            continue
        existing = channels_config.get(provider)
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(runtime_config)
        channels_config[provider] = merged


def merge_runtime_channel_configs(
    channels_config: dict[str, Any],
    channel_connections_config: Any,
    *,
    store: RuntimeConfigStore,
) -> None:
    """Merge persisted runtime provider config into ``channels_config`` in-place (blocks: reads ``store``)."""
    if channel_connections_config is None or not getattr(channel_connections_config, "enabled", False):
        return
    overlay_runtime_channel_configs(channels_config, channel_connections_config, store.load_all())


def apply_runtime_connection_config(
    channel_connections_config: Any,
    *,
    store: RuntimeConfigStore,
) -> Any:
    """Apply persisted connection metadata that lives outside ``channels``.

    Telegram uses a bot username for deep links; UI-entered values are stored
    with the runtime channel config so local restarts keep the provider
    configured. Blocks: reads ``store``.
    """
    if channel_connections_config is None or not getattr(channel_connections_config, "enabled", False):
        return channel_connections_config

    telegram_runtime_config = store.get_provider_config("telegram")
    bot_username = ""
    if isinstance(telegram_runtime_config, dict):
        bot_username = str(telegram_runtime_config.get("bot_username") or "").strip()
    if not bot_username or not provider_binding_enabled(channel_connections_config, "telegram"):
        return channel_connections_config

    config = channel_connections_config.model_copy(deep=True)
    config.telegram.bot_username = bot_username
    return config
