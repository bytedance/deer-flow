"""OpenSandbox-backed community ``SandboxProvider`` for DeerFlow."""

from __future__ import annotations

import atexit
import base64
import ipaddress
import logging
import math
import os
import posixpath
import re
import shlex
import stat
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

from deerflow.community.provider_credentials import resolve_api_key
from deerflow.config import get_app_config
from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.acquire_serialization import AcquireSerializer, AcquireSerializerClosed
from deerflow.sandbox.exceptions import SandboxCapacityExceededError
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.sandbox_provider import SandboxProvider
from deerflow.sandbox.warm_pool import WarmPoolLifecycleMixin
from deerflow.skills.projection import SkillProjectionPaths, _projection_lock, current_thread_view_signature
from deerflow.skills.types import SkillCategory

from .sandbox import _MAX_DOWNLOAD_SIZE, OpenSandboxSandbox, execution_stdout, format_execution

if TYPE_CHECKING:
    from opensandbox.config.connection_sync import ConnectionConfigSync
    from opensandbox.models import PVC, Volume
    from opensandbox.models.execd import RunCommandOpts
    from opensandbox.models.sandboxes import SandboxFilter, SandboxInfo
    from opensandbox.sync import SandboxManagerSync, SandboxSync

logger = logging.getLogger(__name__)

