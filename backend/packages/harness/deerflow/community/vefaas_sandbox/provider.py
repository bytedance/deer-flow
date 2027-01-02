"""``VeFaaSSandboxProvider`` — DeerFlow :class:`SandboxProvider` for BytePlus veFaaS Cloud Sandbox.

Runs each DeerFlow thread sandbox as a managed BytePlus Function Service
(veFaaS) Cloud Sandbox instance running the All-in-One Sandbox image. The
control plane calls the BytePlus veFaaS OpenAPI (``Version=2024-06-06``) with
SigV4 authentication, while the data plane reuses :class:`AioSandbox` over the
sandbox application's unified access domain (routing to each instance via
``X-Faas-Instance-Name``) or an instance URL template.
"""

from __future__ import annotations

import atexit
import datetime
import io
import json
import logging
import math
import os
import posixpath
import shlex
import signal
import stat
import tarfile
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

import requests

from deerflow.config import get_app_config
from deerflow.sandbox.acquire_serialization import AcquireSerializer, AcquireSerializerClosed
from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.ownership import (
    OwnershipBackendError,
    RenewOutcome,
    SandboxOwnershipStore,
    generate_owner_id,
    make_sandbox_ownership_store,
    resolve_ownership_config,
)
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.sandbox_provider import SandboxProvider, _sandbox_config_already_validated_for, host_owns_sandbox_shutdown
from deerflow.sandbox.warm_pool import WarmPoolLifecycleMixin
from deerflow.utils.provider_credentials import redact_secret, resolve_api_key

from ..aio_sandbox.aio_sandbox import AioSandbox
from ..aio_sandbox.backend import sandbox_http_trust_env, wait_for_sandbox_ready
from .client import (
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_VEFAAS_REGION,
    VeFaaSApiError,
    VeFaaSClient,
    VeFaaSPrecacheTicket,
    VeFaaSSandboxNotFoundError,
    VeFaaSSandboxRecord,
    VeFaaSSnapshotNotFoundError,
    VeFaaSSnapshotRecord,
    validate_endpoint_url,
)

if TYPE_CHECKING:
    from deerflow.skills.projection import SkillProjectionPaths

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MINUTES = 60
MIN_TIMEOUT_MINUTES = 3
MAX_TIMEOUT_MINUTES = 1440
MIN_CPU_MILLI = 250
MAX_CPU_MILLI = 16000
MIN_MEMORY_MB = 512
MAX_MEMORY_MB = 131072
DEFAULT_READY_TIMEOUT = 60.0
DEFAULT_COMMAND_TIMEOUT = 600.0
DEFAULT_SNAPSHOT_TYPE = "disk"
VALID_SNAPSHOT_TYPES = frozenset({"disk", "full"})
MIN_SNAPSHOT_RETENTION_DAYS = 1
MAX_SNAPSHOT_RETENTION_DAYS = 365
DEFAULT_SNAPSHOT_TIMEOUT = 120.0
DEFAULT_MAX_SNAPSHOTS_PER_SANDBOX = 3
MAX_SNAPSHOTS_PER_SANDBOX_LIMIT = 100
DEFAULT_PRECACHE_TIMEOUT = 300.0
DEFAULT_SANDBOX_ACCESS_HEADER = "Authorization"
INSTANCE_ROUTING_HEADER = "X-Faas-Instance-Name"
USER_DATA_ROOT = "/mnt/user-data"
WORKSPACE_ROOT = f"{USER_DATA_ROOT}/workspace"
OUTPUTS_ROOT = f"{USER_DATA_ROOT}/outputs"
SKILL_CATEGORIES = ("public", "custom", "legacy", "integrations")
META_KEY_PROVIDER = "deer_flow_provider"
META_KEY_SANDBOX_ID = "deer_flow_sandbox_id"
META_VAL_PROVIDER = "vefaas_sandbox"

_PROTECTED_ROOTS = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/usr",
    "/var",
)
_WINDOWS_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"})
_BOOTSTRAP_OK_MARKER = "DEERFLOW_VEFAAS_BOOTSTRAP_OK"
# Use a split printf format so PTY echo of the command string cannot satisfy the marker check,
# and run in a subshell with ``set +e`` outside so persistent shell state is never poisoned.
_BOOTSTRAP_COMMAND = "set +e; ( mkdir -p -- /mnt/user-data/workspace /mnt/user-data/uploads /mnt/user-data/outputs && printf 'DEERFLOW_VEFAAS_%s\\n' 'BOOTSTRAP_OK' )"
_SYNC_LIST_BEGIN_MARKER = "DEERFLOW_VEFAAS_SYNC_LIST_BEGIN"
_SYNC_LIST_OK_MARKER = "DEERFLOW_VEFAAS_SYNC_LIST_OK"
_SYNC_MODES_BEGIN_MARKER = "DEERFLOW_VEFAAS_SYNC_MODES_BEGIN"
_SYNC_MODES_OK_MARKER = "DEERFLOW_VEFAAS_SYNC_MODES_OK"
_INIT_MARKER_PATH = "/tmp/.deerflow-vefaas-initialized"
_ADOPT_INIT_WAIT_SECONDS = 10.0
_ADOPT_INIT_POLL_INTERVAL_SECONDS = 0.2
_REMOTE_INIT_LOCKS_GUARD = threading.Lock()
_REMOTE_INIT_LOCKS: dict[tuple[str, str, str], tuple[threading.RLock, int]] = {}
_MAX_UPLOAD_FILES = 5000
_MAX_UPLOAD_BYTES = 64 * 1024 * 1024
_MAX_SYNC_FILES = 2000
_MAX_SYNC_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_SYNC_LISTING_BYTES = 512 * 1024
_SYNC_DEADLINE_SECONDS = 120.0
_POLL_STATUS_INTERVAL_SECONDS = 1.0
_FAST_READY_BACKOFF_SECONDS = (0.08, 0.15, 0.3, 0.5)
DEFAULT_LIFECYCLE = "thread"
VALID_LIFECYCLES = frozenset({"thread", "request"})
_QUARANTINE_STATE_VERSION = 1

VEFAAS_EXTRA_CONFIG_KEYS = frozenset(
    {
        "vefaas",
        "region",
        "endpoint",
        "function_id",
        "sandbox_base_url",
        "access_key",
        "secret_key",
        "session_token",
        "access_key_env",
        "secret_key_env",
        "session_token_env",
        "sandbox_access_token",
        "sandbox_access_header",
        "cpu_milli",
        "memory_mb",
        "timeout_minutes",
        "ready_timeout",
        "request_timeout",
        "allow_insecure_http",
        "tos_mount",
        "metadata",
        "snapshot_id",
        "pause_on_idle",
        "auto_pause",
        "snapshot_on_idle",
        "snapshot_type",
        "snapshot_retention_days",
        "snapshot_timeout",
        "max_snapshots_per_sandbox",
        "precache_images",
        "precache_on_startup",
        "command",
        "lifecycle",
        "sync_workspace_on_release",
        "quarantine_state_path",
    }
)
_TOS_MOUNT_KEYS = frozenset({"enabled", "bucket", "prefix", "local_mount_path", "read_only", "endpoint"})
_DISCOVER_TRANSITION_STATUSES = frozenset({"pausing", "resuming", "snapshotting"})


class VeFaaSWriterFencedError(RuntimeError):
    """Raised when a sandbox scope is fenced pending authoritative absence proof."""

    def __init__(
        self,
        message: str,
        *,
        sandbox_id: str,
        remote_ids: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.sandbox_id = sandbox_id
        self.remote_ids = remote_ids


class _VeFaaSShutdownIncompleteError(RuntimeError):
    """Raised when shutdown leaves unconfirmed teardowns or running workers."""


class _VeFaaSSnapshotSettledFailureError(RuntimeError):
    """Raised when the control plane confirms a snapshot failed or disappeared."""


class _PeerTeardownError(RuntimeError):
    """Raised when a peer holds a destructive teardown lease for a sandbox."""


@dataclass
class _TrackedVeFaaSSandbox:
    """In-memory handle pairing a DeerFlow logical ID with its remote veFaaS instance."""

    sandbox_id: str
    remote_sandbox_id: str
    sandbox: AioSandbox
    thread_id: str | None
    user_id: str | None
    workspace_restore_complete: bool = True


@dataclass(frozen=True)
class _PendingRollback:
    """Failed provisioning generation retained for retryable teardown and shutdown."""

    sandbox_id: str
    remote_sandbox_id: str
    release_ownership: bool


@dataclass
class _UploadBudget:
    """Aggregate file-count and byte ceiling for one tar upload pass."""

    max_files: int
    max_bytes: int
    files: int = 0
    bytes: int = 0

    def admit(self, size: int) -> bool:
        if self.files + 1 > self.max_files or self.bytes + size > self.max_bytes:
            return False
        self.files += 1
        self.bytes += size
        return True


def _validate_skills_root(container_path: str) -> str:
    """Validate that the managed skills root is an isolated, non-system absolute path."""
    raw = (container_path or "").rstrip("/")
    normalized = posixpath.normpath(raw) if raw else ""
    if not normalized.startswith("/") or normalized == "/" or normalized != raw:
        raise ValueError(f"skills.container_path {container_path!r} is not a safe veFaaS skills root: use a normalized absolute path such as /mnt/skills")
    if normalized in {"/home", "/mnt", "/tmp"} or any(normalized == root or normalized.startswith(f"{root}/") for root in _PROTECTED_ROOTS):
        raise ValueError(f"skills.container_path {container_path!r} is not a safe veFaaS skills root: it is a system directory")
    if normalized == USER_DATA_ROOT or normalized.startswith(f"{USER_DATA_ROOT}/") or USER_DATA_ROOT.startswith(f"{normalized}/"):
        raise ValueError(f"skills.container_path {container_path!r} must not overlap {USER_DATA_ROOT}")
    return normalized


def _validate_sandbox_url_template(raw_url: str, *, allow_insecure_http: bool) -> str:
    """Validate a unified sandbox URL or a ``{sandbox_id}`` URL template."""
    trimmed = raw_url.strip().rstrip("/")
    if not trimmed:
        raise ValueError("sandbox.sandbox_base_url must not be empty")
    probe = trimmed.replace("{sandbox_id}", "sandbox-placeholder")
    validate_endpoint_url(probe, allow_insecure_http=allow_insecure_http)
    return trimmed


def _sanitize_tos_prefix(raw_prefix: str) -> str:
    """Normalize a TOS bucket prefix while rejecting path traversal."""
    cleaned = raw_prefix.strip().strip("/")
    if not cleaned:
        return ""
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} or "\\" in part for part in parts):
        raise ValueError(f"sandbox.tos_mount.prefix {raw_prefix!r} contains invalid path segments")
    return "/".join(parts)


def _is_uncertain_create_error(exc: Exception) -> bool:
    """Return True when a CreateSandbox failure left remote state unknown."""
    if isinstance(exc, VeFaaSSnapshotNotFoundError):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    if isinstance(exc, VeFaaSApiError):
        status = exc.status_code
        # Transport errors (status is None), malformed/unreadable 2xx-3xx replies that
        # cannot establish the remote SandboxId (status < 400), request timeouts (408),
        # and 5xx responses all leave remote creation state uncertain.
        if status is None or status < 400 or status == 408 or status >= 500:
            return True
    return False


def _poll_sandbox_ready_backoff(
    sandbox_url: str,
    timeout: float,
    *,
    headers: Mapping[str, str] | None = None,
    intervals: Sequence[float] = _FAST_READY_BACKOFF_SECONDS,
) -> bool:
    """Poll ``/v1/sandbox`` with bounded exponential backoff for fast per-run cold starts."""
    schedule = tuple(intervals) or _FAST_READY_BACKOFF_SECONDS
    deadline = time.monotonic() + timeout
    attempt = 0
    with requests.Session() as session:
        session.trust_env = sandbox_http_trust_env(sandbox_url)
        if headers:
            session.headers.update(headers)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                response = session.get(f"{sandbox_url}/v1/sandbox", timeout=min(5.0, remaining))
                if response.status_code == 200:
                    return True
            except requests.exceptions.RequestException as exc:
                # Transient connection failures are expected while the sandbox HTTP server boots.
                logger.debug("veFaaS sandbox readiness probe failed (%s)", type(exc).__name__)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            delay = schedule[min(attempt, len(schedule) - 1)]
            attempt += 1
            time.sleep(min(delay, remaining))


def _snapshot_sort_key(record: VeFaaSSnapshotRecord) -> tuple[int, float, str, str]:
    """Order snapshots newest-first by UTC creation timestamp with deterministic ID tie-break."""
    raw = record.created_at.strip()
    if raw:
        try:
            parsed = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.UTC)
            return (1, parsed.timestamp(), raw, record.id)
        except ValueError:
            return (0, 0.0, raw, record.id)
    return (0, 0.0, "", record.id)