DEFAULT_IMAGE = "python:3.11"
DEFAULT_READY_TIMEOUT = 30.0
DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_SANDBOX_TIMEOUT = 4 * 60 * 60
DEFAULT_COMMAND_TIMEOUT = 10 * 60
_BOOTSTRAP_TIMEOUT = 30.0
_BOOTSTRAP_COMMAND = "mkdir -p /mnt/user-data/workspace /mnt/user-data/uploads /mnt/user-data/outputs"
_WINDOWS_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"})
_SKILL_CATEGORIES = (SkillCategory.PUBLIC, SkillCategory.CUSTOM, SkillCategory.LEGACY, SkillCategory.INTEGRATION)
# A thread view install that has not captured the host view yet.
_NOT_CAPTURED = object()
_PROTECTED_SKILLS_ROOTS = tuple(PurePosixPath(path) for path in ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/libx32", "/proc", "/run", "/sbin", "/sys", "/usr", "/var", "/mnt/user-data", "/mnt/acp-workspace"))


class _DeletionRetry(NamedTuple):
    sandbox_id: str
    key: str
    remote_id: str
    deadline: float


class _SkillUploadError(RuntimeError):
    """The upload failed before the published skill view was changed."""


def _skills_root(path: str) -> PurePosixPath:
    root = PurePosixPath(path)
    if (
        len(root.parts) < 2
        or not root.is_absolute()
        or path.startswith("//")
        or root.as_posix() != path
        or ".." in root.parts
        or "\\" in path
        or "\0" in path
        or path in {"/home", "/root"}
        or any(root.is_relative_to(protected) or protected.is_relative_to(root) for protected in _PROTECTED_SKILLS_ROOTS)
    ):
        raise ValueError("skills.container_path must be a dedicated absolute OpenSandbox skills directory")
    return root


def _portable_skill_name(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not ("\\" in name or ":" in name or name.endswith((" ", ".")) or name.partition(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES)


def _skill_link_target(path: Path, package: Path) -> Path | None:
    raw_target = Path(os.readlink(path))
    if raw_target.is_absolute() or any(part != ".." and not _portable_skill_name(part) for part in raw_target.parts):
        return None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(package) or not all(_portable_skill_name(part) for part in resolved.relative_to(package).parts):
        return None
    return resolved


def _uses_insecure_remote_http(domain: Any, protocol: str) -> bool:
    if not domain:
        return False
    value = str(domain)
    try:
        parsed = urlsplit(value if "://" in value else f"{protocol}://{value}")
    except ValueError:
        return False
    if parsed.scheme.lower() != "http" or not parsed.hostname:
        return False
    if parsed.hostname.lower() == "localhost":
        return False
    try:
        return not ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return True


def _import_sdk() -> tuple[type[SandboxSync], type[ConnectionConfigSync], type[RunCommandOpts]]:
    """Import the optional OpenSandbox sync SDK only when this provider is used."""
    try:
        from opensandbox.config.connection_sync import ConnectionConfigSync
        from opensandbox.models.execd import RunCommandOpts
        from opensandbox.sync import SandboxSync
    except ImportError as exc:  # pragma: no cover - depends on optional install state
        raise ImportError("OpenSandboxProvider requires the optional 'opensandbox' dependency. Install it with: pip install 'deerflow-harness[opensandbox]' or pip install 'opensandbox>=1.1.0,<2.0.0'.") from exc
    return SandboxSync, ConnectionConfigSync, RunCommandOpts


DEFAULT_THREAD_WORKSPACE_CLAIM_PREFIX = "deerflow-ws-"
THREAD_WORKSPACE_VOLUME = "user-data"
# Metadata naming the claim a sandbox mounts, so a later process can find the
# sandbox that still holds a ReadWriteOnce claim.
THREAD_WORKSPACE_METADATA_KEY = "deer_flow_workspace"
_CLAIM_PREFIX_RE = re.compile(r"[a-z][-a-z0-9]{0,40}")
# Kubernetes quantity: a decimal number with an optional binary, decimal or
# exponent suffix.
_QUANTITY_RE = re.compile(r"(?P<number>[+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:[eE][+-]?\d+|[KMGTPE]i|[numkMGTPE])?")
_UPLOADS_DIR = f"{VIRTUAL_PATH_PREFIX}/uploads"
_HANDOFF_POLL_SECONDS = 1.0


def _positive_quantity(value: str) -> bool:
    match = _QUANTITY_RE.fullmatch(value)
    return match is not None and float(match.group("number")) > 0


def _import_manager() -> tuple[type[SandboxManagerSync], type[SandboxFilter]]:
    """Import the SDK's lifecycle manager only for workspace handoff or deletion checks."""
    from opensandbox.models.sandboxes import SandboxFilter
    from opensandbox.sync import SandboxManagerSync

    return SandboxManagerSync, SandboxFilter


def _is_not_found(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 404


def _remaining_remote(manager: SandboxManagerSync, remote_id: str) -> SandboxInfo | None:
    try:
        info = manager.get_sandbox_info(remote_id)
    except Exception as exc:
        if _is_not_found(exc):
            return None
        # Only a transient status read defers cleanup. A failed DELETE or
        # an authorization error must still reach the caller as such.
        from opensandbox.exceptions import SandboxTimeoutException

        if getattr(exc, "is_retryable", False) or isinstance(exc, SandboxTimeoutException):
            raise SandboxCapacityExceededError("OpenSandbox termination is unconfirmed", transitioning=1, retry_after_seconds=OpenSandboxProvider.CAPACITY_RETRY_AFTER_SECONDS) from exc
        raise
    return None if str(info.status.state).lower() == "terminated" else info


def _remote_terminated(manager: SandboxManagerSync, remote_id: str) -> bool:
    return _remaining_remote(manager, remote_id) is None


def _claim_name(workspace: Mapping[str, Any], sandbox_id: str) -> str:
    return f"{workspace['claim_prefix']}{sandbox_id}"


def _import_volume_models() -> tuple[type[Volume], type[PVC]]:
    """Import the SDK's volume models only when a thread workspace is configured."""
    from opensandbox.models import PVC, Volume

    return Volume, PVC


def _thread_workspace_volume(workspace: Mapping[str, Any], sandbox_id: str, *, discard_new_claim: bool = False) -> Volume:
    """The thread's persistent ``/mnt/user-data`` volume for a create request.

    The claim is named after the sandbox scope token, so it follows the same
    (user, thread) scope as the sandbox and the next sandbox of that scope
    mounts it again. OpenSandbox creates the claim when it is missing and never
    deletes it; removing unused claims is left to the operator. With
    ``discard_new_claim`` a claim this request creates is deleted again when
    the sandbox ends (an existing claim is kept).
    """
    volume_cls, pvc_cls = _import_volume_models()
    return volume_cls(
        name=THREAD_WORKSPACE_VOLUME,
        pvc=pvc_cls(
            claim_name=_claim_name(workspace, sandbox_id),
            create_if_not_exists=True,
            delete_on_sandbox_termination=discard_new_claim,
            storage=workspace["size"],
            storage_class=workspace["storage_class"],
            access_modes=["ReadWriteOnce"],
        ),
        mount_path=VIRTUAL_PATH_PREFIX,
        read_only=False,
    )


class OpenSandboxProvider(WarmPoolLifecycleMixin[OpenSandboxSandbox], SandboxProvider):
    """Create one OpenSandbox environment per effective user/thread scope."""

    uses_thread_data_mounts = False
    needs_upload_permission_adjustment = True
    supports_agent_skill_isolation = True
    # acquire() installs the thread's prepared skill view on new and warm
    # remotes, so a fresh policy-scoped run can defer acquisition. An active
    # or initializing remote can already hold a different view.
    supports_lazy_agent_skill_isolation = True
    # Every remote shows a copy of the host view made under its projection
    # lock, and the provider tracks which revision each copy is.
    supports_skill_view_pinning = True
    _idle_checker_thread_name = "opensandbox-idle-reaper"
    # Retry hint for overflow_policy: reject. A slot frees when any run releases
    # its sandbox, so this matches the E2B capacity hint rather than idle_timeout.
    CAPACITY_RETRY_AFTER_SECONDS = 30.0
    _MAX_SYNC_FILES = 2000
    _MAX_SYNC_TOTAL_BYTES = 512 * 1024 * 1024
    _MAX_SYNC_LISTING_BYTES = 512 * 1024
    _SYNC_DEADLINE_SECONDS = 120.0
    _MAX_SKILL_FILES = 2000
    _MAX_SKILL_FILE_BYTES = 100 * 1024 * 1024
    _MAX_SKILL_TOTAL_BYTES = 512 * 1024 * 1024

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sandboxes: dict[str, OpenSandboxSandbox] = {}
        self._thread_sandboxes: dict[tuple[str, str], str] = {}
        self._warm_pool: dict[str, tuple[OpenSandboxSandbox, float]] = {}
        self._reserved_creates: set[str] = set()
        # A retirement is in flight (None) or retryable until its monotonic deadline
        # (math.inf for remotes without a server-side lifetime). Both consume a slot.
        self._retiring: dict[str, float | None] = {}
        self._pending_deletions: dict[str, dict[str, str]] = {}
        self._acquire_serializer: AcquireSerializer[str] = AcquireSerializer(thread_name_prefix="opensandbox-acquire-wait")
        # Thread views being installed: remote id -> signature of the host view
        # captured under its projection lock, or _NOT_CAPTURED until then
        # (see can_preserve_skill_view).
        self._installing_skill_views: dict[str, object] = {}
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread: threading.Thread | None = None
        self._shutdown_called = False
        self._sdk: tuple[type[SandboxSync], type[ConnectionConfigSync], type[RunCommandOpts]] | None = None
        self._config = self._load_config()
        atexit.register(self.shutdown)
        self._start_idle_checker()

    @staticmethod
    def _positive_float(name: str, value: Any, default: float) -> float:
        try:
            resolved = float(default if value is None else value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"sandbox.{name} must be positive") from exc
        if not math.isfinite(resolved) or resolved <= 0:
            raise ValueError(f"sandbox.{name} must be positive")
        return resolved

    def _load_config(self) -> dict[str, Any]:
        app_config = get_app_config()
        sandbox_config = app_config.sandbox

        def option(name: str) -> Any:
            return getattr(sandbox_config, name, None)

        def bool_option(name: str) -> bool:
            value = option(name)
            if value is None:
                return False
            if not isinstance(value, bool):
                raise ValueError(f"sandbox.{name} must be true or false")
            return value

        def resource_quantity(value: Any) -> str | None:
            if isinstance(value, str):
                quantity = value.strip()
                return quantity if _positive_quantity(quantity) else None
            if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                return str(value)
            return None

        def resource_option(name: str) -> dict[str, str] | None:
            value = option(name)
            if value is None:
                return None
            invalid = ValueError(f"sandbox.{name} must map resource names to positive quantities, e.g. {{cpu: '2', memory: 4Gi}}")
            if not isinstance(value, Mapping):
                raise invalid
            resources: dict[str, str] = {}
            for key, raw in value.items():
                quantity = resource_quantity(raw)
                if not isinstance(key, str) or not key.strip() or quantity is None:
                    raise invalid
                resources[key.strip()] = quantity
            return resources or None

        def thread_workspace_option() -> dict[str, Any] | None:
            value = option("thread_workspace")
            if value is None:
                return None
            if not isinstance(value, Mapping):
                raise ValueError("sandbox.thread_workspace must be a mapping, e.g. {size: 2Gi}")
            unknown = sorted(str(key) for key in value if key not in ("size", "storage_class", "claim_prefix"))
            if unknown:
                raise ValueError(f"sandbox.thread_workspace has unknown keys: {', '.join(unknown)}")
            size = resource_quantity(value.get("size"))
            if size is None:
                raise ValueError("sandbox.thread_workspace.size must be a positive quantity, e.g. 2Gi")
            storage_class = value.get("storage_class")
            if storage_class is not None and not isinstance(storage_class, str):
                raise ValueError("sandbox.thread_workspace.storage_class must be a string")
            claim_prefix = value.get("claim_prefix", DEFAULT_THREAD_WORKSPACE_CLAIM_PREFIX)
            if not isinstance(claim_prefix, str) or not _CLAIM_PREFIX_RE.fullmatch(claim_prefix):
                raise ValueError("sandbox.thread_workspace.claim_prefix must start with a lowercase letter and contain only lowercase letters, digits and '-' (at most 41 characters)")
            return {"size": size, "storage_class": (storage_class or "").strip() or None, "claim_prefix": claim_prefix}

        # The SDK falls back to OPEN_SANDBOX_API_KEY on its own, so resolving it
        # here only strips a padded value; a configured key still wins.
        api_key = resolve_api_key(option("api_key")) or resolve_api_key(os.environ.get("OPEN_SANDBOX_API_KEY"))
        domain = option("domain")
        protocol = option("protocol") or "http"
        effective_domain = domain or os.environ.get("OPEN_SANDBOX_DOMAIN")
        if not api_key and not effective_domain:
            logger.warning("OpenSandboxProvider: no api_key or domain configured (set sandbox.api_key/sandbox.domain in config.yaml or OPEN_SANDBOX_API_KEY/OPEN_SANDBOX_DOMAIN). The SDK will default to unauthenticated localhost:8080.")
        if _uses_insecure_remote_http(effective_domain, protocol):
            logger.warning("OpenSandboxProvider: remote OpenSandbox domain uses HTTP; use HTTPS to protect credentials and sandbox traffic.")
        overflow_policy = option("overflow_policy") or "wait"
        if overflow_policy == "burst":
            logger.warning("OpenSandboxProvider: overflow_policy 'burst' is E2B-only; OpenSandbox keeps the replicas soft cap. Use 'reject' for a hard cap.")
        # $VARS in config.yaml are already resolved by AppConfig.resolve_env_variables;
        # resolving again would rewrite a secret that itself starts with $.
        environment = dict(option("environment") or {})
        _validate_extra_env(environment)
        replicas = option("replicas")
        idle_timeout = option("idle_timeout")
        raw_sandbox_timeout = option("sandbox_timeout")
        try:
            sandbox_timeout = float(DEFAULT_SANDBOX_TIMEOUT if raw_sandbox_timeout is None else raw_sandbox_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("sandbox.sandbox_timeout must be non-negative") from exc
        if not math.isfinite(sandbox_timeout) or sandbox_timeout < 0:
            raise ValueError("sandbox.sandbox_timeout must be non-negative")
        return {
            "api_key": api_key,
            "domain": domain,
            "protocol": protocol,
            "request_timeout": self._positive_float("request_timeout", option("request_timeout"), DEFAULT_REQUEST_TIMEOUT),
            "use_server_proxy": bool_option("use_server_proxy"),
            "secure_access": bool_option("secure_access"),
            "image": option("image") or DEFAULT_IMAGE,
            "ready_timeout": self._positive_float("ready_timeout", option("ready_timeout"), DEFAULT_READY_TIMEOUT),
            "sandbox_timeout": None if sandbox_timeout == 0 else sandbox_timeout,
            "command_timeout": self._positive_float("bash_command_timeout", option("bash_command_timeout"), DEFAULT_COMMAND_TIMEOUT),
            "environment": environment,
            "replicas": replicas if replicas is not None else self.DEFAULT_REPLICAS,
            "overflow_policy": overflow_policy,
            "idle_timeout": idle_timeout if idle_timeout is not None else self.DEFAULT_IDLE_TIMEOUT,
            "resource": resource_option("resource"),
            "resource_requests": resource_option("resource_requests"),
            "thread_workspace": thread_workspace_option(),
            "skills_root": _skills_root(app_config.skills.container_path),
        }

    def _get_sdk(self) -> tuple[type[SandboxSync], type[ConnectionConfigSync], type[RunCommandOpts]]:
        with self._lock:
            sdk = self._sdk
        if sdk is not None:
            return sdk
        imported = _import_sdk()
        with self._lock:
            if self._sdk is None:
                self._sdk = imported
                return imported
            return self._sdk

    def _new_connection_config(self, connection_config_cls: type[ConnectionConfigSync]) -> ConnectionConfigSync:
        # SandboxSync.create() derives an SDK-owned transport on a config copy,
        # and destroy() closes that transport. A fresh base config per remote
        # ensures no live sandbox can inherit another sandbox's transport.
        return connection_config_cls(
            api_key=self._config["api_key"],
            domain=self._config["domain"],
            protocol=self._config["protocol"],
            request_timeout=timedelta(seconds=self._config["request_timeout"]),
            use_server_proxy=self._config["use_server_proxy"],
        )

    @staticmethod
    def _sandbox_id(thread_id: str, user_id: str) -> str:
        return derive_sandbox_scope_token(user_id=user_id, thread_id=thread_id)

    @staticmethod
    def _thread_key(thread_id: str, user_id: str | None) -> tuple[str, str]:
        return (user_id or "", thread_id)

    def _start_idle_checker(self) -> None:
        if self._config["idle_timeout"] <= 0:
            return
        super()._start_idle_checker()

    def _active_count_locked(self) -> int:
        # A remote still consumes a slot until deletion is confirmed or its lifetime ends.
        return len(self._sandboxes) + self._retiring_count_locked()

    def _pop_warm_for_retirement_locked(self, sandbox_id: str) -> tuple[str, OpenSandboxSandbox]:
        # A thread can acquire another remote while the previous one is still retiring.
        _, entry = super()._pop_warm_for_retirement_locked(sandbox_id)
        return self._mark_retiring_locked(entry), entry

    def _destroy_warm_entry(self, sandbox_id: str, entry: OpenSandboxSandbox, *, reason: str) -> None:
        self._retire(sandbox_id, entry, reason=reason)

    def _retire(self, retiring_key: str, sandbox: OpenSandboxSandbox, *, reason: str, propagate: bool = False) -> bool:
        """Destroy a remote that left the warm pool; it stays counted until deletion is confirmed."""
        try:
            sandbox.destroy()
            if self._config["overflow_policy"] == "reject":
                # destroy() closes its client even when the remote is still Stopping.
                with closing(self._new_deletion_manager()) as manager:
                    self._confirm_deletion(manager, sandbox.remote_id)
        except Exception as exc:
            lifetime = self._config["sandbox_timeout"]
            with self._lock:
                confirmed = retiring_key not in self._retiring
                if not confirmed:
                    self._retiring[retiring_key] = math.inf if lifetime is None else time.monotonic() + lifetime
                shutting_down = self._shutdown_called
            if confirmed:
                logger.info("OpenSandbox %s deletion raised %s after workspace handoff confirmed termination (reason=%s)", sandbox.id, type(exc).__name__, reason)
                return True
            if shutting_down:
                self._retry_shutdown_deletions()
                if not propagate:
                    with self._lock:
                        return retiring_key not in self._retiring
            if propagate:
                raise
            fallback = "the Gateway restarts" if lifetime is None else "its server-side lifetime ends"
            logger.warning("Error destroying OpenSandbox %s (reason=%s): %s; its slot stays occupied until deletion is confirmed or %s", sandbox.id, reason, exc, fallback)
            return False
        with self._lock:
            self._clear_retiring_locked(sandbox.id, retiring_key)
        return True

    def _mark_retiring_locked(self, sandbox: OpenSandboxSandbox) -> str:
        """Count an untracked remote against the hard cap until ``_retire`` confirms its deletion."""
        key = f"{sandbox.id}#{uuid.uuid4().hex[:8]}"
        self._retiring[key] = None
        # Handoff must be able to match this generation before the first DELETE starts.
        self._pending_deletions.setdefault(sandbox.id, {})[key] = sandbox.remote_id
        return key

    def _claim_deletion_retries_locked(self, sandbox_id: str) -> list[_DeletionRetry]:
        retries = []
        for key, remote_id in self._pending_deletions.get(sandbox_id, {}).items():
            deadline = self._retiring.get(key)
            if deadline is not None:
                # A manager retry owns the remote just like the original DELETE.
                self._retiring[key] = None
                retries.append(_DeletionRetry(sandbox_id, key, remote_id, deadline))
        return retries

    def _wait_for_termination(self, check: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + self._config["ready_timeout"]
        while not check():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(_HANDOFF_POLL_SECONDS, remaining))
        return True

    def _new_deletion_manager(self) -> SandboxManagerSync:
        manager_cls, _ = _import_manager()
        _, connection_config_cls, _ = self._get_sdk()
        return manager_cls.create(self._new_connection_config(connection_config_cls))

    def _confirm_deletion(self, manager: SandboxManagerSync, remote_id: str) -> None:
        # DELETE may only have moved the remote to Stopping.
        if not self._wait_for_termination(partial(_remote_terminated, manager, remote_id)):
            raise SandboxCapacityExceededError("OpenSandbox deletion is still pending", transitioning=1, retry_after_seconds=self.CAPACITY_RETRY_AFTER_SECONDS)

    def _retry_deletions(self, retries: list[_DeletionRetry]) -> Exception | None:
        if not retries:
            return None
        manager = None
        first_error = None
        try:
            manager = self._new_deletion_manager()
            for retry in retries:
                try:
                    manager.kill_sandbox(retry.remote_id)
                    self._confirm_deletion(manager, retry.remote_id)
                except Exception as exc:
                    if not _is_not_found(exc):
                        if first_error is None:
                            first_error = exc
                        continue
                with self._lock:
                    self._clear_retiring_locked(retry.sandbox_id, retry.key)
        except Exception as exc:
            if first_error is None:
                first_error = exc
        finally:
            if manager is not None:
                try:
                    manager.close()
                except Exception as exc:
                    logger.warning("Could not close OpenSandbox manager after deletion retry: %s", exc)
            with self._lock:
                for retry in retries:
                    # Restore the original expiry only if handoff did not settle this generation.
                    if retry.key in self._retiring:
                        self._retiring[retry.key] = retry.deadline
        return first_error

    def _retry_shutdown_deletions(self) -> None:
        # Shutdown skips in-flight requests. Their owners revisit cleanup on failure.
        with self._lock:
            if not self._shutdown_called or not self._pending_deletions:
                return
            self._retiring_count_locked()
            retries = [retry for scope in self._pending_deletions for retry in self._claim_deletion_retries_locked(scope)]
        error = self._retry_deletions(retries)
        if error is not None:
            logger.warning("Could not clean up pending OpenSandbox remotes during shutdown: %s", error)

    def _retire_unregistered(self, sandbox: OpenSandboxSandbox, *, reason: str) -> None:
        """Transfer the create reservation to retirement before cleaning up failed setup."""
        with self._lock:
            key = self._mark_retiring_locked(sandbox)
            self._reserved_creates.discard(sandbox.id)
        self._retire(key, sandbox, reason=reason)

    def _retire_scope_sandbox(self, sandbox: OpenSandboxSandbox, *, reason: str) -> None:
        """Untrack this exact active or warm remote so nothing reuses it, then destroy it."""
        sandbox_id = sandbox.id
        with self._lock:
            warm_entry = self._warm_pool.get(sandbox_id)
            if self._sandboxes.get(sandbox_id) is sandbox:
                self._sandboxes.pop(sandbox_id)
            elif warm_entry is not None and warm_entry[0] is sandbox:
                self._warm_pool.pop(sandbox_id)
            else:
                return
            for key in [key for key, value in self._thread_sandboxes.items() if value == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
            retiring_key = self._mark_retiring_locked(sandbox)
        self._retire(retiring_key, sandbox, reason=reason)

    def _clear_retiring_locked(self, sandbox_id: str, retiring_key: str) -> None:
        self._retiring.pop(retiring_key, None)
        pending = self._pending_deletions.get(sandbox_id)
        if pending is not None:
            pending.pop(retiring_key, None)
            if not pending:
                self._pending_deletions.pop(sandbox_id, None)

    def _retiring_count_locked(self) -> int:
        now = time.monotonic()
        for sandbox_id in [key for key, until in self._retiring.items() if until is not None and until <= now]:
            del self._retiring[sandbox_id]
        for scope_id, pending in list(self._pending_deletions.items()):
            for retiring_key in [key for key in pending if key not in self._retiring]:
                del pending[retiring_key]
            if not pending:
                del self._pending_deletions[scope_id]
        return len(self._retiring)

    @staticmethod
    def _destroy_quietly(sandbox: OpenSandboxSandbox, *, context: str) -> None:
        try:
            sandbox.destroy()
        except Exception as exc:
            logger.warning("Error destroying OpenSandbox %s (%s): %s", sandbox.id, context, exc)

    def _invalidate_sandbox(self, sandbox: OpenSandboxSandbox, reason: str) -> None:
        # A terminal command error does not prove that the remote has stopped.
        self._retire_scope_sandbox(sandbox, reason="terminal failure")

    def can_preserve_skill_view(self, thread_id: str, *, user_id: str, view_signature: str) -> bool:
        # Called under the thread's projection lock, which every upload of a
        # thread view also takes to capture it. An install that has captured
        # delivers what it captured; on acquire, the capture stays recorded
        # until the remote is registered. An install that has not captured
        # yet, and any later one, captures the pinned host view: new and warm
        # remotes are given it on acquire, and an active remote is
        # re-synchronized from it. Without either, the active remote must hold
        # that revision from its last install.
        sandbox_id = self._sandbox_id(thread_id, user_id)
        with self._lock:
            if sandbox_id in self._installing_skill_views:
                captured = self._installing_skill_views[sandbox_id]
                return captured is _NOT_CAPTURED or captured == view_signature
            existing = self._thread_sandboxes.get(self._thread_key(thread_id, user_id))
            active = self._sandboxes.get(existing) if existing is not None else None
            return active is None or active.skill_view_signature == view_signature

    def requires_eager_agent_skill_sync(self, thread_id: str, *, user_id: str | None) -> bool:
        sandbox_id = self._sandbox_id(thread_id, user_id or "")
        with self._lock:
            existing = self._thread_sandboxes.get(self._thread_key(thread_id, user_id))
            if existing is not None and existing in self._sandboxes:
                return True
            # An acquire can already be uploading an older view before the
            # remote enters the active registry. Read both under the registry
            # lock so publication cannot fall between these checks.
            return self._acquire_serializer.has_pending(sandbox_id)

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        with self._lock:
            if self._shutdown_called:
                raise RuntimeError("OpenSandboxProvider has been shut down")
        if thread_id is None:
            sandbox_id = str(uuid.uuid4())[:8]
            with ExitStack() as stack:
                stack.enter_context(self._create_capacity(sandbox_id))
                sandbox = self._create_sandbox(sandbox_id, thread_id=None, user_id=user_id)
                try:
                    self._prepare_new_skill_view(sandbox, thread_id=None, user_id=user_id)
                except BaseException:
                    self._retire_unregistered(sandbox, reason="skill projection setup failed")
                    raise
                with self._lock:
                    if self._shutdown_called:
                        destroy_after_unlock = True
                    else:
                        self._sandboxes[sandbox_id] = sandbox
                        self._reserved_creates.discard(sandbox_id)
                        destroy_after_unlock = False
                if destroy_after_unlock:
                    self._destroy_quietly(sandbox, context="created during shutdown")
                    raise RuntimeError("OpenSandboxProvider shut down during acquire")
                return sandbox_id

        key = self._thread_key(thread_id, user_id)
        sandbox_id = self._sandbox_id(thread_id, user_id or "")
        with self._acquire_serializer.hold(sandbox_id):
            return self._acquire_scope_locked(key, sandbox_id, thread_id=thread_id, user_id=user_id)

    async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        """Acquire without blocking the event loop.

        The entire synchronous acquire (serializer wait + body) runs on the
        serializer's dedicated executor — never the default executor. A
        cancelled awaiter abandons the worker thread, which runs to
        completion and releases the hold itself, so a retry serializes
        behind it instead of overlapping the abandoned body.
        """
        acquire = partial(self.acquire, thread_id, user_id=user_id)
        return await self._acquire_serializer.run_on_executor(acquire)

    def _acquire_scope_locked(self, key: tuple[str, str], sandbox_id: str, *, thread_id: str, user_id: str | None) -> str:
        with self._lock:
            existing = self._thread_sandboxes.get(key)
            active = self._sandboxes.get(existing) if existing is not None else None
        if existing is not None and active is not None:
            try:
                active.renew()
                return existing
            except Exception:
                # A terminal renewal failure invokes _invalidate_sandbox,
                # which removes and closes this exact client. Rebuild in the
                # same acquire; transient errors leave the registry intact
                # and must remain visible to the caller.
                with self._lock:
                    invalidated = self._sandboxes.get(existing) is not active and existing not in self._warm_pool
                    shutting_down = self._shutdown_called
                if not invalidated or not active.is_closed or shutting_down:
                    raise
                logger.info("Rebuilding terminal OpenSandbox %s during acquire", existing)
        sandbox = self._reclaim_warm_pool(sandbox_id)
        reclaimed = sandbox is not None
        with ExitStack() as stack:
            if reclaimed:
                stack.callback(self._release_reservation, sandbox_id)
            else:
                stack.enter_context(self._create_capacity(sandbox_id))
                sandbox = self._create_sandbox(sandbox_id, thread_id=thread_id, user_id=user_id)
            # The captured thread view stays recorded until the remote is
            # registered, so can_preserve_skill_view never sees neither.
            stack.callback(self._forget_skill_view_capture, sandbox_id)
            try:
                self._prepare_new_skill_view(sandbox, thread_id=thread_id, user_id=user_id)
            except BaseException as exc:
                if reclaimed and isinstance(exc, _SkillUploadError):
                    self._park_failed_skill_upload(sandbox, was_active=False)
                else:
                    self._retire_unregistered(sandbox, reason="skill projection setup failed")
                raise
            with self._lock:
                self._installing_skill_views.pop(sandbox_id, None)
                if self._shutdown_called:
                    destroy_after_unlock = True
                else:
                    self._sandboxes[sandbox_id] = sandbox
                    self._thread_sandboxes[key] = sandbox_id
                    self._reserved_creates.discard(sandbox_id)
                    destroy_after_unlock = False
            if destroy_after_unlock:
                self._destroy_quietly(sandbox, context="created during shutdown")
                raise RuntimeError("OpenSandboxProvider shut down during acquire")
            return sandbox_id

    def _occupied_slots_locked(self) -> int:
        return len(self._sandboxes) + len(self._warm_pool) + len(self._reserved_creates) + self._retiring_count_locked()

    def _recheck_full_capacity(self, replicas: int, sandbox_id: str) -> None:
        """Probe failed retirements once before rejecting or evicting a healthy warm remote."""
        with self._lock:
            if not self._pending_deletions or self._occupied_slots_locked() < replicas:
                return
            retryable = [(scope, key, remote_id) for scope, pending in self._pending_deletions.items() for key, remote_id in pending.items() if self._retiring[key] is not None]
        # A live holder of this very claim can occupy the last slot. Run
        # handoff before admission, but never kill another scope to free space.
        workspace = self._config["thread_workspace"]
        if workspace is not None and any(scope == sandbox_id for scope, _, _ in retryable):
            self._release_stale_claim_holders(_claim_name(workspace, sandbox_id), sandbox_id=sandbox_id)
            retryable = [entry for entry in retryable if entry[0] != sandbox_id]
        if not retryable:
            return
        with closing(self._new_deletion_manager()) as manager:
            for scope, key, remote_id in retryable:
                try:
                    terminated = _remote_terminated(manager, remote_id)
                except SandboxCapacityExceededError as exc:
                    logger.warning("Could not recheck OpenSandbox deletion for %s (%s)", scope, type(exc).__name__)
                    continue
                if terminated:
                    with self._lock:
                        # A retry may now own the key or a new generation may occupy the scope.
                        if self._retiring.get(key) is not None and self._pending_deletions.get(scope, {}).get(key) == remote_id:
                            self._clear_retiring_locked(scope, key)

    @contextmanager
    def _create_capacity(self, sandbox_id: str) -> Iterator[None]:
        """Reserve a hard-cap slot through active registration, or preserve the soft cap."""
        if self._config["overflow_policy"] != "reject":
            yield
            return

        evicted: tuple[str, OpenSandboxSandbox] | None = None
        try:
            replicas = int(self._config["replicas"])
            self._recheck_full_capacity(replicas, sandbox_id)
            with self._lock:
                if self._shutdown_called:
                    raise RuntimeError("OpenSandboxProvider shut down during acquire")
                if self._occupied_slots_locked() >= replicas:
                    if not self._warm_pool:
                        raise self._capacity_error_locked(replicas, len(self._retiring))
                    warm_id = min(self._warm_pool, key=lambda key: self._warm_pool[key][1])
                    evicted = self._pop_warm_for_retirement_locked(warm_id)
                self._reserved_creates.add(sandbox_id)
            if evicted is not None and not self._retire(*evicted, reason="replica_enforcement"):
                # The evicted remote may still hold its slot: never create a replacement beside it.
                with self._lock:
                    raise self._capacity_error_locked(replicas, self._retiring_count_locked())
            yield
        finally:
            self._release_reservation(sandbox_id)

    def _capacity_error_locked(self, replicas: int, retiring: int) -> SandboxCapacityExceededError:
        return SandboxCapacityExceededError(
            f"All {replicas} OpenSandbox capacity slots are in use and overflow_policy is 'reject'",
            active=len(self._sandboxes),
            warm=len(self._warm_pool),
            reserved=len(self._reserved_creates),
            transitioning=retiring,
            replicas=replicas,
            retry_after_seconds=self.CAPACITY_RETRY_AFTER_SECONDS,
        )

    def _release_reservation(self, sandbox_id: str) -> None:
        with self._lock:
            self._reserved_creates.discard(sandbox_id)

    def _create_sandbox(self, sandbox_id: str, *, thread_id: str | None, user_id: str | None, purge: bool = False) -> OpenSandboxSandbox:
        sandbox_cls, connection_config_cls, run_command_opts_cls = self._get_sdk()
        connection_config = self._new_connection_config(connection_config_cls)
        metadata = {"deer_flow_provider": "opensandbox"}
        if thread_id is not None:
            metadata["deer_flow_thread"] = thread_id
        if user_id is not None:
            metadata["deer_flow_user"] = user_id
        workspace = self._config["thread_workspace"] if thread_id is not None else None
        volumes = None
        if workspace is not None:
            claim = _claim_name(workspace, sandbox_id)
            metadata[THREAD_WORKSPACE_METADATA_KEY] = claim
            self._release_stale_claim_holders(claim, sandbox_id=sandbox_id)
            volumes = [_thread_workspace_volume(workspace, sandbox_id, discard_new_claim=purge)]

        # Workspace handoff may have just freed a retiring slot.
        if self._config["overflow_policy"] != "reject":
            replicas, total = self._replica_count()
            if total >= replicas:
                evicted = self._evict_oldest_warm()
                self._log_replicas_soft_cap(replicas, sandbox_id, evicted)

        # Handoff or eviction may have blocked while shutdown drained the pool.
        with self._lock:
            if self._shutdown_called:
                raise RuntimeError("OpenSandboxProvider shut down during acquire")

        remote = sandbox_cls.create(
            self._config["image"],
            timeout=None if self._config["sandbox_timeout"] is None else timedelta(seconds=self._config["sandbox_timeout"]),
            ready_timeout=timedelta(seconds=self._config["ready_timeout"]),
            env=self._config["environment"] or None,
            metadata=metadata,
            resource=self._config["resource"],
            resource_requests=self._config["resource_requests"],
            connection_config=connection_config,
            secure_access=self._config["secure_access"],
            volumes=volumes,
        )
        sandbox = OpenSandboxSandbox(
            sandbox_id,
            remote,
            run_command_opts_cls=run_command_opts_cls,
            default_env=self._config["environment"],
            sandbox_timeout=None if self._config["sandbox_timeout"] is None else timedelta(seconds=self._config["sandbox_timeout"]),
            default_command_timeout=self._config["command_timeout"],
            on_terminal_failure=lambda _sandbox_id, reason: self._invalidate_sandbox(sandbox, reason),
        )
        try:
            bootstrap = remote.commands.run(
                _BOOTSTRAP_COMMAND,
                opts=run_command_opts_cls(
                    timeout=timedelta(seconds=_BOOTSTRAP_TIMEOUT),
                    envs=self._config["environment"] or None,
                ),
            )
            exit_code = getattr(bootstrap, "exit_code", None)
            if exit_code != 0:
                detail = format_execution(bootstrap).strip() or ("no exit code" if exit_code is None else f"exit code {exit_code}")
                raise RuntimeError(f"OpenSandbox bootstrap failed: {detail}")
            if workspace is not None and thread_id is not None and user_id and not purge:
                self._drop_deleted_uploads(remote, run_command_opts_cls, thread_id=thread_id, user_id=user_id)
        except Exception:
            self._retire_unregistered(sandbox, reason="bootstrap failure")
            raise
        return sandbox

    def _release_stale_claim_holders(self, claim: str, *, sandbox_id: str) -> None:
        """Terminate remotes that still mount ``claim`` and wait until they are gone.

        A remote from an earlier Gateway process (an ungraceful restart) or a
        remote this process failed to destroy keeps the ReadWriteOnce claim
        attached; a replacement on another node would not become ready until
        that remote's lifetime ends. Like the warm pool, this assumes one
        Gateway process serves a thread at a time.
        """
        with self._lock:
            generations = self._pending_deletions.get(sandbox_id, {}).copy()
        unlisted = set(generations.values())
        pending: set[str] = set()
        to_stop: set[str] = set()

        def confirm_terminated(remote_id: str) -> None:
            pending.discard(remote_id)
            # An in-flight or timed-out eviction can still count this generation.
            with self._lock:
                for key, target in generations.items():
                    if target == remote_id:
                        self._clear_retiring_locked(sandbox_id, key)

        def record_holder(info: SandboxInfo) -> None:
            remote_id = str(info.id)
            state = str(info.status.state).lower()
            if state == "terminated":
                confirm_terminated(remote_id)
                return
            holder_claim = (info.metadata or {}).get(THREAD_WORKSPACE_METADATA_KEY)
            if not holder_claim or state in ("", "unknown"):
                raise SandboxCapacityExceededError("OpenSandbox workspace holder is unconfirmed", transitioning=1, retry_after_seconds=self.CAPACITY_RETRY_AFTER_SECONDS)
            if holder_claim == claim:
                pending.add(remote_id)
                if state != "stopping":
                    to_stop.add(remote_id)

        def holders_gone() -> bool:
            for remote_id in sorted(pending):
                if _remote_terminated(manager, remote_id):
                    confirm_terminated(remote_id)
            return not pending

        manager_cls, filter_cls = _import_manager()
        _, connection_config_cls, _ = self._get_sdk()
        manager = manager_cls.create(self._new_connection_config(connection_config_cls))
        try:
            infos = manager.list_sandbox_infos(filter_cls(metadata={THREAD_WORKSPACE_METADATA_KEY: claim}, page_size=50)).sandbox_infos
            for info in infos:
                unlisted.discard(str(info.id))
                record_holder(info)
            # The listing can miss a live holder as well as a completed DELETE.
            for remote_id in sorted(unlisted):
                info = _remaining_remote(manager, remote_id)
                if info is None:
                    confirm_terminated(remote_id)
                else:
                    record_holder(info)
            if not pending:
                return
            logger.warning("Terminating %d earlier OpenSandbox remote(s) that still mount workspace claim %s", len(pending), claim)
            for remote_id in sorted(to_stop):
                try:
                    manager.kill_sandbox(remote_id)
                except Exception as exc:
                    if not _is_not_found(exc):
                        raise
                    confirm_terminated(remote_id)
            if not self._wait_for_termination(holders_gone):
                raise RuntimeError(f"Earlier OpenSandbox remote(s) still hold workspace claim {claim}; retry shortly")
        finally:
            manager.close()

    @staticmethod
    def _upload_deletions_dir(thread_id: str, user_id: str) -> Path:
        """Host record of upload deletions a retained workspace still has to apply."""
        from deerflow.config.paths import get_paths

        return get_paths().sandbox_uploads_dir(thread_id, user_id=user_id).with_name(".upload-deletions")

    @classmethod
    def _drop_deleted_uploads(cls, remote: Any, run_command_opts_cls: Any, *, thread_id: str, user_id: str) -> None:
        """Remove uploads from a reused workspace that the user deleted.

        Only explicitly recorded deletions are applied, so a lost or restored
        Gateway uploads directory never erases retained files. A recorded name
        that the Gateway has again was uploaded anew and stays.
        """
        from deerflow.config.paths import get_paths

        deletions = cls._upload_deletions_dir(thread_id, user_id)
        try:
            names = sorted(entry.name for entry in deletions.iterdir() if entry.is_file())
        except FileNotFoundError:
            return
        uploads = get_paths().sandbox_uploads_dir(thread_id, user_id=user_id)
        drop = [name for name in names if not (uploads / name).exists()]
        if drop:
            quoted = " ".join(shlex.quote(name) for name in drop)
            command = f'cd {shlex.quote(_UPLOADS_DIR)} 2>/dev/null || exit 0; for _f in {quoted}; do [ -f "$_f" ] && [ ! -L "$_f" ] || continue; rm -f -- "$_f" || exit 1; done'
            result = remote.commands.run(command, opts=run_command_opts_cls(timeout=timedelta(seconds=_BOOTSTRAP_TIMEOUT)))
            if getattr(result, "exit_code", None) != 0:
                raise RuntimeError("OpenSandbox could not remove deleted uploads from the thread workspace")
        for name in names:
            (deletions / name).unlink(missing_ok=True)

    def _live_scope_sandbox(self, thread_id: str, user_id: str | None) -> OpenSandboxSandbox | None:
        """The scope's active or warm remote, read from process memory only."""
        sandbox_id = self._sandbox_id(thread_id, user_id or "")
        with self._lock:
            active = self._sandboxes.get(sandbox_id)
            warm = self._warm_pool.get(sandbox_id)
        return active if active is not None else (warm[0] if warm is not None else None)

    @staticmethod
    def _run_strict(sandbox: OpenSandboxSandbox, command: str, *, failure: str) -> None:
        result = sandbox._run(command, timeout=_BOOTSTRAP_TIMEOUT)
        if getattr(result, "exit_code", None) != 0 or getattr(result, "error", None) is not None:
            raise RuntimeError(failure)

    def delete_thread_upload(self, thread_id: str, filename: str, *, user_id: str | None) -> None:
        """Delete the upload from this scope's live remote, if any.

        Waits for an in-flight acquire of the scope, so a remote it is about to
        publish cannot keep the file. With ``thread_workspace`` the deletion is
        recorded first, and the next remote on the retained workspace applies it.
        A live remote that cannot delete its copy is retired instead of reused.
        """
        if not filename or "/" in filename or filename in (".", ".."):
            raise ValueError("Invalid upload filename")
        sandbox_id = self._sandbox_id(thread_id, user_id or "")
        with self._acquire_serializer.hold(sandbox_id):
            recorded = self._config["thread_workspace"] is not None and bool(user_id)
            if recorded:
                deletions = self._upload_deletions_dir(thread_id, user_id)
                deletions.mkdir(parents=True, exist_ok=True)
                (deletions / filename).touch()
            sandbox = self._live_scope_sandbox(thread_id, user_id)
            if sandbox is None:
                return
            path = shlex.quote(f"{_UPLOADS_DIR}/{filename}")
            try:
                self._run_strict(sandbox, f"rm -f -- {path}", failure="OpenSandbox could not delete the upload")
            except Exception:
                logger.warning("Retiring OpenSandbox %s: it could not delete a deleted upload", sandbox_id, exc_info=True)
                self._retire_scope_sandbox(sandbox, reason="upload deletion failed")
                return
            if recorded:
                (deletions / filename).unlink(missing_ok=True)

    def delete_thread_storage(self, thread_id: str, *, user_id: str | None) -> None:
        with self.prepare_thread_storage_deletion(thread_id, user_id=user_id) as purge:
            purge()

    @contextmanager
    def prepare_thread_storage_deletion(self, thread_id: str, *, user_id: str | None) -> Iterator[Callable[[], None]]:
        """Reserve a remote for the purge without emptying the workspace claim.

        Without ``thread_workspace`` the files live only in the remote, so the
        yielded purge destroys any live remote without starting a new one. With
        it, the claim outlives every remote: the scope's live remote, or a
        short-lived one, deletes the files. A claim that the short-lived remote
        had to create is deleted with it; an emptied existing claim is left to
        the operator's retention job.
        """
        if self._config["thread_workspace"] is None:
            sandbox_id = self._sandbox_id(thread_id, user_id or "")

            def destroy_live_remotes() -> None:
                with self._acquire_serializer.hold(sandbox_id):
                    with self._lock:
                        self._retiring_count_locked()
                        # A successful purge lets the Gateway remove the local thread.
                        # An in-flight eviction still owns its DELETE and may fail.
                        if any(self._retiring[key] is None for key in self._pending_deletions.get(sandbox_id, {})):
                            raise SandboxCapacityExceededError("OpenSandbox deletion is in progress", transitioning=1, retry_after_seconds=self.CAPACITY_RETRY_AFTER_SECONDS)
                        active = self._sandboxes.pop(sandbox_id, None)
                        warm = self._warm_pool.pop(sandbox_id, None)
                        remotes = [remote for remote in (active, warm[0] if warm is not None else None) if remote is not None]
                        if len(remotes) == 2 and remotes[0] is remotes[1]:
                            remotes = remotes[:1]
                        for key in [key for key, value in self._thread_sandboxes.items() if value == sandbox_id]:
                            self._thread_sandboxes.pop(key, None)
                        retrying = self._claim_deletion_retries_locked(sandbox_id)
                        newly_retiring = [(self._mark_retiring_locked(sandbox), sandbox) for sandbox in remotes]

                    first_error: Exception | None = None
                    for retiring_key, sandbox in newly_retiring:
                        try:
                            self._retire(retiring_key, sandbox, reason="thread deleted", propagate=True)
                        except Exception as exc:
                            if first_error is None:
                                first_error = exc

                    retry_error = self._retry_deletions(retrying)
                    if retry_error is not None:
                        self._retry_shutdown_deletions()
                    if first_error is None:
                        first_error = retry_error
                    if first_error is not None:
                        raise first_error

            yield destroy_live_remotes
            return
        sandbox_id = self._sandbox_id(thread_id, user_id or "")
        with self._acquire_serializer.hold(sandbox_id):
            with self._lock:
                active = self._sandboxes.pop(sandbox_id, None)
                warm = self._warm_pool.pop(sandbox_id, None)
                popped = [remote for remote in (active, warm[0] if warm is not None else None) if remote is not None]
                for key in [key for key, value in self._thread_sandboxes.items() if value == sandbox_id]:
                    self._thread_sandboxes.pop(key, None)
                # Untracked remotes stay counted against the hard cap until their deletion is confirmed.
                retiring = [(self._mark_retiring_locked(remote), remote) for remote in popped]
            for key, extra in retiring[1:]:
                self._retire(key, extra, reason="thread deleted")
            with ExitStack() as stack:
                if retiring:
                    key, sandbox = retiring[0]
                else:
                    stack.enter_context(self._create_capacity(sandbox_id))
                    sandbox = self._create_sandbox(sandbox_id, thread_id=thread_id, user_id=user_id, purge=True)
                    with self._lock:
                        # Transfer the slot to retiring without charging twice during shutdown.
                        key = self._mark_retiring_locked(sandbox)
                        self._reserved_creates.discard(sandbox_id)
                purged = False

                def release_workspace() -> None:
                    self._retire(key, sandbox, reason="thread deleted", propagate=purged)

                stack.callback(release_workspace)
                if retiring and not sandbox.ping():
                    raise RuntimeError("OpenSandbox workspace is unavailable for deletion")

                def purge_workspace() -> None:
                    nonlocal purged
                    self._run_strict(
                        sandbox,
                        f"find {shlex.quote(VIRTUAL_PATH_PREFIX)} -mindepth 1 -delete",
                        failure="OpenSandbox could not delete the thread workspace files",
                    )
                    if self._config["overflow_policy"] == "reject":
                        # The Gateway removes local data once purge returns. Run cleanup
                        # here so a pending deletion is visible to the caller.
                        purged = True
                        stack.close()

                yield purge_workspace

    def _reclaim_warm_pool(self, sandbox_id: str) -> OpenSandboxSandbox | None:
        with self._lock:
            warm_entry = self._warm_pool.get(sandbox_id)
        if warm_entry is None:
            return None
        sandbox = warm_entry[0]
        if not sandbox.ping():
            with self._lock:
                if self._warm_pool.get(sandbox_id) is not warm_entry:
                    return None
                retiring_key, removed = self._pop_warm_for_retirement_locked(sandbox_id)
            self._destroy_warm_entry(retiring_key, removed, reason="health_check_failed")
            return None
        with self._lock:
            removed = self._warm_pool.pop(sandbox_id, None)
            if removed is None:
                return None
            # Keep the slot counted until the caller registers or releases it.
            self._reserved_creates.add(sandbox_id)
        logger.info("Reclaimed warm OpenSandbox %s (remote=%s)", sandbox_id, sandbox.remote_id)
        return removed[0]

    def get(self, sandbox_id: str) -> Sandbox | None:
        with self._lock:
            return self._sandboxes.get(sandbox_id)

    def _forget_skill_view_capture(self, sandbox_id: str) -> None:
        with self._lock:
            self._installing_skill_views.pop(sandbox_id, None)

    def _prepare_new_skill_view(self, sandbox: OpenSandboxSandbox, *, thread_id: str | None, user_id: str | None) -> None:
        if not user_id:
            return
        from deerflow.skills.projection import ensure_skill_projections, get_thread_skill_projection_paths, thread_skill_projection_exists
        from deerflow.skills.storage import get_or_new_user_skill_storage

        storage = get_or_new_user_skill_storage(user_id, app_config=get_app_config())
        if thread_id is not None and thread_skill_projection_exists(storage, thread_id):
            # A policy-scoped thread gets the view the middleware prepared for
            # the run. Clear first so a failed upload never leaves the shared
            # view or a previous agent's files on a parked warm remote.
            # Installing the view here lets the middleware defer acquisition
            # to the first sandbox tool call (supports_lazy_agent_skill_isolation).
            self._replace_skill_projection(sandbox, None)
            # The capture stays recorded for the acquire, which registers
            # the remote and drops it.
            self._replace_skill_projection(sandbox, get_thread_skill_projection_paths(storage, thread_id), thread_view=True, keep_capture=True)
            return
        self._replace_skill_projection(sandbox, ensure_skill_projections(storage))

    def _park_failed_skill_upload(self, sandbox: OpenSandboxSandbox, *, was_active: bool) -> None:
        sandbox_id = sandbox.id
        with self._lock:
            if was_active:
                if self._sandboxes.get(sandbox_id) is not sandbox:
                    return
                self._sandboxes.pop(sandbox_id)
                for key in [key for key, value in self._thread_sandboxes.items() if value == sandbox_id]:
                    self._thread_sandboxes.pop(key)
            if not self._shutdown_called:
                self._warm_pool[sandbox_id] = (sandbox, time.monotonic())
                # A reclaimed remote's slot moves back from its reservation to the pool in one step.
                self._reserved_creates.discard(sandbox_id)
                return
        self._destroy_quietly(sandbox, context="skill upload failed during shutdown")

    def sync_agent_skills(self, sandbox_id: str, *, thread_id: str, user_id: str, projection: SkillProjectionPaths) -> None:
        from deerflow.skills.projection import get_thread_skill_projection_paths
        from deerflow.skills.storage import get_or_new_user_skill_storage

        with self._acquire_serializer.hold(sandbox_id):
            with self._lock:
                sandbox = self._sandboxes.get(sandbox_id)
                owner_matches = self._thread_sandboxes.get(self._thread_key(thread_id, user_id)) == sandbox_id
            if sandbox is None or not owner_matches:
                raise RuntimeError("OpenSandbox is not active for this skill projection scope")
            storage = get_or_new_user_skill_storage(user_id, app_config=get_app_config())
            if projection != get_thread_skill_projection_paths(storage, thread_id):
                raise RuntimeError("OpenSandbox skill projection does not belong to this scope")
            try:
                self._replace_skill_projection(sandbox, projection, thread_view=True)
            except _SkillUploadError:
                self._park_failed_skill_upload(sandbox, was_active=True)
                raise
            except BaseException:
                self._invalidate_sandbox(sandbox, "skill projection setup failed")
                raise

    def _replace_skill_projection(
        self,
        sandbox: OpenSandboxSandbox,
        projection: SkillProjectionPaths | None,
        *,
        thread_view: bool = False,
        keep_capture: bool = False,
    ) -> None:
        """Install a projection on the remote; ``thread_view`` for a thread's own view.

        A thread view's signature is recorded on the remote once it is in
        place, and cleared first, so a failed install never vouches for one.
        ``keep_capture`` leaves a successful install's capture recorded for an
        acquire to drop when it registers the remote.
        """
        with self._lock:
            sandbox.skill_view_signature = None
            if thread_view:
                self._installing_skill_views[sandbox.id] = _NOT_CAPTURED
        try:
            view_signature = self._install_skill_projection(sandbox, projection, thread_view=thread_view)
        except BaseException:
            self._forget_skill_view_capture(sandbox.id)
            raise
        with self._lock:
            sandbox.skill_view_signature = view_signature
            if not keep_capture:
                self._installing_skill_views.pop(sandbox.id, None)

    def _install_skill_projection(self, sandbox: OpenSandboxSandbox, projection: SkillProjectionPaths | None, *, thread_view: bool) -> str | None:
        root = self._config["skills_root"]
        stage = root / ".deerflow-skills-stage"
        deadline = time.monotonic() + self._SYNC_DEADLINE_SECONDS
        ancestors = [*reversed(root.parents[:-1]), root]
        no_links = "; ".join(f"test ! -L {shlex.quote(str(path))}" for path in ancestors)
        destinations = " ".join(shlex.quote(str(root / category)) for category in _SKILL_CATEGORIES)
        staged = " ".join(shlex.quote(str(stage / category)) for category in _SKILL_CATEGORIES)
        qroot = shlex.quote(str(root))
        qstage = shlex.quote(str(stage))

        def run(script: str) -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("OpenSandbox skill projection deadline exceeded")
            result = sandbox._run(f"set -e; {script}", timeout=min(remaining, _BOOTSTRAP_TIMEOUT))
            if getattr(result, "exit_code", None) != 0:
                raise RuntimeError("OpenSandbox skill projection command failed")

        try:
            run(f"{no_links}; mkdir -p -- {qroot}; chmod -R -- u+w {qstage} 2>/dev/null || true; rm -rf -- {qstage}; mkdir -m 700 -- {qstage}; mkdir -- {staged}")
        except Exception as exc:
            raise RuntimeError("Failed to synchronize OpenSandbox skill projection") from exc
        view_signature = None
        if projection is not None:
            try:
                view_signature = self._upload_skill_projection(sandbox, projection, thread_view=thread_view, stage=stage, run=run, deadline=deadline)
            except Exception as exc:
                raise _SkillUploadError("Failed to synchronize OpenSandbox skill projection") from exc
        try:
            run(f"{no_links}; test ! -L {qstage}; chmod -R -- u+w {destinations} 2>/dev/null || true; rm -rf -- {destinations}; mv -- {staged} {qroot}; rmdir -- {qstage}; chmod -R -- a-w {destinations}")
        except Exception as exc:
            raise RuntimeError("Failed to synchronize OpenSandbox skill projection") from exc
        return view_signature

    def _upload_skill_projection(
        self,
        sandbox: OpenSandboxSandbox,
        projection: SkillProjectionPaths,
        *,
        thread_view: bool,
        stage: PurePosixPath,
        run: Callable[[str], None],
        deadline: float,
    ) -> str | None:
        """Upload a projection; return the signature of a thread view it captured."""
        sources = (projection.public, projection.custom, projection.legacy, projection.integrations)
        view_signature = None
        entries: list[tuple[PurePosixPath, int, bool]] = []
        links: list[tuple[PurePosixPath, PurePosixPath, bool]] = []
        total = 0

        def fail_scan(error: OSError) -> None:
            raise error

        def check_deadline() -> None:
            if time.monotonic() >= deadline:
                raise TimeoutError("OpenSandbox skill projection deadline exceeded")

        def portable(name: str) -> bool:
            if _portable_skill_name(name):
                return True
            logger.warning("Skipping non-portable OpenSandbox skill path component %r", name)
            return False

        # Capture under the publication locks, but do not hold the global
        # public projection lock across SDK calls for one user's sandbox.
        with tempfile.TemporaryFile() as payload:
            with ExitStack() as locks:
                for lock_root in dict.fromkeys(source.parent for source in sources):
                    locks.enter_context(_projection_lock(lock_root, timeout=5.0))
                if thread_view:
                    # Sign what this captures, and publish it while the lock
                    # still keeps the host view from changing.
                    view_signature = current_thread_view_signature(projection)
                    with self._lock:
                        self._installing_skill_views[sandbox.id] = view_signature
                for category, source in zip(_SKILL_CATEGORIES, sources, strict=True):
                    if source.is_symlink() or any(parent.is_symlink() for parent in source.parents):
                        raise ValueError("Symlink in OpenSandbox skill projection root")
                    packages: set[Path] = set()
                    category_root = stage / category
                    for directory, dirnames, filenames in os.walk(source, followlinks=False, onerror=fail_scan):
                        check_deadline()
                        parent = Path(directory)
                        package = next((root for root in (parent, *parent.parents) if root in packages), None)
                        if package is None and "SKILL.md" in filenames and stat.S_ISREG((parent / "SKILL.md").lstat().st_mode):
                            packages.add(parent)
                            package = parent
                        target_dir = category_root / parent.relative_to(source).as_posix()
                        dirnames[:] = [name for name in dirnames if portable(name)]
                        dir_links = {name for name in dirnames if (parent / name).is_symlink()}
                        dirnames[:] = [name for name in dirnames if name not in dir_links]
                        for name in (*dir_links, *(name for name in filenames if portable(name))):
                            check_deadline()
                            path = parent / name
                            info = path.lstat()
                            if stat.S_ISLNK(info.st_mode):
                                resolved = _skill_link_target(path, package) if package is not None else None
                                if resolved is None or not (resolved.is_dir() or resolved.is_file()):
                                    logger.warning("Skipping unsafe OpenSandbox skill link %r", path.relative_to(source).as_posix())
                                    continue
                                if len(entries) + len(links) >= self._MAX_SKILL_FILES:
                                    raise ValueError("OpenSandbox skill projection exceeds upload limits")
                                links.append((target_dir / name, category_root / resolved.relative_to(source).as_posix(), resolved.is_dir()))
                                continue
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            if len(entries) + len(links) >= self._MAX_SKILL_FILES or info.st_size > min(self._MAX_SKILL_FILE_BYTES, self._MAX_SKILL_TOTAL_BYTES - total):
                                raise ValueError("OpenSandbox skill projection exceeds upload limits")
                            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
                            with os.fdopen(os.open(path, flags), "rb") as file:
                                opened = os.fstat(file.fileno())
                                if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                                    raise ValueError("OpenSandbox skill projection changed during upload")
                                data = file.read(info.st_size + 1)
                            if len(data) != info.st_size:
                                raise ValueError("OpenSandbox skill projection changed during upload")
                            payload.write(data)
                            entries.append((target_dir / name, len(data), bool(info.st_mode & stat.S_IXUSR)))
                            total += len(data)
            payload.seek(0)
            created = {stage / category for category in _SKILL_CATEGORIES}

            def ensure_dir(path: PurePosixPath) -> None:
                if path not in created:
                    run(f"mkdir -p -- {shlex.quote(str(path))}")
                    created.add(path)

            for target, size, executable in entries:
                ensure_dir(target.parent)
                check_deadline()
                sandbox._upload_skill_file(str(target), payload.read(size), executable=executable)
            files = {target for target, _, _ in entries}
            for link, target, is_dir in links:
                if is_dir:
                    ensure_dir(target)
                elif target not in files:
                    continue
                ensure_dir(link.parent)
                relative = posixpath.relpath(target, start=link.parent)
                run(f"ln -sT -- {shlex.quote(relative)} {shlex.quote(str(link))}")
        return view_signature

    def release(self, sandbox_id: str) -> None:
        # Same scope lock as acquire: no next turn may reuse a client while its
        # previous outputs are still being mirrored. Keep it active until sync
        # finishes so the warm-pool reaper cannot destroy it during transfer.
        with self._lock:
            if sandbox_id not in self._sandboxes:
                return
        try:
            with self._acquire_serializer.hold(sandbox_id):
                self._release_scope_locked(sandbox_id)
        except AcquireSerializerClosed:
            # reset/shutdown can close the serializer between the existence
            # check and checkout. Preserve release's no-op after termination.
            with self._lock:
                untracked = sandbox_id not in self._sandboxes
            if not untracked:
                raise

    def _release_scope_locked(self, sandbox_id: str) -> None:
        with self._lock:
            sandbox = self._sandboxes.get(sandbox_id)
            scope = next((key for key, value in self._thread_sandboxes.items() if value == sandbox_id), None)
        if sandbox is None:
            return
        if scope is not None and scope[0]:
            try:
                self._sync_outputs_to_host(sandbox, user_id=scope[0], thread_id=scope[1])
            except Exception:
                logger.warning("Failed to synchronize OpenSandbox outputs for %s", sandbox_id, exc_info=True)
        with self._lock:
            # Terminal transfer failures or shutdown may already untrack
            # this client. Never resurrect it in the warm pool.
            if self._sandboxes.get(sandbox_id) is not sandbox:
                return
            self._sandboxes.pop(sandbox_id)
            for key in [key for key, value in self._thread_sandboxes.items() if value == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
            destroy_after_unlock = self._shutdown_called
            if not destroy_after_unlock:
                self._warm_pool[sandbox_id] = (sandbox, time.monotonic())
        if destroy_after_unlock:
            self._destroy_quietly(sandbox, context="released during shutdown")

    @staticmethod
    def _output_parts(remote_path: str) -> tuple[str, ...]:
        prefix = "/mnt/user-data/outputs/"
        if not remote_path.startswith(prefix) or "\\" in remote_path:
            raise ValueError("Output path is outside the outputs directory")
        parts = remote_path[len(prefix) :].split("/")
        if any(part in {"", ".", ".."} or ":" in part or part.partition(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES or part.endswith((" ", ".")) for part in parts):
            raise ValueError("Unsafe output path")
        return tuple(parts)

    @staticmethod
    def _output_name_key(name: str) -> str:
        return unicodedata.normalize("NFC", name.casefold())

    @classmethod
    def _ambiguous_output_paths(cls, remote_paths: list[str | None]) -> set[str]:
        # Component IDs keep this preflight linear in the bounded listing size,
        # even for deeply nested names. A directory alias rejects all children.
        components: dict[tuple[int, str], tuple[str, int]] = {}
        ambiguous: set[int] = set()
        path_nodes: dict[str, list[int]] = {}
        for remote_path in remote_paths:
            if remote_path is None:
                continue
            try:
                parts = cls._output_parts(remote_path)
            except ValueError:
                continue
            parent = 0
            nodes = path_nodes.setdefault(remote_path, [])
            for part in parts:
                key = (parent, cls._output_name_key(part))
                spelling, node = components.setdefault(key, (part, len(components) + 1))
                if spelling != part:
                    ambiguous.add(node)
                nodes.append(node)
                parent = node
        return {path for path, nodes in path_nodes.items() if ambiguous.intersection(nodes)}

    @classmethod
    def _output_destination(cls, root: Path, remote_path: str) -> Path:
        parts = cls._output_parts(remote_path)
        target = root.joinpath(*PurePosixPath(*parts).parts)
        # Reject links/junctions in existing parents, including the owner/thread
        # bucket. Resolving the root first would trust an escaped linked root.
        for component in reversed((target, *target.parents)):
            if component.is_symlink() or component.is_junction():
                raise ValueError("Symlinked output destination")
        parent = root
        for part in parts:
            if parent.is_dir():
                key = cls._output_name_key(part)
                with os.scandir(parent) as entries:
                    if any(entry.name != part and cls._output_name_key(entry.name) == key for entry in entries):
                        raise ValueError("Output destination aliases an existing path")
            parent = parent / part
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not stat.S_ISREG(target.stat().st_mode):
            raise ValueError("Output destination is not a regular file")
        return target

    def _sync_outputs_to_host(self, sandbox: OpenSandboxSandbox, *, thread_id: str, user_id: str) -> None:
        """Best-effort bounded mirror before parking a remote sandbox."""
        from deerflow.config.paths import get_paths

        root = get_paths().sandbox_outputs_dir(thread_id, user_id=user_id)
        deadline = time.monotonic() + self._SYNC_DEADLINE_SECONDS
        remote_root = shlex.quote("/mnt/user-data/outputs")
        command = (
            # POSIX sh lacks pipefail: preserve each stage's own exit status.
            'set +e; ( for _tool in find head base64 mktemp; do command -v "$_tool" >/dev/null || exit 127; done; '
            f"[ -d {remote_root} ] && [ ! -L {remote_root} ] || exit 1; "
            "_st=$(mktemp -d) || exit 1; "
            f'{{ find {remote_root} -type f -print0; echo $? > "$_st/find"; }} | '
            f'{{ head -c {self._MAX_SYNC_LISTING_BYTES + 1}; echo $? > "$_st/head"; }} | base64; _enc=$?; '
            '_find=$(cat "$_st/find" 2>/dev/null); _head=$(cat "$_st/head" 2>/dev/null); '
            'rm -f "$_st/find" "$_st/head"; rmdir "$_st"; '
            'printf "\\n__DF_OUTPUT_SYNC__:%s:%s:%s\\n" "$_find" "$_head" "$_enc"; exit 0 )'
        )
        execution = sandbox._run(command, timeout=self._SYNC_DEADLINE_SECONDS)
        if getattr(execution, "exit_code", None) != 0 or getattr(execution, "error", None) is not None:
            raise OSError("OpenSandbox output listing failed")
        # SSE stdout is line-oriented. Base64 keeps event boundaries from
        # inserting newlines into filenames (NUL frames alone cannot do that).
        payload, marker = execution_stdout(execution).rsplit("\n", 1)
        if marker not in {"__DF_OUTPUT_SYNC__:0:0:0", "__DF_OUTPUT_SYNC__:1:0:0", "__DF_OUTPUT_SYNC__:141:0:0"}:
            raise OSError(f"OpenSandbox output listing failed: {marker}")
        raw_listing = base64.b64decode("".join(payload.split()), validate=True)
        if marker == "__DF_OUTPUT_SYNC__:141:0:0" and len(raw_listing) <= self._MAX_SYNC_LISTING_BYTES:
            raise OSError("OpenSandbox output listing failed: unexpected SIGPIPE")
        if len(raw_listing) > self._MAX_SYNC_LISTING_BYTES:
            logger.warning("OpenSandbox output listing exceeded %d bytes; skipping synchronization", self._MAX_SYNC_LISTING_BYTES)
            return
        if raw_listing and not raw_listing.endswith(b"\0"):
            raise OSError("OpenSandbox output listing was incomplete")
        if marker == "__DF_OUTPUT_SYNC__:1:0:0":
            logger.warning("OpenSandbox output listing had traversal errors; synchronizing complete records")
        remote_paths: list[str | None] = []
        for remote_record in filter(None, raw_listing.split(b"\0")):
            try:
                remote_paths.append(remote_record.decode("utf-8"))
            except UnicodeDecodeError:
                logger.warning("Skipping non-UTF-8 OpenSandbox output %r", remote_record)
                remote_paths.append(None)
        # Include records beyond the transfer cap: publishing the first of two
        # aliases would otherwise expose its bytes through both artifact URLs.
        ambiguous_paths = self._ambiguous_output_paths(remote_paths)
        total = 0
        for index, remote_path in enumerate(remote_paths):
            if index >= self._MAX_SYNC_FILES or total >= self._MAX_SYNC_TOTAL_BYTES or time.monotonic() >= deadline:
                logger.warning("OpenSandbox output synchronization stopped at its file, byte or time limit")
                break
            if remote_path is None:
                continue
            if remote_path in ambiguous_paths:
                logger.warning("Skipping ambiguous OpenSandbox output %r", remote_path)
                continue
            staged: Path | None = None
            transferring = False
            try:
                target = self._output_destination(root, remote_path)
                transferring = True
                data = sandbox._download_file_bounded(remote_path, max_bytes=min(_MAX_DOWNLOAD_SIZE, self._MAX_SYNC_TOTAL_BYTES - total), deadline=deadline)
                transferring = False
                total += len(data)
                with tempfile.NamedTemporaryFile(prefix=".opensandbox-sync-", dir=target.parent, delete=False) as output:
                    staged = Path(output.name)
                    output.write(data)
                # Recheck confinement after the network operation before
                # publishing, preserving any previous complete version on error.
                self._output_destination(root, remote_path)
                staged.replace(target)
            except (OSError, ValueError):
                logger.warning("Could not synchronize OpenSandbox output %r", remote_path, exc_info=True)
                # A failed stream may already have consumed bytes that the
                # caller cannot account for. Stop rather than reset its budget.
                if transferring:
                    break
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)

    def reset(self) -> None:
        """Park active clients so the detached provider still owns their cleanup."""
        with self._lock:
            now = time.monotonic()
            for sandbox_id, sandbox in self._sandboxes.items():
                self._warm_pool.setdefault(sandbox_id, (sandbox, now))
            self._sandboxes.clear()
            self._thread_sandboxes.clear()
            self._acquire_serializer.close()

    def shutdown(self) -> None:
        with self._lock:
            already_shutdown = self._shutdown_called
            self._shutdown_called = True
        if already_shutdown:
            self._retry_shutdown_deletions()
            return
        try:
            self._stop_idle_checker()
        except Exception:
            with self._lock:
                self._shutdown_called = False
            raise
        with self._lock:
            sandboxes = list(self._sandboxes.values()) + [entry for entry, _ in self._warm_pool.values()]
            self._sandboxes.clear()
            self._warm_pool.clear()
            self._thread_sandboxes.clear()
            self._acquire_serializer.close()
        for sandbox in sandboxes:
            self._destroy_quietly(sandbox, context="shutdown")
        self._retry_shutdown_deletions()


__all__ = ["OpenSandboxProvider"]