class VeFaaSSandboxProvider(WarmPoolLifecycleMixin[_TrackedVeFaaSSandbox], SandboxProvider):
    """Manage BytePlus veFaaS Cloud Sandbox instances reusing :class:`AioSandbox`."""

    uses_thread_data_mounts = False
    needs_upload_permission_adjustment = True
    supports_agent_skill_isolation = True
    supports_lazy_agent_skill_isolation = False
    _idle_checker_thread_name = "vefaas-sandbox-idle-reaper"
    _snapshot_watch_interval = _POLL_STATUS_INTERVAL_SECONDS

    def __init__(self, *, client: VeFaaSClient | None = None) -> None:
        self._lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._quarantine_file_lock = threading.Lock()
        self._sandboxes: dict[str, _TrackedVeFaaSSandbox] = {}
        self._thread_sandboxes: dict[tuple[str, str], str] = {}
        self._warm_pool: dict[str, tuple[_TrackedVeFaaSSandbox, float]] = {}
        self._quarantined_remote_ids: dict[str, set[str]] = {}
        self._unsynced_remote_ids: dict[str, set[str]] = {}
        self._quarantined_scopes: set[str] = set()
        self._pending_sync_releases: dict[str, _TrackedVeFaaSSandbox] = {}
        self._pending_destroys: dict[str, _TrackedVeFaaSSandbox] = {}
        self._pending_rollbacks: dict[str, _PendingRollback] = {}
        self._destroying_remote_ids: set[str] = set()
        self._mirroring_output_ids: set[str] = set()
        self._snapshotting_remote_ids: dict[str, int] = {}
        self._remote_snapshot_fences: dict[str, int] = {}
        self._snapshot_fence_locks: dict[str, tuple[threading.Lock, int]] = {}
        self._snapshot_watchers: set[threading.Thread] = set()
        self._snapshot_metadata_filter_supported = True
        self._snapshot_status_filter_supported = True
        # Same-process exclusion against warm-pool reaping and stale lease renewals:
        # - _local_teardown: refcount of teardowns currently active in this process
        # - _acquire_inflight: refcount of acquires currently publishing ownership
        # - _acquire_epoch: monotonic generation bumped whenever this process publishes an acquire
        # - _acquires: total in-flight acquire() calls gated by shutdown()
        self._local_teardown: dict[str, int] = {}
        self._acquire_inflight: dict[str, int] = {}
        self._acquire_epoch: dict[str, int] = {}
        self._acquire_epoch_counter = 0
        self._acquires = 0
        self._acquire_serializer: AcquireSerializer[str] = AcquireSerializer(thread_name_prefix="vefaas-sandbox-acquire-wait")
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread: threading.Thread | None = None
        self._renewal_stop = threading.Event()
        self._renewal_thread: threading.Thread | None = None
        self._precache_stop = threading.Event()
        self._precache_thread: threading.Thread | None = None
        self._shutdown_called = False
        self._shutdown_complete = False
        self._accepting = True
        self._owner_id = generate_owner_id()
        self._client_override = client
        self._client: VeFaaSClient | None = client
        self._config = self._load_config()
        self._load_quarantine_state()

        self._ownership_config = resolve_ownership_config(
            self._config.get("ownership"),
            stream_bridge=self._config.get("stream_bridge"),
        )
        self._ownership: SandboxOwnershipStore = make_sandbox_ownership_store(
            self._ownership_config,
            owner_id=self._owner_id,
        )

        atexit.register(self._shutdown_at_exit)
        self._register_signal_handlers()
        self._start_idle_checker()
        self._start_renewal_thread()
        self._start_precache_thread()

    # ── Config ───────────────────────────────────────────────────────────

    @staticmethod
    def _bounded_int(name: str, value: Any, *, minimum: int, maximum: int, default: int | None = None) -> int | None:
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"sandbox.{name} must be an integer")
        if value < minimum or value > maximum:
            raise ValueError(f"sandbox.{name} must be between {minimum} and {maximum}")
        return value

    @staticmethod
    def _positive_float(name: str, value: Any, default: float) -> float:
        if value is not None and isinstance(value, bool):
            raise ValueError(f"sandbox.{name} must be a positive number")
        try:
            resolved = float(default if value is None else value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"sandbox.{name} must be a positive number") from exc
        if not math.isfinite(resolved) or resolved <= 0:
            raise ValueError(f"sandbox.{name} must be a positive number")
        return resolved

    @staticmethod
    def _bool_option(name: str, value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        if not isinstance(value, bool):
            raise ValueError(f"sandbox.{name} must be true or false")
        return value

    @staticmethod
    def _validate_snapshot_type(value: Any, *, default: str = DEFAULT_SNAPSHOT_TYPE) -> str:
        if value is None:
            return default
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"sandbox.snapshot_type must be one of: {', '.join(sorted(VALID_SNAPSHOT_TYPES))}")
        normalized = value.strip().lower()
        if normalized not in VALID_SNAPSHOT_TYPES:
            raise ValueError(f"sandbox.snapshot_type must be one of: {', '.join(sorted(VALID_SNAPSHOT_TYPES))}")
        return normalized

    @staticmethod
    def _validate_precache_images(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise ValueError("sandbox.precache_images must be a list of non-empty image URLs")
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("sandbox.precache_images must contain only non-empty strings")
            url = item.strip()
            if url not in seen:
                seen.add(url)
                cleaned.append(url)
        return cleaned

    def _load_config(self) -> dict[str, Any]:
        app_config = get_app_config()
        sandbox_config = app_config.sandbox
        model_extra = dict(getattr(sandbox_config, "model_extra", None) or {})
        unknown_top = sorted(set(model_extra) - VEFAAS_EXTRA_CONFIG_KEYS)
        # Unified startup validation already warned on top-level unknown keys,
        # including during an in-flight unbound cold start. Suppress only for
        # the exact validated startup config or its construction snapshot, so a
        # different hot-reloaded sandbox.* config still reports unknown keys.
        if unknown_top and not _sandbox_config_already_validated_for("vefaas", sandbox_config):
            logger.warning("VeFaaSSandboxProvider: unknown sandbox config fields: %s", ", ".join(unknown_top))

        nested = model_extra.get("vefaas")
        if nested is not None and not isinstance(nested, Mapping):
            raise ValueError("sandbox.vefaas must be a mapping")
        nested_map = dict(nested or {})
        unknown_nested = sorted(set(nested_map) - (VEFAAS_EXTRA_CONFIG_KEYS - {"vefaas"}))
        if unknown_nested:
            logger.warning("VeFaaSSandboxProvider: unknown sandbox.vefaas config fields: %s", ", ".join(unknown_nested))

        def opt(name: str, default: Any = None) -> Any:
            if name in nested_map and nested_map[name] is not None:
                return nested_map[name]
            val = getattr(sandbox_config, name, None)
            return default if val is None else val

        allow_insecure_http = self._bool_option("allow_insecure_http", opt("allow_insecure_http"), default=False)
        region = str(opt("region") or os.environ.get("BYTEPLUS_REGION") or os.environ.get("VOLC_REGION") or os.environ.get("VOLCENGINE_REGION") or DEFAULT_VEFAAS_REGION).strip()
        if not region:
            raise ValueError("sandbox.region must not be empty")

        raw_ak_env = opt("access_key_env")
        raw_sk_env = opt("secret_key_env")
        raw_st_env = opt("session_token_env")
        ak_env = str(raw_ak_env or "BYTEPLUS_ACCESS_KEY_ID").strip()
        sk_env = str(raw_sk_env or "BYTEPLUS_SECRET_ACCESS_KEY").strip()
        st_env = str(raw_st_env or "BYTEPLUS_SESSION_TOKEN").strip()

        bp_ak = resolve_api_key(os.environ.get(ak_env))
        bp_sk = resolve_api_key(os.environ.get(sk_env))
        volc_ak = None if raw_ak_env else (resolve_api_key(os.environ.get("VOLC_ACCESSKEY")) or resolve_api_key(os.environ.get("VOLCENGINE_ACCESS_KEY")))
        volc_sk = None if raw_sk_env else (resolve_api_key(os.environ.get("VOLC_SECRETKEY")) or resolve_api_key(os.environ.get("VOLCENGINE_SECRET_KEY")))

        access_key = resolve_api_key(opt("access_key")) or bp_ak or volc_ak
        secret_key = resolve_api_key(opt("secret_key")) or bp_sk or volc_sk
        session_token = (
            resolve_api_key(opt("session_token")) or resolve_api_key(os.environ.get(st_env)) or (None if raw_st_env else (resolve_api_key(os.environ.get("VOLC_SESSION_TOKEN")) or resolve_api_key(os.environ.get("VOLCENGINE_SESSION_TOKEN"))))
        )

        using_volc_env = bool((volc_ak or volc_sk) and not (bp_ak or bp_sk))
        default_endpoint = "https://open.volcengineapi.com" if (region.lower().startswith("cn-") or using_volc_env) else f"https://vefaas.{region}.byteplusapi.com"
        raw_endpoint = str(opt("endpoint") or os.environ.get("BYTEPLUS_VEFAAS_ENDPOINT") or os.environ.get("VOLC_VEFAAS_ENDPOINT") or os.environ.get("VOLCENGINE_VEFAAS_ENDPOINT") or default_endpoint).strip()
        endpoint = validate_endpoint_url(raw_endpoint, allow_insecure_http=allow_insecure_http)

        function_id = str(opt("function_id") or os.environ.get("BYTEPLUS_VEFAAS_SANDBOX_APP_ID") or os.environ.get("VOLC_VEFAAS_SANDBOX_APP_ID") or os.environ.get("VEFAAS_FUNCTION_ID") or "").strip()
        raw_sandbox_base_url = str(opt("sandbox_base_url") or os.environ.get("BYTEPLUS_VEFAAS_SANDBOX_BASE_URL") or os.environ.get("VOLC_VEFAAS_SANDBOX_BASE_URL") or os.environ.get("VEFAAS_SANDBOX_BASE_URL") or "").strip()
        sandbox_base_url = _validate_sandbox_url_template(raw_sandbox_base_url, allow_insecure_http=allow_insecure_http) if raw_sandbox_base_url else ""

        sandbox_access_token = (
            resolve_api_key(opt("sandbox_access_token"))
            or resolve_api_key(os.environ.get("BYTEPLUS_VEFAAS_SANDBOX_ACCESS_TOKEN"))
            or resolve_api_key(os.environ.get("VOLC_VEFAAS_SANDBOX_ACCESS_TOKEN"))
            or resolve_api_key(os.environ.get("VEFAAS_SANDBOX_ACCESS_TOKEN"))
        )
        sandbox_access_header = str(opt("sandbox_access_header") or DEFAULT_SANDBOX_ACCESS_HEADER).strip()
        if not sandbox_access_header:
            raise ValueError("sandbox.sandbox_access_header must not be empty")

        cpu_milli = self._bounded_int("cpu_milli", opt("cpu_milli"), minimum=MIN_CPU_MILLI, maximum=MAX_CPU_MILLI)
        memory_mb = self._bounded_int("memory_mb", opt("memory_mb"), minimum=MIN_MEMORY_MB, maximum=MAX_MEMORY_MB)
        timeout_minutes = self._bounded_int(
            "timeout_minutes",
            opt("timeout_minutes"),
            minimum=MIN_TIMEOUT_MINUTES,
            maximum=MAX_TIMEOUT_MINUTES,
            default=DEFAULT_TIMEOUT_MINUTES,
        )
        assert timeout_minutes is not None

        raw_metadata = opt("metadata") or {}
        if not isinstance(raw_metadata, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_metadata.items()):
            raise ValueError("sandbox.metadata must map strings to strings")

        tos_mount_cfg = self._parse_tos_mount(opt("tos_mount"), allow_insecure_http=allow_insecure_http)

        raw_snapshot_id = opt("snapshot_id")
        if raw_snapshot_id is None:
            snapshot_id = None
        elif isinstance(raw_snapshot_id, str) and raw_snapshot_id.strip():
            snapshot_id = raw_snapshot_id.strip()
        else:
            raise ValueError("sandbox.snapshot_id must be a non-empty string")

        pause_on_idle = self._bool_option("pause_on_idle", opt("pause_on_idle"), default=False)
        auto_pause = self._bool_option("auto_pause", opt("auto_pause"), default=False)
        snapshot_on_idle = self._bool_option("snapshot_on_idle", opt("snapshot_on_idle"), default=False)
        snapshot_type = self._validate_snapshot_type(opt("snapshot_type"))
        snapshot_retention_days = self._bounded_int(
            "snapshot_retention_days",
            opt("snapshot_retention_days"),
            minimum=MIN_SNAPSHOT_RETENTION_DAYS,
            maximum=MAX_SNAPSHOT_RETENTION_DAYS,
        )
        snapshot_timeout = self._positive_float("snapshot_timeout", opt("snapshot_timeout"), DEFAULT_SNAPSHOT_TIMEOUT)
        max_snapshots_per_sandbox = self._bounded_int(
            "max_snapshots_per_sandbox",
            opt("max_snapshots_per_sandbox"),
            minimum=1,
            maximum=MAX_SNAPSHOTS_PER_SANDBOX_LIMIT,
            default=DEFAULT_MAX_SNAPSHOTS_PER_SANDBOX,
        )
        assert max_snapshots_per_sandbox is not None
        precache_images = self._validate_precache_images(opt("precache_images"))
        precache_on_startup = self._bool_option("precache_on_startup", opt("precache_on_startup"), default=False)

        raw_lifecycle = opt("lifecycle")
        if raw_lifecycle is None:
            lifecycle = DEFAULT_LIFECYCLE
        elif isinstance(raw_lifecycle, str) and raw_lifecycle.strip().lower() in VALID_LIFECYCLES:
            lifecycle = raw_lifecycle.strip().lower()
        else:
            raise ValueError(f"sandbox.lifecycle must be one of: {', '.join(sorted(VALID_LIFECYCLES))}")
        if lifecycle == "request" and pause_on_idle:
            logger.warning("VeFaaSSandboxProvider: pause_on_idle is ignored when lifecycle='request'")

        raw_sync_workspace = opt("sync_workspace_on_release")
        sync_workspace_on_release = self._bool_option("sync_workspace_on_release", raw_sync_workspace, default=(lifecycle == "request"))

        raw_quarantine_path = opt("quarantine_state_path")
        if raw_quarantine_path is None:
            quarantine_state_path: Path | None = None
        elif isinstance(raw_quarantine_path, str) and raw_quarantine_path.strip():
            quarantine_state_path = Path(raw_quarantine_path.strip())
        else:
            raise ValueError("sandbox.quarantine_state_path must be a non-empty path string")

        environment = dict(getattr(sandbox_config, "environment", None) or {})
        _validate_extra_env(environment)

        replicas = getattr(sandbox_config, "replicas", None)
        idle_timeout = getattr(sandbox_config, "idle_timeout", None)
        command_timeout = self._positive_float(
            "bash_command_timeout",
            getattr(sandbox_config, "bash_command_timeout", None),
            DEFAULT_COMMAND_TIMEOUT,
        )

        raw_command = opt("command")
        if raw_command is None:
            command = None
        elif isinstance(raw_command, str) and raw_command.strip():
            command = raw_command.strip()
        else:
            raise ValueError("sandbox.command must be a non-empty string")

        image = getattr(sandbox_config, "image", None)
        port = getattr(sandbox_config, "port", None)
        if (command or image) and port is None:
            raise ValueError("sandbox.port is required when sandbox.vefaas.command or sandbox.image is set (veFaaS CreateSandbox requires InstanceImageInfo.Port whenever InstanceImageInfo is supplied)")

        return {
            "region": region,
            "endpoint": endpoint,
            "function_id": function_id,
            "sandbox_base_url": sandbox_base_url,
            "access_key": access_key,
            "secret_key": secret_key,
            "session_token": session_token,
            "sandbox_access_token": sandbox_access_token,
            "sandbox_access_header": sandbox_access_header,
            "cpu_milli": cpu_milli,
            "memory_mb": memory_mb,
            "timeout_minutes": timeout_minutes,
            "ready_timeout": self._positive_float("ready_timeout", opt("ready_timeout"), DEFAULT_READY_TIMEOUT),
            "request_timeout": self._positive_float("request_timeout", opt("request_timeout"), DEFAULT_REQUEST_TIMEOUT),
            "allow_insecure_http": allow_insecure_http,
            "image": image,
            "port": port,
            "command": command,
            "tos_mount": tos_mount_cfg,
            "metadata": dict(raw_metadata),
            "snapshot_id": snapshot_id,
            "pause_on_idle": pause_on_idle,
            "auto_pause": auto_pause,
            "snapshot_on_idle": snapshot_on_idle,
            "snapshot_type": snapshot_type,
            "snapshot_retention_days": snapshot_retention_days,
            "snapshot_timeout": snapshot_timeout,
            "max_snapshots_per_sandbox": max_snapshots_per_sandbox,
            "precache_images": precache_images,
            "precache_on_startup": precache_on_startup,
            "lifecycle": lifecycle,
            "sync_workspace_on_release": sync_workspace_on_release,
            "quarantine_state_path": quarantine_state_path,
            "environment": environment,
            "skills_container_path": _validate_skills_root(app_config.skills.container_path),
            "replicas": replicas if replicas is not None else self.DEFAULT_REPLICAS,
            "idle_timeout": idle_timeout if idle_timeout is not None else self.DEFAULT_IDLE_TIMEOUT,
            "command_timeout": command_timeout,
            "ownership": getattr(sandbox_config, "ownership", None),
            "stream_bridge": getattr(app_config, "stream_bridge", None),
        }

    def _parse_tos_mount(self, raw: Any, *, allow_insecure_http: bool) -> dict[str, Any] | None:
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise ValueError("sandbox.tos_mount must be a mapping")
        unknown = sorted(set(raw) - _TOS_MOUNT_KEYS)
        if unknown:
            logger.warning("VeFaaSSandboxProvider: unknown sandbox.tos_mount fields: %s", ", ".join(unknown))
        enabled = self._bool_option("tos_mount.enabled", raw.get("enabled"), default=False)
        if not enabled:
            return None
        bucket = str(raw.get("bucket") or "").strip()
        if not bucket:
            raise ValueError("sandbox.tos_mount.bucket is required when tos_mount.enabled is true")
        prefix = _sanitize_tos_prefix(str(raw.get("prefix") or ""))
        local_mount_path = posixpath.normpath(str(raw.get("local_mount_path") or USER_DATA_ROOT).strip())
        if not local_mount_path.startswith("/") or local_mount_path == "/":
            raise ValueError("sandbox.tos_mount.local_mount_path must be a non-root absolute path")
        read_only = self._bool_option("tos_mount.read_only", raw.get("read_only"), default=False)
        tos_endpoint = raw.get("endpoint")
        validated_endpoint = validate_endpoint_url(str(tos_endpoint), allow_insecure_http=allow_insecure_http) if tos_endpoint else None
        return {
            "enabled": True,
            "bucket": bucket,
            "prefix": prefix,
            "local_mount_path": local_mount_path,
            "read_only": read_only,
            "endpoint": validated_endpoint,
        }

    def _get_client(self) -> VeFaaSClient:
        with self._lock:
            if self._client is not None:
                return self._client
        access_key = self._config["access_key"]
        secret_key = self._config["secret_key"]
        if not access_key or not secret_key:
            raise ValueError("VeFaaSSandboxProvider requires BytePlus credentials: set sandbox.access_key / sandbox.secret_key or BYTEPLUS_ACCESS_KEY_ID / BYTEPLUS_SECRET_ACCESS_KEY")
        client = VeFaaSClient(
            endpoint=self._config["endpoint"],
            region=self._config["region"],
            access_key=access_key,
            secret_key=secret_key,
            session_token=self._config["session_token"],
            timeout=self._config["request_timeout"],
            allow_insecure_http=self._config["allow_insecure_http"],
        )
        with self._lock:
            if self._client is None:
                self._client = client
                return client
            existing = self._client
        client.close()
        return existing

    def _require_provisioning_settings(self) -> tuple[str, str]:
        function_id = self._config["function_id"]
        sandbox_base_url = self._config["sandbox_base_url"]
        if not function_id:
            raise ValueError("VeFaaSSandboxProvider requires sandbox.function_id (or BYTEPLUS_VEFAAS_SANDBOX_APP_ID)")
        if not sandbox_base_url:
            raise ValueError("VeFaaSSandboxProvider requires sandbox.sandbox_base_url (or BYTEPLUS_VEFAAS_SANDBOX_BASE_URL)")
        return function_id, sandbox_base_url

    # ── Identity & data-plane construction ───────────────────────────────

    @staticmethod
    def _sandbox_id(thread_id: str, user_id: str | None) -> str:
        return derive_sandbox_scope_token(user_id=user_id or "", thread_id=thread_id)

    @staticmethod
    def _thread_key(thread_id: str, user_id: str | None) -> tuple[str, str]:
        return (user_id or "", thread_id)

    def _resolve_data_plane(self, remote_sandbox_id: str) -> tuple[str, dict[str, str]]:
        """Build the data-plane URL and ephemeral headers for one veFaaS instance."""
        _, template = self._require_provisioning_settings()
        headers: dict[str, str] = {}
        if "{sandbox_id}" in template:
            url = template.replace("{sandbox_id}", remote_sandbox_id)
        else:
            url = template
            headers[INSTANCE_ROUTING_HEADER] = remote_sandbox_id

        token = self._config["sandbox_access_token"]
        if token:
            header_name = self._config["sandbox_access_header"]
            if header_name.lower() == "authorization" and " " not in token:
                headers[header_name] = f"Bearer {token}"
            else:
                headers[header_name] = token
        return url, headers

    def _build_aio_sandbox(self, sandbox_id: str, remote_sandbox_id: str) -> AioSandbox:
        url, headers = self._resolve_data_plane(remote_sandbox_id)
        return AioSandbox(
            id=sandbox_id,
            base_url=url,
            request_headers=headers or None,
            default_command_timeout=self._config["command_timeout"],
            lark_cli_broker=False,
        )

    def _build_tos_mount_config(self, sandbox_id: str) -> dict[str, Any] | None:
        tos_cfg = self._config["tos_mount"]
        if not tos_cfg:
            return None
        prefix = tos_cfg["prefix"]
        bucket_path = f"/{prefix}/{sandbox_id}" if prefix else f"/{sandbox_id}"
        mount_point: dict[str, Any] = {
            "BucketName": tos_cfg["bucket"],
            "BucketPath": bucket_path,
            "LocalMountPath": tos_cfg["local_mount_path"],
            "ReadOnly": tos_cfg["read_only"],
        }
        if tos_cfg.get("endpoint"):
            mount_point["Endpoint"] = tos_cfg["endpoint"]
        return {
            "Enable": True,
            "TosMountPoints": [mount_point],
        }

    def _uses_tos_for_user_data(self) -> bool:
        tos_cfg = self._config["tos_mount"]
        return bool(tos_cfg and tos_cfg["local_mount_path"] == USER_DATA_ROOT)

    # ── Non-blocking lookups (event-loop hot path) ───────────────────────

    def get(self, sandbox_id: str) -> Sandbox | None:
        """Return an active sandbox purely from process memory (never blocks)."""
        with self._lock:
            tracked = self._sandboxes.get(sandbox_id)
            return tracked.sandbox if tracked is not None else None

    def get_scoped(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
    ) -> Sandbox | None:
        """Return an active sandbox only when it matches ``(user_id, thread_id)``."""
        expected_id = self._sandbox_id(thread_id, user_id)
        if sandbox_id != expected_id:
            return None
        with self._lock:
            tracked = self._sandboxes.get(sandbox_id)
            if tracked is None:
                return None
            if (tracked.user_id or "") != (user_id or "") or tracked.thread_id != thread_id:
                return None
            return tracked.sandbox

    # ── Warm pool & ownership maintenance ────────────────────────────────

    def _start_idle_checker(self) -> None:
        if self._config["lifecycle"] == "request" or self._config["idle_timeout"] <= 0:
            return
        super()._start_idle_checker()

    def _active_count_locked(self) -> int:
        return len(self._sandboxes) + len(self._pending_sync_releases) + len(self._pending_destroys)

    def _has_local_owned_generation_locked(self, sandbox_id: str) -> bool:
        """Return True if this worker still tracks a live or pending generation for ``sandbox_id``."""
        if sandbox_id in self._sandboxes or sandbox_id in self._warm_pool or sandbox_id in self._pending_sync_releases or sandbox_id in self._quarantined_scopes:
            return True
        if any(entry.sandbox_id == sandbox_id for entry in self._pending_destroys.values()):
            return True
        if any(rb.sandbox_id == sandbox_id and rb.release_ownership for rb in self._pending_rollbacks.values()):
            return True
        return False

    def _bump_acquire_epoch_locked(self, sandbox_id: str) -> int:
        self._acquire_epoch_counter += 1
        self._acquire_epoch[sandbox_id] = self._acquire_epoch_counter
        return self._acquire_epoch_counter

    @contextmanager
    def _acquiring(self) -> Iterator[None]:
        with self._lock:
            if not self._accepting or self._shutdown_called:
                raise RuntimeError("VeFaaSSandboxProvider has been shut down")
            self._acquires += 1
        try:
            yield
        finally:
            with self._lock:
                self._acquires -= 1

    @staticmethod
    def _is_sandbox_dirty(sandbox: AioSandbox) -> bool:
        # Read pending session creates before requires_container_recycle so a
        # pending -> ambiguous transition cannot slip into warm reuse, pause, or snapshot.
        return getattr(sandbox, "has_pending_session_creates", False) is True or getattr(sandbox, "requires_container_recycle", False) is True

    def _cleanup_idle_resources(self, idle_timeout: float) -> None:
        self._retry_pending_destroys()
        self._reap_expired_warm(idle_timeout)

    def _destroy_warm_entry(self, sandbox_id: str, entry: _TrackedVeFaaSSandbox, *, reason: str) -> bool:
        def still_reapable(sid: str = sandbox_id, expected: _TrackedVeFaaSSandbox = entry) -> bool:
            return self._warm_pool.get(sid, (None, 0.0))[0] is expected and sid not in self._sandboxes and sid not in self._acquire_inflight and expected.remote_sandbox_id not in self._snapshotting_remote_ids

        is_dirty = self._is_sandbox_dirty(entry.sandbox)
        want_pause = bool(self._config["pause_on_idle"]) and not is_dirty
        want_snapshot = bool(self._config["snapshot_on_idle"]) and not is_dirty
        if not want_pause and not want_snapshot:
            return self._destroy_tracked(
                entry,
                reason=f"warm_pool:{reason}",
                still_reapable=still_reapable,
                pop_warm=True,
            )
        return self._retire_warm_entry(
            entry,
            reason=f"warm_pool:{reason}",
            still_reapable=still_reapable,
            pause=want_pause,
            snapshot=want_snapshot,
        )

    def _evict_oldest_warm(self) -> str | None:
        """Evict the oldest eligible warm entry while keeping it fenced until teardown reserves it."""
        attempted: set[str] = set()
        while True:
            with self._lock:
                candidates = [
                    (sid, entry, ts)
                    for sid, (entry, ts) in self._warm_pool.items()
                    if sid not in attempted and sid not in self._local_teardown and sid not in self._acquire_inflight and sid not in self._sandboxes and entry.remote_sandbox_id not in self._snapshotting_remote_ids
                ]
                if not candidates:
                    return None
                sandbox_id, entry, _ = min(candidates, key=lambda item: item[2])
            attempted.add(sandbox_id)
            if self._destroy_warm_entry(sandbox_id, entry, reason="replica_enforcement"):
                return sandbox_id

    def _reap_expired_warm(self, idle_timeout: float | None = None) -> None:
        """Reap expired warm entries using per-sandbox local teardown reservations."""
        timeout = float(self._config.get("idle_timeout", self.DEFAULT_IDLE_TIMEOUT) if idle_timeout is None else idle_timeout)
        if timeout <= 0:
            return
        now = time.monotonic()
        with self._lock:
            expired = [
                (sandbox_id, entry)
                for sandbox_id, (entry, timestamp) in self._warm_pool.items()
                if now - timestamp > timeout and sandbox_id not in self._local_teardown and sandbox_id not in self._acquire_inflight and entry.remote_sandbox_id not in self._snapshotting_remote_ids
            ]
        for sandbox_id, entry in expired:
            self._destroy_warm_entry(sandbox_id, entry, reason="idle_timeout")

    def _start_renewal_thread(self) -> None:
        if not self._ownership.supports_cross_process:
            return
        if self._renewal_thread is not None and self._renewal_thread.is_alive():
            return
        self._renewal_stop.clear()
        self._renewal_thread = threading.Thread(
            target=self._renewal_loop,
            name="vefaas-sandbox-lease-renewer",
            daemon=True,
        )
        self._renewal_thread.start()

    def _stop_renewal_thread(self) -> None:
        self._renewal_stop.set()
        thread = self._renewal_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("veFaaS ownership renewal thread is still running after stop timeout")

    def _resolve_precache_urls(self, image_urls: Sequence[str] | None = None) -> list[str]:
        if image_urls is not None:
            return self._validate_precache_images(image_urls)
        configured = list(self._config["precache_images"])
        if configured:
            return configured
        image = self._config.get("image")
        if isinstance(image, str) and image.strip():
            return [image.strip()]
        return []

    def _start_precache_thread(self) -> None:
        if not self._config["precache_on_startup"]:
            return
        urls = self._resolve_precache_urls()
        if not urls:
            logger.debug("Skipping veFaaS startup image precache: no precache_images or image configured")
            return
        self._precache_stop.clear()
        self._precache_thread = threading.Thread(
            target=self._run_startup_precache,
            args=(urls,),
            name="vefaas-sandbox-image-precache",
            daemon=True,
        )
        self._precache_thread.start()

    def _stop_precache_thread(self) -> None:
        self._precache_stop.set()
        thread = self._precache_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("veFaaS image precache thread is still running after stop timeout")

    def _run_startup_precache(self, image_urls: list[str]) -> None:
        with self._lock:
            if self._precache_stop.is_set() or self._shutdown_called:
                return
        try:
            ticket_id = self._get_client().precache_sandbox_images(image_urls)
            logger.info("Submitted veFaaS startup image precache ticket %s for %d image(s)", ticket_id, len(image_urls))
        except Exception as exc:
            logger.warning("veFaaS startup image precache failed: %s", self._redact(exc))

    def _renewal_loop(self) -> None:
        interval = self._ownership_config.renewal_interval_seconds
        while not self._renewal_stop.wait(interval):
            try:
                self._renew_leases_once()
            except Exception:
                logger.exception("Error in veFaaS sandbox ownership renewal loop")

    def _renew_leases_once(self) -> None:
        with self._lock:
            is_req = self._config["lifecycle"] == "request"
            quarantined_scopes = sorted(self._quarantined_scopes)
            quarantined_scope_set = set(quarantined_scopes)
            tracked_ids = sorted(
                (set(self._sandboxes) | set(self._warm_pool) | set(self._pending_sync_releases) | {entry.sandbox_id for rid, entry in self._pending_destroys.items() if is_req or rid in self._snapshotting_remote_ids}) - quarantined_scope_set
            )
            fenced_remotes = sorted(self._remote_snapshot_fences)
        for remote_id in fenced_remotes:
            self._refresh_snapshot_fence(remote_id)
        for scope in quarantined_scopes:
            try:
                self._ownership.claim(scope, for_destroy=True)
            except OwnershipBackendError as exc:
                logger.warning("Failed to renew uncertain-create fence lease for veFaaS scope %s: %s", scope, exc)
        for sandbox_id in tracked_ids:
            with self._lock:
                if sandbox_id in self._local_teardown or sandbox_id in self._acquire_inflight:
                    continue
                epoch = self._acquire_epoch.get(sandbox_id, 0)
            try:
                outcome = self._ownership.renew(sandbox_id)
            except OwnershipBackendError as exc:
                logger.warning("Failed to renew ownership lease for veFaaS sandbox %s: %s", sandbox_id, exc)
                continue
            if outcome is RenewOutcome.RENEWED:
                continue
            if outcome is RenewOutcome.LAPSED:
                try:
                    reclaimed = self._ownership.claim(sandbox_id)
                except OwnershipBackendError as exc:
                    logger.warning("Failed to re-claim lapsed lease for veFaaS sandbox %s: %s", sandbox_id, exc)
                    continue
                if not reclaimed:
                    self._forget_lost_sandbox(sandbox_id, expected_epoch=epoch)
            elif outcome is RenewOutcome.LOST:
                self._forget_lost_sandbox(sandbox_id, expected_epoch=epoch)

    def _forget_lost_sandbox(self, sandbox_id: str, *, expected_epoch: int | None = None) -> None:
        """Stop tracking a sandbox whose ownership moved to a peer (never kill it)."""
        with self._lock:
            if sandbox_id in self._local_teardown:
                logger.debug("Not dropping veFaaS sandbox %s: this instance is tearing it down", sandbox_id)
                return
            if sandbox_id in self._acquire_inflight:
                logger.info("Not dropping veFaaS sandbox %s: an acquire is publishing ownership for it", sandbox_id)
                return
            if expected_epoch is not None and self._acquire_epoch.get(sandbox_id, 0) != expected_epoch:
                logger.info("Not dropping veFaaS sandbox %s: this instance re-acquired it after the lease check", sandbox_id)
                return
            active = self._sandboxes.pop(sandbox_id, None)
            warm = self._warm_pool.pop(sandbox_id, None)
            self._acquire_epoch.pop(sandbox_id, None)
            for key in [k for k, v in self._thread_sandboxes.items() if v == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
        tracked = active or (warm[0] if warm is not None else None)
        if tracked is not None:
            logger.info("Forgetting veFaaS sandbox %s after ownership moved to a peer", sandbox_id)
            tracked.sandbox.close()

    def _register_signal_handlers(self) -> None:
        if host_owns_sandbox_shutdown():
            return
        if threading.current_thread() is not threading.main_thread():
            return
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            prev = signal.getsignal(sig)

            def _handler(signum: int, frame: Any, _prev: Any = prev) -> None:
                try:
                    self.shutdown()
                except Exception:
                    logger.exception("veFaaS sandbox shutdown failed while handling signal %s; forwarding signal", signum)
                if callable(_prev):
                    _prev(signum, frame)
                elif _prev == signal.SIG_DFL:
                    signal.signal(signum, signal.SIG_DFL)
                    signal.raise_signal(signum)

            try:
                signal.signal(sig, _handler)
            except (OSError, ValueError):
                # Signal registration is unsupported outside the main thread or in restricted runtimes.
                logger.debug("Skipping %s handler registration for VeFaaSSandboxProvider", sig_name)

    # ── Acquisition ──────────────────────────────────────────────────────

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        with self._acquiring():
            if thread_id is None:
                sandbox_id = str(uuid.uuid4())[:8]
                with self._lock:
                    self._acquire_inflight[sandbox_id] = self._acquire_inflight.get(sandbox_id, 0) + 1
                try:
                    tracked = self._create_new_sandbox(sandbox_id, thread_id=None, user_id=user_id)
                    with self._lock:
                        if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                            self._pending_destroys[tracked.remote_sandbox_id] = tracked
                            rollback = True
                        else:
                            self._sandboxes[sandbox_id] = tracked
                            self._bump_acquire_epoch_locked(sandbox_id)
                            rollback = False
                finally:
                    with self._lock:
                        remaining = self._acquire_inflight.get(sandbox_id, 1) - 1
                        if remaining <= 0:
                            self._acquire_inflight.pop(sandbox_id, None)
                        else:
                            self._acquire_inflight[sandbox_id] = remaining
                if rollback:
                    self._destroy_tracked(tracked, reason="created_during_shutdown", require_pending=True)
                    raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")
                return sandbox_id

            key = self._thread_key(thread_id, user_id)
            sandbox_id = self._sandbox_id(thread_id, user_id)
            with self._acquire_serializer.hold(sandbox_id):
                return self._acquire_scope_locked(key, sandbox_id, thread_id=thread_id, user_id=user_id)

    async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        """Acquire a veFaaS sandbox off the event loop via the serializer's dedicated executor."""
        fn = partial(self.acquire, thread_id, user_id=user_id)
        return await self._acquire_serializer.run_on_executor(fn)

    def _acquire_scope_locked(
        self,
        key: tuple[str, str],
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str | None,
    ) -> str:
        with self._lock:
            if not self._accepting or self._shutdown_called:
                raise RuntimeError("VeFaaSSandboxProvider has been shut down")
            if sandbox_id in self._local_teardown:
                raise RuntimeError(f"veFaaS sandbox {sandbox_id} is currently being torn down")
            existing_id = self._thread_sandboxes.get(key)
            active = self._sandboxes.get(existing_id) if existing_id is not None else None
            if active is not None:
                return active.sandbox_id
            self._acquire_inflight[sandbox_id] = self._acquire_inflight.get(sandbox_id, 0) + 1

        try:
            is_request_lifecycle = self._config["lifecycle"] == "request"
            if not is_request_lifecycle:
                reclaimed = self._reclaim_warm_pool(sandbox_id, key=key, thread_id=thread_id, user_id=user_id)
                if reclaimed is not None:
                    return reclaimed

            with self._lock:
                if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                    raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")

            # Fence any quarantined remote generations or unknown-outcome creates
            # before creating or adopting a replacement.
            self._drain_quarantine_for_scope(sandbox_id)

            if not is_request_lifecycle:
                discovered = self._discover_existing_sandbox(sandbox_id, thread_id=thread_id, user_id=user_id)
                if discovered is not None:
                    with self._lock:
                        if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                            rollback = True
                        else:
                            self._sandboxes[sandbox_id] = discovered
                            self._thread_sandboxes[key] = sandbox_id
                            self._bump_acquire_epoch_locked(sandbox_id)
                            rollback = False
                    if rollback:
                        discovered.sandbox.close()
                        raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")
                    return sandbox_id

            scope_claimed = False
            if is_request_lifecycle:
                if not self._ownership.claim(sandbox_id):
                    raise VeFaaSWriterFencedError(
                        f"Cannot acquire request-scoped veFaaS sandbox {sandbox_id}: owned by a live peer or tearing down",
                        sandbox_id=sandbox_id,
                    )
                scope_claimed = True

            try:
                tracked = self._create_new_sandbox(
                    sandbox_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    ownership_claimed=scope_claimed,
                )
            except BaseException:
                if scope_claimed:
                    with self._lock:
                        retain_claim = self._has_local_owned_generation_locked(sandbox_id)
                    if not retain_claim:
                        self._release_ownership_best_effort(sandbox_id, context="failed request-scoped acquire")
                raise

            with self._lock:
                if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                    self._pending_destroys[tracked.remote_sandbox_id] = tracked
                    rollback = True
                else:
                    self._sandboxes[sandbox_id] = tracked
                    self._thread_sandboxes[key] = sandbox_id
                    self._bump_acquire_epoch_locked(sandbox_id)
                    rollback = False
            if rollback:
                self._destroy_tracked(tracked, reason="created_during_shutdown", require_pending=True)
                raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")
            return sandbox_id
        finally:
            with self._lock:
                remaining = self._acquire_inflight.get(sandbox_id, 1) - 1
                if remaining <= 0:
                    self._acquire_inflight.pop(sandbox_id, None)
                else:
                    self._acquire_inflight[sandbox_id] = remaining

    @staticmethod
    def _needs_warm_resume(record: VeFaaSSandboxRecord) -> bool:
        return record.is_paused or record.is_transitioning

    def _discard_absent_warm_entry(self, sandbox_id: str, tracked: _TrackedVeFaaSSandbox) -> None:
        """Drop a warm entry whose remote instance is authoritatively absent or terminal."""
        with self._lock:
            removed = self._warm_pool.pop(sandbox_id, None) if self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
        if removed is not None:
            removed[0].sandbox.close()
            self._release_ownership_best_effort(sandbox_id, context="absent warm sandbox")

    def _destroy_warm_on_reclaim(self, sandbox_id: str, tracked: _TrackedVeFaaSSandbox, *, reason: str) -> None:
        """Atomically move an unhealthy or unadoptable warm entry to pending destroys and tear it down."""
        with self._lock:
            removed = self._warm_pool.pop(sandbox_id, None) if self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
            if removed is not None:
                self._pending_destroys[removed[0].remote_sandbox_id] = removed[0]
        if removed is not None:
            self._destroy_tracked(removed[0], reason=reason, require_pending=True)

    def _reclaim_paused_warm_entry(
        self,
        sandbox_id: str,
        tracked: _TrackedVeFaaSSandbox,
        *,
        record: VeFaaSSandboxRecord,
        key: tuple[str, str],
        function_id: str,
        thread_id: str,
        user_id: str | None,
    ) -> str | None:
        """Resume and adopt a paused/transitioning warm entry while keeping it tracked.

        Keeps ``tracked`` in ``_warm_pool`` across all transient control-plane and
        readiness errors so a failed acquire never drops the cleanup record for an
        owned remote instance. Only removes ``tracked`` from ``_warm_pool`` once the
        remote instance is adopted, confirmed absent/terminal, confirmed under peer
        teardown, or moved atomically into ``_pending_destroys``.
        """
        remote_id = tracked.remote_sandbox_id
        logger.info(
            "Warm veFaaS sandbox %s (remote=%s) is %s; resuming tracked instance in place",
            sandbox_id,
            remote_id,
            record.status,
        )
        candidate: VeFaaSSandboxRecord | None = record
        if not candidate.is_paused and not candidate.is_running:
            candidate = self._wait_for_transition_settled(
                function_id,
                remote_id,
                deadline=time.monotonic() + self._config["ready_timeout"],
            )
            if candidate is None:
                self._discard_absent_warm_entry(sandbox_id, tracked)
                return None

        try:
            outcome, adopted = self._resume_and_adopt_paused_sandbox_outcome(
                sandbox_id,
                remote_id,
                function_id=function_id,
                thread_id=thread_id,
                user_id=user_id,
            )
        except _PeerTeardownError:
            with self._lock:
                removed = self._warm_pool.pop(sandbox_id, None) if self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
            if removed is not None:
                removed[0].sandbox.close()
            raise
        except Exception:
            # If initialization rollback already quarantined this generation under _pending_rollbacks,
            # drop the stale warm entry so a retry drains quarantine instead of reclaiming it.
            with self._lock:
                quarantined = remote_id in self._pending_rollbacks or remote_id in self._quarantined_remote_ids.get(sandbox_id, set())
                removed = self._warm_pool.pop(sandbox_id, None) if quarantined and self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
            if removed is not None:
                removed[0].sandbox.close()
            raise

        if outcome == "absent":
            self._discard_absent_warm_entry(sandbox_id, tracked)
            return None
        if outcome != "adopted" or adopted is None:
            self._destroy_warm_on_reclaim(sandbox_id, tracked, reason="warm_resume_unadoptable")
            return None

        with self._lock:
            removed = self._warm_pool.pop(sandbox_id, None) if self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
            if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                self._pending_destroys.setdefault(adopted.remote_sandbox_id, adopted)
                rollback = True
            else:
                self._sandboxes[sandbox_id] = adopted
                self._thread_sandboxes[key] = sandbox_id
                self._bump_acquire_epoch_locked(sandbox_id)
                rollback = False
        if removed is not None:
            removed[0].sandbox.close()
        if rollback:
            self._destroy_tracked(adopted, reason="reclaimed_during_shutdown", require_pending=True)
            adopted.sandbox.close()
            raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")
        logger.info("Reclaimed paused warm veFaaS sandbox %s (remote=%s)", sandbox_id, remote_id)
        return sandbox_id

    def _reclaim_warm_pool(
        self,
        sandbox_id: str,
        *,
        key: tuple[str, str],
        thread_id: str,
        user_id: str | None,
    ) -> str | None:
        with self._lock:
            if sandbox_id in self._local_teardown:
                raise RuntimeError(f"veFaaS sandbox {sandbox_id} is currently being torn down")
            warm_entry = self._warm_pool.get(sandbox_id)
            quarantined_tracked: _TrackedVeFaaSSandbox | None = None
            if warm_entry is not None:
                remote_id = warm_entry[0].remote_sandbox_id
                if remote_id in self._pending_rollbacks or remote_id in self._quarantined_remote_ids.get(sandbox_id, set()):
                    self._warm_pool.pop(sandbox_id, None)
                    quarantined_tracked = warm_entry[0]
                    warm_entry = None
        if quarantined_tracked is not None:
            quarantined_tracked.sandbox.close()
        if warm_entry is None:
            return None
        tracked = warm_entry[0]
        function_id, _ = self._require_provisioning_settings()
        if self._config["auto_pause"]:
            record = self._get_client().describe_sandbox(function_id, tracked.remote_sandbox_id)
            if record is None or record.is_terminal_failure:
                self._discard_absent_warm_entry(sandbox_id, tracked)
                return None
            if self._needs_warm_resume(record):
                return self._reclaim_paused_warm_entry(
                    sandbox_id,
                    tracked,
                    record=record,
                    key=key,
                    function_id=function_id,
                    thread_id=thread_id,
                    user_id=user_id,
                )
        url, headers = self._resolve_data_plane(tracked.remote_sandbox_id)
        healthy = wait_for_sandbox_ready(url, timeout=5, headers=headers)
        if not healthy:
            record = self._get_client().describe_sandbox(function_id, tracked.remote_sandbox_id)
            if record is None or record.is_terminal_failure:
                self._discard_absent_warm_entry(sandbox_id, tracked)
                return None
            if self._needs_warm_resume(record):
                return self._reclaim_paused_warm_entry(
                    sandbox_id,
                    tracked,
                    record=record,
                    key=key,
                    function_id=function_id,
                    thread_id=thread_id,
                    user_id=user_id,
                )
            self._destroy_warm_on_reclaim(sandbox_id, tracked, reason="warm_health_check_failed")
            return None

        if not self._ownership.take(sandbox_id):
            with self._lock:
                removed = self._warm_pool.pop(sandbox_id, None) if self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
            if removed is not None:
                removed[0].sandbox.close()
            raise _PeerTeardownError(f"veFaaS sandbox {sandbox_id} is currently being destroyed by a peer")

        try:
            self._get_client().set_sandbox_timeout(
                function_id,
                tracked.remote_sandbox_id,
                timeout_minutes=self._config["timeout_minutes"],
            )
        except Exception as exc:
            logger.warning("Failed to extend veFaaS timeout for %s on reclaim: %s", tracked.remote_sandbox_id, exc)

        with self._lock:
            removed = self._warm_pool.pop(sandbox_id, None) if self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked else None
            if removed is None:
                if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                    raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")
                return None
            if not self._accepting or self._shutdown_called or sandbox_id in self._local_teardown:
                self._pending_destroys[removed[0].remote_sandbox_id] = removed[0]
                rollback = True
            else:
                self._sandboxes[sandbox_id] = removed[0]
                self._thread_sandboxes[key] = sandbox_id
                self._bump_acquire_epoch_locked(sandbox_id)
                rollback = False
        if rollback:
            self._destroy_tracked(removed[0], reason="reclaimed_during_shutdown", require_pending=True)
            raise RuntimeError("VeFaaSSandboxProvider shut down during acquire")
        logger.info("Reclaimed warm veFaaS sandbox %s (remote=%s)", sandbox_id, tracked.remote_sandbox_id)
        return sandbox_id

    @contextmanager
    def _remote_init_lock(self, remote_sandbox_id: str) -> Iterator[None]:
        """Serialize marker checks and initialization for the same remote instance in-process."""
        key = (str(self._config.get("endpoint") or ""), str(self._config.get("function_id") or ""), remote_sandbox_id)
        with _REMOTE_INIT_LOCKS_GUARD:
            lock, refs = _REMOTE_INIT_LOCKS.get(key, (threading.RLock(), 0))
            _REMOTE_INIT_LOCKS[key] = (lock, refs + 1)
        try:
            with lock:
                yield
        finally:
            with _REMOTE_INIT_LOCKS_GUARD:
                entry = _REMOTE_INIT_LOCKS.get(key)
                if entry is not None:
                    cur_lock, cur_refs = entry
                    if cur_refs <= 1:
                        _REMOTE_INIT_LOCKS.pop(key, None)
                    else:
                        _REMOTE_INIT_LOCKS[key] = (cur_lock, cur_refs - 1)

    @staticmethod
    def _write_init_marker(sandbox: AioSandbox, sandbox_id: str) -> None:
        """Persist an ephemeral marker proving DeerFlow finished sandbox initialization."""
        sandbox.update_file(_INIT_MARKER_PATH, f"{sandbox_id}\n".encode())

    @staticmethod
    def _probe_init_marker(sandbox: AioSandbox, sandbox_id: str) -> Literal["initialized", "missing", "invalid"]:
        """Check whether an existing remote instance completed DeerFlow initialization."""
        quoted_marker = shlex.quote(_INIT_MARKER_PATH)
        output = sandbox.execute_command(f"set +e; ( if [ -f {quoted_marker} ] && [ ! -L {quoted_marker} ]; then printf 'INIT_MARKER:%s\\n' \"$(cat {quoted_marker})\"; else echo 'INIT_MARKER:MISSING'; fi )")
        for line in output.splitlines():
            stripped = line.strip()
            if stripped == f"INIT_MARKER:{sandbox_id}":
                return "initialized"
            if stripped == "INIT_MARKER:MISSING":
                return "missing"
        return "invalid"

    def _initialize_remote_sandbox(
        self,
        sandbox: AioSandbox,
        *,
        sandbox_id: str,
        thread_id: str | None,
        user_id: str | None,
        replace_workspace: bool = False,
    ) -> bool:
        """Create workspace directories, restore host thread files/skills, and write init marker.

        Returns ``True`` only when 100% of host ``workspace/`` entries were packed and restored
        without truncation, skip, or error (or when host workspace restoration does not apply).
        """
        bootstrap_output = sandbox.execute_command(_BOOTSTRAP_COMMAND)
        if not any(line.strip() == _BOOTSTRAP_OK_MARKER for line in bootstrap_output.splitlines()):
            raise RuntimeError(f"veFaaS sandbox bootstrap failed for {sandbox_id}: {bootstrap_output[:200]}")

        workspace_restore_complete = True
        if thread_id is not None and user_id:
            if not self._uses_tos_for_user_data():
                if replace_workspace:
                    workspace_restore_complete = self._replace_thread_workspace(sandbox, thread_id=thread_id, user_id=user_id)
                    self._restore_thread_uploads(sandbox, thread_id=thread_id, user_id=user_id)
                    self._restore_thread_outputs(sandbox, thread_id=thread_id, user_id=user_id)
                else:
                    workspace_restore_complete = self._restore_thread_files(sandbox, thread_id=thread_id, user_id=user_id)
            self._upload_shared_skills(sandbox, thread_id=thread_id, user_id=user_id)

        self._write_init_marker(sandbox, sandbox_id)
        return workspace_restore_complete

    def _release_ownership_best_effort(self, sandbox_id: str, *, context: str) -> None:
        try:
            self._ownership.release(sandbox_id)
        except OwnershipBackendError as rel_exc:
            logger.warning("Failed to release ownership (%s) for veFaaS sandbox %s: %s", context, sandbox_id, rel_exc)

    def _adopt_running_sandbox(
        self,
        sandbox_id: str,
        remote_id: str,
        *,
        function_id: str,
        thread_id: str,
        user_id: str | None,
        ownership_claimed: bool = False,
        refresh_timeout: bool = True,
    ) -> _TrackedVeFaaSSandbox | None:
        """Verify initialization state, claim/take ownership, and adopt a running instance."""
        sandbox = self._build_aio_sandbox(sandbox_id, remote_id)
        adopt_deadline = time.monotonic() + min(self._config["ready_timeout"], _ADOPT_INIT_WAIT_SECONDS)
        adopted = False
        workspace_restore_complete = True
        while True:
            with self._remote_init_lock(remote_id):
                try:
                    init_state = self._probe_init_marker(sandbox, sandbox_id)
                except Exception as exc:
                    logger.warning("Failed to verify initialization state for veFaaS sandbox %s (remote=%s): %s", sandbox_id, remote_id, self._redact(exc))
                    if ownership_claimed:
                        self._release_ownership_best_effort(sandbox_id, context="failed probe")
                    break
                if init_state == "invalid":
                    logger.warning("Refusing to adopt veFaaS sandbox %s (remote=%s): invalid or mismatched initialization marker", sandbox_id, remote_id)
                    if ownership_claimed:
                        self._release_ownership_best_effort(sandbox_id, context="invalid marker")
                    break
                if init_state == "initialized":
                    if not ownership_claimed:
                        try:
                            taken = self._ownership.take(sandbox_id)
                        except OwnershipBackendError:
                            sandbox.close()
                            raise
                        if not taken:
                            sandbox.close()
                            raise _PeerTeardownError(f"veFaaS sandbox {sandbox_id} is being destroyed by a peer")
                    adopted = True
                    break

                # Marker is missing: only an exclusive claim (never a takeover from a live
                # peer) may initialize this remote instance, preventing a second worker from
                # restoring older host files over a peer's live workspace.
                if ownership_claimed:
                    claimed = True
                else:
                    try:
                        claimed = self._ownership.claim(sandbox_id)
                    except OwnershipBackendError:
                        sandbox.close()
                        raise
                if claimed:
                    if not ownership_claimed:
                        try:
                            init_state = self._probe_init_marker(sandbox, sandbox_id)
                        except Exception as exc:
                            logger.warning("Failed to re-verify initialization state for veFaaS sandbox %s (remote=%s): %s", sandbox_id, remote_id, self._redact(exc))
                            self._release_ownership_best_effort(sandbox_id, context="failed re-probe")
                            break
                        if init_state == "invalid":
                            logger.warning("Refusing to adopt veFaaS sandbox %s (remote=%s): invalid or mismatched initialization marker", sandbox_id, remote_id)
                            self._release_ownership_best_effort(sandbox_id, context="invalid marker after claim")
                            break
                    if init_state == "missing":
                        logger.info("Completing DeerFlow initialization before adopting veFaaS sandbox %s (remote=%s)", sandbox_id, remote_id)
                        try:
                            workspace_restore_complete = self._initialize_remote_sandbox(
                                sandbox,
                                sandbox_id=sandbox_id,
                                thread_id=thread_id,
                                user_id=user_id,
                            )
                        except Exception:
                            sandbox.close()
                            self._rollback_remote_sandbox(sandbox_id, remote_id, release_ownership=True)
                            raise
                    adopted = True
                    break

            # Outside _remote_init_lock: another live worker holds ownership while this
            # sandbox is still uninitialized. Wait briefly for it to publish the marker
            # or drop ownership instead of stealing and restoring over live files.
            remaining = adopt_deadline - time.monotonic()
            if remaining <= 0:
                sandbox.close()
                raise RuntimeError(f"Timed out waiting for peer to initialize veFaaS sandbox {sandbox_id} (remote={remote_id})")
            time.sleep(min(_ADOPT_INIT_POLL_INTERVAL_SECONDS, remaining))

        if not adopted:
            sandbox.close()
            return None
        if refresh_timeout:
            try:
                self._get_client().set_sandbox_timeout(
                    function_id,
                    remote_id,
                    timeout_minutes=self._config["timeout_minutes"],
                )
            except Exception as exc:
                logger.warning("Failed to refresh timeout on discovered veFaaS sandbox %s: %s", remote_id, exc)
        logger.info("Adopted existing veFaaS sandbox %s (remote=%s)", sandbox_id, remote_id)
        return _TrackedVeFaaSSandbox(
            sandbox_id=sandbox_id,
            remote_sandbox_id=remote_id,
            sandbox=sandbox,
            thread_id=thread_id,
            user_id=user_id,
            workspace_restore_complete=workspace_restore_complete,
        )

    def _wait_for_transition_settled(self, function_id: str, remote_sandbox_id: str, *, deadline: float) -> VeFaaSSandboxRecord | None:
        """Wait for a Pausing/Resuming/Snapshotting sandbox to reach Running, Paused, or absent."""
        client = self._get_client()
        while True:
            record = client.describe_sandbox(function_id, remote_sandbox_id)
            if record is None or record.is_terminal_failure:
                return None
            if record.is_running or record.is_paused:
                return record
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for veFaaS sandbox {remote_sandbox_id} to leave {record.status!r} state")
            time.sleep(min(_POLL_STATUS_INTERVAL_SECONDS, remaining))

    def _resume_and_adopt_paused_sandbox(
        self,
        sandbox_id: str,
        remote_id: str,
        *,
        function_id: str,
        thread_id: str,
        user_id: str | None,
    ) -> _TrackedVeFaaSSandbox | None:
        """Resume a paused veFaaS sandbox under exclusive ownership and adopt it."""
        _, tracked = self._resume_and_adopt_paused_sandbox_outcome(
            sandbox_id,
            remote_id,
            function_id=function_id,
            thread_id=thread_id,
            user_id=user_id,
        )
        return tracked

    def _resume_and_adopt_paused_sandbox_outcome(
        self,
        sandbox_id: str,
        remote_id: str,
        *,
        function_id: str,
        thread_id: str,
        user_id: str | None,
    ) -> tuple[Literal["adopted", "absent", "unadoptable"], _TrackedVeFaaSSandbox | None]:
        """Resume a paused veFaaS sandbox and classify absence vs. refusal to adopt."""
        client = self._get_client()
        resume_deadline = time.monotonic() + self._config["ready_timeout"]

        while True:
            already_running = False
            with self._remote_init_lock(remote_id):
                current = client.describe_sandbox(function_id, remote_id)
                if current is None or current.is_terminal_failure:
                    return "absent", None
                if current.is_running:
                    already_running = True
                elif current.is_paused:
                    taken = self._ownership.take(sandbox_id)
                    if not taken:
                        raise _PeerTeardownError(f"veFaaS sandbox {sandbox_id} is being destroyed by a peer")
                    lease_held = True
                    try:
                        lease_lost = False
                        resumed_by_us = False
                        with self._ownership_lease_heartbeat(sandbox_id) as heartbeat:

                            def _refresh_resume_lease() -> bool:
                                if heartbeat["lost"]:
                                    return False
                                if not self._refresh_owned_lease(sandbox_id):
                                    heartbeat["lost"] = True
                                    return False
                                return True

                            refreshed = client.describe_sandbox(function_id, remote_id)
                            if refreshed is None or refreshed.is_terminal_failure:
                                return "absent", None
                            if refreshed.is_paused:
                                try:
                                    client.resume_sandbox(
                                        function_id,
                                        remote_id,
                                        timeout_minutes=self._config["timeout_minutes"],
                                    )
                                    resumed_by_us = True
                                except VeFaaSSandboxNotFoundError:
                                    return "absent", None
                            running = self._wait_for_remote_running(
                                function_id,
                                remote_id,
                                deadline=resume_deadline,
                                refresh_lease=_refresh_resume_lease,
                            )
                            if running is None:
                                lease_lost = True
                            else:
                                url, headers = self._resolve_data_plane(remote_id)
                                remaining = max(1, int(math.ceil(resume_deadline - time.monotonic())))
                                if not wait_for_sandbox_ready(url, timeout=remaining, headers=headers):
                                    if heartbeat["lost"]:
                                        lease_lost = True
                                    else:
                                        raise TimeoutError(f"Resumed veFaaS sandbox {remote_id} did not become HTTP-ready within {self._config['ready_timeout']}s")

                        if lease_lost or heartbeat["lost"] or not self._verify_owned_lease_strict(sandbox_id):
                            lease_held = False
                            post = client.describe_sandbox(function_id, remote_id)
                            if post is None or post.is_terminal_failure:
                                return "absent", None
                            if post.is_running:
                                already_running = True
                            else:
                                raise _PeerTeardownError(f"Lost ownership lease while resuming veFaaS sandbox {sandbox_id} (remote={remote_id})")
                        else:
                            # Hand ownership lifecycle to _adopt_running_sandbox from this point on.
                            lease_held = False
                            tracked = self._adopt_running_sandbox(
                                sandbox_id,
                                remote_id,
                                function_id=function_id,
                                thread_id=thread_id,
                                user_id=user_id,
                                ownership_claimed=True,
                                refresh_timeout=not resumed_by_us,
                            )
                            if tracked is not None:
                                logger.info("Resumed paused veFaaS sandbox %s (remote=%s)", sandbox_id, remote_id)
                                return "adopted", tracked
                            return "unadoptable", None
                    finally:
                        if lease_held:
                            self._release_ownership_best_effort(sandbox_id, context="failed resume")

            if already_running:
                url, headers = self._resolve_data_plane(remote_id)
                remaining = max(1, int(math.ceil(resume_deadline - time.monotonic())))
                if not wait_for_sandbox_ready(url, timeout=remaining, headers=headers):
                    raise TimeoutError(f"veFaaS sandbox {remote_id} did not become HTTP-ready within {self._config['ready_timeout']}s")
                adopted = self._adopt_running_sandbox(
                    sandbox_id,
                    remote_id,
                    function_id=function_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    ownership_claimed=False,
                    refresh_timeout=True,
                )
                if adopted is not None:
                    return "adopted", adopted
                return "unadoptable", None

            remaining = resume_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting to resume veFaaS sandbox {sandbox_id} (remote={remote_id})")
            time.sleep(min(_ADOPT_INIT_POLL_INTERVAL_SECONDS, remaining))

    def _discover_existing_sandbox(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str | None,
    ) -> _TrackedVeFaaSSandbox | None:
        function_id, _ = self._require_provisioning_settings()
        client = self._get_client()
        expected_metadata = {
            META_KEY_PROVIDER: META_VAL_PROVIDER,
            META_KEY_SANDBOX_ID: sandbox_id,
        }
        records = client.list_sandboxes(function_id, metadata=expected_metadata)
        with self._lock:
            quarantined = set(self._quarantined_remote_ids.get(sandbox_id, set()))

        running: list[VeFaaSSandboxRecord] = []
        paused: list[VeFaaSSandboxRecord] = []
        transitioning: list[VeFaaSSandboxRecord] = []
        for record in records:
            if record.id in quarantined or record.is_terminal_failure:
                continue
            if any(record.metadata.get(k) != v for k, v in expected_metadata.items()):
                continue
            if record.is_running:
                running.append(record)
            elif record.is_paused:
                paused.append(record)
            elif record.status.strip().lower() in _DISCOVER_TRANSITION_STATUSES:
                transitioning.append(record)

        for record in running + paused + transitioning:
            candidate = record
            if candidate.status.strip().lower() in _DISCOVER_TRANSITION_STATUSES:
                settled = self._wait_for_transition_settled(
                    function_id,
                    candidate.id,
                    deadline=time.monotonic() + self._config["ready_timeout"],
                )
                if settled is None:
                    continue
                candidate = settled

            if candidate.is_paused:
                resumed = self._resume_and_adopt_paused_sandbox(
                    sandbox_id,
                    candidate.id,
                    function_id=function_id,
                    thread_id=thread_id,
                    user_id=user_id,
                )
                if resumed is not None:
                    return resumed
                continue

            if not candidate.is_running:
                continue
            url, headers = self._resolve_data_plane(candidate.id)
            if not wait_for_sandbox_ready(url, timeout=5, headers=headers):
                continue
            adopted = self._adopt_running_sandbox(
                sandbox_id,
                candidate.id,
                function_id=function_id,
                thread_id=thread_id,
                user_id=user_id,
                ownership_claimed=False,
                refresh_timeout=True,
            )
            if adopted is not None:
                return adopted
        return None

    def _wait_for_remote_running(
        self,
        function_id: str,
        remote_sandbox_id: str,
        *,
        deadline: float,
        refresh_lease: Callable[[], bool] | None = None,
        poll_intervals: Sequence[float] | None = None,
    ) -> VeFaaSSandboxRecord | None:
        client = self._get_client()
        schedule = tuple(poll_intervals) if poll_intervals else None
        attempt = 0
        while True:
            if refresh_lease is not None and not refresh_lease():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for veFaaS sandbox {remote_sandbox_id} to reach Running state")
            record = client.describe_sandbox(function_id, remote_sandbox_id)
            if record is None:
                raise RuntimeError(f"veFaaS sandbox {remote_sandbox_id} disappeared before becoming ready")
            if record.is_running:
                return record
            if record.is_terminal_failure:
                detail = record.error_message or record.error_code or record.status
                raise RuntimeError(f"veFaaS sandbox {remote_sandbox_id} entered terminal state {record.status!r}: {detail}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for veFaaS sandbox {remote_sandbox_id} to reach Running state")
            delay = schedule[min(attempt, len(schedule) - 1)] if schedule else _POLL_STATUS_INTERVAL_SECONDS
            attempt += 1
            time.sleep(min(delay, remaining))

    def _scoped_metadata(self, sandbox_id: str) -> dict[str, str]:
        metadata = dict(self._config["metadata"])
        metadata[META_KEY_PROVIDER] = META_VAL_PROVIDER
        metadata[META_KEY_SANDBOX_ID] = sandbox_id
        return metadata

    def _list_scoped_snapshots(
        self,
        function_id: str,
        sandbox_id: str | None = None,
        *,
        status: str | None = None,
    ) -> list[VeFaaSSnapshotRecord]:
        """List snapshots for ``function_id`` using server-side filters with strict client verification."""
        client = self._get_client()
        use_meta_filters = self._snapshot_metadata_filter_supported
        use_status_filter = status is not None and self._snapshot_status_filter_supported

        def _build_filters(*, include_meta: bool, include_status: bool) -> list[dict[str, Any]] | None:
            items: list[dict[str, Any]] = []
            if include_meta:
                items.append({"Name": f"Metadata.{META_KEY_PROVIDER}", "Values": [META_VAL_PROVIDER]})
                if sandbox_id is not None:
                    items.append({"Name": f"Metadata.{META_KEY_SANDBOX_ID}", "Values": [sandbox_id]})
            if include_status and status is not None:
                items.append({"Name": "Status", "Values": [status]})
            return items or None

        filters = _build_filters(include_meta=use_meta_filters, include_status=use_status_filter)
        try:
            snapshots = client.list_sandbox_snapshots(function_id, filters=filters)
        except VeFaaSApiError as exc:
            if exc.status_code != 400 or not filters:
                raise
            if use_meta_filters:
                logger.warning(
                    "veFaaS ListSandboxSnapshots rejected Metadata filters for %s; falling back without metadata filters: %s",
                    function_id,
                    self._redact(exc),
                )
                self._snapshot_metadata_filter_supported = False
                fallback_filters = _build_filters(include_meta=False, include_status=use_status_filter)
                try:
                    snapshots = client.list_sandbox_snapshots(function_id, filters=fallback_filters)
                except VeFaaSApiError as status_exc:
                    if status_exc.status_code != 400 or not fallback_filters:
                        raise
                    logger.warning(
                        "veFaaS ListSandboxSnapshots rejected Status filter for %s; falling back to unfiltered listing: %s",
                        function_id,
                        self._redact(status_exc),
                    )
                    self._snapshot_status_filter_supported = False
                    snapshots = client.list_sandbox_snapshots(function_id)
            else:
                logger.warning(
                    "veFaaS ListSandboxSnapshots rejected Status filter for %s; falling back to unfiltered listing: %s",
                    function_id,
                    self._redact(exc),
                )
                self._snapshot_status_filter_supported = False
                snapshots = client.list_sandbox_snapshots(function_id)

        wanted_status = status.strip().lower() if status is not None else None
        return [
            snap
            for snap in snapshots
            if snap.metadata.get(META_KEY_PROVIDER) == META_VAL_PROVIDER
            and (sandbox_id is None or snap.metadata.get(META_KEY_SANDBOX_ID) == sandbox_id)
            and (wanted_status is None or (snap.is_ready if wanted_status == "ready" else snap.status.strip().lower() == wanted_status))
        ]

    def _find_latest_ready_snapshot(self, function_id: str, sandbox_id: str) -> str | None:
        """Return the newest Ready snapshot strictly matching ``sandbox_id``'s scope metadata."""
        matching = self._list_scoped_snapshots(function_id, sandbox_id, status="Ready")
        if not matching:
            return None
        matching.sort(key=_snapshot_sort_key, reverse=True)
        return matching[0].id

    def _create_new_sandbox(
        self,
        sandbox_id: str,
        *,
        thread_id: str | None,
        user_id: str | None,
        ownership_claimed: bool = False,
    ) -> _TrackedVeFaaSSandbox:
        function_id, _ = self._require_provisioning_settings()
        is_request_lifecycle = self._config["lifecycle"] == "request"
        if not is_request_lifecycle:
            replicas, total = self._replica_count()
            if total >= replicas:
                evicted = self._evict_oldest_warm()
                self._log_replicas_soft_cap(replicas, sandbox_id, evicted)

        client = self._get_client()
        metadata = self._scoped_metadata(sandbox_id)

        image_info: dict[str, Any] | None = None
        if self._config["image"] or self._config["port"] or self._config["command"]:
            image_info = {}
            if self._config["image"]:
                image_info["Image"] = self._config["image"]
            if self._config["port"]:
                image_info["Port"] = self._config["port"]
            if self._config["command"]:
                image_info["Command"] = self._config["command"]

        tos_mount_config = self._build_tos_mount_config(sandbox_id)
        auto_pause_config: dict[str, Any] | None = None
        if self._config["auto_pause"]:
            auto_pause_config = {
                "Enable": True,
                "SnapshotType": self._config["snapshot_type"],
            }

        resolved_snapshot_id: str | None = None
        using_thread_snapshot = False
        if thread_id is not None and self._config["snapshot_on_idle"]:
            resolved_snapshot_id = self._find_latest_ready_snapshot(function_id, sandbox_id)
            using_thread_snapshot = resolved_snapshot_id is not None
        if resolved_snapshot_id is None:
            resolved_snapshot_id = self._config["snapshot_id"]

        create_kwargs: dict[str, Any] = {
            "cpu_milli": self._config["cpu_milli"],
            "memory_mb": self._config["memory_mb"],
            "timeout_minutes": self._config["timeout_minutes"],
            "metadata": metadata,
            "envs": self._config["environment"] or None,
            "instance_image_info": image_info,
            "instance_tos_mount_config": tos_mount_config,
            "session_id": sandbox_id,
            "auto_pause_config": auto_pause_config,
        }
        booted_from_snapshot = resolved_snapshot_id is not None
        try:
            remote_sandbox_id = client.create_sandbox(
                function_id,
                snapshot_id=resolved_snapshot_id,
                **create_kwargs,
            )
        except VeFaaSSnapshotNotFoundError:
            if not using_thread_snapshot:
                raise
            logger.warning(
                "Auto-discovered veFaaS snapshot %s for %s disappeared before CreateSandbox; falling back to base snapshot/image",
                resolved_snapshot_id,
                sandbox_id,
            )
            fallback_snapshot_id = self._config["snapshot_id"]
            booted_from_snapshot = fallback_snapshot_id is not None
            try:
                remote_sandbox_id = client.create_sandbox(
                    function_id,
                    snapshot_id=fallback_snapshot_id,
                    **create_kwargs,
                )
            except Exception as fallback_exc:
                if thread_id is not None and _is_uncertain_create_error(fallback_exc):
                    self._fence_unknown_create(sandbox_id)
                raise
        except Exception as exc:
            if thread_id is not None and _is_uncertain_create_error(exc):
                self._fence_unknown_create(sandbox_id)
            raise

        sandbox: AioSandbox | None = None
        ownership_taken = False
        try:
            # Publish or re-verify ownership immediately after CreateSandbox (while the
            # instance is still starting up) so a concurrent peer cannot claim and
            # initialize it before this worker finishes bootstrapping.
            if ownership_claimed:
                if not self._ownership.claim(sandbox_id):
                    raise VeFaaSWriterFencedError(
                        f"Refused to hand out request-scoped veFaaS sandbox {sandbox_id}: lost scope ownership claim during creation",
                        sandbox_id=sandbox_id,
                        remote_ids=(remote_sandbox_id,),
                    )
            elif not self._ownership.take(sandbox_id):
                raise RuntimeError(f"Refused to hand out veFaaS sandbox {sandbox_id}: peer holds teardown lease")
            ownership_taken = True

            deadline = time.monotonic() + self._config["ready_timeout"]
            self._wait_for_remote_running(
                function_id,
                remote_sandbox_id,
                deadline=deadline,
                poll_intervals=_FAST_READY_BACKOFF_SECONDS if is_request_lifecycle else None,
            )

            url, headers = self._resolve_data_plane(remote_sandbox_id)
            remaining = max(1, int(math.ceil(deadline - time.monotonic())))
            ready = _poll_sandbox_ready_backoff(url, timeout=remaining, headers=headers) if is_request_lifecycle else wait_for_sandbox_ready(url, timeout=remaining, headers=headers)
            if not ready:
                raise TimeoutError(f"veFaaS sandbox {remote_sandbox_id} did not become HTTP-ready within {self._config['ready_timeout']}s")

            workspace_restore_complete = True
            with self._remote_init_lock(remote_sandbox_id):
                sandbox = self._build_aio_sandbox(sandbox_id, remote_sandbox_id)
                init_state = self._probe_init_marker(sandbox, sandbox_id)
                if init_state == "invalid":
                    raise RuntimeError(f"Refused to hand out veFaaS sandbox {sandbox_id}: invalid initialization marker")
                if init_state == "missing":
                    workspace_restore_complete = self._initialize_remote_sandbox(
                        sandbox,
                        sandbox_id=sandbox_id,
                        thread_id=thread_id,
                        user_id=user_id,
                        replace_workspace=is_request_lifecycle and booted_from_snapshot,
                    )
                elif booted_from_snapshot and thread_id is not None and user_id:
                    # A restored disk/full snapshot may preserve /tmp/.deerflow-vefaas-initialized.
                    # In request lifecycle mode, host workspace/ is authoritative over the snapshot's
                    # workspace/, so replace remote workspace/ unconditionally. In thread mode, keep
                    # the snapshot's workspace/outputs intact while syncing newer host uploads.
                    if not self._uses_tos_for_user_data():
                        if is_request_lifecycle:
                            workspace_restore_complete = self._replace_thread_workspace(sandbox, thread_id=thread_id, user_id=user_id)
                        self._restore_thread_uploads(sandbox, thread_id=thread_id, user_id=user_id)
                    self._upload_shared_skills(sandbox, thread_id=thread_id, user_id=user_id)

            return _TrackedVeFaaSSandbox(
                sandbox_id=sandbox_id,
                remote_sandbox_id=remote_sandbox_id,
                sandbox=sandbox,
                thread_id=thread_id,
                user_id=user_id,
                workspace_restore_complete=workspace_restore_complete,
            )
        except Exception:
            if sandbox is not None:
                sandbox.close()
            self._rollback_remote_sandbox(sandbox_id, remote_sandbox_id, release_ownership=ownership_taken)
            raise

    def _rollback_remote_sandbox(self, sandbox_id: str, remote_sandbox_id: str, *, release_ownership: bool) -> None:
        entry = _PendingRollback(
            sandbox_id=sandbox_id,
            remote_sandbox_id=remote_sandbox_id,
            release_ownership=release_ownership,
        )
        self._cleanup_rollback(entry, reason="rollback")

    def _cleanup_rollback(self, entry: _PendingRollback, *, reason: str, require_pending: bool = False) -> bool:
        """Kill and confirm absence of a failed provisioning generation.

        Returns ``True`` only once the remote instance is authoritatively absent
        (and any owned lease released). Failed rollbacks remain queued in
        ``_pending_rollbacks`` and ``_quarantined_remote_ids`` so background
        retries and ``shutdown()`` keep retrying until deletion is confirmed.
        """
        sandbox_id = entry.sandbox_id
        remote_id = entry.remote_sandbox_id
        with self._lock:
            if require_pending and self._pending_rollbacks.get(remote_id) is not entry:
                return False
            self._pending_rollbacks[remote_id] = entry
            if remote_id in self._destroying_remote_ids:
                return False
            self._destroying_remote_ids.add(remote_id)

        confirmed = False
        try:
            function_id = self._config["function_id"]
            self._get_client().kill_sandbox(function_id, remote_id)
            if self._confirm_remote_absent(function_id, remote_id):
                confirmed = True
            else:
                logger.warning(
                    "veFaaS rollback sandbox %s (remote=%s) still present after KillSandbox (%s); keeping quarantine fence",
                    sandbox_id,
                    remote_id,
                    reason,
                )
        except Exception as exc:
            logger.warning(
                "Failed to roll back veFaaS sandbox %s (remote=%s, %s): %s",
                sandbox_id,
                remote_id,
                reason,
                self._redact(exc),
            )
        finally:
            if confirmed and entry.release_ownership:
                try:
                    self._ownership.release(sandbox_id)
                except OwnershipBackendError as exc:
                    logger.warning("Failed to release ownership after veFaaS rollback for %s: %s", sandbox_id, exc)
                    confirmed = False
            with self._lock:
                self._destroying_remote_ids.discard(remote_id)
                if confirmed:
                    self._pending_rollbacks.pop(remote_id, None)
                    bucket = self._quarantined_remote_ids.get(sandbox_id)
                    if bucket is not None:
                        bucket.discard(remote_id)
                        if not bucket:
                            self._quarantined_remote_ids.pop(sandbox_id, None)
                else:
                    self._quarantined_remote_ids.setdefault(sandbox_id, set()).add(remote_id)
            self._persist_quarantine_state()
        return confirmed

    def _redact(self, value: object) -> str:
        text = redact_secret(value, self._config.get("secret_key"))
        text = redact_secret(text, self._config.get("access_key"))
        text = redact_secret(text, self._config.get("session_token"))
        text = redact_secret(text, self._config.get("sandbox_access_token"))
        return text

    # ── Quarantine & authoritative teardown ──────────────────────────────

    def _load_quarantine_state(self) -> None:
        state_path: Path | None = self._config.get("quarantine_state_path")
        if state_path is None or not state_path.exists():
            return
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Failed to load veFaaS quarantine state from {state_path}: {exc}") from exc
        if not isinstance(raw, Mapping) or raw.get("version") != _QUARANTINE_STATE_VERSION:
            raise RuntimeError(f"Invalid veFaaS quarantine state format in {state_path}")
        raw_remotes = raw.get("remote_ids") or {}
        raw_unsynced = raw.get("unsynced_remote_ids") or {}
        raw_scopes = raw.get("scopes") or []
        if not isinstance(raw_remotes, Mapping) or not isinstance(raw_unsynced, Mapping) or not isinstance(raw_scopes, list):
            raise RuntimeError(f"Invalid veFaaS quarantine state entries in {state_path}")
        loaded_remotes: dict[str, set[str]] = {}
        for sid, rids in raw_remotes.items():
            if not isinstance(sid, str) or not isinstance(rids, list) or not all(isinstance(r, str) and r for r in rids):
                raise RuntimeError(f"Invalid veFaaS quarantine remote_ids entry in {state_path}")
            if rids:
                loaded_remotes[sid] = set(rids)
        loaded_unsynced: dict[str, set[str]] = {}
        for sid, rids in raw_unsynced.items():
            if not isinstance(sid, str) or not isinstance(rids, list) or not all(isinstance(r, str) and r for r in rids):
                raise RuntimeError(f"Invalid veFaaS quarantine unsynced_remote_ids entry in {state_path}")
            if rids:
                loaded_unsynced[sid] = set(rids)
                loaded_remotes.setdefault(sid, set()).update(rids)
        if not all(isinstance(sid, str) and sid for sid in raw_scopes):
            raise RuntimeError(f"Invalid veFaaS quarantine scopes entry in {state_path}")
        with self._lock:
            self._quarantined_remote_ids = loaded_remotes
            self._unsynced_remote_ids = loaded_unsynced
            self._quarantined_scopes = set(raw_scopes)

    def _persist_quarantine_state(self) -> None:
        state_path: Path | None = self._config.get("quarantine_state_path")
        if state_path is None:
            return
        with self._quarantine_file_lock:
            with self._lock:
                remote_ids = {sid: sorted(rids) for sid, rids in sorted(self._quarantined_remote_ids.items()) if rids}
                unsynced_remote_ids = {sid: sorted(rids) for sid, rids in sorted(self._unsynced_remote_ids.items()) if rids}
                scopes = sorted(self._quarantined_scopes)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {
                    "version": _QUARANTINE_STATE_VERSION,
                    "remote_ids": remote_ids,
                    "unsynced_remote_ids": unsynced_remote_ids,
                    "scopes": scopes,
                },
                sort_keys=True,
                indent=2,
            )
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    prefix=".vefaas-quarantine-",
                    dir=state_path.parent,
                    delete=False,
                ) as tmp:
                    tmp_path = Path(tmp.name)
                    os.chmod(tmp_path, 0o600)
                    tmp.write(payload)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                tmp_path.replace(state_path)
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    def _fence_unknown_create(self, sandbox_id: str) -> None:
        with self._lock:
            self._quarantined_scopes.add(sandbox_id)
        try:
            self._ownership.claim(sandbox_id, for_destroy=True)
        except OwnershipBackendError as exc:
            logger.warning("Failed to retain shared fence lease for uncertain create on %s: %s", sandbox_id, exc)
        logger.warning("Fencing veFaaS scope %s after CreateSandbox returned an unknown outcome", sandbox_id)
        self._persist_quarantine_state()

    def release_quarantine(self, sandbox_id: str, *, confirm_absent: bool = False) -> None:
        """Operator recovery helper to clear a scope fence after external absence proof.

        Any tracked remote IDs (including pending sync and persisted unsynced entries)
        are verified via ``DescribeSandbox`` before clearing so an active remote
        instance can never be unfenced early.
        """
        if not confirm_absent:
            raise ValueError("release_quarantine requires confirm_absent=True")
        with self._lock:
            quarantined_set = set(self._quarantined_remote_ids.get(sandbox_id, set()))
            quarantined_set.update(self._unsynced_remote_ids.get(sandbox_id, set()))
            pending_sync = self._pending_sync_releases.get(sandbox_id)
            if pending_sync is not None:
                quarantined_set.add(pending_sync.remote_sandbox_id)
            quarantined_set.update(rid for rid, entry in self._pending_destroys.items() if entry.sandbox_id == sandbox_id)
            quarantined_set.update(rid for rid, rb in self._pending_rollbacks.items() if rb.sandbox_id == sandbox_id)
            quarantined = sorted(quarantined_set)
        if quarantined:
            function_id, _ = self._require_provisioning_settings()
            for remote_id in quarantined:
                if not self._confirm_remote_absent(function_id, remote_id):
                    raise VeFaaSWriterFencedError(
                        f"Cannot release quarantine for veFaaS sandbox {sandbox_id}: remote {remote_id} is still active",
                        sandbox_id=sandbox_id,
                        remote_ids=(remote_id,),
                    )
        detached_entries: list[_TrackedVeFaaSSandbox] = []
        with self._lock:
            for remote_id in quarantined:
                dropped = self._pending_destroys.pop(remote_id, None)
                if dropped is not None:
                    detached_entries.append(dropped)
                self._pending_rollbacks.pop(remote_id, None)
            dropped_sync = self._pending_sync_releases.pop(sandbox_id, None)
            if dropped_sync is not None:
                detached_entries.append(dropped_sync)
            self._unsynced_remote_ids.pop(sandbox_id, None)
            self._quarantined_remote_ids.pop(sandbox_id, None)
            self._quarantined_scopes.discard(sandbox_id)
            release_lease = not self._has_local_owned_generation_locked(sandbox_id)
        for entry in detached_entries:
            entry.sandbox.close()
        if release_lease:
            self._release_ownership_best_effort(sandbox_id, context="release_quarantine")
        self._persist_quarantine_state()

    def _confirm_absent_best_effort(self, function_id: str | None, remote_sandbox_id: str) -> bool:
        """Return True only when ``DescribeSandbox`` authoritatively confirms absence."""
        if not function_id:
            return False
        try:
            return self._confirm_remote_absent(function_id, remote_sandbox_id)
        except Exception as exc:
            logger.warning("Failed to confirm absence for veFaaS remote %s: %s", remote_sandbox_id, self._redact(exc))
            return False

    def _confirm_remote_absent(self, function_id: str, remote_sandbox_id: str) -> bool:
        """Confirm absence authoritatively via ``DescribeSandbox`` (API errors raise)."""
        record = self._get_client().describe_sandbox(function_id, remote_sandbox_id)
        if record is None:
            return True
        return record.is_terminal_failure

    @staticmethod
    def _snapshot_fence_key(remote_id: str) -> str:
        """Cross-worker ownership store key fencing teardowns while manual snapshots settle."""
        return f"snapshot-fence:{remote_id}"

    @staticmethod
    def _is_uncertain_snapshot_submit_error(exc: Exception) -> bool:
        """Return True when ``CreateSandboxSnapshot`` may have been accepted despite raising."""
        if isinstance(exc, VeFaaSApiError):
            # Definitive 4xx API errors (including SandboxNotFound) prove rejection.
            # Transport/timeout errors (status_code=None), malformed 2xx replies, and 5xx
            # responses leave submission state uncertain.
            return exc.status_code is None or exc.status_code >= 500 or exc.status_code < 400
        return isinstance(exc, (TimeoutError, ConnectionError, OSError))

    @contextmanager
    def _snapshot_fence_lock(self, remote_id: str) -> Iterator[None]:
        """Serialize cross-worker snapshot fence reservation with last-key deletion per remote."""
        with self._lock:
            lock, refs = self._snapshot_fence_locks.get(remote_id, (threading.Lock(), 0))
            self._snapshot_fence_locks[remote_id] = (lock, refs + 1)
        try:
            with lock:
                yield
        finally:
            with self._lock:
                current = self._snapshot_fence_locks.get(remote_id)
                if current is not None:
                    cur_lock, cur_refs = current
                    if cur_refs <= 1:
                        self._snapshot_fence_locks.pop(remote_id, None)
                    else:
                        self._snapshot_fence_locks[remote_id] = (cur_lock, cur_refs - 1)

    def _refresh_snapshot_fence(self, remote_id: str) -> bool:
        """Best-effort refresh of our cross-worker snapshot fence for ``remote_id``."""
        try:
            return self._ownership.claim(self._snapshot_fence_key(remote_id), for_destroy=True)
        except OwnershipBackendError as exc:
            logger.warning("Failed to refresh cross-worker snapshot fence for veFaaS remote %s: %s", remote_id, exc)
            return True

    def _is_remote_snapshot_fenced(self, remote_id: str) -> bool:
        """Return True if any worker holds a snapshot reservation for ``remote_id`` (fail closed)."""
        with self._lock:
            if remote_id in self._snapshotting_remote_ids:
                return True
        try:
            owner = self._ownership.owner(self._snapshot_fence_key(remote_id))
            return isinstance(owner, str) and bool(owner)
        except OwnershipBackendError as exc:
            logger.warning(
                "Failed to check cross-worker snapshot fence for veFaaS remote %s; deferring teardown: %s",
                remote_id,
                exc,
            )
            return True

    def _may_own_for_teardown(self, sandbox_id: str) -> bool:
        """Return True if this worker might still be responsible for tearing down ``sandbox_id``."""
        try:
            current_owner = self._ownership.owner(sandbox_id)
        except OwnershipBackendError:
            return True
        return current_owner is None or current_owner == self._ownership.owner_id

    def _restore_deferred_teardown_lease(self, sandbox_id: str, *, context: str) -> None:
        """Unwind our destructive ``del:`` claim and best-effort restore ``own:`` when teardown defers."""
        self._release_ownership_best_effort(sandbox_id, context=context)
        try:
            self._ownership.claim(sandbox_id)
        except OwnershipBackendError as exc:
            logger.warning("Failed to restore ownership lease (%s) for veFaaS sandbox %s: %s", context, sandbox_id, exc)

    def _refresh_owned_lease(self, sandbox_id: str) -> bool:
        """Refresh our normal ``own:`` lease; return False if a peer took or started destroying it."""
        try:
            outcome = self._ownership.renew(sandbox_id)
        except OwnershipBackendError as exc:
            logger.warning("Failed to refresh ownership lease for veFaaS sandbox %s: %s", sandbox_id, exc)
            return True
        if outcome is RenewOutcome.RENEWED:
            return True
        if outcome is RenewOutcome.LAPSED:
            try:
                return self._ownership.claim(sandbox_id)
            except OwnershipBackendError as exc:
                logger.warning("Failed to re-claim lapsed ownership lease for veFaaS sandbox %s: %s", sandbox_id, exc)
                return True
        return False

    def _verify_owned_lease_strict(self, sandbox_id: str) -> bool:
        """Authoritatively confirm we still hold ``own:`` for ``sandbox_id`` (fail closed on backend errors)."""
        outcome = self._ownership.renew(sandbox_id)
        if outcome is RenewOutcome.RENEWED:
            return True
        if outcome is RenewOutcome.LAPSED:
            return self._ownership.claim(sandbox_id)
        return False

    @contextmanager
    def _ownership_lease_heartbeat(self, sandbox_id: str) -> Iterator[dict[str, bool]]:
        """Keep ``sandbox_id``'s normal ownership lease alive across long resume/readiness waits."""
        state = {"lost": False}
        stop = threading.Event()
        interval = self._ownership_config.renewal_interval_seconds

        def _beat() -> None:
            while not stop.wait(interval):
                try:
                    if not self._refresh_owned_lease(sandbox_id):
                        state["lost"] = True
                        logger.warning("Lost ownership lease for veFaaS sandbox %s during resume", sandbox_id)
                        return
                except Exception as exc:
                    logger.warning("Failed to refresh ownership lease for veFaaS sandbox %s: %s", sandbox_id, self._redact(exc))

        thread: threading.Thread | None = None
        if interval > 0:
            thread = threading.Thread(
                target=_beat,
                name="vefaas-sandbox-resume-lease",
                daemon=True,
            )
            thread.start()
        try:
            yield state
        finally:
            stop.set()
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=5)
                if thread.is_alive():
                    logger.warning("veFaaS resume lease heartbeat for %s did not exit within 5s", sandbox_id)

    @contextmanager
    def _teardown_lease_heartbeat(self, sandbox_id: str) -> Iterator[dict[str, bool]]:
        """Keep ``sandbox_id``'s destructive teardown lease alive across long retirements."""
        state = {"lost": False, "exited": True}
        stop = threading.Event()
        interval = self._ownership_config.renewal_interval_seconds

        def _beat() -> None:
            while not stop.wait(interval):
                try:
                    if not self._ownership.claim(sandbox_id, for_destroy=True):
                        state["lost"] = True
                        logger.warning("Lost destructive teardown lease for veFaaS sandbox %s during retirement", sandbox_id)
                        return
                except Exception as exc:
                    logger.warning("Failed to refresh destructive teardown lease for veFaaS sandbox %s: %s", sandbox_id, self._redact(exc))

        thread: threading.Thread | None = None
        if interval > 0:
            thread = threading.Thread(
                target=_beat,
                name="vefaas-sandbox-teardown-lease",
                daemon=True,
            )
            thread.start()
        try:
            yield state
        finally:
            stop.set()
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=5)
                if thread.is_alive():
                    state["exited"] = False
                    logger.warning("veFaaS teardown lease heartbeat for %s did not exit within 5s", sandbox_id)

    def _confirm_remote_paused(
        self,
        function_id: str,
        remote_sandbox_id: str,
        *,
        deadline: float,
        refresh_lease: Callable[[], bool] | None = None,
    ) -> Literal["paused", "absent", "failed", "lost"]:
        """Poll ``DescribeSandbox`` until the instance confirms Paused, absent, failed, or lost."""
        client = self._get_client()
        while True:
            if refresh_lease is not None and not refresh_lease():
                return "lost"
            record = client.describe_sandbox(function_id, remote_sandbox_id)
            if record is None or record.is_terminal_failure:
                return "absent"
            if record.is_paused:
                return "paused"
            status_lower = record.status.strip().lower()
            if status_lower != "pausing" and not record.pending:
                return "failed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "failed"
            time.sleep(min(_POLL_STATUS_INTERVAL_SECONDS, remaining))

    def _wait_for_snapshot_ready(
        self,
        function_id: str,
        snapshot_id: str,
        *,
        deadline: float,
        refresh_lease: Callable[[], bool] | None = None,
    ) -> VeFaaSSnapshotRecord:
        """Poll ``DescribeSandboxSnapshot`` until the snapshot is Ready or terminates."""
        client = self._get_client()
        while True:
            if refresh_lease is not None and not refresh_lease():
                raise RuntimeError(f"Lost teardown lease while waiting for veFaaS snapshot {snapshot_id}")
            record = client.describe_sandbox_snapshot(function_id, snapshot_id)
            if record is None:
                raise _VeFaaSSnapshotSettledFailureError(f"veFaaS snapshot {snapshot_id} disappeared before becoming ready")
            if record.is_ready:
                return record
            if record.is_terminal_failure:
                raise _VeFaaSSnapshotSettledFailureError(f"veFaaS snapshot {snapshot_id} entered terminal state {record.status!r}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for veFaaS snapshot {snapshot_id} to become Ready")
            time.sleep(min(_POLL_STATUS_INTERVAL_SECONDS, remaining))

    def _prune_old_snapshots(
        self,
        function_id: str,
        sandbox_id: str,
        *,
        keep: int,
        refresh_lease: Callable[[], bool] | None = None,
    ) -> None:
        """Best-effort pruning of older ready snapshots belonging strictly to ``sandbox_id``."""
        if keep <= 0:
            return
        client = self._get_client()
        try:
            matching = self._list_scoped_snapshots(function_id, sandbox_id, status="Ready")
        except Exception as exc:
            logger.warning("Failed to list veFaaS snapshots for pruning %s: %s", sandbox_id, self._redact(exc))
            return
        if len(matching) <= keep:
            return
        matching.sort(key=_snapshot_sort_key, reverse=True)
        for stale in matching[keep:]:
            if refresh_lease is not None and not refresh_lease():
                return
            try:
                client.delete_sandbox_snapshot(function_id, stale.id)
            except Exception as exc:
                logger.warning("Failed to prune old veFaaS snapshot %s for %s: %s", stale.id, sandbox_id, self._redact(exc))

    def _snapshot_before_destroy(
        self,
        function_id: str,
        *,
        sandbox_id: str,
        remote_id: str,
        reason: str,
        refresh_lease: Callable[[], bool] | None = None,
    ) -> None:
        """Best-effort scoped snapshot before destroying an idle sandbox."""
        client = self._get_client()
        try:
            snapshot_id = client.create_sandbox_snapshot(
                function_id,
                remote_id,
                snapshot_type=self._config["snapshot_type"],
                retention_days=self._config["snapshot_retention_days"],
                metadata=self._scoped_metadata(sandbox_id),
            )
            self._wait_for_snapshot_ready(
                function_id,
                snapshot_id,
                deadline=time.monotonic() + self._config["snapshot_timeout"],
                refresh_lease=refresh_lease,
            )
            logger.info("Captured idle snapshot %s for veFaaS sandbox %s (remote=%s, %s)", snapshot_id, sandbox_id, remote_id, reason)
            self._prune_old_snapshots(
                function_id,
                sandbox_id,
                keep=self._config["max_snapshots_per_sandbox"],
                refresh_lease=refresh_lease,
            )
        except Exception as exc:
            logger.warning(
                "Failed to capture idle snapshot for veFaaS sandbox %s (remote=%s, %s); continuing teardown: %s",
                sandbox_id,
                remote_id,
                reason,
                self._redact(exc),
            )

    def _retire_warm_entry(
        self,
        tracked: _TrackedVeFaaSSandbox,
        *,
        reason: str,
        still_reapable: Callable[[], bool],
        pause: bool,
        snapshot: bool,
    ) -> bool:
        """Pause or snapshot-then-destroy an idle warm sandbox under full teardown fencing."""
        remote_id = tracked.remote_sandbox_id
        sandbox_id = tracked.sandbox_id
        if self._is_remote_snapshot_fenced(remote_id):
            return False
        with self._lock:
            if self._shutdown_called or not self._accepting:
                shutdown_active = True
            else:
                shutdown_active = False
                if sandbox_id in self._local_teardown or not still_reapable():
                    return False
                if remote_id in self._destroying_remote_ids or remote_id in self._mirroring_output_ids or remote_id in self._snapshotting_remote_ids:
                    return False
                self._local_teardown[sandbox_id] = self._local_teardown.get(sandbox_id, 0) + 1
                self._destroying_remote_ids.add(remote_id)
                self._pending_destroys[remote_id] = tracked
        if shutdown_active:
            return self._destroy_tracked(tracked, reason=reason, still_reapable=still_reapable, pop_warm=True)

        confirmed = False
        release_lease = False
        deferred_by_snapshot = False
        handle_closed = False
        try:
            claimed = self._ownership.claim(sandbox_id, for_destroy=True)
            if not claimed:
                logger.info("Skipping remote retirement for veFaaS sandbox %s (%s): owned by a peer", sandbox_id, reason)
                confirmed = True
            elif self._is_remote_snapshot_fenced(remote_id):
                logger.info("Deferring remote retirement for veFaaS sandbox %s (remote=%s, %s): snapshot fence active", sandbox_id, remote_id, reason)
                deferred_by_snapshot = True
                self._restore_deferred_teardown_lease(sandbox_id, context="deferred warm retirement")
            else:
                tracked.sandbox.close()
                handle_closed = True
                release_lease = True
                needs_kill = True
                function_id = self._config["function_id"]
                client = self._get_client()
                with self._teardown_lease_heartbeat(sandbox_id) as heartbeat:

                    def _refresh_teardown_lease() -> bool:
                        if heartbeat["lost"]:
                            return False
                        try:
                            if not self._ownership.claim(sandbox_id, for_destroy=True):
                                heartbeat["lost"] = True
                                return False
                            return True
                        except OwnershipBackendError as exc:
                            logger.warning("Failed to refresh destructive teardown lease for veFaaS sandbox %s: %s", sandbox_id, exc)
                            return True

                    if pause:
                        try:
                            client.pause_sandbox(function_id, remote_id)
                            pause_state = self._confirm_remote_paused(
                                function_id,
                                remote_id,
                                deadline=time.monotonic() + self._config["ready_timeout"],
                                refresh_lease=_refresh_teardown_lease,
                            )
                            if pause_state == "lost":
                                logger.warning("Skipping remote kill for veFaaS sandbox %s (remote=%s, %s): teardown lease lost during pause", sandbox_id, remote_id, reason)
                                confirmed = True
                                needs_kill = False
                                release_lease = False
                            elif pause_state in {"paused", "absent"}:
                                confirmed = True
                                needs_kill = False
                                if pause_state == "paused":
                                    logger.info("Paused idle veFaaS sandbox %s (remote=%s, %s)", sandbox_id, remote_id, reason)
                            else:
                                logger.warning(
                                    "veFaaS sandbox %s (remote=%s) did not reach Paused state (%s); falling back to KillSandbox",
                                    sandbox_id,
                                    remote_id,
                                    reason,
                                )
                        except VeFaaSSandboxNotFoundError:
                            confirmed = True
                            needs_kill = False
                        except Exception as exc:
                            logger.warning(
                                "Failed to pause idle veFaaS sandbox %s (remote=%s, %s); falling back to KillSandbox: %s",
                                sandbox_id,
                                remote_id,
                                reason,
                                self._redact(exc),
                            )

                    if needs_kill and snapshot:
                        self._snapshot_before_destroy(
                            function_id,
                            sandbox_id=sandbox_id,
                            remote_id=remote_id,
                            reason=reason,
                            refresh_lease=_refresh_teardown_lease,
                        )

                    if needs_kill:
                        if heartbeat["lost"] or not self._ownership.claim(sandbox_id, for_destroy=True):
                            logger.warning(
                                "Skipping remote kill for veFaaS sandbox %s (remote=%s, %s): teardown lease lost to a peer during retirement",
                                sandbox_id,
                                remote_id,
                                reason,
                            )
                            confirmed = True
                            release_lease = False
                        else:
                            client.kill_sandbox(function_id, remote_id)
                            if self._confirm_remote_absent(function_id, remote_id):
                                confirmed = True
                            else:
                                logger.warning(
                                    "veFaaS sandbox %s (remote=%s) still present after KillSandbox (%s); keeping quarantine fence",
                                    sandbox_id,
                                    remote_id,
                                    reason,
                                )
                if not heartbeat["exited"]:
                    release_lease = False
                    confirmed = False
        except Exception as exc:
            logger.warning("Failed to retire veFaaS sandbox %s (remote=%s, %s): %s", sandbox_id, remote_id, reason, self._redact(exc))
        finally:
            if confirmed and release_lease:
                try:
                    self._ownership.release(sandbox_id)
                except OwnershipBackendError as exc:
                    logger.warning("Failed to release ownership lease for retired veFaaS sandbox %s: %s", sandbox_id, exc)
                    confirmed = False
            with self._lock:
                remaining_teardowns = self._local_teardown.get(sandbox_id, 1) - 1
                if remaining_teardowns <= 0:
                    self._local_teardown.pop(sandbox_id, None)
                else:
                    self._local_teardown[sandbox_id] = remaining_teardowns
                if not deferred_by_snapshot and self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked:
                    self._warm_pool.pop(sandbox_id, None)
                self._destroying_remote_ids.discard(remote_id)
                if deferred_by_snapshot:
                    self._pending_destroys.pop(remote_id, None)
                elif confirmed:
                    self._pending_destroys.pop(remote_id, None)
                    bucket = self._quarantined_remote_ids.get(sandbox_id)
                    if bucket is not None:
                        bucket.discard(remote_id)
                        if not bucket:
                            self._quarantined_remote_ids.pop(sandbox_id, None)
                else:
                    self._quarantined_remote_ids.setdefault(sandbox_id, set()).add(remote_id)
            self._persist_quarantine_state()
            if not handle_closed and not deferred_by_snapshot:
                tracked.sandbox.close()
        return not deferred_by_snapshot

    def _clear_unsynced_remote_locked(self, sandbox_id: str, remote_id: str) -> bool:
        bucket = self._unsynced_remote_ids.get(sandbox_id)
        if bucket is None or remote_id not in bucket:
            return False
        bucket.discard(remote_id)
        if not bucket:
            self._unsynced_remote_ids.pop(sandbox_id, None)
        return True

    def _drain_quarantine_for_scope(self, sandbox_id: str) -> None:
        with self._lock:
            pending_sync = self._pending_sync_releases.get(sandbox_id)
        if pending_sync is not None:
            if self._attempt_user_data_sync(pending_sync):
                with self._lock:
                    if self._pending_sync_releases.get(sandbox_id) is pending_sync:
                        self._pending_sync_releases.pop(sandbox_id, None)
                        self._pending_destroys[pending_sync.remote_sandbox_id] = pending_sync
                        self._clear_unsynced_remote_locked(sandbox_id, pending_sync.remote_sandbox_id)
                self._persist_quarantine_state()
            elif self._confirm_absent_best_effort(self._config.get("function_id"), pending_sync.remote_sandbox_id):
                with self._lock:
                    if self._pending_sync_releases.get(sandbox_id) is pending_sync:
                        self._pending_sync_releases.pop(sandbox_id, None)
                    self._clear_unsynced_remote_locked(sandbox_id, pending_sync.remote_sandbox_id)
                    q_bucket = self._quarantined_remote_ids.get(sandbox_id)
                    if q_bucket is not None:
                        q_bucket.discard(pending_sync.remote_sandbox_id)
                        if not q_bucket:
                            self._quarantined_remote_ids.pop(sandbox_id, None)
                    release_empty = not self._has_local_owned_generation_locked(sandbox_id) and not self._quarantined_remote_ids.get(sandbox_id)
                pending_sync.sandbox.close()
                self._persist_quarantine_state()
                if release_empty:
                    self._release_ownership_best_effort(sandbox_id, context="absent pending sync sandbox")
            else:
                raise VeFaaSWriterFencedError(
                    f"Cannot replace veFaaS sandbox {sandbox_id}: release synchronization for remote {pending_sync.remote_sandbox_id} has not completed",
                    sandbox_id=sandbox_id,
                    remote_ids=(pending_sync.remote_sandbox_id,),
                )

        with self._lock:
            quarantined_set = set(self._quarantined_remote_ids.get(sandbox_id, set()))
            quarantined_set.update(self._unsynced_remote_ids.get(sandbox_id, set()))
            quarantined_set.update(rid for rid, entry in self._pending_destroys.items() if entry.sandbox_id == sandbox_id)
            quarantined_set.update(rid for rid, rb in self._pending_rollbacks.items() if rb.sandbox_id == sandbox_id)
            quarantined = sorted(quarantined_set)
            scope_fenced = sandbox_id in self._quarantined_scopes
        if not quarantined and not scope_fenced:
            return

        if not self._ownership.claim(sandbox_id, for_destroy=True):
            raise VeFaaSWriterFencedError(
                f"Cannot reconcile quarantined veFaaS scope {sandbox_id}: owned by a live peer",
                sandbox_id=sandbox_id,
                remote_ids=tuple(quarantined),
            )

        function_id, _ = self._require_provisioning_settings()
        client = self._get_client()
        discovered_any = False
        if scope_fenced:
            expected_metadata = {
                META_KEY_PROVIDER: META_VAL_PROVIDER,
                META_KEY_SANDBOX_ID: sandbox_id,
            }
            try:
                records = client.list_sandboxes(function_id, metadata=expected_metadata)
            except Exception as exc:
                raise VeFaaSWriterFencedError(
                    f"Cannot reconcile quarantined veFaaS scope {sandbox_id}: {self._redact(exc)}",
                    sandbox_id=sandbox_id,
                    remote_ids=tuple(quarantined),
                ) from exc
            discovered_ids: list[str] = []
            for record in records:
                if record.is_terminal_failure:
                    continue
                if any(record.metadata.get(k) != v for k, v in expected_metadata.items()):
                    continue
                discovered_ids.append(record.id)
            if discovered_ids:
                discovered_any = True
                with self._lock:
                    bucket = self._quarantined_remote_ids.setdefault(sandbox_id, set())
                    bucket.update(discovered_ids)
                    quarantined = sorted(bucket | set(quarantined))
                self._persist_quarantine_state()
            elif not quarantined:
                # Unknown-outcome CreateSandbox without a returned ID cannot be
                # unlocked from a single empty ListSandboxes response. Keep the
                # shared cross-worker claim held until reconciliation or release_quarantine().
                raise VeFaaSWriterFencedError(
                    f"veFaaS scope {sandbox_id} is writer-fenced after an unknown-outcome CreateSandbox; confirm absence before calling release_quarantine()",
                    sandbox_id=sandbox_id,
                )

        still_present: list[str] = []
        unsynced_still_present: list[str] = []
        deferred_snapshot_fence = False
        for remote_id in quarantined:
            with self._lock:
                pending_rollback = self._pending_rollbacks.get(remote_id)
                pending_destroy = self._pending_destroys.get(remote_id)
                is_unsynced = remote_id in self._unsynced_remote_ids.get(sandbox_id, set())
            if is_unsynced:
                # Never auto-kill an unsynced remote sandbox after reload/restart; only
                # clear it automatically if DescribeSandbox confirms it is already absent.
                if self._confirm_absent_best_effort(function_id, remote_id):
                    with self._lock:
                        self._clear_unsynced_remote_locked(sandbox_id, remote_id)
                        bucket = self._quarantined_remote_ids.get(sandbox_id)
                        if bucket is not None:
                            bucket.discard(remote_id)
                            if not bucket:
                                self._quarantined_remote_ids.pop(sandbox_id, None)
                    self._persist_quarantine_state()
                else:
                    still_present.append(remote_id)
                    unsynced_still_present.append(remote_id)
                continue
            if pending_rollback is not None:
                if not self._cleanup_rollback(pending_rollback, reason="drain_quarantine", require_pending=True):
                    with self._lock:
                        if remote_id in self._pending_rollbacks or remote_id in self._quarantined_remote_ids.get(sandbox_id, set()):
                            still_present.append(remote_id)
                continue
            if pending_destroy is not None:
                self._destroy_tracked(pending_destroy, reason="drain_quarantine", require_pending=True)
                with self._lock:
                    is_still_pending = remote_id in self._pending_destroys or remote_id in self._quarantined_remote_ids.get(sandbox_id, set())
                    snap_active = remote_id in self._snapshotting_remote_ids
                if is_still_pending:
                    still_present.append(remote_id)
                    if snap_active or self._is_remote_snapshot_fenced(remote_id):
                        deferred_snapshot_fence = True
                continue
            if self._is_remote_snapshot_fenced(remote_id):
                still_present.append(remote_id)
                deferred_snapshot_fence = True
                continue
            try:
                client.kill_sandbox(function_id, remote_id)
                if self._confirm_remote_absent(function_id, remote_id):
                    with self._lock:
                        bucket = self._quarantined_remote_ids.get(sandbox_id)
                        if bucket is not None:
                            bucket.discard(remote_id)
                            if not bucket:
                                self._quarantined_remote_ids.pop(sandbox_id, None)
                    self._persist_quarantine_state()
                else:
                    still_present.append(remote_id)
            except Exception as exc:
                raise VeFaaSWriterFencedError(
                    f"Cannot replace quarantined veFaaS sandbox {sandbox_id} (remote={remote_id}): {self._redact(exc)}",
                    sandbox_id=sandbox_id,
                    remote_ids=(remote_id,),
                ) from exc
        if still_present:
            if unsynced_still_present:
                raise VeFaaSWriterFencedError(
                    f"Unsynced veFaaS sandbox generation(s) remain preserved for {sandbox_id}: {', '.join(unsynced_still_present)}; confirm absence before calling release_quarantine()",
                    sandbox_id=sandbox_id,
                    remote_ids=tuple(still_present),
                )
            if deferred_snapshot_fence:
                self._restore_deferred_teardown_lease(sandbox_id, context="deferred snapshot teardown during quarantine drain")
            raise VeFaaSWriterFencedError(
                f"Quarantined veFaaS sandbox generation(s) still active for {sandbox_id}: {', '.join(still_present)}",
                sandbox_id=sandbox_id,
                remote_ids=tuple(still_present),
            )
        if scope_fenced:
            if not discovered_any:
                raise VeFaaSWriterFencedError(
                    f"veFaaS scope {sandbox_id} remains writer-fenced after an unknown-outcome CreateSandbox; confirm absence before calling release_quarantine()",
                    sandbox_id=sandbox_id,
                )
            with self._lock:
                self._quarantined_scopes.discard(sandbox_id)
            self._persist_quarantine_state()
        self._release_ownership_best_effort(sandbox_id, context="drained quarantine")

    def _destroy_tracked(
        self,
        tracked: _TrackedVeFaaSSandbox,
        *,
        reason: str,
        still_reapable: Callable[[], bool] | None = None,
        pop_warm: bool = False,
        require_pending: bool = False,
    ) -> bool:
        remote_id = tracked.remote_sandbox_id
        sandbox_id = tracked.sandbox_id
        if pop_warm and self._is_remote_snapshot_fenced(remote_id):
            return False
        quarantine_on_early_defer = False
        with self._lock:
            if require_pending and self._pending_destroys.get(remote_id) is not tracked:
                return False
            if still_reapable is not None and (sandbox_id in self._local_teardown or not still_reapable()):
                return False
            if remote_id in self._destroying_remote_ids or remote_id in self._mirroring_output_ids or remote_id in self._snapshotting_remote_ids:
                if pop_warm:
                    return False
                self._pending_destroys[remote_id] = tracked
                self._quarantined_remote_ids.setdefault(sandbox_id, set()).add(remote_id)
                quarantine_on_early_defer = True
            else:
                self._local_teardown[sandbox_id] = self._local_teardown.get(sandbox_id, 0) + 1
                self._destroying_remote_ids.add(remote_id)
                self._pending_destroys[remote_id] = tracked
        if quarantine_on_early_defer:
            self._persist_quarantine_state()
            return False

        confirmed = False
        release_lease = False
        deferred_by_snapshot = False
        handle_closed = False
        try:
            claimed = self._ownership.claim(sandbox_id, for_destroy=True)
            if not claimed:
                # Owned by a live peer: never destroy remotely; drop local pending state.
                logger.info("Skipping remote kill for veFaaS sandbox %s (%s): owned by a peer", sandbox_id, reason)
                confirmed = True
            elif self._is_remote_snapshot_fenced(remote_id):
                logger.info("Deferring remote kill for veFaaS sandbox %s (remote=%s, %s): snapshot fence active", sandbox_id, remote_id, reason)
                deferred_by_snapshot = True
                self._restore_deferred_teardown_lease(sandbox_id, context="deferred teardown")
            else:
                tracked.sandbox.close()
                handle_closed = True
                release_lease = True
                function_id = self._config["function_id"]
                self._get_client().kill_sandbox(function_id, remote_id)
                if self._confirm_remote_absent(function_id, remote_id):
                    confirmed = True
                else:
                    logger.warning("veFaaS sandbox %s (remote=%s) still present after KillSandbox (%s); keeping quarantine fence", sandbox_id, remote_id, reason)
        except Exception as exc:
            logger.warning("Failed to destroy veFaaS sandbox %s (remote=%s, %s): %s", sandbox_id, remote_id, reason, self._redact(exc))
        finally:
            if confirmed and release_lease:
                try:
                    self._ownership.release(sandbox_id)
                except OwnershipBackendError as exc:
                    logger.warning("Failed to release ownership lease for destroyed veFaaS sandbox %s: %s", sandbox_id, exc)
                    confirmed = False
            with self._lock:
                remaining_teardowns = self._local_teardown.get(sandbox_id, 1) - 1
                if remaining_teardowns <= 0:
                    self._local_teardown.pop(sandbox_id, None)
                else:
                    self._local_teardown[sandbox_id] = remaining_teardowns
                if pop_warm and not deferred_by_snapshot and self._warm_pool.get(sandbox_id, (None, 0.0))[0] is tracked:
                    self._warm_pool.pop(sandbox_id, None)
                self._destroying_remote_ids.discard(remote_id)
                if deferred_by_snapshot:
                    if pop_warm:
                        self._pending_destroys.pop(remote_id, None)
                    else:
                        self._quarantined_remote_ids.setdefault(sandbox_id, set()).add(remote_id)
                elif confirmed:
                    self._pending_destroys.pop(remote_id, None)
                    bucket = self._quarantined_remote_ids.get(sandbox_id)
                    if bucket is not None:
                        bucket.discard(remote_id)
                        if not bucket:
                            self._quarantined_remote_ids.pop(sandbox_id, None)
                else:
                    self._quarantined_remote_ids.setdefault(sandbox_id, set()).add(remote_id)
            self._persist_quarantine_state()
            if not handle_closed and not deferred_by_snapshot:
                tracked.sandbox.close()
        return not deferred_by_snapshot

    def _storage_prefix_for_scope(self, sandbox_id: str) -> str | None:
        tos_cfg = self._config.get("tos_mount")
        if not tos_cfg:
            return None
        prefix = tos_cfg["prefix"]
        return f"s3://{tos_cfg['bucket']}/{prefix}/{sandbox_id}/" if prefix else f"s3://{tos_cfg['bucket']}/{sandbox_id}/"

    def delete_scoped_unit(
        self,
        sandbox_id: str,
        *,
        revoke_key: Callable[[], None] | None = None,
        purge_storage: Callable[[str | None], None] | None = None,
    ) -> dict[str, Any]:
        """Run strict verifiable unit teardown and return a deletion receipt.

        Order:
        1. Invoke ``revoke_key()`` (if supplied) so no late request spawns a replacement.
        2. Reject if an output mirror, snapshot, or unknown-outcome create fence blocks teardown.
        3. Kill every active/warm/pending/discovered remote sandbox for ``sandbox_id`` and
           confirm absence authoritatively via ``DescribeSandbox`` before proceeding.
        4. Release the ownership lease.
        5. Delete all metadata-verified snapshots belonging to ``sandbox_id``.
        6. Invoke ``purge_storage(storage_prefix)`` (if supplied) only after steps 1-5 succeed.
        """
        if not isinstance(sandbox_id, str) or not sandbox_id.strip():
            raise ValueError("sandbox_id must be a non-empty string")
        scope = sandbox_id.strip()

        if revoke_key is not None:
            revoke_key()

        with self._acquire_serializer.hold(scope):
            function_id, _ = self._require_provisioning_settings()
            client = self._get_client()

            with self._lock:
                tracked_entries: list[_TrackedVeFaaSSandbox] = []
                for candidate in (
                    self._sandboxes.get(scope),
                    self._warm_pool.get(scope, (None, 0.0))[0],
                    self._pending_sync_releases.get(scope),
                ):
                    if candidate is not None and candidate not in tracked_entries:
                        tracked_entries.append(candidate)
                for entry in self._pending_destroys.values():
                    if entry.sandbox_id == scope and entry not in tracked_entries:
                        tracked_entries.append(entry)

                in_flight_remote_ids = {entry.remote_sandbox_id for entry in tracked_entries if entry.remote_sandbox_id in self._mirroring_output_ids or entry.remote_sandbox_id in self._snapshotting_remote_ids}
                if in_flight_remote_ids:
                    raise VeFaaSWriterFencedError(
                        f"Cannot delete veFaaS unit {scope}: mirror or snapshot in progress for {', '.join(sorted(in_flight_remote_ids))}",
                        sandbox_id=scope,
                        remote_ids=tuple(sorted(in_flight_remote_ids)),
                    )

                remote_ids: set[str] = {entry.remote_sandbox_id for entry in tracked_entries}
                remote_ids.update(rid for rid, rb in self._pending_rollbacks.items() if rb.sandbox_id == scope)
                remote_ids.update(self._quarantined_remote_ids.get(scope, set()))

            fenced_remotes = sorted(rid for rid in remote_ids if self._is_remote_snapshot_fenced(rid))
            if fenced_remotes:
                raise VeFaaSWriterFencedError(
                    f"Cannot delete veFaaS unit {scope}: snapshot fence active for {', '.join(fenced_remotes)}",
                    sandbox_id=scope,
                    remote_ids=tuple(fenced_remotes),
                )

            if not self._ownership.claim(scope, for_destroy=True):
                raise VeFaaSWriterFencedError(
                    f"Cannot delete veFaaS unit {scope}: owned by a live peer",
                    sandbox_id=scope,
                    remote_ids=tuple(sorted(remote_ids)),
                )

            expected_metadata = {
                META_KEY_PROVIDER: META_VAL_PROVIDER,
                META_KEY_SANDBOX_ID: scope,
            }
            try:
                discovered = client.list_sandboxes(function_id, metadata=expected_metadata)
                discovered_non_terminal: set[str] = set()
                for record in discovered:
                    if record.is_terminal_failure:
                        continue
                    if any(record.metadata.get(k) != v for k, v in expected_metadata.items()):
                        continue
                    discovered_non_terminal.add(record.id)

                with self._lock:
                    tracked_entries = []
                    for candidate in (
                        self._sandboxes.get(scope),
                        self._warm_pool.get(scope, (None, 0.0))[0],
                        self._pending_sync_releases.get(scope),
                    ):
                        if candidate is not None and candidate not in tracked_entries:
                            tracked_entries.append(candidate)
                    for entry in self._pending_destroys.values():
                        if entry.sandbox_id == scope and entry not in tracked_entries:
                            tracked_entries.append(entry)

                    remote_ids = {entry.remote_sandbox_id for entry in tracked_entries}
                    remote_ids.update(rid for rid, rb in self._pending_rollbacks.items() if rb.sandbox_id == scope)
                    remote_ids.update(self._quarantined_remote_ids.get(scope, set()))
                    remote_ids.update(discovered_non_terminal)
                    scope_fenced = scope in self._quarantined_scopes
                    in_flight_remote_ids = {rid for rid in remote_ids if rid in self._mirroring_output_ids or rid in self._snapshotting_remote_ids}

                if in_flight_remote_ids:
                    raise VeFaaSWriterFencedError(
                        f"Cannot delete veFaaS unit {scope}: mirror or snapshot in progress for {', '.join(sorted(in_flight_remote_ids))}",
                        sandbox_id=scope,
                        remote_ids=tuple(sorted(in_flight_remote_ids)),
                    )

                fenced_remotes = sorted(rid for rid in remote_ids if self._is_remote_snapshot_fenced(rid))
                if fenced_remotes:
                    raise VeFaaSWriterFencedError(
                        f"Cannot delete veFaaS unit {scope}: snapshot fence active for {', '.join(fenced_remotes)}",
                        sandbox_id=scope,
                        remote_ids=tuple(fenced_remotes),
                    )

                if scope_fenced and not remote_ids:
                    raise VeFaaSWriterFencedError(
                        f"Cannot delete veFaaS unit {scope}: writer-fenced after an unknown-outcome CreateSandbox",
                        sandbox_id=scope,
                    )
            except Exception:
                with self._lock:
                    restore_own = self._has_local_owned_generation_locked(scope)
                if restore_own:
                    self._restore_deferred_teardown_lease(scope, context="aborted delete before teardown")
                else:
                    self._release_ownership_best_effort(scope, context="aborted delete before teardown")
                raise

            killed_remote_ids: list[str] = []
            still_present: list[str] = []
            teardown_reserved = False
            release_on_exit = False
            delete_succeeded = False
            with self._lock:
                detached_active = self._sandboxes.pop(scope, None)
                detached_warm = self._warm_pool.pop(scope, None)
                detached_sync = self._pending_sync_releases.pop(scope, None)
                self._acquire_epoch.pop(scope, None)
                for key in [k for k, v in self._thread_sandboxes.items() if v == scope]:
                    self._thread_sandboxes.pop(key, None)
                for detached in (
                    detached_active,
                    detached_warm[0] if detached_warm is not None else None,
                    detached_sync,
                ):
                    if detached is not None:
                        self._pending_destroys[detached.remote_sandbox_id] = detached
                        if detached not in tracked_entries:
                            tracked_entries.append(detached)
                        remote_ids.add(detached.remote_sandbox_id)
                if remote_ids:
                    self._local_teardown[scope] = self._local_teardown.get(scope, 0) + 1
                    teardown_reserved = True
                    self._quarantined_remote_ids.setdefault(scope, set()).update(remote_ids)
            heartbeat: dict[str, bool] = {"lost": False, "exited": True}
            try:
                with self._teardown_lease_heartbeat(scope) as hb:
                    heartbeat = hb
                    try:
                        for entry in tracked_entries:
                            entry.sandbox.close()
                        if remote_ids:
                            self._persist_quarantine_state()
                        for remote_id in sorted(remote_ids):
                            try:
                                client.kill_sandbox(function_id, remote_id)
                                if self._confirm_remote_absent(function_id, remote_id):
                                    killed_remote_ids.append(remote_id)
                                    with self._lock:
                                        self._pending_destroys.pop(remote_id, None)
                                        self._pending_rollbacks.pop(remote_id, None)
                                        self._clear_unsynced_remote_locked(scope, remote_id)
                                        bucket = self._quarantined_remote_ids.get(scope)
                                        if bucket is not None:
                                            bucket.discard(remote_id)
                                            if not bucket:
                                                self._quarantined_remote_ids.pop(scope, None)
                                    self._persist_quarantine_state()
                                else:
                                    still_present.append(remote_id)
                            except Exception as exc:
                                raise VeFaaSWriterFencedError(
                                    f"Failed to confirm veFaaS sandbox {remote_id} absent during delete of {scope}: {self._redact(exc)}",
                                    sandbox_id=scope,
                                    remote_ids=(remote_id,),
                                ) from exc
                        if still_present:
                            raise VeFaaSWriterFencedError(
                                f"Cannot finish deleting veFaaS unit {scope}: remote generation(s) still active: {', '.join(still_present)}",
                                sandbox_id=scope,
                                remote_ids=tuple(still_present),
                            )
                        if scope_fenced and discovered_non_terminal:
                            with self._lock:
                                self._quarantined_scopes.discard(scope)
                            self._persist_quarantine_state()
                    finally:
                        if teardown_reserved:
                            with self._lock:
                                remaining_teardowns = self._local_teardown.get(scope, 1) - 1
                                if remaining_teardowns <= 0:
                                    self._local_teardown.pop(scope, None)
                                else:
                                    self._local_teardown[scope] = remaining_teardowns

                    # Keep the destructive claim held across snapshot discovery,
                    # snapshot deletion, and storage purge so no peer can mount the
                    # same writable TOS prefix before purge finishes.
                    release_on_exit = True
                    snapshots = self._list_scoped_snapshots(function_id, scope)
                    deleted_snapshot_ids: list[str] = []
                    snapshot_errors: list[str] = []
                    for snap in snapshots:
                        try:
                            client.delete_sandbox_snapshot(function_id, snap.id)
                            deleted_snapshot_ids.append(snap.id)
                        except Exception as exc:
                            snapshot_errors.append(f"{snap.id}: {self._redact(exc)}")
                    if snapshot_errors:
                        raise RuntimeError(f"Failed to delete metadata-verified snapshots for veFaaS unit {scope}: {'; '.join(snapshot_errors)}")

                    storage_prefix = self._storage_prefix_for_scope(scope)
                    storage_purged = False
                    if purge_storage is not None:
                        if heartbeat["lost"] or not self._ownership.claim(scope, for_destroy=True):
                            raise VeFaaSWriterFencedError(
                                f"Cannot purge storage for veFaaS unit {scope}: lost destructive ownership claim",
                                sandbox_id=scope,
                            )
                        purge_storage(storage_prefix)
                        storage_purged = True

                    delete_succeeded = True
                    return {
                        "sandbox_id": scope,
                        "killed_remote_ids": killed_remote_ids,
                        "deleted_snapshot_ids": deleted_snapshot_ids,
                        "storage_prefix": storage_prefix,
                        "storage_purged": storage_purged,
                    }
            finally:
                # Release only after _teardown_lease_heartbeat has stopped its thread so
                # a late heartbeat beat cannot re-claim the scope after deletion finishes.
                if release_on_exit and heartbeat["exited"] and not heartbeat["lost"]:
                    if delete_succeeded:
                        self._ownership.release(scope)
                    else:
                        with self._lock:
                            keep_claim = self._has_local_owned_generation_locked(scope)
                        if not keep_claim:
                            self._release_ownership_best_effort(scope, context="delete_scoped_unit exit")

    def delete_thread_storage(self, thread_id: str, *, user_id: str | None) -> None:
        """Verifiably kill remote sandboxes and delete metadata-verified snapshots for a thread."""
        sandbox_id = self._sandbox_id(thread_id, user_id)
        self.delete_scoped_unit(sandbox_id)

    def _retry_pending_destroys(self) -> None:
        with self._lock:
            pending = list(self._pending_destroys.values())
            pending_rollbacks = list(self._pending_rollbacks.values())
        for tracked in pending:
            self._destroy_tracked(tracked, reason="retry_destroy", require_pending=True)
        for rollback in pending_rollbacks:
            self._cleanup_rollback(rollback, reason="retry_rollback", require_pending=True)

    # ── Upload-based file restoration & per-agent skills isolation ───────

    @staticmethod
    def _add_tree_to_tar(archive: tarfile.TarFile, source: Path, arc_prefix: str, budget: _UploadBudget) -> bool:
        complete = True
        for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
            dirnames.sort()
            filenames.sort()
            current_dir = Path(dirpath)
            rel_dir = current_dir.relative_to(source)
            # Prune symlinked directories so a local link cannot smuggle host files.
            kept_dirs: list[str] = []
            for dname in dirnames:
                candidate = current_dir / dname
                if candidate.is_symlink():
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in filenames:
                file_path = current_dir / fname
                if file_path.is_symlink():
                    continue
                try:
                    st = file_path.stat()
                except OSError:
                    logger.warning("Skipping unreadable file %r while packing veFaaS %s", file_path, arc_prefix)
                    complete = False
                    continue
                if not stat.S_ISREG(st.st_mode):
                    complete = False
                    continue
                if not budget.admit(st.st_size):
                    return False
                rel_file = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                arcname = f"{arc_prefix}/{rel_file}"
                try:
                    archive.add(file_path, arcname=arcname, recursive=False)
                except OSError:
                    logger.warning("Skipping unreadable file %r while adding to veFaaS %s archive", file_path, arc_prefix)
                    complete = False
                    continue
        return complete

    def _upload_trees_detailed(
        self,
        sandbox: AioSandbox,
        sources: list[tuple[Path, str]],
        *,
        dest_root: str,
        replace: tuple[str, ...] = (),
        read_only: bool = False,
    ) -> tuple[bool, dict[str, bool]]:
        budget = _UploadBudget(max_files=_MAX_UPLOAD_FILES, max_bytes=_MAX_UPLOAD_BYTES)
        complete = True
        per_source: dict[str, bool] = {}
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for source, arc_prefix in sources:
                for part in (source, *source.parents):
                    if part.is_symlink():
                        raise ValueError(f"Refusing symlinked upload root for {arc_prefix}")
                if not complete:
                    per_source[arc_prefix] = False
                    continue
                if not source.is_dir():
                    per_source[arc_prefix] = True
                    continue
                src_ok = self._add_tree_to_tar(archive, source, arc_prefix, budget)
                per_source[arc_prefix] = src_ok
                if not src_ok:
                    complete = False

        if not complete and replace:
            return False, per_source
        if budget.files == 0 and not replace:
            return complete, per_source

        token = uuid.uuid4().hex
        remote_tar = f"/tmp/deerflow-vefaas-{token}.tar.gz"
        sandbox.update_file(remote_tar, buffer.getvalue())

        quoted_root = shlex.quote(dest_root)
        quoted_tar = shlex.quote(remote_tar)
        # Always run in a subshell with ``set +e`` outside so ``set -e``, ``trap EXIT``,
        # and ``exit`` never poison AioSandbox's persistent PTY shell session.
        # Pass ``-p`` to preserve POSIX executable bits regardless of container umask.
        if replace:
            staging_dir = f"{dest_root}/.vefaas-stage-{token}"
            quoted_stage = shlex.quote(staging_dir)
            stage_dirs = " ".join(shlex.quote(f"{staging_dir}/{name}") for name in replace)
            swap_steps = " ".join(
                (f"chmod -R -- u+w {shlex.quote(f'{dest_root}/{name}')} 2>/dev/null || true; " if read_only else "")
                + f"rm -rf -- {shlex.quote(f'{dest_root}/{name}')}; mv -- {shlex.quote(f'{staging_dir}/{name}')} {shlex.quote(f'{dest_root}/{name}')};"
                + (f" chmod -R -- a-w {shlex.quote(f'{dest_root}/{name}')};" if read_only else "")
                for name in replace
            )
            script = (
                f"set +e; ( set -e; trap 'rm -rf -- {quoted_tar} {quoted_stage}' EXIT; "
                f"if [ -L {quoted_root} ]; then echo 'Refusing symlinked destination' >&2; exit 2; fi; "
                f"mkdir -p -- {quoted_root} {quoted_stage} {stage_dirs}; "
                f"tar -xzpf {quoted_tar} -C {quoted_stage} --no-same-owner; "
                f"{swap_steps} echo UPLOAD_OK )"
            )
        else:
            unlock_root = f"chmod -R -- u+w {quoted_root} 2>/dev/null || true; " if read_only else ""
            lock_root = f"chmod -R -- a-w {quoted_root}; " if read_only else ""
            script = (
                f"set +e; ( set -e; trap 'rm -f -- {quoted_tar}' EXIT; "
                f"if [ -L {quoted_root} ]; then echo 'Refusing symlinked destination' >&2; exit 2; fi; "
                f"mkdir -p -- {quoted_root}; "
                f"{unlock_root}"
                f"tar -xzpf {quoted_tar} -C {quoted_root} --no-same-owner; "
                f"{lock_root}echo UPLOAD_OK )"
            )
        output = sandbox.execute_command(script)
        if "UPLOAD_OK" not in output:
            raise RuntimeError(f"veFaaS upload into {dest_root} failed: {output[:200]}")
        return complete, per_source

    def _upload_trees(
        self,
        sandbox: AioSandbox,
        sources: list[tuple[Path, str]],
        *,
        dest_root: str,
        replace: tuple[str, ...] = (),
        read_only: bool = False,
    ) -> bool:
        complete, _ = self._upload_trees_detailed(
            sandbox,
            sources,
            dest_root=dest_root,
            replace=replace,
            read_only=read_only,
        )
        return complete

    def _restore_thread_files(self, sandbox: AioSandbox, *, thread_id: str, user_id: str) -> bool:
        from deerflow.config.paths import get_paths

        paths = get_paths()
        # Pack workspace/ BEFORE uploads/ so large uploads cannot starve workspace restoration.
        sources = [
            (paths.sandbox_work_dir(thread_id, user_id=user_id), "workspace"),
            (paths.sandbox_uploads_dir(thread_id, user_id=user_id), "uploads"),
            (paths.sandbox_outputs_dir(thread_id, user_id=user_id), "outputs"),
        ]
        complete, per_source = self._upload_trees_detailed(sandbox, sources, dest_root=USER_DATA_ROOT)
        if not complete:
            logger.warning(
                "Thread files for veFaaS sandbox %s exceed %d files or %d bytes; remaining files were skipped",
                sandbox.id,
                _MAX_UPLOAD_FILES,
                _MAX_UPLOAD_BYTES,
            )
        return per_source.get("workspace", False)

    def _replace_thread_workspace(self, sandbox: AioSandbox, *, thread_id: str, user_id: str) -> bool:
        """Replace remote workspace/ with the authoritative host workspace/."""
        from deerflow.config.paths import get_paths

        paths = get_paths()
        sources = [(paths.sandbox_work_dir(thread_id, user_id=user_id), "workspace")]
        complete, per_source = self._upload_trees_detailed(
            sandbox,
            sources,
            dest_root=USER_DATA_ROOT,
            replace=("workspace",),
        )
        if not complete:
            logger.warning(
                "Host workspace for veFaaS sandbox %s could not be fully restored (exceeded %d files, %d bytes, or skipped entries); keeping remote workspace intact",
                sandbox.id,
                _MAX_UPLOAD_FILES,
                _MAX_UPLOAD_BYTES,
            )
        return complete and per_source.get("workspace", False)

    def _restore_thread_outputs(self, sandbox: AioSandbox, *, thread_id: str, user_id: str) -> None:
        """Sync host outputs into a sandbox without overwriting workspace."""
        from deerflow.config.paths import get_paths

        paths = get_paths()
        sources = [(paths.sandbox_outputs_dir(thread_id, user_id=user_id), "outputs")]
        if not self._upload_trees(sandbox, sources, dest_root=USER_DATA_ROOT):
            logger.warning(
                "Thread outputs for veFaaS sandbox %s exceed %d files or %d bytes; remaining files were skipped",
                sandbox.id,
                _MAX_UPLOAD_FILES,
                _MAX_UPLOAD_BYTES,
            )

    def _restore_thread_uploads(self, sandbox: AioSandbox, *, thread_id: str, user_id: str) -> None:
        """Sync host uploads into a snapshot-restored sandbox without overwriting snapshot workspace."""
        from deerflow.config.paths import get_paths

        paths = get_paths()
        sources = [(paths.sandbox_uploads_dir(thread_id, user_id=user_id), "uploads")]
        if not self._upload_trees(sandbox, sources, dest_root=USER_DATA_ROOT):
            logger.warning(
                "Thread uploads for veFaaS sandbox %s exceed %d files or %d bytes; remaining files were skipped",
                sandbox.id,
                _MAX_UPLOAD_FILES,
                _MAX_UPLOAD_BYTES,
            )

    def _upload_shared_skills(self, sandbox: AioSandbox, *, thread_id: str, user_id: str) -> None:
        from deerflow.config.paths import get_paths
        from deerflow.skills.projection import ensure_skill_projections
        from deerflow.skills.storage import get_or_new_user_skill_storage

        try:
            if get_paths().thread_skills_view_dir(thread_id, user_id=user_id).exists():
                return
            storage = get_or_new_user_skill_storage(user_id, app_config=get_app_config())
            projection = ensure_skill_projections(storage)
            self._upload_skills(sandbox, projection)
        except Exception as exc:
            logger.warning("Could not upload shared skills projection for veFaaS sandbox %s: %s", sandbox.id, exc)

    def _upload_skills(self, sandbox: AioSandbox, projection: SkillProjectionPaths) -> None:
        sources = [(Path(getattr(projection, category)), category) for category in SKILL_CATEGORIES]
        if not self._upload_trees(
            sandbox,
            sources,
            dest_root=self._config["skills_container_path"],
            replace=SKILL_CATEGORIES,
            read_only=True,
        ):
            raise RuntimeError("Skills projection exceeds the veFaaS upload limit")

    def sync_agent_skills(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        projection: SkillProjectionPaths,
    ) -> None:
        """Atomically replace the managed skills tree inside the veFaaS sandbox."""
        with self._acquire_serializer.hold(sandbox_id):
            with self._lock:
                tracked = self._sandboxes.get(sandbox_id)
            if tracked is None:
                raise RuntimeError(f"veFaaS sandbox {sandbox_id} is not available for skill synchronization")
            if (tracked.user_id or "") != (user_id or "") or tracked.thread_id != thread_id:
                raise RuntimeError(f"veFaaS sandbox {sandbox_id} does not match target identity ({user_id}, {thread_id})")
            self._upload_skills(tracked.sandbox, projection)

    # ── Snapshots & image precaching ─────────────────────────────────────

    def create_snapshot(
        self,
        sandbox_id: str,
        *,
        snapshot_type: str | None = None,
        retention_days: int | None = None,
        wait: bool = True,
        timeout: float | None = None,
    ) -> VeFaaSSnapshotRecord:
        """Create a scoped snapshot of a tracked (active or warm) veFaaS sandbox."""
        resolved_type = self._validate_snapshot_type(snapshot_type, default=self._config["snapshot_type"])
        resolved_retention = (
            self._config["snapshot_retention_days"]
            if retention_days is None
            else self._bounded_int(
                "snapshot_retention_days",
                retention_days,
                minimum=MIN_SNAPSHOT_RETENTION_DAYS,
                maximum=MAX_SNAPSHOT_RETENTION_DAYS,
            )
        )
        resolved_timeout = self._positive_float("snapshot_timeout", timeout, self._config["snapshot_timeout"])
        function_id, _ = self._require_provisioning_settings()

        with self._acquiring():
            with self._acquire_serializer.hold(sandbox_id):
                with self._lock:
                    if not self._accepting or self._shutdown_called:
                        raise RuntimeError("VeFaaSSandboxProvider has been shut down")
                    if sandbox_id in self._local_teardown:
                        raise RuntimeError(f"veFaaS sandbox {sandbox_id} is currently being torn down")
                    tracked = self._sandboxes.get(sandbox_id)
                    if tracked is None:
                        warm = self._warm_pool.get(sandbox_id)
                        tracked = warm[0] if warm is not None else None
                    if tracked is None:
                        raise RuntimeError(f"veFaaS sandbox {sandbox_id} is not tracked by this provider")
                    remote_id = tracked.remote_sandbox_id
                    self._snapshotting_remote_ids[remote_id] = self._snapshotting_remote_ids.get(remote_id, 0) + 1
                snapshot_id: str | None = None
                settled = True
                handed_off = False
                remote_fence_reserved = False
                submission_uncertain = False
                try:
                    if self._is_sandbox_dirty(tracked.sandbox):
                        raise RuntimeError(f"Refusing to snapshot corrupted veFaaS sandbox {sandbox_id}")
                    fence_key = self._snapshot_fence_key(remote_id)
                    with self._snapshot_fence_lock(remote_id):
                        if not self._ownership.claim(sandbox_id):
                            raise RuntimeError(f"Refusing to snapshot veFaaS sandbox {sandbox_id}: owned by a peer or tearing down")
                        if not self._ownership.claim(fence_key, for_destroy=True):
                            raise RuntimeError(f"Refusing to snapshot veFaaS sandbox {sandbox_id} (remote={remote_id}): another worker holds a snapshot reservation")
                        with self._lock:
                            self._remote_snapshot_fences[remote_id] = self._remote_snapshot_fences.get(remote_id, 0) + 1
                        remote_fence_reserved = True
                        # Dekker re-check: verify no peer claimed destructive teardown on sandbox_id
                        # before fence_key became visible.
                        if not self._ownership.claim(sandbox_id):
                            raise RuntimeError(f"Refusing to snapshot veFaaS sandbox {sandbox_id}: ownership moved to a peer before snapshot started")

                    metadata = self._scoped_metadata(sandbox_id)
                    with self._teardown_lease_heartbeat(fence_key):
                        try:
                            snapshot_id = self._get_client().create_sandbox_snapshot(
                                function_id,
                                remote_id,
                                snapshot_type=resolved_type,
                                retention_days=resolved_retention,
                                metadata=metadata,
                            )
                        except Exception as submit_exc:
                            if self._is_uncertain_snapshot_submit_error(submit_exc):
                                submission_uncertain = True
                                settled = False
                            raise
                        settled = False
                        if not wait:
                            return VeFaaSSnapshotRecord(
                                id=snapshot_id,
                                sandbox_id=remote_id,
                                function_id=function_id,
                                status="Creating",
                                snapshot_type=resolved_type,
                                retention_days=resolved_retention,
                                metadata=metadata,
                            )
                        try:
                            record = self._wait_for_snapshot_ready(
                                function_id,
                                snapshot_id,
                                deadline=time.monotonic() + resolved_timeout,
                                refresh_lease=lambda: self._refresh_snapshot_fence(remote_id) or True,
                            )
                            settled = True
                            return record
                        except _VeFaaSSnapshotSettledFailureError:
                            settled = True
                            raise
                finally:
                    if not settled:
                        if snapshot_id is not None:
                            try:
                                self._start_snapshot_watcher(
                                    function_id=function_id,
                                    remote_id=remote_id,
                                    snapshot_id=snapshot_id,
                                )
                                handed_off = True
                            except Exception as watch_exc:
                                logger.warning(
                                    "Failed to start completion watcher for veFaaS snapshot %s (remote=%s): %s",
                                    snapshot_id,
                                    remote_id,
                                    self._redact(watch_exc),
                                )
                        elif submission_uncertain:
                            try:
                                self._start_uncertain_snapshot_watcher(
                                    function_id=function_id,
                                    remote_id=remote_id,
                                )
                                handed_off = True
                            except Exception as watch_exc:
                                logger.warning(
                                    "Failed to start reconciliation watcher for uncertain veFaaS snapshot submission (remote=%s): %s",
                                    remote_id,
                                    self._redact(watch_exc),
                                )
                    if not handed_off:
                        self._release_snapshot_fence(remote_id, release_remote=remote_fence_reserved)

    def _release_snapshot_fence(self, remote_id: str, *, release_remote: bool) -> None:
        if release_remote:
            with self._snapshot_fence_lock(remote_id):
                drop_remote_key = False
                with self._lock:
                    remote_remaining = self._remote_snapshot_fences.get(remote_id, 1) - 1
                    if remote_remaining <= 0:
                        self._remote_snapshot_fences.pop(remote_id, None)
                        drop_remote_key = True
                    else:
                        self._remote_snapshot_fences[remote_id] = remote_remaining
                if drop_remote_key:
                    self._release_ownership_best_effort(self._snapshot_fence_key(remote_id), context="snapshot fence")
        with self._lock:
            snap_remaining = self._snapshotting_remote_ids.get(remote_id, 1) - 1
            if snap_remaining <= 0:
                self._snapshotting_remote_ids.pop(remote_id, None)
            else:
                self._snapshotting_remote_ids[remote_id] = snap_remaining

    def _start_snapshot_watcher(self, *, function_id: str, remote_id: str, snapshot_id: str) -> None:
        thread = threading.Thread(
            target=self._watch_snapshot_completion,
            kwargs={
                "function_id": function_id,
                "remote_id": remote_id,
                "snapshot_id": snapshot_id,
            },
            name=f"vefaas-snapshot-watch-{snapshot_id[:12]}",
            daemon=True,
        )
        with self._lock:
            self._snapshot_watchers.add(thread)
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._snapshot_watchers.discard(thread)
            raise

    def _start_uncertain_snapshot_watcher(self, *, function_id: str, remote_id: str) -> None:
        thread = threading.Thread(
            target=self._watch_uncertain_snapshot_submission,
            kwargs={
                "function_id": function_id,
                "remote_id": remote_id,
            },
            name=f"vefaas-snapshot-reconcile-{remote_id[:12]}",
            daemon=True,
        )
        with self._lock:
            self._snapshot_watchers.add(thread)
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._snapshot_watchers.discard(thread)
            raise

    def _watch_snapshot_completion(self, *, function_id: str, remote_id: str, snapshot_id: str) -> None:
        """Keep ``remote_id`` fenced until the control plane confirms ``snapshot_id`` settled."""
        waiter = threading.Event()
        try:
            client = self._get_client()
            while True:
                self._refresh_snapshot_fence(remote_id)
                try:
                    record = client.describe_sandbox_snapshot(function_id, snapshot_id)
                except Exception as exc:
                    logger.warning(
                        "Transient error polling veFaaS snapshot %s (remote=%s): %s",
                        snapshot_id,
                        remote_id,
                        self._redact(exc),
                    )
                else:
                    if record is None:
                        logger.info("veFaaS snapshot %s (remote=%s) disappeared; releasing teardown fence", snapshot_id, remote_id)
                        return
                    if record.is_ready:
                        logger.info("veFaaS snapshot %s (remote=%s) is Ready; releasing teardown fence", snapshot_id, remote_id)
                        return
                    if record.is_terminal_failure:
                        logger.warning(
                            "veFaaS snapshot %s (remote=%s) entered terminal state %r; releasing teardown fence",
                            snapshot_id,
                            remote_id,
                            record.status,
                        )
                        return
                waiter.wait(self._snapshot_watch_interval)
        finally:
            self._release_snapshot_fence(remote_id, release_remote=True)
            with self._lock:
                self._snapshot_watchers.discard(threading.current_thread())

    def _watch_uncertain_snapshot_submission(self, *, function_id: str, remote_id: str) -> None:
        """Keep ``remote_id`` fenced after an uncertain submit until no snapshot is in progress."""
        waiter = threading.Event()
        try:
            client = self._get_client()
            while True:
                self._refresh_snapshot_fence(remote_id)
                try:
                    snapshots = client.list_sandbox_snapshots(function_id, sandbox_id=remote_id)
                    in_progress = [snap for snap in snapshots if snap.sandbox_id == remote_id and not snap.is_ready and not snap.is_terminal_failure]
                    if not in_progress:
                        sandbox = client.describe_sandbox(function_id, remote_id)
                        if sandbox is None or sandbox.status.strip().lower() != "snapshotting":
                            logger.info("Uncertain veFaaS snapshot submission on remote=%s reconciled (no in-progress snapshot); releasing teardown fence", remote_id)
                            return
                except Exception as exc:
                    logger.warning(
                        "Transient error reconciling uncertain veFaaS snapshot submission (remote=%s): %s",
                        remote_id,
                        self._redact(exc),
                    )
                waiter.wait(self._snapshot_watch_interval)
        finally:
            self._release_snapshot_fence(remote_id, release_remote=True)
            with self._lock:
                self._snapshot_watchers.discard(threading.current_thread())

    def _join_snapshot_watchers(self) -> None:
        current = threading.current_thread()
        with self._lock:
            watchers = [thread for thread in self._snapshot_watchers if thread is not current]
        for thread in watchers:
            if thread.is_alive():
                thread.join(timeout=5)
                if thread.is_alive():
                    raise RuntimeError("veFaaS snapshot completion watcher is still running after join timeout")

    def list_snapshots(self, sandbox_id: str | None = None) -> list[VeFaaSSnapshotRecord]:
        """List DeerFlow-scoped snapshots for this veFaaS function, newest first."""
        function_id, _ = self._require_provisioning_settings()
        with self._acquiring():
            matching = self._list_scoped_snapshots(function_id, sandbox_id)
        matching.sort(key=_snapshot_sort_key, reverse=True)
        return matching

    def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a veFaaS sandbox snapshot (idempotent when already absent)."""
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            raise ValueError("snapshot_id must be a non-empty string")
        function_id, _ = self._require_provisioning_settings()
        with self._acquiring():
            self._get_client().delete_sandbox_snapshot(function_id, snapshot_id.strip())

    def precache_images(
        self,
        image_urls: Sequence[str] | None = None,
        *,
        wait: bool = False,
        timeout: float | None = None,
    ) -> VeFaaSPrecacheTicket:
        """Trigger veFaaS sandbox image precaching and optionally wait for completion."""
        urls = self._resolve_precache_urls(image_urls)
        if not urls:
            raise ValueError("precache_images requires image_urls or configured sandbox.precache_images / sandbox.image")
        resolved_timeout = self._positive_float("precache_timeout", timeout, DEFAULT_PRECACHE_TIMEOUT)
        with self._acquiring():
            client = self._get_client()
            ticket_id = client.precache_sandbox_images(urls)
            if not wait:
                return VeFaaSPrecacheTicket(ticket_id=ticket_id, status="Pending")
            deadline = time.monotonic() + resolved_timeout
            while True:
                ticket = client.get_sandbox_image_precache_ticket(ticket_id)
                if ticket.is_succeeded:
                    return ticket
                if ticket.is_terminal_failure:
                    raise RuntimeError(f"veFaaS image precache ticket {ticket_id} failed with status {ticket.status!r}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for veFaaS image precache ticket {ticket_id} to complete")
                time.sleep(min(_POLL_STATUS_INTERVAL_SECONDS, remaining))

    # ── Release & bounded output mirroring ───────────────────────────────

    def release(self, sandbox_id: str) -> None:
        """Mirror outputs (and workspace when enabled), then park or destroy per lifecycle."""
        with self._lock:
            if sandbox_id not in self._sandboxes and sandbox_id not in self._pending_sync_releases:
                return
        try:
            with self._acquire_serializer.hold(sandbox_id):
                self._release_scope_locked(sandbox_id)
        except AcquireSerializerClosed:
            with self._lock:
                untracked = sandbox_id not in self._sandboxes and sandbox_id not in self._pending_sync_releases
            if not untracked:
                raise

    def _attempt_user_data_sync(self, tracked: _TrackedVeFaaSSandbox, *, allow_during_shutdown: bool = False) -> bool:
        """Synchronize remote outputs and (when enabled) workspace back to the host."""
        if self._uses_tos_for_user_data() or not tracked.thread_id or not tracked.user_id:
            return True
        remote_id = tracked.remote_sandbox_id
        with self._lock:
            if self._shutdown_complete:
                return False
            if self._shutdown_called and not allow_during_shutdown and self._config["lifecycle"] != "request":
                return True
            if self._sandboxes.get(tracked.sandbox_id) is not tracked and self._pending_sync_releases.get(tracked.sandbox_id) is not tracked:
                return False
            self._mirroring_output_ids.add(remote_id)
        try:
            outputs_ok = self._sync_outputs_to_host(tracked.sandbox, thread_id=tracked.thread_id, user_id=tracked.user_id)
            workspace_ok = True
            if self._config["sync_workspace_on_release"]:
                workspace_ok = self._sync_workspace_to_host(
                    tracked.sandbox,
                    thread_id=tracked.thread_id,
                    user_id=tracked.user_id,
                    prune_deleted=tracked.workspace_restore_complete,
                )
            return outputs_ok and workspace_ok
        except Exception:
            logger.warning("Failed to synchronize veFaaS user data for %s", tracked.sandbox_id, exc_info=True)
            return False
        finally:
            with self._lock:
                self._mirroring_output_ids.discard(remote_id)

    def _release_scope_locked(self, sandbox_id: str) -> None:
        with self._lock:
            tracked = self._sandboxes.get(sandbox_id)
            from_pending_sync = False
            if tracked is None:
                tracked = self._pending_sync_releases.get(sandbox_id)
                from_pending_sync = tracked is not None
        if tracked is None:
            return
        is_request_lifecycle = self._config["lifecycle"] == "request"
        needs_recycle = self._is_sandbox_dirty(tracked.sandbox)
        has_host_user_data = not self._uses_tos_for_user_data() and bool(tracked.thread_id and tracked.user_id)
        sync_complete = True
        if has_host_user_data:
            if needs_recycle:
                # Never silently destroy an unsynced dirty sandbox in request mode.
                if is_request_lifecycle:
                    sync_complete = False
            else:
                if not is_request_lifecycle:
                    with self._lock:
                        if self._shutdown_called or self._sandboxes.get(sandbox_id) is not tracked:
                            return
                sync_complete = self._attempt_user_data_sync(tracked)
                needs_recycle = self._is_sandbox_dirty(tracked.sandbox)

        if is_request_lifecycle and not sync_complete:
            # If the remote sandbox is already absent/expired on veFaaS, drop the
            # pending/unsynced entry so the scope is not permanently wedged.
            if self._confirm_absent_best_effort(self._config.get("function_id"), tracked.remote_sandbox_id):
                with self._lock:
                    if not from_pending_sync and self._sandboxes.get(sandbox_id) is not tracked:
                        return
                    if from_pending_sync and self._pending_sync_releases.get(sandbox_id) is not tracked:
                        return
                    self._sandboxes.pop(sandbox_id, None)
                    self._pending_sync_releases.pop(sandbox_id, None)
                    for key in [k for k, v in self._thread_sandboxes.items() if v == sandbox_id]:
                        self._thread_sandboxes.pop(key, None)
                    self._clear_unsynced_remote_locked(sandbox_id, tracked.remote_sandbox_id)
                    q_bucket = self._quarantined_remote_ids.get(sandbox_id)
                    if q_bucket is not None:
                        q_bucket.discard(tracked.remote_sandbox_id)
                        if not q_bucket:
                            self._quarantined_remote_ids.pop(sandbox_id, None)
                    release_lease = not self._has_local_owned_generation_locked(sandbox_id)
                tracked.sandbox.close()
                if release_lease:
                    self._release_ownership_best_effort(sandbox_id, context="absent unsynced sandbox on release")
                try:
                    self._persist_quarantine_state()
                except OSError as exc:
                    logger.warning("Could not persist veFaaS quarantine state after dropping absent unsynced sandbox %s: %s", sandbox_id, exc)
                return

            with self._lock:
                if not from_pending_sync and self._sandboxes.get(sandbox_id) is not tracked:
                    return
                if from_pending_sync and self._pending_sync_releases.get(sandbox_id) is not tracked:
                    return
                self._sandboxes.pop(sandbox_id, None)
                for key in [k for k, v in self._thread_sandboxes.items() if v == sandbox_id]:
                    self._thread_sandboxes.pop(key, None)
                self._pending_sync_releases[sandbox_id] = tracked
                self._quarantined_remote_ids.setdefault(sandbox_id, set()).add(tracked.remote_sandbox_id)
                self._unsynced_remote_ids.setdefault(sandbox_id, set()).add(tracked.remote_sandbox_id)
            try:
                self._persist_quarantine_state()
            except OSError as exc:
                logger.warning("Could not persist veFaaS quarantine state after sync failure for %s: %s", sandbox_id, exc)
            raise VeFaaSWriterFencedError(
                f"Failed to synchronize veFaaS user data for {sandbox_id}; preserving remote sandbox {tracked.remote_sandbox_id} for retry",
                sandbox_id=sandbox_id,
                remote_ids=(tracked.remote_sandbox_id,),
            )

        cleared_unsynced = False
        with self._lock:
            if not from_pending_sync and self._sandboxes.get(sandbox_id) is not tracked:
                return
            if from_pending_sync and self._pending_sync_releases.get(sandbox_id) is not tracked:
                return
            self._sandboxes.pop(sandbox_id, None)
            self._pending_sync_releases.pop(sandbox_id, None)
            cleared_unsynced = self._clear_unsynced_remote_locked(sandbox_id, tracked.remote_sandbox_id)
            for key in [k for k, v in self._thread_sandboxes.items() if v == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
            destroy_now = needs_recycle or is_request_lifecycle or self._shutdown_called or not self._accepting
            if destroy_now:
                # Register pending teardown in the same critical section as removing the active
                # entry so a concurrent shutdown() cannot miss this sandbox or close the client early.
                self._pending_destroys[tracked.remote_sandbox_id] = tracked
            else:
                self._warm_pool[sandbox_id] = (tracked, time.monotonic())
        if cleared_unsynced:
            try:
                self._persist_quarantine_state()
            except OSError as exc:
                logger.warning("Could not persist cleared veFaaS unsynced state for %s: %s", sandbox_id, exc)
        if destroy_now:
            if needs_recycle:
                reason = "recycle_corrupted"
                logger.warning("Recycling veFaaS sandbox %s instead of returning it to the warm pool", sandbox_id)
            elif is_request_lifecycle:
                reason = "request_lifecycle_complete"
            else:
                reason = "released_during_shutdown"
            self._destroy_tracked(tracked, reason=reason, require_pending=True)
        else:
            logger.info("Released veFaaS sandbox %s to the warm pool", sandbox_id)

    @staticmethod
    def _tree_parts(remote_path: str, *, remote_root: str) -> tuple[str, ...]:
        prefix = f"{remote_root}/"
        if not remote_path.startswith(prefix) or "\\" in remote_path:
            raise ValueError(f"Path is outside {remote_root}")
        parts = remote_path[len(prefix) :].split("/")
        if any(part in {"", ".", ".."} or ":" in part or part.partition(".")[0].rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES or part.endswith((" ", ".")) for part in parts):
            raise ValueError("Unsafe remote path")
        return tuple(parts)

    @staticmethod
    def _output_parts(remote_path: str) -> tuple[str, ...]:
        return VeFaaSSandboxProvider._tree_parts(remote_path, remote_root=OUTPUTS_ROOT)

    @staticmethod
    def _output_name_key(name: str) -> str:
        return unicodedata.normalize("NFC", name.casefold())

    @classmethod
    def _ambiguous_tree_paths(cls, remote_paths: list[str], *, remote_root: str) -> set[str]:
        # The sandbox filesystem is case-sensitive but the mirroring host may not
        # be, so two names that differ only by case or Unicode normalization
        # collide on it. Component IDs keep this preflight linear in the bounded
        # listing size, even for deeply nested names, and a directory alias
        # rejects all children. Mirrors OpenSandbox and boxd.
        components: dict[tuple[int, str], tuple[str, int]] = {}
        ambiguous: set[int] = set()
        path_nodes: dict[str, list[int]] = {}
        for remote_path in remote_paths:
            try:
                parts = cls._tree_parts(remote_path, remote_root=remote_root)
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
    def _ambiguous_output_paths(cls, remote_paths: list[str]) -> set[str]:
        return cls._ambiguous_tree_paths(remote_paths, remote_root=OUTPUTS_ROOT)

    @classmethod
    def _tree_destination(cls, root: Path, remote_path: str, *, remote_root: str) -> Path:
        parts = cls._tree_parts(remote_path, remote_root=remote_root)
        target = root.joinpath(*PurePosixPath(*parts).parts)
        for component in reversed((target, *target.parents)):
            if component.is_symlink() or component.is_junction():
                raise ValueError("Symlinked mirror destination")
        # A same-key spelling already in an existing directory must never be
        # overwritten by this mirror: the staged file is discarded instead.
        parent = root
        for part in parts:
            if parent.is_dir():
                key = cls._output_name_key(part)
                with os.scandir(parent) as entries:
                    if any(entry.name != part and cls._output_name_key(entry.name) == key for entry in entries):
                        raise ValueError("Mirror destination aliases an existing path")
            parent = parent / part
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and not stat.S_ISREG(target.stat().st_mode):
            raise ValueError("Mirror destination is not a regular file")
        return target

    @classmethod
    def _output_destination(cls, root: Path, remote_path: str) -> Path:
        return cls._tree_destination(root, remote_path, remote_root=OUTPUTS_ROOT)

    def _list_remote_files(self, sandbox: AioSandbox, *, remote_root: str) -> tuple[bool, list[str]]:
        """List regular files under ``remote_root`` with completion and truncation verification."""
        quoted_root = shlex.quote(remote_root)
        script = (
            "set +e; ( "
            f"if [ -L {quoted_root} ]; then exit 2; fi; "
            "printf 'DEERFLOW_VEFAAS_%s\\n' 'SYNC_LIST_BEGIN'; "
            f"if [ -d {quoted_root} ]; then "
            f'{{ rc=$( {{ {{ find {quoted_root} -type f 2>/dev/null; printf "%s" "$?" >&3; }} | {{ head -c {_MAX_SYNC_LISTING_BYTES + 2} >&4; cat >/dev/null; }}; }} 3>&1 ); }} 4>&1; '
            '[ "$rc" = "0" ] || exit 3; '
            "fi; "
            "printf '\\nDEERFLOW_VEFAAS_%s\\n' 'SYNC_LIST_OK' )"
        )
        raw_output = sandbox.execute_command(script)
        lines = raw_output.splitlines()
        try:
            begin_idx = next(i for i, line in enumerate(lines) if line.strip() == _SYNC_LIST_BEGIN_MARKER)
        except StopIteration:
            return False, []
        end_idx: int | None = None
        for i in range(len(lines) - 1, begin_idx, -1):
            if lines[i].strip() == _SYNC_LIST_OK_MARKER:
                end_idx = i
                break
        if end_idx is None:
            return False, []
        body_lines = lines[begin_idx + 1 : end_idx]
        body_bytes = "\n".join(body_lines).encode("utf-8", errors="ignore")
        if len(body_bytes) > _MAX_SYNC_LISTING_BYTES:
            return False, []
        prefix = f"{remote_root}/"
        remote_paths: list[str] = []
        for raw_line in body_lines:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if not stripped.startswith(prefix):
                return False, []
            remote_paths.append(stripped)
        return True, remote_paths

    def _fetch_remote_file_modes(self, sandbox: AioSandbox, *, remote_root: str) -> dict[str, int]:
        """Fetch POSIX permission bits (masked to ``0o777``) for regular files under ``remote_root``."""
        quoted_root = shlex.quote(remote_root)
        script = (
            "set +e; ( "
            f"if [ -L {quoted_root} ] || [ ! -d {quoted_root} ]; then exit 2; fi; "
            "printf 'DEERFLOW_VEFAAS_%s\\n' 'SYNC_MODES_BEGIN'; "
            "if stat -c '%a %n' /dev/null >/dev/null 2>&1; then "
            f"find {quoted_root} -type f -exec stat -c '%a %n' {{}} + 2>/dev/null || exit 3; "
            "else "
            f"find {quoted_root} -type f -exec stat -f '%Lp %N' {{}} + 2>/dev/null || exit 3; "
            "fi; "
            "printf '\\nDEERFLOW_VEFAAS_%s\\n' 'SYNC_MODES_OK' )"
        )
        try:
            raw_output = sandbox.execute_command(script)
        except Exception as exc:
            logger.debug("Could not fetch remote file modes under %r: %s", remote_root, exc)
            return {}
        lines = raw_output.splitlines()
        try:
            begin_idx = next(i for i, line in enumerate(lines) if line.strip() == _SYNC_MODES_BEGIN_MARKER)
        except StopIteration:
            return {}
        end_idx: int | None = None
        for i in range(len(lines) - 1, begin_idx, -1):
            if lines[i].strip() == _SYNC_MODES_OK_MARKER:
                end_idx = i
                break
        if end_idx is None:
            return {}
        prefix = f"{remote_root}/"
        modes: dict[str, int] = {}
        for raw_line in lines[begin_idx + 1 : end_idx]:
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            parts = line.split(" ", 1)
            if len(parts) != 2:
                continue
            raw_mode, remote_path = parts
            if not remote_path.startswith(prefix):
                continue
            try:
                modes[remote_path] = int(raw_mode, 8) & 0o777
            except ValueError:
                continue
        return modes

    def _sync_directory_to_host(
        self,
        sandbox: AioSandbox,
        *,
        remote_root: str,
        host_root: Path,
        label: str,
        prune_deleted: bool = False,
    ) -> bool:
        try:
            listing_ok, remote_paths = self._list_remote_files(sandbox, remote_root=remote_root)
        except Exception:
            logger.warning("Could not list veFaaS %s directory %r", label, remote_root, exc_info=True)
            return False
        if not listing_ok:
            logger.warning("Incomplete or failed veFaaS %s listing under %r", label, remote_root)
            return False

        remote_modes = self._fetch_remote_file_modes(sandbox, remote_root=remote_root) if remote_paths and remote_root == WORKSPACE_ROOT else {}

        # The preflight covers the whole listing, including records beyond the
        # transfer caps below: publishing the first of two aliases would expose
        # its bytes through both artifact URLs.
        ambiguous_paths = self._ambiguous_output_paths(remote_paths) if remote_root == OUTPUTS_ROOT else self._ambiguous_tree_paths(remote_paths, remote_root=remote_root)
        deadline = time.monotonic() + _SYNC_DEADLINE_SECONDS
        total = 0

        if not prune_deleted:
            complete = True
            for index, remote_path in enumerate(remote_paths):
                if index >= _MAX_SYNC_FILES or total >= _MAX_SYNC_TOTAL_BYTES or time.monotonic() >= deadline:
                    complete = False
                    break
                if remote_path in ambiguous_paths:
                    logger.warning("Skipping ambiguous veFaaS %s %r", label, remote_path)
                    continue
                staged: Path | None = None
                try:
                    target = self._output_destination(host_root, remote_path) if remote_root == OUTPUTS_ROOT else self._tree_destination(host_root, remote_path, remote_root=remote_root)
                    data = sandbox.download_file(remote_path, max_bytes=min(DEFAULT_DOWNLOAD_LIMIT, _MAX_SYNC_TOTAL_BYTES - total))
                    total += len(data)
                    with tempfile.NamedTemporaryFile(prefix=".vefaas-sync-", dir=target.parent, delete=False) as tmp:
                        staged = Path(tmp.name)
                        tmp.write(data)
                    if remote_path in remote_modes:
                        os.chmod(staged, remote_modes[remote_path])
                    if remote_root == OUTPUTS_ROOT:
                        self._output_destination(host_root, remote_path)
                    else:
                        self._tree_destination(host_root, remote_path, remote_root=remote_root)
                    staged.replace(target)
                except Exception:
                    complete = False
                    logger.warning("Could not synchronize veFaaS %s %r", label, remote_path, exc_info=True)
                finally:
                    if staged is not None:
                        staged.unlink(missing_ok=True)
            return complete

        for component in reversed((host_root, *host_root.parents)):
            if component.is_symlink() or component.is_junction():
                logger.warning("Refusing symlinked veFaaS %s destination %r", label, host_root)
                return False
        if not remote_paths and not host_root.exists():
            return True

        # Reject any unsafe/unmappable remote path BEFORE staging or pruning so
        # original host files can never be deleted due to a skipped remote entry.
        validated_parts: dict[str, tuple[str, ...]] = {}
        for remote_path in remote_paths:
            try:
                validated_parts[remote_path] = self._tree_parts(remote_path, remote_root=remote_root)
            except ValueError:
                logger.warning("Refusing to prune veFaaS %s: rejected unsafe remote path %r", label, remote_path)
                return False

        protected_keys: set[tuple[str, ...]] = set()
        for skipped_path in ambiguous_paths:
            skipped_parts = validated_parts.get(skipped_path)
            if skipped_parts is not None:
                protected_keys.add(tuple(self._output_name_key(p) for p in skipped_parts))

        try:
            host_root.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".vefaas-ws-sync-", dir=host_root.parent) as stage_dir_str:
                stage_root = Path(stage_dir_str)
                staged_files: dict[tuple[str, ...], Path] = {}
                for index, remote_path in enumerate(remote_paths):
                    if index >= _MAX_SYNC_FILES or total >= _MAX_SYNC_TOTAL_BYTES or time.monotonic() >= deadline:
                        logger.warning("veFaaS %s synchronization exceeded transfer cap or deadline", label)
                        return False
                    if remote_path in ambiguous_paths:
                        logger.warning("Skipping ambiguous veFaaS %s %r", label, remote_path)
                        continue
                    parts = validated_parts[remote_path]
                    try:
                        data = sandbox.download_file(remote_path, max_bytes=min(DEFAULT_DOWNLOAD_LIMIT, _MAX_SYNC_TOTAL_BYTES - total))
                        total += len(data)
                        stage_target = stage_root.joinpath(*PurePosixPath(*parts).parts)
                        stage_target.parent.mkdir(parents=True, exist_ok=True)
                        stage_target.write_bytes(data)
                        if remote_path in remote_modes:
                            os.chmod(stage_target, remote_modes[remote_path])
                        staged_files[parts] = stage_target
                    except Exception:
                        logger.warning("Could not synchronize veFaaS %s %r", label, remote_path, exc_info=True)
                        return False

                for parts in staged_files:
                    probe = host_root
                    for part in parts:
                        probe = probe / part
                        if probe.is_symlink() or probe.is_junction():
                            raise ValueError("Symlinked mirror destination")

                needed_dirs: set[tuple[str, ...]] = {parts[:idx] for parts in staged_files for idx in range(1, len(parts))}
                if host_root.exists():
                    if not host_root.is_dir():
                        raise ValueError("Workspace mirror destination is not a directory")
                    for dirpath, dirnames, filenames in os.walk(host_root, topdown=False, followlinks=False):
                        cur_dir = Path(dirpath)
                        for fname in filenames:
                            fpath = cur_dir / fname
                            if fpath.is_symlink() or fpath.is_junction():
                                continue
                            rel_parts = fpath.relative_to(host_root).parts
                            rel_key = tuple(self._output_name_key(p) for p in rel_parts)
                            if rel_parts not in staged_files and rel_key not in protected_keys:
                                if stat.S_ISREG(fpath.lstat().st_mode):
                                    fpath.unlink()
                        for dname in dirnames:
                            dpath = cur_dir / dname
                            if dpath.is_symlink() or dpath.is_junction():
                                continue
                            rel_dir_parts = dpath.relative_to(host_root).parts
                            if rel_dir_parts not in needed_dirs:
                                try:
                                    dpath.rmdir()
                                except OSError:
                                    # Directory still contains protected or non-regular entries; keep intact.
                                    logger.debug("Keeping non-empty workspace directory %s during prune", dpath)

                for parts, staged_path in staged_files.items():
                    target = host_root.joinpath(*PurePosixPath(*parts).parts)
                    for component in reversed((target, *target.parents)):
                        if component.is_symlink() or component.is_junction():
                            raise ValueError("Symlinked mirror destination")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() and not stat.S_ISREG(target.lstat().st_mode):
                        raise ValueError("Mirror destination is not a regular file")
                    staged_path.replace(target)
            return True
        except Exception:
            logger.warning("Could not commit synchronized veFaaS %s tree to %r", label, host_root, exc_info=True)
            return False

    def _sync_outputs_to_host(self, sandbox: AioSandbox, *, thread_id: str, user_id: str) -> bool:
        from deerflow.config.paths import get_paths

        root = get_paths().sandbox_outputs_dir(thread_id, user_id=user_id)
        return self._sync_directory_to_host(sandbox, remote_root=OUTPUTS_ROOT, host_root=root, label="output", prune_deleted=False)

    def _sync_workspace_to_host(
        self,
        sandbox: AioSandbox,
        *,
        thread_id: str,
        user_id: str,
        prune_deleted: bool = True,
    ) -> bool:
        from deerflow.config.paths import get_paths

        root = get_paths().sandbox_work_dir(thread_id, user_id=user_id)
        return self._sync_directory_to_host(sandbox, remote_root=WORKSPACE_ROOT, host_root=root, label="workspace", prune_deleted=prune_deleted)

    # ── Reset & Shutdown ─────────────────────────────────────────────────

    def reset(self) -> None:
        """Retire admission and park tracked sandboxes in this instance's warm pool."""
        with self._lock:
            self._accepting = False
            now = time.monotonic()
            for sandbox_id, tracked in self._sandboxes.items():
                self._warm_pool.setdefault(sandbox_id, (tracked, now))
            self._sandboxes.clear()
            self._thread_sandboxes.clear()
        self._acquire_serializer.close()

    def _shutdown_at_exit(self) -> None:
        try:
            self.shutdown()
        except _VeFaaSShutdownIncompleteError as exc:
            logger.warning("%s", exc)

    def shutdown(self) -> None:
        """Close admission, stop maintenance threads, and tear down owned remote sandboxes."""
        with self._shutdown_lock:
            with self._lock:
                if self._shutdown_complete:
                    return
                self._shutdown_called = True
                self._accepting = False
                if self._mirroring_output_ids or self._snapshotting_remote_ids:
                    # Keep clients, snapshot sources, and lease renewal alive until in-flight
                    # output mirrors and manual snapshots settle.
                    raise _VeFaaSShutdownIncompleteError(f"veFaaS shutdown incomplete: {len(self._mirroring_output_ids)} output mirror(s) and {len(self._snapshotting_remote_ids)} snapshot(s) active; retry shutdown")
                pending_sync_items = list(self._pending_sync_releases.items())

            failed_sync_items: list[tuple[str, str]] = []
            for sid, tracked in pending_sync_items:
                try:
                    synced = self._attempt_user_data_sync(tracked, allow_during_shutdown=True)
                except Exception as exc:
                    logger.warning("Unexpected error syncing veFaaS sandbox %s during shutdown: %s", sid, self._redact(exc))
                    synced = False
                if synced:
                    with self._lock:
                        if self._pending_sync_releases.get(sid) is tracked:
                            self._pending_sync_releases.pop(sid, None)
                            self._pending_destroys[tracked.remote_sandbox_id] = tracked
                        cleared = self._clear_unsynced_remote_locked(sid, tracked.remote_sandbox_id)
                    if cleared:
                        try:
                            self._persist_quarantine_state()
                        except OSError as exc:
                            logger.warning("Could not persist cleared veFaaS unsynced state for %s: %s", sid, exc)
                elif self._confirm_absent_best_effort(self._config.get("function_id"), tracked.remote_sandbox_id):
                    with self._lock:
                        if self._pending_sync_releases.get(sid) is tracked:
                            self._pending_sync_releases.pop(sid, None)
                        self._clear_unsynced_remote_locked(sid, tracked.remote_sandbox_id)
                        q_bucket = self._quarantined_remote_ids.get(sid)
                        if q_bucket is not None:
                            q_bucket.discard(tracked.remote_sandbox_id)
                            if not q_bucket:
                                self._quarantined_remote_ids.pop(sid, None)
                        release_lease = not self._has_local_owned_generation_locked(sid)
                    tracked.sandbox.close()
                    if release_lease:
                        self._release_ownership_best_effort(sid, context="absent pending sync sandbox on shutdown")
                    try:
                        self._persist_quarantine_state()
                    except OSError as exc:
                        logger.warning("Could not persist veFaaS quarantine state on shutdown for %s: %s", sid, exc)
                else:
                    failed_sync_items.append((sid, tracked.remote_sandbox_id))

            failed_sync_remote_ids = {rid for _, rid in failed_sync_items}
            with self._lock:
                tracked_remote_scopes = {
                    entry.remote_sandbox_id: entry.sandbox_id
                    for entry in (list(self._sandboxes.values()) + [entry for entry, _ in self._warm_pool.values()] + list(self._pending_sync_releases.values()) + list(self._pending_destroys.values()))
                }
            fenced_owned_remotes = [rid for rid, sid in sorted(tracked_remote_scopes.items()) if rid not in failed_sync_remote_ids and self._is_remote_snapshot_fenced(rid) and self._may_own_for_teardown(sid)]
            blocked_remote_ids = failed_sync_remote_ids | set(fenced_owned_remotes)

            threads_stopped = True
            if not blocked_remote_ids:
                self._acquire_serializer.close()
                try:
                    self._stop_idle_checker()
                except RuntimeError:
                    threads_stopped = False
                try:
                    self._stop_renewal_thread()
                except RuntimeError:
                    threads_stopped = False
                try:
                    self._stop_precache_thread()
                except RuntimeError:
                    threads_stopped = False
                try:
                    self._join_snapshot_watchers()
                except RuntimeError:
                    threads_stopped = False

            with self._lock:
                active = [entry for entry in self._sandboxes.values() if entry.remote_sandbox_id not in blocked_remote_ids]
                warm = [entry for entry, _ in self._warm_pool.values() if entry.remote_sandbox_id not in blocked_remote_ids]
                pending = [entry for entry in self._pending_destroys.values() if entry.remote_sandbox_id not in blocked_remote_ids]
                pending_rollbacks = list(self._pending_rollbacks.values())
                for entry in active:
                    if self._sandboxes.get(entry.sandbox_id) is entry:
                        self._sandboxes.pop(entry.sandbox_id, None)
                    for key in [k for k, v in self._thread_sandboxes.items() if v == entry.sandbox_id]:
                        self._thread_sandboxes.pop(key, None)
                for entry in warm:
                    if self._warm_pool.get(entry.sandbox_id, (None, 0.0))[0] is entry:
                        self._warm_pool.pop(entry.sandbox_id, None)

            teardown_errors: list[str] = []
            unique = {entry.remote_sandbox_id: entry for entry in active + warm + pending}
            for tracked in unique.values():
                try:
                    self._destroy_tracked(tracked, reason="shutdown")
                except Exception as exc:
                    teardown_errors.append(f"{tracked.sandbox_id} ({tracked.remote_sandbox_id}): {self._redact(exc)}")
            for rollback in pending_rollbacks:
                try:
                    self._cleanup_rollback(rollback, reason="shutdown", require_pending=True)
                except Exception as exc:
                    teardown_errors.append(f"{rollback.sandbox_id} ({rollback.remote_sandbox_id}): {self._redact(exc)}")

            with self._lock:
                still_pending = len(self._pending_destroys) + len(self._pending_rollbacks)
                still_pending_sync = len(self._pending_sync_releases)
                in_flight_acquires = self._acquires
                if in_flight_acquires or still_pending or still_pending_sync or not threads_stopped or self._snapshotting_remote_ids or failed_sync_items or fenced_owned_remotes or teardown_errors:
                    reasons: list[str] = []
                    if failed_sync_items:
                        formatted = ", ".join(f"{sid} (remote={rid})" for sid, rid in failed_sync_items)
                        reasons.append(f"unsynchronized request sandbox(es) pending release: {formatted}")
                    if fenced_owned_remotes:
                        reasons.append(f"{len(fenced_owned_remotes)} peer snapshot fence(s) active")
                    if teardown_errors:
                        reasons.append(f"teardown errors: {'; '.join(teardown_errors)}")
                    reasons.append(f"{in_flight_acquires} acquire(s) active, {still_pending} teardown(s) pending, {still_pending_sync} sync release(s) pending, threads_stopped={threads_stopped}")
                    raise _VeFaaSShutdownIncompleteError(f"veFaaS shutdown incomplete: {'; '.join(reasons)}; retry shutdown")
                self._shutdown_complete = True

            if self._client is not None and self._client_override is None:
                self._client.close()
            self._ownership.close()


__all__ = ["VeFaaSSandboxProvider", "VeFaaSWriterFencedError"]
