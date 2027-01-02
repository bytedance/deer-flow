"""AIO Sandbox Provider — orchestrates sandbox lifecycle with pluggable backends.

This provider composes:
- SandboxBackend: how sandboxes are provisioned (local container vs remote/K8s)

The provider itself handles:
- In-process caching for fast repeated access
- Idle timeout management
- Graceful shutdown with signal handling
- Mount computation (thread-specific, skills)
"""

import asyncio
import atexit
import contextlib
import contextvars
import errno
import hashlib
import logging
import math
import re
import signal
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import PureWindowsPath
from types import SimpleNamespace
from typing import Any, NoReturn, cast

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]
    import msvcrt

from deerflow.config import get_app_config
from deerflow.config.paths import VIRTUAL_PATH_PREFIX, SkillSandboxScope, get_paths, join_host_path, sandbox_data_thread_id
from deerflow.constants import DEFAULT_SKILLS_CONTAINER_PATH
from deerflow.integrations.lark_cli import INTEGRATION_ID as LARK_CLI_INTEGRATION_ID
from deerflow.integrations.lark_cli import (
    LARK_CLI_SANDBOX_CONFIG_DIR,
    LARK_CLI_SANDBOX_DATA_DIR,
    LARK_CLI_SANDBOX_LOCKS_DIR,
    LARK_CLI_SANDBOX_RUNTIME_DIR,
    LarkBrokerCapabilityUnknownError,
    ensure_lark_cli_credential_tree,
    lark_skills_installed,
)
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.sandbox.acquire_serialization import AcquireSerializer
from deerflow.sandbox.exceptions import SandboxCapacityExceededError, SandboxRecoveryDeferredError, SandboxRuntimeError
from deerflow.sandbox.file_operation_lock import canonicalize_local_lock_path
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.lease import discard_sandbox_lease_manager, get_sandbox_lease_manager, run_sync_lifecycle_operation
from deerflow.sandbox.ownership import (
    OwnershipBackendError,
    RenewOutcome,
    SandboxOwnershipStore,
    compute_lease_ttl,
    generate_owner_id,
    make_sandbox_ownership_store,
    resolve_ownership_config,
)
from deerflow.sandbox.recovery import SandboxFailureEvidence, SandboxInstanceRef, SandboxRecoveryDrainRequired
from deerflow.sandbox.sandbox import Sandbox
from deerflow.sandbox.sandbox_provider import SandboxProvider, host_owns_sandbox_shutdown
from deerflow.sandbox.search import normalize_sandbox_path
from deerflow.sandbox.warm_pool import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_REPLICAS,
    WarmPoolLifecycleMixin,
)
from deerflow.sandbox.warm_pool import (
    IDLE_CHECK_INTERVAL as _SHARED_IDLE_CHECK_INTERVAL,
)
from deerflow.skills.types import SkillCategory
from deerflow.utils.file_io import await_drained

from .aio_sandbox import AioSandbox
from .backend import SANDBOX_LOCAL_PROVIDER_READY_TIMEOUT, SandboxBackend, SandboxCreationError, wait_for_sandbox_ready, wait_for_sandbox_ready_async
from .local_backend import LocalContainerBackend
from .quarantine import DockerTeardownTarget, SandboxQuarantine
from .remote_backend import RemoteSandboxBackend, _normalize_skills_container_path
from .sandbox_info import PendingRecovery, SandboxInfo

logger = logging.getLogger(__name__)

# Default configuration
DEFAULT_IMAGE = "enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:latest"
DEFAULT_PORT = 8080
DEFAULT_CONTAINER_PREFIX = "deer-flow-sandbox"
IDLE_CHECK_INTERVAL = _SHARED_IDLE_CHECK_INTERVAL
# The supported semver AIO images currently default to ten shell sessions.
# Leave lower-concurrency deployments on the image default; only override it
# when DeerFlow's configured execution capacity cannot fit.
_AIO_DEFAULT_MAX_SHELL_SESSIONS = 10
_SHELL_SESSION_HEADROOM = 1


class SandboxBeingDestroyedError(RuntimeError):
    """A peer is tearing this container down, so it must not be handed out.

    Raised on the acquire path when the ownership lease is in its teardown state.
    The caller drops the container from tracking and lets the normal
    discover-or-create path provision a fresh one, rather than handing an agent a
    sandbox that is about to stop underneath it.
    """

    def __init__(self, sandbox_id: str) -> None:
        super().__init__(f"sandbox {sandbox_id} is being destroyed by another instance")
        self.sandbox_id = sandbox_id


class SandboxPolicyReplacementDeferredError(RuntimeError):
    """A quarantined or incompatible sandbox cannot be replaced until it is a true orphan."""

    def __init__(self, sandbox_id: str, *, reason: str | None = None) -> None:
        detail = reason or "has an incompatible provisioning policy; replacement is deferred until its current owner releases it"
        super().__init__(f"sandbox {sandbox_id} {detail}")
        self.sandbox_id = sandbox_id


class SandboxBrokerModeUnverifiedError(RuntimeError):
    """An existing runtime lacks the attestation needed for Lark admission."""

    def __init__(self, sandbox_id: str) -> None:
        super().__init__(f"sandbox {sandbox_id} Lark broker mode is unverified; update the provisioner before retrying; the existing runtime is preserved")
        self.sandbox_id = sandbox_id


class SandboxIdentityCollisionError(RuntimeError):
    """A deterministic ID is already tracked for a different user/thread."""

    def __init__(
        self,
        sandbox_id: str,
        stored_key: tuple[str, str] | None,
        requested_key: tuple[str, str],
    ) -> None:
        super().__init__(f"sandbox ID collision for {sandbox_id}: tracked identity is {stored_key!r}, requested identity is {requested_key!r}")
        self.sandbox_id = sandbox_id


async def _run_started_acquire_worker[T](
    executor,
    func: Callable[..., T],
    /,
    *args: Any,
    **kwargs: Any,
) -> T:
    """Cancel queued acquire work, but drain a worker once it has started."""
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    context = contextvars.copy_context()
    call = partial(func, *args, **kwargs)
    worker = executor.submit(context.run, call)
    worker.add_done_callback(lambda _future: loop.call_soon_threadsafe(done.set))
    wrapped = asyncio.wrap_future(worker, loop=loop)
    try:
        return await wrapped
    except asyncio.CancelledError as cancellation:
        # Awaiting wrapped already asks the concurrent future to cancel. If it
        # was still queued, preserve the old to_thread behavior: it never runs.
        if worker.cancelled() or worker.cancel():
            raise
        # Once running, the worker cannot be stopped safely. Keep same-scope
        # serializer ownership until it settles, absorbing repeated cancellation.
        while not worker.done():
            try:
                await asyncio.shield(done.wait())
            except asyncio.CancelledError:
                continue
        try:
            worker.result()
        except Exception:
            logger.warning("Cancelled AIO acquire worker failed while draining", exc_info=True)
        raise cancellation


def _lock_file_exclusive(lock_file) -> None:
    if fcntl is not None:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        return

    lock_file.seek(0)
    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)


def _try_lock_file_exclusive(lock_file) -> bool:
    """Attempt the cross-process lock once without blocking the worker thread."""
    try:
        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # pragma: no cover - Windows
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


def _unlock_file(lock_file) -> None:
    if fcntl is not None:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        return

    lock_file.seek(0)
    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


def _open_lock_file(lock_path):
    return open(lock_path, "a", encoding="utf-8")


class AioSandboxProvider(WarmPoolLifecycleMixin[SandboxInfo], SandboxProvider):
    """Sandbox provider that manages containers running the AIO sandbox.

    Architecture:
        This provider composes a SandboxBackend (how to provision), enabling:
        - Local Docker/Apple Container mode (auto-start containers)
        - Remote/K8s mode (connect to pre-existing sandbox URL)

    Configuration options in config.yaml under sandbox:
        use: deerflow.community.aio_sandbox:AioSandboxProvider
        image: <container image>
        port: 8080                      # Base port for local containers
        container_prefix: deer-flow-sandbox
        idle_timeout: 600               # Idle timeout in seconds (0 to disable)
        replicas: 3                     # Max concurrent sandbox containers (LRU eviction when exceeded)
        thread_data_mounts: null        # null = backend auto-detection
        mounts:                         # Volume mounts for local containers
          - host_path: /path/on/host
            container_path: /path/in/container
            read_only: false
        environment:                    # Environment variables for containers
          NODE_ENV: production
          API_KEY: $MY_API_KEY
    """

    supports_instance_recovery = True
    supports_agent_skill_isolation = True
    supports_lazy_agent_skill_isolation = True

    # How long `_held_teardown_lease` waits for its heartbeat thread to exit
    # before deferring the final lease release to that (still-running) thread.
    # The store's socket timeout bounds each operation, but context exit can
    # catch the heartbeat in one final refresh and must then wait for its final
    # release. Keep this above both sequential five-second operation bounds so a
    # normally timing-out refresh + release still finishes synchronously.
    _TEARDOWN_JOIN_TIMEOUT_SECONDS = 12.0

    @staticmethod
    def _positive_float(name: str, value: Any, default: float) -> float:
        try:
            resolved = float(default if value is None else value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"sandbox.{name} must be positive") from exc
        if not math.isfinite(resolved) or resolved <= 0:
            raise ValueError(f"sandbox.{name} must be positive")
        return resolved

    def __init__(self):
        self._lock = threading.Lock()
        self._sandboxes: dict[str, AioSandbox] = {}  # sandbox_id -> AioSandbox instance
        self._sandbox_infos: dict[str, SandboxInfo] = {}  # sandbox_id -> SandboxInfo (for destroy)
        self._thread_sandboxes: dict[tuple[str, str], str] = {}  # (user_id, thread_id) -> sandbox_id
        self._acquire_serializer: AcquireSerializer[tuple[str, str]] = AcquireSerializer(thread_name_prefix="aio-sandbox-lock-wait")
        # Lock waiters can block every serializer worker on one hot key. Work
        # performed *after* a key is held must therefore use a separate pool:
        # submitting it behind those waiters makes the holder wait for workers
        # that are themselves waiting for the holder to release the key.
        self._acquire_worker_executor = ThreadPoolExecutor(thread_name_prefix="aio-sandbox-owned-worker")
        self._last_activity: dict[str, float] = {}  # sandbox_id -> last activity timestamp
        # Warm pool: released sandboxes whose containers are still running.
        # Maps sandbox_id -> (SandboxInfo, release_timestamp).
        # Containers here can be reclaimed quickly (no cold-start) or destroyed
        # when replicas capacity is exhausted.
        self._warm_pool: dict[str, tuple[SandboxInfo, float]] = {}
        self._active_sandbox_identity: dict[str, tuple[str, str] | None] = {}
        self._warm_pool_identity: dict[str, tuple[str, str] | None] = {}
        # sandbox_id -> (first unowned observation, container generation).
        # Gates adoption behind a recovery grace (see _grace_decision);
        # the generation restarts the timer when the id outlives its container.
        self._unowned_since: dict[str, tuple[float, str | None]] = {}
        # Grace decisions span store round trips, so a reset must invalidate
        # decisions already in flight. Epochs fence stale decisions, inflight
        # serializes concurrent decisions for one id, and the counter hands out
        # unique epochs.
        self._grace_epoch: dict[str, int] = {}
        self._grace_epoch_counter = 0
        self._grace_inflight: dict[str, int] = {}
        # The two halves of same-process exclusion. The ownership store excludes
        # peers and nothing else — `claim()` and `take()` both succeed against
        # our own lease by design — so `del:` says nothing to this process's own
        # threads. See _reserve_local_teardown / _acquire_epoch.
        self._local_teardown: set[str] = set()
        self._acquire_epoch: dict[str, int] = {}
        self._acquire_epoch_counter = 0
        self._acquire_inflight: dict[str, int] = {}
        self._shutdown_called = False
        # Unlike `_shutdown_called`, a failed teardown never reopens admission.
        self._admission_closed = False
        self._cleanup_retry_ids: set[str] = set()
        self._docker_shutdown_targets: set[tuple[str, str | None]] | None = None
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread: threading.Thread | None = None
        self._renewal_stop = threading.Event()
        self._renewal_thread: threading.Thread | None = None
        # Per-instance id used for cross-instance sandbox ownership leases (#4206).
        self._owner_id = generate_owner_id()

        self._config = self._load_config()
        self._ownership_config = resolve_ownership_config(self._config.get("ownership"), stream_bridge=self._config.get("stream_bridge"))
        self._ownership: SandboxOwnershipStore = make_sandbox_ownership_store(self._ownership_config, owner_id=self._owner_id)
        if not self._ownership.supports_cross_process:
            # Peers cannot see these leases, so every container looks like an
            # orphan to them. Say so once rather than letting #4206 resurface
            # silently on a multi-worker deployment that never set the config.
            logger.warning(
                "Sandbox ownership store cannot coordinate across processes (sandbox.ownership.type: %s). "
                "Safe for a single gateway instance only — multi-worker / load-balanced gateways sharing a "
                "container backend must set sandbox.ownership.type: redis, or peers will adopt and idle-destroy "
                "each other's live sandboxes (#4206).",
                self._ownership_config.type,
            )
        self._backend: SandboxBackend = self._create_backend()

        # Register shutdown handler
        atexit.register(self.shutdown)
        self._register_or_defer_signal_handlers()

        # Reconcile orphaned containers from previous process lifecycles
        self._reconcile_orphans()

        # Renewal is independent of idle cleanup: an owner must keep proving it is
        # alive even when the idle reaper is disabled, or peers adopt its live
        # containers once the lease lapses (idle_timeout: 0 is a supported config).
        self._start_lease_renewal()

        # Start idle checker if enabled
        if self._config.get("idle_timeout", DEFAULT_IDLE_TIMEOUT) > 0:
            self._start_idle_checker()

    @property
    def uses_thread_data_mounts(self) -> bool:
        """Whether thread workspace/uploads/outputs are visible via mounts.

        Local container backends bind-mount the thread data directories, so files
        written by the gateway are already visible when the sandbox starts.
        Remote backends may require explicit file sync. Operators can override
        this detection when gateway and remote sandboxes share the same storage.
        """
        override = self._config.get("thread_data_mounts")
        if override is not None:
            return override
        return isinstance(self._backend, LocalContainerBackend)

    # ── Factory methods ──────────────────────────────────────────────────

    def _create_backend(self) -> SandboxBackend:
        """Create the appropriate backend based on configuration.

        Selection logic (checked in order):
        1. ``provisioner_url`` set → RemoteSandboxBackend (provisioner mode)
              Provisioner dynamically creates Pods + Services in k3s.
        2. Default → LocalContainerBackend (local mode)
              Local provider manages container lifecycle directly (start/stop).
        """
        provisioner_url = self._config.get("provisioner_url")
        configured_api_key = str(self._config.get("provisioner_api_key") or "").strip()
        if not provisioner_url and configured_api_key:
            logger.warning(
                "sandbox.provisioner_api_key is set but sandbox.provisioner_url is empty; "
                "AioSandboxProvider will use local container sandboxes instead of provisioner "
                "Pods; local sandboxes need a Docker or Apple Container runtime. If provisioner mode "
                "was intended, check the spelling of sandbox.provisioner_url, then restart the "
                "Gateway after correcting it (rerun the launcher for Docker Compose so it "
                "applies provisioner mode); if local mode is intended, remove "
                "sandbox.provisioner_api_key."
            )
        if provisioner_url:
            if self.sandbox_network_mode() != "open":
                raise RuntimeError("sandbox.network restricted modes are currently supported only by the local Docker AIO backend")
            logger.info(f"Using remote sandbox backend with provisioner at {provisioner_url}")
            api_key = self._config.get("provisioner_api_key", "")
            return RemoteSandboxBackend(
                provisioner_url=provisioner_url,
                api_key=api_key,
                max_shell_sessions=self._config.get("max_shell_sessions"),
                max_bash_sessions=self._config.get("max_bash_sessions", 50),
                required_shell_sessions=self._config.get("required_shell_sessions", 0),
                environment=self._config.get("environment"),
            )

        logger.info("Using local container sandbox backend")
        return LocalContainerBackend(
            image=self._config["image"],
            base_port=self._config["port"],
            container_prefix=self._config["container_prefix"],
            config_mounts=self._config["mounts"],
            environment=self._config["environment"],
            network_config=self._config["network"],
            required_shell_sessions=self._config.get("required_shell_sessions", 0),
        )

    # ── Configuration ────────────────────────────────────────────────────

    def _load_config(self) -> dict:
        """Load sandbox configuration from app config."""
        config = get_app_config()
        sandbox_config = config.sandbox

        idle_timeout = getattr(sandbox_config, "idle_timeout", None)
        replicas = getattr(sandbox_config, "replicas", None)
        configured_skills_path = getattr(
            getattr(config, "skills", None),
            "container_path",
            None,
        )
        if not isinstance(configured_skills_path, str):
            configured_skills_path = DEFAULT_SKILLS_CONTAINER_PATH

        # $VARS in config.yaml are already resolved by AppConfig.resolve_env_variables;
        # resolving again would rewrite a secret that itself starts with $.
        environment = dict(sandbox_config.environment or {})
        command_timeout = self._positive_float(
            "bash_command_timeout",
            getattr(sandbox_config, "bash_command_timeout", None),
            AioSandbox._DEFAULT_HARD_TIMEOUT,
        )
        max_running_subagents = int(getattr(getattr(config, "subagent_runtime", None), "max_running", 3))
        try:
            max_bash_sessions = int(environment.get("AIO_BASH_MAX_SESSIONS", "50"))
        except (TypeError, ValueError) as exc:
            raise ValueError("sandbox.environment.AIO_BASH_MAX_SESSIONS must be a positive integer") from exc
        if max_bash_sessions <= 0:
            raise ValueError("sandbox.environment.AIO_BASH_MAX_SESSIONS must be a positive integer")
        # Explicitly configure the same budget used by client admission. Bash
        # and persistent Shell have independent server-side session pools.
        environment["AIO_BASH_MAX_SESSIONS"] = str(max_bash_sessions)
        required_shell_sessions = max_running_subagents + _SHELL_SESSION_HEADROOM
        configured_shell_sessions = environment.get("MAX_SHELL_SESSIONS")
        if configured_shell_sessions is None:
            max_shell_sessions = required_shell_sessions if required_shell_sessions > _AIO_DEFAULT_MAX_SHELL_SESSIONS else None
            if max_shell_sessions is not None:
                environment["MAX_SHELL_SESSIONS"] = str(max_shell_sessions)
        else:
            try:
                max_shell_sessions = int(configured_shell_sessions)
            except (TypeError, ValueError) as exc:
                raise ValueError("sandbox.environment.MAX_SHELL_SESSIONS must be a positive integer") from exc
            if max_shell_sessions < required_shell_sessions:
                raise ValueError(f"sandbox.environment.MAX_SHELL_SESSIONS must be at least subagent_runtime.max_running + {_SHELL_SESSION_HEADROOM} ({required_shell_sessions} for the current configuration)")

        return {
            "image": sandbox_config.image or DEFAULT_IMAGE,
            "port": sandbox_config.port or DEFAULT_PORT,
            "container_prefix": sandbox_config.container_prefix or DEFAULT_CONTAINER_PREFIX,
            "idle_timeout": idle_timeout if idle_timeout is not None else DEFAULT_IDLE_TIMEOUT,
            "auto_restart": getattr(sandbox_config, "auto_restart", True),
            "command_timeout": command_timeout,
            "replicas": replicas if replicas is not None else DEFAULT_REPLICAS,
            "mounts": sandbox_config.mounts or [],
            "thread_data_mounts": getattr(sandbox_config, "thread_data_mounts", None),
            "environment": environment,
            "max_shell_sessions": max_shell_sessions,
            "max_bash_sessions": max_bash_sessions,
            "required_shell_sessions": required_shell_sessions,
            "network": sandbox_config.network.model_dump(),
            "ownership": getattr(sandbox_config, "ownership", None),
            # A redis stream bridge means the deployment is multi-instance, which
            # is what the ownership store must default to. Read the same source
            # the bridge's own resolver reads, not just its env var.
            "stream_bridge": getattr(config, "stream_bridge", None),
            # provisioner URL for dynamic pod management (e.g. http://provisioner:8002)
            "provisioner_url": getattr(sandbox_config, "provisioner_url", None) or "",
            "provisioner_api_key": getattr(sandbox_config, "provisioner_api_key", None) or "",
            "skills_container_path": _normalize_skills_container_path(
                configured_skills_path,
            ),
        }

    def sandbox_network_mode(self) -> str:
        return str(self._config.get("network", {}).get("mode", "open"))

    def sandbox_network_temporary_grant_ttl(self) -> int:
        return int(self._config.get("network", {}).get("temporary_grant_ttl", 300))

    def consume_network_policy_events(self, sandbox_id: str) -> list[dict[str, object]]:
        if not isinstance(self._backend, LocalContainerBackend):
            return []
        return self._backend.consume_network_policy_events(sandbox_id)

    def deny_pending_network_policy_events(self, sandbox_id: str) -> bool:
        if not isinstance(self._backend, LocalContainerBackend):
            return True
        return self._backend.deny_pending_network_policy_events(sandbox_id)

    def decide_network_policy_request(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        if not isinstance(self._backend, LocalContainerBackend):
            return False
        return self._backend.decide_network_policy_request(sandbox_id, request_id, decision)

    # ── Cross-instance ownership leases ───────────────────────────────────

    def _publish_ownership(self, sandbox_id: str) -> int:
        """Take responsibility for *sandbox_id* and return this acquire's epoch.

        Takes over from whichever instance served this thread last — the
        container is deterministic per (user, thread), so a turn routing here is
        a legitimate handover. The previous owner's next renewal reports LOST and
        it stops tracking the container without touching it.

        Deliberately **not** fail-open. Swallowing the error and handing the
        sandbox out anyway would leave it unowned while in active use, so a peer
        would see an orphan and reap it — the exact failure this store exists to
        stop. Callers must let this propagate.

        The intent mark is published **before** the round trip, and that ordering
        is the point. ``take()`` makes the takeover durable before it returns —
        on redis the server has committed the SET while the reply is still in
        flight — so bumping the epoch afterwards leaves a window where the store
        already says the container is ours but the guard still reads as though it
        were not. A renewal holding an older ``LOST`` walks straight through it,
        drops the maps, and closes the client this call is about to hand back, so
        acquire returns an id the provider no longer tracks and ``get()`` answers
        ``None``. A guard must become visible no later than the transition it
        guards; the epoch alone cannot, because it can only be written after the
        call that performs the transition returns.

        So the two marks cover the two halves and are both needed: the intent
        mark covers "an acquire is mid-flight", the epoch covers "an acquire
        completed since you decided".

        Raises:
            SandboxBeingDestroyedError: a peer is tearing this container down, so
                it must not be handed to an agent (the destroy → re-acquire race).
            OwnershipBackendError: ownership could not be published.
        """
        with self._lock:
            if self._being_torn_down_locally(sandbox_id):
                raise SandboxBeingDestroyedError(sandbox_id)
            tracked = self._sandbox_infos.get(sandbox_id)
            if tracked is not None and tracked.pending_recovery is not None and tracked.pending_recovery.ownership_lost:
                raise SandboxRecoveryDeferredError(sandbox_id, "ownership was lost during acquisition")
            self._acquire_inflight[sandbox_id] = self._acquire_inflight.get(sandbox_id, 0) + 1
        try:
            if not self._ownership.take(sandbox_id):
                raise SandboxBeingDestroyedError(sandbox_id)
            with self._lock:
                self._acquire_epoch_counter += 1
                self._acquire_epoch[sandbox_id] = self._acquire_epoch_counter
                self._clear_grace_locked(sandbox_id)
                return self._acquire_epoch_counter
        finally:
            # A count rather than a set: acquires for one id are serialized by
            # the per-thread lock today, so a set would be equivalent — but that
            # is an assumption about a caller two layers up, and if it ever
            # stopped holding, a set would be cleared by the first finisher and
            # silently reopen this window. Counting removes the assumption.
            with self._lock:
                remaining = self._acquire_inflight.get(sandbox_id, 0) - 1
                if remaining > 0:
                    self._acquire_inflight[sandbox_id] = remaining
                else:
                    self._acquire_inflight.pop(sandbox_id, None)

    # ── Same-process exclusion (the half the store does not provide) ───────
    #
    # A lease excludes *peers*: `claim()` succeeds against our own `own:` lease
    # by design (that is what lets a destroy path claim what it already owns),
    # and `take()` succeeds against it too. So between this process's reaper
    # threads — idle checker, renewal, eviction — and its own acquire path, the
    # store provides **no exclusion at all**. Every reaper decides outside
    # `self._lock` (a store round trip must not be held under the lock that
    # guards every acquire), so each one acts on a decision an acquire may
    # already have invalidated. The two helpers below are that missing half, one
    # per direction:
    #
    #   reaping  — we are about to stop/drop it, so nothing may promote it:
    #              reserve it, and make every promote path honour the reservation
    #              exactly as it honours a peer's `del:`.
    #   forgetting — a peer legitimately owns it and must win, so the promote is
    #              the thing to detect: compare the acquire epoch we decided on.

    def _reserve_local_teardown(self, sandbox_id: str, still_reapable: Callable[[], bool]) -> bool:
        """Reserve *sandbox_id* for teardown by this process.

        ``still_reapable`` is evaluated in the **same** critical section as the
        reservation, so no acquire can slip between the last check and the mark.
        That pairing is the whole point: checking first and marking second is the
        window, not a narrower version of it.

        Consequence, and the one rule a new caller has to know: **the predicate
        runs with ``self._lock`` held**, which is a plain ``Lock``, so a predicate
        that touches the lock — directly, or via a provider method that takes it —
        deadlocks. Predicates must be cheap, non-blocking reads of the maps
        (``sandbox_id in self._warm_pool``, a ``_last_activity`` comparison). The
        constraint is stated rather than engineered around on purpose: making the
        lock reentrant to tolerate it would trade a loud hang for a quiet class of
        re-entrancy bugs everywhere else in this provider.
        """
        with self._lock:
            if sandbox_id in self._local_teardown or not still_reapable():
                return False
            self._local_teardown.add(sandbox_id)
            return True

    def _reserve_untracked_teardown(self, sandbox_id: str, *, grace_epoch: int | None = None) -> bool:
        """Reserve teardown only while the sandbox is untracked and its decision is current."""
        return self._reserve_local_teardown(
            sandbox_id,
            lambda: self._grace_decision_is_valid_locked(sandbox_id, grace_epoch) and sandbox_id not in self._sandboxes and sandbox_id not in self._sandbox_infos and sandbox_id not in self._warm_pool,
        )

    def _finish_local_teardown(self, sandbox_id: str) -> None:
        with self._lock:
            self._local_teardown.discard(sandbox_id)

    def _being_torn_down_locally(self, sandbox_id: str) -> bool:
        """Whether a reaper thread in *this* process holds *sandbox_id*.

        Callers must already hold ``self._lock``.
        """
        return sandbox_id in self._local_teardown

    def _acquire_epoch_of(self, sandbox_id: str) -> int:
        """Snapshot the acquire generation, so a stale decision can be detected.

        Bumped only by ``_publish_ownership`` — i.e. exactly when an acquire path
        (re)takes the lease on the way to handing the sandbox to an agent.
        Re-establishing a lapsed lease from ``_refresh_ownership`` deliberately
        does not bump it: nothing was handed out, so a reaper's decision about
        that id is still current.
        """
        with self._lock:
            return self._acquire_epoch.get(sandbox_id, 0)

    def _claim_ownership(self, sandbox_id: str, *, for_destroy: bool = False) -> bool:
        """Take (or refresh) ownership of *sandbox_id*.

        A successful claim is what makes acting on the container safe: while we
        hold the lease a peer's claim fails. With ``for_destroy`` the lease is
        additionally marked as a teardown, which a concurrent acquire-side
        ``take()`` refuses — that is what closes the ownership-check → container-
        stop window the deleted per-sandbox flock guard used to cover.

        Fails closed on a backend error: ownership unknown is treated as
        "not ours" so we neither adopt nor destroy the container.
        """
        try:
            return self._ownership.claim(sandbox_id, for_destroy=for_destroy)
        except OwnershipBackendError as e:
            logger.warning("Sandbox ownership claim failed for %s (treating as not owned): %s", sandbox_id, e)
            return False

    def _release_ownership(self, sandbox_id: str) -> None:
        try:
            self._ownership.release(sandbox_id)
        except OwnershipBackendError as e:
            # Best effort: the lease expires on its own, so a failed release
            # delays reuse rather than corrupting ownership.
            logger.warning("Failed to release sandbox ownership for %s: %s", sandbox_id, e)

    def _refresh_ownership(self, sandbox_id: str) -> bool:
        """Keep holding *sandbox_id*'s lease. False when a peer has taken it.

        A **lapsed** lease is re-established rather than treated as lost: nobody
        holds it, so re-claiming is safe, and this is what keeps a Redis restart
        (which drops every key) from evicting every live sandbox fleet-wide. A
        lease a peer actually holds is never re-taken — that is the #4206 kill.
        """
        try:
            outcome = self._ownership.renew(sandbox_id)
        except OwnershipBackendError as e:
            # Unknown, not lost: keep the sandbox and retry next tick. The TTL
            # still bounds how long a genuinely dead owner holds the lease.
            logger.warning("Could not renew sandbox ownership for %s, will retry: %s", sandbox_id, e)
            return True

        if outcome is RenewOutcome.RENEWED:
            return True
        if outcome is RenewOutcome.LAPSED:
            # Free: re-establish. This is the deliberate fail-open renewal path,
            # so it cannot use `_claim_ownership`: that helper turns a backend
            # error into False for adopt/reap callers, which would conflate an
            # outage between these two round trips with a peer takeover and
            # evict a live sandbox. Unknown means keep-and-retry here, exactly as
            # it does when the `renew()` call itself cannot answer above.
            try:
                if self._ownership.claim(sandbox_id):
                    logger.info("Re-established a lapsed ownership lease for %s", sandbox_id)
                    return True
            except OwnershipBackendError as e:
                logger.warning("Could not re-establish lapsed lease for %s, will retry: %s", sandbox_id, e)
                return True
            logger.warning("Lapsed ownership lease for %s was taken by a peer", sandbox_id)
            return False
        return False

    @contextlib.contextmanager
    def _held_teardown_lease(self, sandbox_id: str):
        """Keep *sandbox_id*'s teardown marker alive for as long as its stop runs.

        ``claim(..., for_destroy=True)`` writes the ``del:`` marker with the
        ordinary lease TTL, and normal ``renew()`` extends only ``own:`` while
        deliberately reporting a teardown as ``LOST``. Tracked entries can
        remain visible while the stop runs, so the local teardown reservation
        guards against misreading our own marker as a peer takeover. Without this heartbeat,
        a container stop that outlived the TTL let the marker lapse, a peer's
        ``take()`` succeeded against the still-running container, and the stop
        landed on the turn that had just been handed it — the very window the
        ``del:`` state exists to close, reopened by its own expiry.

        This is what the per-sandbox ``flock`` used to cover for free: a held lock
        cannot expire. A lease can, so the exclusion has to be held deliberately
        rather than assumed to outlast the work it guards. Reachable without an
        abnormal backend — the config schema permits very short derived TTLs
        (Redis down to 1 ms), so a legal setting can put the TTL below a normal
        container stop, and ``LocalContainerBackend._stop_container`` passes no
        ``timeout`` to ``subprocess.run``, so a wedged daemon blocks unbounded even
        at the default 120s.

        The TTL stays finite on purpose: the heartbeat dies with the process, so a
        destroyer that crashes mid-stop still releases the container one TTL later
        instead of marking it undestroyable forever.

        The final release is the heartbeat's own last act, not the caller's. A
        refresh ``claim`` still in flight when the context exits (the socket
        timeout bounds it, but it can be mid-call) would otherwise land *after* a
        caller-side release and rewrite the ``del:`` marker on a container whose
        stop had already completed — stranding a fresh ``take()`` (or rolling back
        a fresh create) until the TTL. Releasing from inside the heartbeat, after
        its loop has stopped, sequences the release strictly after the last
        refresh, so no claim can follow it.
        """
        stop = threading.Event()

        def beat() -> None:
            interval = self._ownership_config.renewal_interval_seconds
            try:
                while not stop.wait(interval):
                    try:
                        if not self._ownership.claim(sandbox_id, for_destroy=True):
                            # Only reachable if the store lost our marker *and* a
                            # peer took it (e.g. a flush mid-stop). The stop is
                            # already in flight and cannot be recalled, so say so
                            # loudly rather than let a peer's container die without
                            # a trace.
                            logger.error(
                                "Lost the teardown exclusion for %s while its container stop was still in flight; a peer may have taken it",
                                sandbox_id,
                            )
                            return
                    except Exception as e:
                        # Broad on purpose: a refresh that raises must not kill the
                        # heartbeat and strand the marker for a stop that can run
                        # unbounded. Unknown, not lost — the marker may still be
                        # live and the TTL bounds a stale one. Retry on the next tick.
                        logger.warning("Could not refresh the teardown lease for %s, will retry: %s", sandbox_id, e)
            finally:
                # Release last, from the heartbeat itself, so an in-flight refresh
                # can never run after the marker is cleared. `release()` drops only
                # our own lease, so this is a safe no-op if a peer took it above.
                self._release_ownership(sandbox_id)

        beater = threading.Thread(target=beat, name="sandbox-teardown-lease", daemon=True)
        beater.start()
        try:
            yield
        finally:
            stop.set()
            beater.join(timeout=self._TEARDOWN_JOIN_TIMEOUT_SECONDS)
            if beater.is_alive():
                # The budget covers a normally timing-out refresh plus the final
                # release. The release is the heartbeat's job and is still
                # pending; clearing the marker here would reopen the exact race
                # this owns, so leave it — the thread will release when it
                # unblocks, or the TTL will reap it.
                logger.warning(
                    "Teardown heartbeat for %s did not exit within %.1fs; its lease release is deferred to that thread",
                    sandbox_id,
                    self._TEARDOWN_JOIN_TIMEOUT_SECONDS,
                )

    # ── Startup reconciliation ────────────────────────────────────────────

    def _grace_maps_locked(self) -> tuple[dict[str, int], dict[str, int]]:
        """Return the grace epoch maps, creating them on first use.

        Callers must already hold ``self._lock``. Lazy initialization keeps tests
        that build the provider via ``__new__`` safe without mirroring every new
        grace attribute in their fixture.
        """
        epochs = getattr(self, "_grace_epoch", None)
        if epochs is None:
            epochs = self._grace_epoch = {}
        inflight = getattr(self, "_grace_inflight", None)
        if inflight is None:
            inflight = self._grace_inflight = {}
        if not hasattr(self, "_grace_epoch_counter"):
            self._grace_epoch_counter = 0
        if getattr(self, "_unowned_since", None) is None:
            self._unowned_since = {}
        return epochs, inflight

    def _clear_grace_locked(self, sandbox_id: str, *, expected_epoch: int | None = None) -> None:
        """Drop *sandbox_id*'s grace timer and fence its in-flight decision.

        Callers must already hold ``self._lock``. With *expected_epoch*, a stale
        caller cannot erase a fresh grace period started after the reset that
        invalidated its own decision.
        """
        epochs, inflight = self._grace_maps_locked()
        if expected_epoch is not None and epochs.get(sandbox_id) != expected_epoch:
            return
        self._unowned_since.pop(sandbox_id, None)
        epochs.pop(sandbox_id, None)
        if expected_epoch is None or inflight.get(sandbox_id) == expected_epoch:
            inflight.pop(sandbox_id, None)

    def _grace_decision_is_valid_locked(self, sandbox_id: str, grace_epoch: int | None) -> bool:
        """Whether a grace decision taken for *sandbox_id* is still current.

        Callers must already hold ``self._lock``. ``None`` is the single-instance
        store's no-grace bypass and is always valid.
        """
        if grace_epoch is None:
            return True
        epochs, _ = self._grace_maps_locked()
        return epochs.get(sandbox_id) == grace_epoch

    @contextlib.contextmanager
    def _grace_decision(self, info: SandboxInfo, now: float):
        """Fence an orphan decision behind the recovery grace for *info*'s sandbox.

        Yields ``(adoptable, grace_epoch)``. When ``adoptable`` is true the
        caller must re-check ``_grace_decision_is_valid_locked`` under
        ``self._lock`` right before acting: any reset invalidates the epoch, so
        a paused caller cannot destroy or adopt a live peer's container after
        the ownership store flushes.

        An absent lease normally proves the owner died and its TTL ran out. But
        the store can lose every key while every owner is alive and serving — a
        Redis restart without persistence, or eviction under ``maxmemory``
        pressure. ``_refresh_ownership`` already refuses to read that as
        abandonment (``LAPSED`` is re-established, not surrendered). Reading the
        same signal as "orphan, adopt" here would contradict it on the other
        path: whoever reconciles first would adopt every live container in the
        window before its owner's next renewal tick, that owner's renewal would
        then report ``LOST``, and it would drop a sandbox it is actively serving
        for the adopter to idle-destroy — #4206 through the back door.

        Waiting one full lease TTL rebuilds the delay the state loss erased. A
        live owner republishes within one renewal interval, which is shorter than
        the TTL by construction (``ttl_multiplier >= 2``), so only a container
        whose owner is really gone stays unowned across the whole grace.

        The timer is bound to the container generation. A sandbox id outlives
        the container that carried it: a peer or an earlier lifecycle can
        destroy one container and create its successor while this instance is
        counting. The successor's creator publishes its lease only after the
        container exists, so for a moment it is indistinguishable from an
        orphan; a timer inherited from the previous container would already be
        spent and this instance would adopt or destroy the new one in that
        window. A different generation therefore starts a fresh grace.

        The binding needs an attested generation. A listing that reports none
        (``generation`` is ``None``, for example a provisioner that does not
        return a Pod UID, the Apple container runtime, or Docker inspect without
        a container ``Id``) cannot be told apart from its predecessor, so a
        successor under the same id inherits the elapsed time. Docker inspect
        returns the container ``Id`` and the provisioner returns the Pod UID, so
        those backends normally attest one.

        Only one caller holds the active decision for an id, and a reset observed
        while its ownership read was in flight cancels the decision instead of
        re-seeding the timer from a stale observation.
        """
        if not self._ownership.supports_cross_process:
            # No peer can hold a lease this store would show us, so an unowned
            # container cannot be a live peer's — it is from a dead lifecycle of
            # this process. Single-instance deployments keep instant cleanup, and
            # a grace could not help a multi-worker one on this store anyway:
            # peers are invisible to each other's leases with or without it.
            yield True, None
            return

        with self._lock:
            epochs, _ = self._grace_maps_locked()
            epoch_before = epochs.get(info.sandbox_id)

        if not self._confirmed_unowned(info.sandbox_id, context="during reconciliation"):
            yield False, None
            return

        with self._lock:
            epochs, inflight = self._grace_maps_locked()
            current_epoch = epochs.get(info.sandbox_id)
            acquired = False
            grace_epoch: int | None = None
            if epoch_before is not None and current_epoch != epoch_before:
                # A reset happened while owner() was in flight; this observation
                # is stale, so do not re-seed the timer from it.
                pass
            elif info.sandbox_id in inflight:
                # Another caller already holds the active decision for this id;
                # leave it undisturbed so its own re-check decides.
                pass
            else:
                timer = self._unowned_since.get(info.sandbox_id)
                if timer is None or timer[1] != info.generation:
                    # A successor under the same id must not inherit the
                    # predecessor's elapsed time; its grace starts now.
                    self._unowned_since[info.sandbox_id] = (now, info.generation)
                    first_seen = now
                else:
                    first_seen = timer[0]
                if current_epoch is None:
                    self._grace_epoch_counter += 1
                    current_epoch = self._grace_epoch_counter
                    epochs[info.sandbox_id] = current_epoch
                if now - first_seen >= compute_lease_ttl(self._ownership_config):
                    inflight[info.sandbox_id] = current_epoch
                    grace_epoch = current_epoch
                    acquired = True

        if not acquired:
            yield False, None
            return

        try:
            yield True, grace_epoch
        finally:
            with self._lock:
                _, inflight = self._grace_maps_locked()
                if inflight.get(info.sandbox_id) == grace_epoch:
                    inflight.pop(info.sandbox_id, None)
                self._clear_grace_locked(info.sandbox_id, expected_epoch=grace_epoch)

    def _confirmed_unowned(self, sandbox_id: str, *, context: str) -> bool:
        """Read the ownership store; drop the grace timer unless it shows no owner.

        A held lease, by a peer or already by us, is not an orphan; a republished
        lease clears the timer rather than let a stale one expire over it, and
        the next confirmed absence starts a fresh grace. An unreadable store is
        unknown, not free: fail closed, same as ``_claim_ownership``. Catch
        broadly because this runs inside the reconciliation loop and the
        failed-enumeration handler, one sandbox at a time: a store that fails
        in a way its contract does not name must clear this timer instead of
        aborting the sweep for all the others. Clearing rather than restarting
        at ``now`` keeps an unobserved outage interval from counting toward the
        grace; the next confirmed absence starts it. Clearing is unconditional
        so any grace decision already in flight is fenced.
        *context* names the caller in the warning, because a sweep that could
        not read the store and a sweep that never enumerated anything need
        different operator follow-up.
        """
        try:
            current_owner = self._ownership.owner(sandbox_id)
        except Exception as e:
            logger.warning("Could not read sandbox ownership for %s %s (clearing its grace): %s", sandbox_id, context, e)
            with self._lock:
                self._clear_grace_locked(sandbox_id)
            return False
        if current_owner is not None:
            with self._lock:
                self._clear_grace_locked(sandbox_id)
            return False
        return True

    def _refresh_grace_after_failed_enumeration(self) -> None:
        """Recheck grace timers before a failed enumeration tick returns.

        A failed enumeration is not evidence that any container disappeared.
        Leaving the timers untouched could let one survive while a live peer
        holds the lease: once that peer's lease lapses, the stale timer would be
        already spent and this instance would adopt a container the peer is
        still serving (#4206). An unreadable ownership store is equally no
        evidence, so its unobserved interval must not count toward the grace.
        """
        if not self._ownership.supports_cross_process:
            return

        for sandbox_id in list(self._unowned_since):
            self._confirmed_unowned(sandbox_id, context="after a failed enumeration")

    def _replace_incompatible_sandbox(self, info: SandboxInfo, now: float) -> bool:
        """Destroy an incompatible sandbox only after both ownership fences.

        Backends report policy mismatches through ``SandboxInfo`` without
        mutating Docker state. That is essential during rolling upgrades: an
        older Gateway may still be serving the container under a live lease.
        Replacement is therefore an orphan-reconciliation operation, not a
        discovery side effect. The recovery grace protects against ownership
        store state loss, the teardown lease excludes peers, and the local
        reservation excludes this provider's own acquire/reaper paths.
        """
        if not info.requires_replacement:
            return False
        with self._grace_decision(info, now) as (adoptable, grace_epoch):
            if not adoptable:
                return False
            if not self._reserve_untracked_teardown(info.sandbox_id, grace_epoch=grace_epoch):
                return False
            try:
                with self._lock:
                    if not self._grace_decision_is_valid_locked(info.sandbox_id, grace_epoch):
                        return False
                if not self._claim_ownership(info.sandbox_id, for_destroy=True):
                    return False
                try:
                    with self._held_teardown_lease(info.sandbox_id):
                        self._destroy_discovered_instance(info)
                except Exception as e:
                    logger.warning("Failed to replace sandbox %s with incompatible provisioning policy: %s", info.sandbox_id, e)
                    return False
                logger.info("Removed orphaned sandbox %s with incompatible provisioning policy", info.sandbox_id)
                return True
            finally:
                self._finish_local_teardown(info.sandbox_id)

    def _reconcile_orphans(self) -> None:
        """Reconcile orphaned containers left by previous process lifecycles.

        On startup (and periodically from the idle checker), enumerate running
        containers matching our prefix and adopt **true orphans** into the warm
        pool.  A container is only adopted when this instance can claim its
        ownership lease — so multi-instance gateways cannot adopt and later
        idle-destroy a peer's live sandbox (#4206).

        Adopted orphans get a fresh warm-pool timestamp; the idle checker then
        destroys them if nobody re-acquires within ``idle_timeout``.  That still
        cleans containers left by a crashed process once its lease expires.

        An unowned container is not adopted on sight — it must stay unowned for a
        recovery grace first, so a store that lost its state cannot be mistaken
        for a fleet of dead owners (see ``_grace_decision``).
        """
        try:
            running = self._backend.list_running()
        except Exception as e:
            logger.warning(f"Failed to enumerate running containers during reconciliation: {e}")
            self._refresh_grace_after_failed_enumeration()
            return

        # Remote enumeration lists Services. A partially deleted, fenced
        # Pod can outlive its Service across many ticks. Keep its UID's
        # grace while unowned, or a shorter idle tick would reset it forever.
        running_ids = {info.sandbox_id for info in running}
        with self._lock:
            epochs, _ = self._grace_maps_locked()
            missing = {sid: (epochs.get(sid), self._unowned_since.get(sid)) for sid in (self._unowned_since.keys() | epochs.keys()) - running_ids}
        for sid, (epoch, timer) in missing.items():
            if isinstance(self._backend, RemoteSandboxBackend) and timer and timer[1]:
                try:
                    if self._quarantine_store().contains_generation(SandboxInfo(sid, "", container_id=timer[1])):
                        self._confirmed_unowned(sid, context="while checking an unlisted quarantined Pod")
                        continue
                except OSError:
                    logger.warning("Could not read quarantine for %s. Resetting recovery grace", sid)
            with self._lock:
                if epochs.get(sid) == epoch:
                    self._clear_grace_locked(sid)

        if not running:
            return

        current_time = time.time()
        adopted = 0
        replaced = 0
        skipped_live = 0
        deferred = 0

        for info in running:
            try:
                targets = self._pending_docker_teardowns(info.sandbox_id)
                if any(not info.container_id or target.container_id == info.container_id for target in targets):
                    with self._grace_decision(info, current_time) as (adoptable, grace_epoch):
                        if adoptable:
                            with self._lock:
                                if not self._grace_decision_is_valid_locked(info.sandbox_id, grace_epoch):
                                    continue
                            self._resume_docker_teardowns(info.sandbox_id)
                    continue
            except SandboxRecoveryDeferredError as exc:
                logger.warning("Docker teardown still pending for %s: %s", info.sandbox_id, exc)
                continue
            if self._quarantine_store().contains(info):
                info.requires_replacement = True
            age = current_time - info.created_at if info.created_at > 0 else float("inf")
            if info.requires_replacement:
                if self._replace_incompatible_sandbox(info, current_time):
                    replaced += 1
                else:
                    deferred += 1
                    logger.debug(
                        "Deferring replacement of container %s during reconciliation: owned, locally tracked, or not yet past the recovery grace",
                        info.sandbox_id,
                    )
                continue

            with self._grace_decision(info, current_time) as (adoptable, grace_epoch):
                if not adoptable:
                    deferred += 1
                    logger.debug("Deferring container %s during reconciliation: owned, or not yet past the recovery grace", info.sandbox_id)
                    continue

                with self._lock:
                    if not self._grace_decision_is_valid_locked(info.sandbox_id, grace_epoch):
                        deferred += 1
                        logger.debug("Deferring container %s during reconciliation: grace fenced by a concurrent reset", info.sandbox_id)
                        continue

                # Claim second: a successful claim proves the container is not a
                # peer's and locks peers out. It says nothing about *us* — it
                # succeeds against our own lease by design — so it is not a substitute
                # for the local teardown check below. The grace above is likewise a
                # precondition, not a substitute; only the claim is atomic.
                if not self._claim_ownership(info.sandbox_id):
                    skipped_live += 1
                    logger.debug("Skipping container %s during reconciliation: owned by another instance", info.sandbox_id)
                    continue

                # Single lock acquisition per container: atomic check-and-insert.
                # Avoids a TOCTOU window between the "already tracked?" check and the
                # warm-pool insert.
                with self._lock:
                    if info.sandbox_id in self._sandboxes or info.sandbox_id in self._warm_pool:
                        continue
                    if self._being_torn_down_locally(info.sandbox_id):
                        # Adoption is a promote, so it needs the same reservation
                        # check as the other three. A container being torn down here
                        # is untracked and still running, which is exactly the shape
                        # this loop adopts — and neither the claim nor the grace
                        # excludes it. On `memory` the grace is skipped outright
                        # (`supports_cross_process = False`), so nothing else stands
                        # in the way there at all; adopting would park a container
                        # into the warm pool moments before its stop lands, leaving a
                        # dead entry for the next reclaim to hand out.
                        deferred += 1
                        logger.debug("Deferring container %s during reconciliation: this instance is tearing it down", info.sandbox_id)
                        continue
                    self._warm_pool[info.sandbox_id] = (info, time.monotonic())
                    self._warm_pool_identity[info.sandbox_id] = None
                adopted += 1
                logger.info(f"Adopted container {info.sandbox_id} into warm pool (age: {age:.0f}s)")

        logger.info(
            "Startup reconciliation complete: %s adopted into warm pool, %s incompatible orphan(s) replaced, %s skipped (live peer ownership), %s deferred (owned, locally tracked, or within recovery grace), %s total found",
            adopted,
            replaced,
            skipped_live,
            deferred,
            len(running),
        )

    # ── Deterministic ID ─────────────────────────────────────────────────

    @staticmethod
    def _effective_acquire_user_id(user_id: str | None) -> str:
        return user_id or get_effective_user_id()

    @staticmethod
    def _thread_key(thread_id: str, user_id: str) -> tuple[str, str]:
        return (user_id, thread_id)

    @staticmethod
    def _deterministic_sandbox_id(thread_id: str, user_id: str) -> str:
        """Generate a deterministic sandbox ID from user/thread scope.

        Includes user_id so a previously-created default-bucket sandbox cannot be
        reused for an auth/channel run that should mount a user-scoped bucket.

        During a mixed-version rollout, older 8-character containers are not
        reused under the new 16-character identity. They remain eligible for
        normal orphan cleanup while the first new-version acquire cold-starts.
        """
        return derive_sandbox_scope_token(user_id=user_id, thread_id=thread_id)

    @staticmethod
    def _thread_skill_projection_active(thread_id: str, user_id: str) -> bool:
        active = get_paths().thread_skills_view_dir(thread_id, user_id=user_id).exists()
        if isinstance(thread_id, SkillSandboxScope) and not active:
            raise SandboxRuntimeError("The isolated sandbox skill projection is missing")
        return active

    @staticmethod
    def _policy_scoped_sandbox_id(
        thread_id: str,
        user_id: str,
        skills_container_path: str,
    ) -> str:
        """Return a root-aware domain-separated identity for a policy sandbox."""
        normalized_root = _normalize_skills_container_path(skills_container_path)
        seed = b"agent-skills-v2\0" + user_id.encode() + b"\0" + thread_id.encode() + b"\0" + normalized_root.encode()
        return hashlib.sha256(seed).hexdigest()[:16]

    @staticmethod
    def _custom_root_sandbox_id(
        thread_id: str,
        user_id: str,
        skills_container_path: str,
    ) -> str:
        """Return an identity for a shared-view sandbox at a custom root."""
        normalized_root = _normalize_skills_container_path(skills_container_path)
        seed = b"skills-root-v1\0" + user_id.encode() + b"\0" + thread_id.encode() + b"\0" + normalized_root.encode()
        return hashlib.sha256(seed).hexdigest()[:16]

    def _assert_active_identity_available_locked(
        self,
        sandbox_id: str,
        requested_key: tuple[str, str],
    ) -> None:
        """Fail closed if an active truncated ID belongs to another identity."""
        if sandbox_id not in self._sandboxes and sandbox_id not in self._sandbox_infos:
            return

        stored_key = self._active_sandbox_identity.get(sandbox_id)
        if stored_key is None:
            matching_keys = [key for key, mapped_id in self._thread_sandboxes.items() if mapped_id == sandbox_id]
            if len(matching_keys) == 1:
                stored_key = matching_keys[0]
        if stored_key != requested_key:
            raise SandboxIdentityCollisionError(sandbox_id, stored_key, requested_key)

    def _assert_warm_identity_available_locked(
        self,
        sandbox_id: str,
        requested_key: tuple[str, str],
    ) -> None:
        """Fail closed if a warm ID changed tenants during an acquire."""
        if sandbox_id not in self._warm_pool:
            return
        # Startup-adopted entries have unknown identity until their first reclaim.
        stored_key = self._warm_pool_identity.get(sandbox_id)
        if stored_key is not None and stored_key != requested_key:
            raise SandboxIdentityCollisionError(sandbox_id, stored_key, requested_key)

    # ── Mount helpers ────────────────────────────────────────────────────

    def _get_extra_mounts(self, thread_id: str | None, *, user_id: str | None = None) -> list[tuple[str, str, bool]]:
        """Collect all extra mounts for a sandbox (thread-specific + skills)."""
        mounts: list[tuple[str, str, bool]] = []
        skills_container_path = self._configured_skills_container_path()

        if thread_id:
            mounts.extend(self._get_thread_mounts(thread_id, user_id=user_id))
            logger.info(f"Adding thread mounts for thread {thread_id}: {mounts}")

        skills_mounts = self._get_skills_mounts(
            thread_id,
            user_id=user_id,
            skills_container_path=skills_container_path,
        )
        if skills_mounts:
            mounts.extend(skills_mounts)
            logger.info(f"Adding skills mounts: {skills_mounts}")

        effective_user_id = self._effective_acquire_user_id(user_id)
        thread_projection_active = bool(
            thread_id
            and self._thread_skill_projection_active(
                thread_id,
                effective_user_id,
            )
        )
        user_skill_mounts = (
            []
            if thread_projection_active
            else self._get_user_skill_mounts(
                user_id=user_id,
                skills_container_path=skills_container_path,
            )
        )
        if user_skill_mounts:
            mounts.extend(user_skill_mounts)
            logger.info(f"Adding user skill mounts: {user_skill_mounts}")

        lark_cli_mounts = self._get_lark_cli_runtime_mounts(user_id=user_id)
        if lark_cli_mounts:
            mounts.extend(lark_cli_mounts)
            logger.info(f"Adding Lark CLI runtime mounts: {lark_cli_mounts}")

        return self._dedupe_mounts_by_container_path(mounts)

    def _local_config_mount_exclusion_root(
        self,
        thread_id: str | None,
        *,
        user_id: str,
    ) -> str | None:
        """Return the skills subtree owned by a policy-scoped local sandbox."""
        if not isinstance(self._backend, LocalContainerBackend) or not thread_id:
            return None
        if not self._thread_skill_projection_active(thread_id, user_id):
            return None
        return self._configured_skills_container_path()

    def _configured_skills_container_path(self) -> str:
        """Return the provider-startup skills root used by IDs and mounts."""
        # A few mount-helper callers intentionally construct an uninitialized
        # provider. Production instances always use the startup snapshot, while
        # that narrow compatibility path loads the same validated value lazily.
        config = getattr(self, "_config", None)
        if not isinstance(config, dict):
            config = self._load_config()
        return _normalize_skills_container_path(
            config.get(
                "skills_container_path",
                DEFAULT_SKILLS_CONTAINER_PATH,
            )
        )

    @staticmethod
    def _dedupe_mounts_by_container_path(mounts: list[tuple[str, str, bool]]) -> list[tuple[str, str, bool]]:
        """Keep the first mount for each container path.

        Duplicate container paths are rejected by the provisioner and can also
        fail local Docker creation. The earlier mount wins because mount helpers
        are appended in priority order: thread data, skill roots, integration
        skill roots, then integration runtimes/credentials.
        """
        seen: set[str] = set()
        deduped: list[tuple[str, str, bool]] = []
        for host_path, container_path, read_only in mounts:
            if container_path in seen:
                logger.warning(
                    "Skipping duplicate sandbox mount for container path %s from host %s",
                    container_path,
                    host_path,
                )
                continue
            seen.add(container_path)
            deduped.append((host_path, container_path, read_only))
        return deduped

    @staticmethod
    def _get_thread_mounts(thread_id: str, *, user_id: str | None = None) -> list[tuple[str, str, bool]]:
        """Get volume mounts for a thread's data directories.

        Creates directories if they don't exist (lazy initialization).
        Mount sources use host_base_dir so that when running inside Docker with a
        mounted Docker socket (DooD), the host Docker daemon can resolve the paths.
        """
        paths = get_paths()
        effective_user_id = AioSandboxProvider._effective_acquire_user_id(user_id)
        paths.ensure_thread_dirs(thread_id, user_id=effective_user_id)

        return [
            (paths.host_sandbox_work_dir(thread_id, user_id=effective_user_id), f"{VIRTUAL_PATH_PREFIX}/workspace", False),
            (paths.host_sandbox_uploads_dir(thread_id, user_id=effective_user_id), f"{VIRTUAL_PATH_PREFIX}/uploads", False),
            (paths.host_sandbox_outputs_dir(thread_id, user_id=effective_user_id), f"{VIRTUAL_PATH_PREFIX}/outputs", False),
            # ACP workspace: read-only inside the sandbox (lead agent reads results;
            # the ACP subprocess writes from the host side, not from within the container).
            (paths.host_acp_workspace_dir(thread_id, user_id=effective_user_id), "/mnt/acp-workspace", True),
        ]

    @staticmethod
    def _get_skills_mounts(
        thread_id: str | None = None,
        *,
        user_id: str | None = None,
        skills_container_path: str | None = None,
    ) -> list[tuple[str, str, bool]]:
        """Get skills directory mount configurations for three-way skills layout.

        Mirrors ``LocalSandboxProvider._build_thread_path_mappings`` for AIO
        sandboxes: public, per-user custom, and legacy (pre-migration
        global-custom) skills are mounted to separate container subdirectories so
        that ``Skill.get_container_path()`` category-aware paths resolve
        correctly inside the sandbox.

        Mount sources use ``DEER_FLOW_HOST_BASE_DIR`` when running inside
        Docker (DooD) so the host Docker daemon can resolve the projection
        paths.
        """
        mounts: list[tuple[str, str, bool]] = []
        try:
            config = get_app_config()
            container_path = _normalize_skills_container_path(skills_container_path or config.skills.container_path)
            effective_user_id = AioSandboxProvider._effective_acquire_user_id(user_id)
            paths = get_paths()
            host_base_dir = str(paths.host_base_dir)

            if thread_id and AioSandboxProvider._thread_skill_projection_active(
                thread_id,
                effective_user_id,
            ):
                host_root = paths.host_thread_skills_view_dir(
                    thread_id,
                    user_id=effective_user_id,
                )
                return [
                    (
                        join_host_path(host_root, category.value),
                        f"{container_path}/{category.value}",
                        True,
                    )
                    for category in SkillCategory
                ]

            AioSandboxProvider._ensure_skills_projection(effective_user_id)

            # 1. Public skills: global, read-only — static, shared by all threads
            mounts.append(
                (
                    join_host_path(host_base_dir, "skills_view", "public"),
                    f"{container_path}/public",
                    True,
                )
            )

            # 2. Per-user custom skills: read-only, per-thread/per-user
            host_user_custom = join_host_path(
                host_base_dir,
                "users",
                effective_user_id,
                "skills_view",
                "custom",
            )
            mounts.append(
                (
                    host_user_custom,
                    f"{container_path}/custom",
                    True,
                )
            )

            # 3. Legacy visibility is encoded by projection contents. Keep the
            # mount stable even when the directory is empty so a later state
            # change is visible without recreating the sandbox.
            mounts.append(
                (
                    join_host_path(host_base_dir, "users", effective_user_id, "skills_view", "legacy"),
                    f"{container_path}/legacy",
                    True,
                )
            )
        except Exception as e:
            if isinstance(thread_id, SkillSandboxScope):
                raise
            logger.warning("Could not setup skills mounts: %s", e)

        return mounts

    @staticmethod
    def _ensure_skills_projection(user_id: str):
        """Best-effort: a projection failure must not fail sandbox acquire.

        Called directly (for its side effect) from ``_acquire_internal`` /
        ``_acquire_internal_async`` outside any try/except, as well as from
        within ``_get_skills_mounts``'s own guarded block — swallowing here
        keeps both call sites safe without duplicating the guard.
        """
        from deerflow.skills.projection import ensure_skill_projections
        from deerflow.skills.storage import get_or_new_user_skill_storage

        try:
            storage = get_or_new_user_skill_storage(user_id, app_config=get_app_config())
            return ensure_skill_projections(storage)
        except Exception as exc:
            logger.warning("Could not ensure skills projection for user %s: %s", user_id, exc, exc_info=True)
            return None

    @staticmethod
    def _get_user_skill_mounts(
        *,
        user_id: str | None = None,
        skills_container_path: str | None = None,
    ) -> list[tuple[str, str, bool]]:
        """Mount enabled managed integration skills into AIO sandboxes.

        Per-user custom skills are already mounted by ``_get_skills_mounts``.
        Integration packages are shared, but their enabled state is per-user, so
        this helper mounts the user's projection instead of the raw shared root.
        """
        try:
            config = get_app_config()
            paths = get_paths()
            resolved_skills_container_path = _normalize_skills_container_path(skills_container_path or config.skills.container_path)
            effective_user_id = AioSandboxProvider._effective_acquire_user_id(user_id)
            AioSandboxProvider._ensure_skills_projection(effective_user_id)
            return [
                (
                    join_host_path(
                        str(paths.host_base_dir),
                        "users",
                        effective_user_id,
                        "skills_view",
                        "integrations",
                    ),
                    f"{resolved_skills_container_path}/integrations",
                    True,
                ),
            ]
        except Exception as e:
            logger.warning(f"Could not setup user skill mounts: {e}")
            return []

    @staticmethod
    def _lark_integration_active(user_id: str | None = None) -> bool:
        """Whether the managed Lark skill pack is installed for this user.

        Drives whether a sandbox requests the lark-cli runtime (init container /
        Gateway-download mount). Independent of whether a local ``sandbox-cli``
        dir exists, so remote/K8s can opt in without a Gateway-side download.
        """
        try:
            effective_user_id = AioSandboxProvider._effective_acquire_user_id(user_id)
            return lark_skills_installed(effective_user_id)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(f"Could not determine Lark integration state: {e}")
            return False

    def _lark_broker_active(self, user_id: str | None = None, *, observed_mode: bool | None = None) -> bool:
        """Whether this user's sandbox should use the lark-cli broker (Pattern B).

        True only when the Lark pack is installed AND the remote provisioner
        reports a configured broker image. When true, the provisioner keeps the
        credentials in a sidecar and the sandbox gets only a shim, so the
        Gateway-side credential-mount overlay must not run either.

        The check uses this provider's startup sandbox settings rather than the
        current global config, so a config hot reload cannot probe an endpoint
        that the already-created backend is not serving.
        """
        if not self._lark_integration_active(user_id):
            return False
        from deerflow.integrations.lark_cli import sandbox_lark_broker_active

        provisioner_url = self._config.get("provisioner_url") or ""
        provisioner_api_key = self._config.get("provisioner_api_key") or ""
        if isinstance(self._backend, RemoteSandboxBackend):
            provisioner_url = provisioner_url or self._backend.provisioner_url
            provisioner_api_key = provisioner_api_key or self._backend.api_key
        config = SimpleNamespace(
            sandbox=SimpleNamespace(
                use="aio",
                provisioner_url=provisioner_url,
                provisioner_api_key=provisioner_api_key,
            )
        )
        return sandbox_lark_broker_active(config, observed_mode=observed_mode) if observed_mode is not None else sandbox_lark_broker_active(config)

    def _quarantine_store(self) -> SandboxQuarantine:
        store = getattr(self, "_quarantine", None)
        if store is None:
            scope = (self._config.get("provisioner_url") or "").rstrip("/") or f"local:{self._config.get('container_prefix', DEFAULT_CONTAINER_PREFIX)}"
            store = SandboxQuarantine(get_paths().base_dir / "sandbox-quarantine", scope)
            self._quarantine = store
        return store

    @property
    def _uses_docker(self) -> bool:
        return isinstance(self._backend, LocalContainerBackend) and self._backend.runtime == "docker"

    def _destroy_discovered_instance(self, info: SandboxInfo) -> None:
        if isinstance(self._backend, LocalContainerBackend) and self._backend.runtime == "container":
            # Legacy Apple fences block admission by name. Only a fence recording the
            # launch label can authorize stopping a rediscovered container under that name.
            if not info.apple_generation or not self._quarantine_store().contains_generation(info):
                raise SandboxRecoveryDeferredError(info.sandbox_id, "could not identify the quarantined Apple container")
        self._backend.destroy(info)

    def _pending_docker_teardowns(self, sandbox_id: str) -> list[DockerTeardownTarget]:
        if not self._uses_docker:
            return []
        try:
            return self._quarantine_store().pending_teardowns(sandbox_id)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SandboxRecoveryDeferredError(sandbox_id, f"could not read Docker cleanup targets: {exc}") from exc

    def _resume_docker_teardowns(self, sandbox_id: str) -> None:
        for target in self._pending_docker_teardowns(sandbox_id):
            if not self._destroy_docker_target(target):
                raise SandboxRecoveryDeferredError(sandbox_id, "the previous Docker teardown is still reserved")

    def _check_sandbox_reuse_policy(self, info: SandboxInfo, user_id: str) -> None:
        if any(not info.container_id or target.container_id == info.container_id for target in self._pending_docker_teardowns(info.sandbox_id)):
            raise SandboxRecoveryDeferredError(info.sandbox_id, "an explicit teardown is pending for this Docker container")
        if self._quarantine_store().contains(info):
            info.requires_replacement = True
        if info.requires_replacement:
            return
        if isinstance(self._backend, RemoteSandboxBackend) and self._lark_integration_active(user_id):
            # Unknown is not evidence of drift. An older provisioner cannot
            # create an attested replacement either, so refuse admission without
            # destroying the user's existing runtime or probing deployment mode.
            if info.lark_cli_broker is None:
                raise SandboxBrokerModeUnverifiedError(info.sandbox_id)
            # A contradictory Pod observation bypasses the cache, sharing one
            # refresh with other workers before deciding on replacement.
            try:
                required_broker = self._lark_broker_active(user_id, observed_mode=info.lark_cli_broker)
            except LarkBrokerCapabilityUnknownError:
                # The Pod's own attestation decides how it executes lark-cli, and
                # execution uses that attested mode. An unavailable deployment-level
                # probe only delays drift detection (replacement); it must not deny
                # reuse of a healthy runtime whose mode is attested. The drift
                # check re-runs on every later acquire once the probe recovers.
                logger.warning(
                    "Lark broker capability probe unavailable; reusing sandbox %s with its attested mode %s",
                    info.sandbox_id,
                    info.lark_cli_broker,
                )
                return
            if info.lark_cli_broker is not required_broker:
                info.requires_replacement = True

    @staticmethod
    def _get_lark_cli_runtime_mounts(*, user_id: str | None = None) -> list[tuple[str, str, bool]]:
        """Mount the per-user lark-cli config/data dirs used by Settings auth.

        Settings endpoints run ``lark-cli`` on the Gateway with
        ``LARKSUITE_CLI_CONFIG_DIR`` / ``DATA_DIR`` pointing at
        ``users/{user}/integrations/lark-cli``. Agent conversations run
        ``lark-cli`` inside the sandbox, so those same directories must be
        mounted into the container or the CLI sees a separate unauthenticated
        profile.

        The ``config`` dir holds the long-lived Lark ``appSecret`` (written by
        ``lark-cli config init`` on the Gateway, never in-sandbox), so it is
        mounted **read-only**: sandbox processes only need to read it, and a
        read-only bind stops a compromised agent from tampering with or
        replacing the app credentials. Newer ``lark-cli`` versions coordinate
        API calls through ``config/locks``, so that empty subdirectory is
        over-mounted writable without exposing the rest of ``config`` to
        writes. The ``data`` dir holds refreshable OAuth tokens that
        ``lark-cli auth`` updates in-sandbox, so it stays writable.
        This is defense-in-depth only — both dirs remain readable to arbitrary
        sandbox processes until the auth-proxy follow-up (issue #4338) lands.
        See the sandbox trust-boundary note in ``backend/AGENTS.md``.
        """
        try:
            paths = get_paths()
            effective_user_id = AioSandboxProvider._effective_acquire_user_id(user_id)
            ensure_lark_cli_credential_tree(effective_user_id, paths=paths)
            config_dir = paths.host_user_integration_config_dir(effective_user_id, LARK_CLI_INTEGRATION_ID)
            mounts = [
                (config_dir, LARK_CLI_SANDBOX_CONFIG_DIR, True),
                (join_host_path(config_dir, "locks"), LARK_CLI_SANDBOX_LOCKS_DIR, False),
                (paths.host_user_integration_data_dir(effective_user_id, LARK_CLI_INTEGRATION_ID), LARK_CLI_SANDBOX_DATA_DIR, False),
            ]
            runtime_dir = paths.base_dir / "integrations" / LARK_CLI_INTEGRATION_ID / "sandbox-cli"
            if runtime_dir.is_dir():
                mounts.append(
                    (
                        join_host_path(str(paths.host_base_dir), "integrations", LARK_CLI_INTEGRATION_ID, "sandbox-cli"),
                        LARK_CLI_SANDBOX_RUNTIME_DIR,
                        True,
                    )
                )
            return mounts
        except Exception as e:
            logger.warning(f"Could not setup Lark CLI runtime mounts: {e}")
            return []

    # ── Idle timeout management ──────────────────────────────────────────

    def _cleanup_idle_resources(self, idle_timeout: float) -> None:
        """Clean AIO resources idle longer than ``idle_timeout`` seconds."""
        # Pick up containers whose peer leases expired since startup (crash path).
        self._reconcile_orphans()
        self._cleanup_idle_sandboxes(idle_timeout)

    # ── Ownership lease renewal ──────────────────────────────────────────

    def _start_lease_renewal(self) -> None:
        """Start the daemon thread that keeps this instance's leases alive.

        Deliberately not folded into the idle checker: that thread only starts
        when ``idle_timeout > 0``, so renewal riding on it silently stopped for
        ``idle_timeout: 0`` deployments — a supported config ("keep warm VMs
        until shutdown") — letting every lease lapse and reopening #4206 one TTL
        later. Liveness and reaping must not share a switch.
        """
        if self._renewal_thread is not None and self._renewal_thread.is_alive():
            return

        self._renewal_stop.clear()
        self._renewal_thread = threading.Thread(
            target=self._lease_renewal_loop,
            name="sandbox-lease-renewal",
            daemon=True,
        )
        self._renewal_thread.start()
        logger.info(
            "Started sandbox ownership renewal thread (interval: %.1fs, ttl: %.1fs)",
            self._ownership_config.renewal_interval_seconds,
            self._ownership_config.renewal_interval_seconds * self._ownership_config.ttl_multiplier,
        )

    def _stop_lease_renewal(self) -> None:
        self._renewal_stop.set()
        thread = self._renewal_thread
        if thread is None or thread is threading.current_thread():
            return
        if thread.is_alive():
            thread.join(timeout=5)
        if thread.is_alive():
            raise RuntimeError("Sandbox lease-renewal thread is still running after stop timeout")

    def _lease_renewal_loop(self) -> None:
        interval = self._ownership_config.renewal_interval_seconds
        while not self._renewal_stop.wait(interval):
            try:
                self._renew_owned_leases()
            except Exception:
                logger.exception("Error in sandbox ownership renewal loop")

    def _renew_owned_leases(self) -> None:
        """Renew every container this instance believes it owns.

        Covers warm entries as well as active ones: a warm container is still
        ours (we hold it for fast reclaim), so letting its lease lapse would let
        a peer adopt a container we are about to hand back to its thread.

        Only a lease a **peer** now holds means the container is no longer ours;
        a lapsed one is re-established (see ``_refresh_ownership``). Conflating
        the two would evict every live sandbox on this instance the first time
        the store lost its state.
        """
        with self._lock:
            owned_ids = list(self._sandboxes.keys()) + list(self._warm_pool.keys())

        for sandbox_id in owned_ids:
            # Snapshot before the round trip: by the time `renew()` answers LOST,
            # an acquire in this process may already have taken the lease back
            # and promoted the id, and the answer is about the lease we held then.
            epoch = self._acquire_epoch_of(sandbox_id)
            if not self._refresh_ownership(sandbox_id):
                logger.warning("Lost sandbox ownership lease for %s", sandbox_id)
                self._forget_lost_sandbox(sandbox_id, expected_epoch=epoch)

    def _forget_lost_sandbox(self, sandbox_id: str, *, expected_epoch: int | None = None) -> None:
        """Drop a sandbox whose lease we no longer hold, without touching the container.

        The container now belongs to whichever instance holds the lease, so
        stopping it here would be the very cross-instance kill this store exists
        to prevent. Only our host-side handle goes away.

        ``expected_epoch`` guards callers whose "we lost it" decision came from a
        store round trip made outside the lock. An acquire **mid-flight** counts
        too: its ``take()`` can already have made the takeover durable while the
        epoch is still unwritten, so the epoch alone would let a stale decision
        through (see ``_publish_ownership``). An acquire that re-took the lease
        in that window has already handed the sandbox to a turn — and, on the
        reuse path, handed out the *same* tracked client, so no object-identity
        check would notice. Dropping it then closes a client mid-turn and leaves
        the agent holding an id whose tool calls fail until the next turn.
        """
        # A cold handoff takes the reaping lease before its final status GET.
        # It can still fail and release the lease. Keep executing clients
        # tracked so the next renewal can reclaim a lapse or retry retirement.
        remote = isinstance(self._backend, RemoteSandboxBackend)
        reservation = get_sandbox_lease_manager(self).reserve_idle_teardown(sandbox_id) if remote else contextlib.nullcontext(True)
        with reservation as idle, self._lock:
            # A warm teardown deliberately keeps its entry visible until the
            # backend stop succeeds. Its own `del:` marker makes `renew()` report
            # LOST, but that is not a peer takeover and must not pop the retained
            # entry — especially when the stop fails and the container remains
            # live for retry/reclaim. The teardown path removes it on success.
            if sandbox_id in self._local_teardown:
                logger.debug("Not dropping sandbox %s: this instance is tearing it down", sandbox_id)
                return
            # The in-flight check is deliberately *not* conditional on
            # `expected_epoch`. Today's epoch-less callers (the two
            # `SandboxBeingDestroyedError` handlers) cannot collide with a
            # publish for the same id — `_publish_ownership` has already cleared
            # the mark by the time they run, and acquires for one id are
            # serialized by the per-thread lock — so this changes no current
            # behaviour. It is here because "no epoch supplied" reading as "no
            # guard at all" is how the next caller of a dangerous primitive gets
            # written; an id being acquired right now must never be dropped.
            if sandbox_id in self._acquire_inflight:
                logger.info("Not dropping sandbox %s: an acquire is publishing ownership for it", sandbox_id)
                return
            if expected_epoch is not None and self._acquire_epoch.get(sandbox_id, 0) != expected_epoch:
                logger.info("Not dropping sandbox %s: this instance re-acquired it after the lease check", sandbox_id)
                return

            # Direct SDK operations do not necessarily have a manager lease.
            client = self._sandboxes.get(sandbox_id)
            if not idle or (remote and client is not None and not client.try_seal_for_recovery()):
                # Existing holders keep their exact transport. New callers must rediscover even if renewal later recovers the lease.
                info = self._sandbox_infos.get(sandbox_id)
                if info is not None:
                    previous = info.pending_recovery
                    info.pending_recovery = PendingRecovery(previous.evidence if previous else SandboxFailureEvidence.SUSPECT, ownership_lost=True)
                return
            sandbox = self._sandboxes.pop(sandbox_id, None)
            info = self._sandbox_infos.pop(sandbox_id, None)
            self._active_sandbox_identity.pop(sandbox_id, None)
            self._last_activity.pop(sandbox_id, None)
            self._warm_pool.pop(sandbox_id, None)
            self._warm_pool_identity.pop(sandbox_id, None)
            self._acquire_epoch.pop(sandbox_id, None)
            for key, mapped_id in list(self._thread_sandboxes.items()):
                if mapped_id == sandbox_id:
                    del self._thread_sandboxes[key]

        # Close the host-side HTTP client we are dropping (#2872); the container
        # itself stays up for its new owner.
        if sandbox is not None:
            try:
                if remote or (info is not None and info.pending_recovery is not None):
                    sandbox.close_transport()
                else:
                    sandbox.close()
            except Exception as e:
                logger.warning(f"Error closing sandbox {sandbox_id} after losing its lease: {e}")

    def _cleanup_idle_sandboxes(self, idle_timeout: float) -> None:
        current_time = time.monotonic()
        active_to_destroy = []

        with self._lock:
            # Active sandboxes: tracked via _last_activity
            for sandbox_id, last_activity in self._last_activity.items():
                idle_duration = current_time - last_activity
                if idle_duration > idle_timeout:
                    active_to_destroy.append(sandbox_id)
                    logger.info(f"Sandbox {sandbox_id} idle for {idle_duration:.1f}s, marking for destroy")

        # Destroy active sandboxes (re-verify still idle before acting).
        #
        # The re-verify has to happen in the same critical section as the
        # teardown reservation, which is why it is handed to `_destroy_tracked`
        # as a predicate rather than run here. Checking here and destroying
        # afterwards left a window — widened by this PR from a few instructions
        # to a store round trip, since `destroy()` now claims ownership before it
        # untracks — in which a turn re-acquires the sandbox and then has its
        # container stopped underneath it.
        def still_idle(sandbox_id: str) -> bool:
            last_activity = self._last_activity.get(sandbox_id)
            if last_activity is None:
                # Already released or destroyed by another path — skip.
                logger.info(f"Sandbox {sandbox_id} already gone before idle destroy, skipping")
                return False
            if (time.monotonic() - last_activity) < idle_timeout:
                # Re-acquired (activity updated) since the snapshot — skip.
                logger.info(f"Sandbox {sandbox_id} was re-acquired before idle destroy, skipping")
                return False
            return True

        for sandbox_id in active_to_destroy:
            try:
                logger.info(f"Destroying idle sandbox {sandbox_id}")
                self._destroy_tracked(sandbox_id, still_reapable=lambda sid=sandbox_id: still_idle(sid))
            except Exception as e:
                logger.error(f"Failed to destroy idle sandbox {sandbox_id}: {e}")

        self._reap_expired_warm(idle_timeout)

    def _reap_expired_warm(self, idle_timeout: float | None = None) -> None:
        """Destroy warm entries older than ``idle_timeout``, never a peer's live container."""
        timeout = float(self._config.get("idle_timeout", DEFAULT_IDLE_TIMEOUT) if idle_timeout is None else idle_timeout)
        if timeout <= 0:
            return

        now = time.monotonic()
        expired: list[tuple[str, SandboxInfo]] = []
        with self._lock:
            for sandbox_id, (entry, timestamp) in self._warm_pool.items():
                if now - timestamp > timeout:
                    expired.append((sandbox_id, entry))

        # Only drop an entry from the warm pool once we know it is really going
        # away. Popping first would lose the container on a refused or
        # unanswerable claim: still running, no longer tracked by anyone. The
        # deferred pop is why the reservation is needed — the entry stays visible
        # to `_reclaim_warm_pool_sandbox` for the whole stop.
        for sandbox_id, entry in expired:
            self._destroy_warm_entry(sandbox_id, entry, reason="idle_timeout", still_reapable=lambda sid=sandbox_id: sid in self._warm_pool)

    def _evict_oldest_warm(self) -> str | None:
        """Evict the oldest warm entry this instance still owns."""
        with self._lock:
            if not self._warm_pool:
                return None
            # Snapshot oldest-first under the lock; ownership is resolved outside
            # it, since a claim can be a network round trip and the provider lock
            # guards every acquire path.
            candidates = [(sandbox_id, entry) for sandbox_id, (entry, _) in sorted(self._warm_pool.items(), key=lambda item: item[1][1])]

        for sandbox_id, entry in candidates:
            # "Still in the warm pool?" is the reapable check, and it has to run
            # in the same critical section as the reservation — checking it here
            # and reserving afterwards is exactly the window a reclaim slips
            # through. `_destroy_warm_entry` does both under one lock hold.
            if not self._destroy_warm_entry(sandbox_id, entry, reason="replica_enforcement", still_reapable=lambda sid=sandbox_id: sid in self._warm_pool):
                continue
            return sandbox_id

        return None

    # ── Signal handling ──────────────────────────────────────────────────

    def _register_signal_handlers(self) -> None:
        """Register signal handlers for graceful shutdown.

        Handles SIGTERM, SIGINT, and SIGHUP (terminal close) to ensure
        sandbox containers are cleaned up even when the user closes the terminal.
        A host that owns sandbox shutdown (the Gateway lifespan) keeps SIGTERM
        and SIGINT: it drains in-flight runs before shutting the provider down,
        and this synchronous teardown would run first on the event-loop thread.
        SIGHUP keeps the fallback because uvicorn does not handle it.
        """
        self._original_sigterm = signal.getsignal(signal.SIGTERM)
        self._original_sigint = signal.getsignal(signal.SIGINT)
        self._original_sighup = signal.getsignal(signal.SIGHUP) if hasattr(signal, "SIGHUP") else None
        signums = [] if host_owns_sandbox_shutdown() else [signal.SIGTERM, signal.SIGINT]
        if hasattr(signal, "SIGHUP"):
            signums.append(signal.SIGHUP)

        def signal_handler(signum, frame):
            try:
                self.shutdown()
            except Exception:
                logger.exception("Sandbox shutdown failed while handling signal %s; forwarding signal", signum)
            if signum == signal.SIGTERM:
                original = self._original_sigterm
            elif hasattr(signal, "SIGHUP") and signum == signal.SIGHUP:
                original = self._original_sighup
            else:
                original = self._original_sigint
            if callable(original):
                original(signum, frame)
            elif original == signal.SIG_DFL:
                signal.signal(signum, signal.SIG_DFL)
                signal.raise_signal(signum)

        try:
            for signum in signums:
                signal.signal(signum, signal_handler)
        except ValueError:
            logger.debug("Could not register signal handlers (not main thread)")

    # ── Thread locking (in-process) ──────────────────────────────────────

    def _sandbox_id_for_thread(self, thread_id: str | None, user_id: str | None) -> str:
        """Return deterministic IDs for thread sandboxes and random IDs otherwise."""
        if not thread_id:
            return str(uuid.uuid4())[:8]
        effective_user_id = self._effective_acquire_user_id(user_id)
        skills_container_path = self._configured_skills_container_path()
        if self._thread_skill_projection_active(thread_id, effective_user_id):
            return self._policy_scoped_sandbox_id(
                thread_id,
                effective_user_id,
                skills_container_path,
            )
        # Preserve the historic deterministic ID for the default root while
        # preventing a custom-root Pod/container from being reused after the
        # configured mount destination changes.
        if skills_container_path != DEFAULT_SKILLS_CONTAINER_PATH:
            return self._custom_root_sandbox_id(
                thread_id,
                effective_user_id,
                skills_container_path,
            )
        return self._deterministic_sandbox_id(thread_id, effective_user_id)

    def _reuse_in_process_sandbox(self, thread_id: str | None, *, user_id: str | None = None, post_lock: bool = False) -> str | None:
        """Reuse an active in-process sandbox for a thread if one is still tracked."""
        if thread_id is None:
            return None

        effective_user_id = self._effective_acquire_user_id(user_id)
        key = self._thread_key(thread_id, effective_user_id)
        root_scoped_identity = (
            self._thread_skill_projection_active(
                thread_id,
                effective_user_id,
            )
            or self._configured_skills_container_path() != DEFAULT_SKILLS_CONTAINER_PATH
        )
        expected_id = self._sandbox_id_for_thread(thread_id, effective_user_id)
        stale_id: str | None = None
        with self._lock:
            if key not in self._thread_sandboxes:
                return None

            existing_id = self._thread_sandboxes[key]
            if root_scoped_identity and existing_id != expected_id:
                stale_id = existing_id
            elif self._being_torn_down_locally(existing_id):
                # A reaper thread in this process is stopping this container.
                # Same answer as a peer's `del:` lease: cold-start instead.
                logger.info("Cached sandbox %s is being destroyed by this instance; not reusing it", existing_id)
                return None
            elif existing_id in self._sandboxes:
                info = self._sandbox_infos.get(existing_id)
            else:
                del self._thread_sandboxes[key]
                return None

        if stale_id is not None:
            logger.info(
                "Replacing sandbox %s with expected identity %s for user/thread %s/%s",
                stale_id,
                expected_id,
                effective_user_id,
                thread_id,
            )
            if not self._destroy_tracked(stale_id, still_reapable=lambda: self._thread_sandboxes.get(key) == stale_id):
                raise SandboxPolicyReplacementDeferredError(stale_id, reason="has an outdated skills identity but is still in use or cannot be destroyed; retry shortly")
            return None

        observation = None
        if info is not None and info.pending_recovery is not None:
            usable, observation = self._check_reusable_instance(info)
            if not usable:
                return None
        if info is not None:
            self._check_sandbox_reuse_policy(info, effective_user_id)
            if info.requires_replacement:
                if self._recycle_fenced_tracked_sandbox(existing_id, expected_info=info, verified=observation):
                    return None
                raise SandboxPolicyReplacementDeferredError(
                    existing_id,
                    reason="is quarantined or carries an incompatible policy and its fenced recycle did not complete; retry shortly",
                )
        with self._lock:
            recycle_candidate = self._sandboxes.get(existing_id)
        if recycle_candidate is not None and getattr(recycle_candidate, "requires_container_recycle", False) is True:
            if self._recycle_fenced_tracked_sandbox(existing_id, expected_info=info, verified=observation):
                return None
            raise SandboxPolicyReplacementDeferredError(
                existing_id,
                reason="is quarantined after an uncertain shell outcome and its fenced recycle did not complete; retry shortly",
            )

        if info is not None and observation is None:
            usable, observation = self._check_reusable_instance(info)
            if not usable:
                return None

        with self._lock:
            if self._thread_sandboxes.get(key) != existing_id:
                return None
            if existing_id not in self._sandboxes:
                self._thread_sandboxes.pop(key, None)
                return None

            suffix = " (post-lock check)" if post_lock else ""
            logger.info(f"Reusing in-process sandbox {existing_id} for user/thread {effective_user_id}/{thread_id}{suffix}")
            self._last_activity[existing_id] = time.monotonic()

        # Fail closed: an OwnershipBackendError propagates rather than handing out
        # a sandbox we could not publish ownership for.
        try:
            self._publish_ownership(existing_id)
        except SandboxBeingDestroyedError:
            # A peer is stopping this container. Drop it and let the caller
            # discover-or-create a fresh one instead of handing over a sandbox
            # that is about to disappear.
            logger.info("Cached sandbox %s is being destroyed by another instance; not reusing it", existing_id)
            self._forget_lost_sandbox(existing_id)
            return None

        if info is not None:
            self._check_sandbox_reuse_policy(info, effective_user_id)
            if info.requires_replacement:
                raise SandboxPolicyReplacementDeferredError(existing_id)
        with self._lock:
            if self._being_torn_down_locally(existing_id):
                # The first reservation check ran before the backend health
                # check and ownership round trip. A local reaper can win while
                # either is in flight, and it deliberately keeps the entry in
                # `_sandboxes` until its destroy claim succeeds. Membership
                # alone therefore cannot prove this id is still safe to return.
                logger.info("Cached sandbox %s was reserved for teardown while publishing ownership; not reusing it", existing_id)
                return None
            if existing_id not in self._sandboxes:
                # Dropped while we were publishing. The intent mark closes the
                # window *inside* `_publish_ownership`, but not the gap before
                # it: until the mark is set a renewal's `LOST` is both current
                # and correct — the peer really did hold the lease — so the
                # forget legitimately runs and closes this client. Returning the
                # id anyway would hand back a sandbox whose `get()` is `None`.
                # Fall through instead; the caller re-discovers and builds a
                # fresh client, and the lease we just took is already ours.
                logger.info("Cached sandbox %s was dropped while publishing ownership; falling through to discovery", existing_id)
                return None
            if getattr(self._sandboxes[existing_id], "requires_container_recycle", False) is True:
                raise SandboxPolicyReplacementDeferredError(
                    existing_id,
                    reason="became quarantined while ownership was published; the next acquire recycles it",
                )
            if info is not None:
                if self._sandbox_infos.get(existing_id) is not info:
                    return None
                self._accept_observation(info, observation)
        return existing_id

    def _recycle_fenced_tracked_sandbox(self, sandbox_id: str, *, expected_info: SandboxInfo | None = None, verified: PendingRecovery | None = None) -> bool:
        """Destroy a fenced sandbox still tracked by this instance (inline recycle).

        A failed ``release()`` recycle leaves the sandbox tracked with its fence
        marked, and neither orphan reconciliation nor the idle reaper owns tracked
        active entries — deferring here would fail every acquire until some later
        release retried. Recycling inline turns that wedge into one slow acquire.
        A live execution holder turns the answer back into a deferral: destroying
        the runtime under a running run would tear it down mid-turn, so the
        recycle waits for the holders to finish — their release retries it, and
        a later acquire retries inline if that failed too.
        Returns True when the residue is gone and the caller may fall through to
        discovery/create; False when the destroy did not complete (the fence is
        retained and the caller must defer).
        """
        with self._lock:
            sandbox = self._sandboxes.get(sandbox_id)
            info = self._sandbox_infos.get(sandbox_id)
            if expected_info is not None and (info is not expected_info or info.pending_recovery is not verified):
                raise SandboxRecoveryDeferredError(sandbox_id, "the tracked runtime changed before quarantine cleanup")
        if sandbox is None:
            return True
        try:
            # Persist genuine uncertainty even when a live holder postpones
            # destruction. Pending creates never reach this path on their own.
            if getattr(sandbox, "requires_container_recycle", False) is True:
                if info is None:
                    raise RuntimeError(f"Cannot quarantine sandbox {sandbox_id} without its runtime metadata")
                info.requires_replacement = True
                self._quarantine_store().mark(info)
            if verified is None:
                return self._destroy_tracked(sandbox_id, still_reapable=lambda: self._sandboxes.get(sandbox_id) is sandbox)
            ref = SandboxInstanceRef(sandbox_id, sandbox)
            with get_sandbox_lease_manager(self).reserve_idle_teardown(ref) as reserved:
                if not reserved:
                    self._require_holder_drain(ref, info, verified)
                return self._destroy_tracked(sandbox_id, still_reapable=lambda: self._sandboxes.get(sandbox_id) is sandbox, ref=ref)
        except SandboxRecoveryDeferredError:
            raise
        except Exception:
            logger.warning("Failed to recycle fenced sandbox %s during acquire; deferring", sandbox_id, exc_info=True)
            return False

    def _require_holder_drain(self, ref: SandboxInstanceRef, info: SandboxInfo, verified: PendingRecovery) -> NoReturn:
        # A different observation, an ambiguous session creation still in flight,
        # or an unrelated generation cannot justify detaching an execution.
        sandbox = cast(AioSandbox, ref.sandbox)
        with self._lock:
            if self._sandboxes.get(ref.sandbox_id) is sandbox and self._sandbox_infos.get(ref.sandbox_id) is info and info.pending_recovery is verified and sandbox.try_seal_for_recovery():
                info.requires_replacement = True
                raise SandboxRecoveryDrainRequired(ref)
        raise SandboxRecoveryDeferredError(ref.sandbox_id, "the observed client still has outstanding work")

    def _new_client(self, info: SandboxInfo) -> AioSandbox:
        return AioSandbox(
            id=info.sandbox_id,
            base_url=info.sandbox_url,
            request_headers=info.request_headers,
            default_command_timeout=self._config.get("command_timeout", AioSandbox._DEFAULT_HARD_TIMEOUT),
            max_bash_sessions=self._config.get("max_bash_sessions", 50),
            lark_cli_broker=info.lark_cli_broker,
            on_failure=self._on_client_failure,
        )

    @staticmethod
    def _normalize_host_lock_path(raw_host: str) -> str:
        if re.match(r"^[A-Za-z]:[\\/]", raw_host) or raw_host.startswith("\\\\") or "\\" in raw_host:
            return str(PureWindowsPath(raw_host)).lower()
        try:
            return canonicalize_local_lock_path(raw_host)
        except (OSError, ValueError):
            return raw_host.rstrip("/") or "/"

    def _shares_thread_data_volume(self) -> bool:
        """Whether sibling sandboxes for a thread mount the same `/mnt/user-data` volume.

        Unlike ``uses_thread_data_mounts`` (which controls whether the Gateway
        can see thread files directly on disk), both ``LocalContainerBackend``
        and ``RemoteSandboxBackend`` mount per-thread ``/mnt/user-data`` storage
        into each pod for the same ``(user_id, thread_id)``.
        """
        return isinstance(self._backend, (LocalContainerBackend, RemoteSandboxBackend)) or self.uses_thread_data_mounts

    def _shared_writable_mounts(
        self,
        *,
        thread_id: str | None = None,
        user_id: str | None = None,
        lark_cli_broker: bool | None = None,
    ) -> tuple[tuple[str, str], ...]:
        is_remote = isinstance(self._backend, RemoteSandboxBackend)
        shared_by_container: dict[str, str] = {}
        effective_user_id = self._effective_acquire_user_id(user_id)
        if not is_remote:
            mounts = self._config.get("mounts") or ()
            built_in_thread_children = (
                {
                    f"{VIRTUAL_PATH_PREFIX}/workspace",
                    f"{VIRTUAL_PATH_PREFIX}/uploads",
                    f"{VIRTUAL_PATH_PREFIX}/outputs",
                }
                if self._shares_thread_data_volume()
                else set()
            )
            for mount in mounts:
                if isinstance(mount, dict):
                    read_only = bool(mount.get("read_only", False))
                    host_path = mount.get("host_path")
                    container_path = mount.get("container_path")
                else:
                    read_only = bool(getattr(mount, "read_only", False))
                    host_path = getattr(mount, "host_path", None)
                    container_path = getattr(mount, "container_path", None)
                if read_only or not host_path or not container_path:
                    continue
                normalized_container = normalize_sandbox_path(str(container_path)).rstrip("/") or "/"
                if normalized_container in built_in_thread_children:
                    continue
                shared_by_container[normalized_container] = self._normalize_host_lock_path(str(host_path))

            # For local containers where the backing host directories of built-in
            # thread-data mounts are known, register them in the same host-path
            # mount map so a configured writable bind pointing to the same host
            # directory (e.g. /mnt/project -> host workspace dir) unifies on the
            # same ("aio-mount", host_path) lock key. Remote backends keep the
            # thread-scoped fallback since host directories are not local.
            if thread_id and self.uses_thread_data_mounts:
                try:
                    paths = get_paths()
                    data_thread_id = sandbox_data_thread_id(thread_id)
                    built_in_host_mounts = (
                        (f"{VIRTUAL_PATH_PREFIX}/workspace", paths.host_sandbox_work_dir(data_thread_id, user_id=effective_user_id)),
                        (f"{VIRTUAL_PATH_PREFIX}/uploads", paths.host_sandbox_uploads_dir(data_thread_id, user_id=effective_user_id)),
                        (f"{VIRTUAL_PATH_PREFIX}/outputs", paths.host_sandbox_outputs_dir(data_thread_id, user_id=effective_user_id)),
                    )
                    for container_root, host_dir in built_in_host_mounts:
                        shared_by_container[container_root] = self._normalize_host_lock_path(str(host_dir))
                except Exception:
                    pass

        # Include provider-generated writable per-user mounts (Lark CLI data/locks)
        # without creating directories on disk during lock wiring. Remote
        # provisioner-backed sandboxes mount these into the sandbox in Pattern A
        # (broker mode off) and into the sidecar in Pattern B (lark_cli_broker=True).
        if not (is_remote and lark_cli_broker is True):
            try:
                paths = get_paths()
                config_dir = paths.host_user_integration_config_dir(effective_user_id, LARK_CLI_INTEGRATION_ID)
                generated_writable_mounts = (
                    (join_host_path(config_dir, "locks"), LARK_CLI_SANDBOX_LOCKS_DIR),
                    (paths.host_user_integration_data_dir(effective_user_id, LARK_CLI_INTEGRATION_ID), LARK_CLI_SANDBOX_DATA_DIR),
                )
                for host_path, container_path in generated_writable_mounts:
                    normalized_container = normalize_sandbox_path(str(container_path)).rstrip("/") or "/"
                    shared_by_container[normalized_container] = self._normalize_host_lock_path(str(host_path))
            except Exception:
                pass

        return tuple(shared_by_container.items())

    def _local_canonicalization_mounts(
        self,
        *,
        thread_id: str | None = None,
        user_id: str | None = None,
        shared_mounts: tuple[tuple[str, str], ...] = (),
    ) -> tuple[tuple[str, str], ...]:
        """Return Gateway-local container->host mount pairs for symlink canonicalization."""
        if isinstance(self._backend, RemoteSandboxBackend):
            return ()
        local_by_container: dict[str, str] = {}
        for container_root, host_root in shared_mounts:
            if "\\" in host_root or re.match(r"^[A-Za-z]:[\\/]", host_root):
                continue
            local_by_container[container_root] = host_root
        if thread_id and self.uses_thread_data_mounts:
            try:
                paths = get_paths()
                effective_user_id = self._effective_acquire_user_id(user_id)
                data_thread_id = sandbox_data_thread_id(thread_id)
                thread_local_mounts = (
                    (f"{VIRTUAL_PATH_PREFIX}/workspace", str(paths.sandbox_work_dir(data_thread_id, user_id=effective_user_id))),
                    (f"{VIRTUAL_PATH_PREFIX}/uploads", str(paths.sandbox_uploads_dir(data_thread_id, user_id=effective_user_id))),
                    (f"{VIRTUAL_PATH_PREFIX}/outputs", str(paths.sandbox_outputs_dir(data_thread_id, user_id=effective_user_id))),
                )
                for container_root, local_dir in thread_local_mounts:
                    local_by_container[container_root] = self._normalize_host_lock_path(local_dir)
            except Exception:
                pass
        return tuple(local_by_container.items())

    def _attach_shared_data_scope(self, sandbox: AioSandbox, thread_id: str | None, user_id: str) -> None:
        if not (isinstance(AioSandbox, type) and isinstance(sandbox, AioSandbox)):
            return
        effective_user_id = self._effective_acquire_user_id(user_id)
        scope = f"thread:{len(effective_user_id)}:{effective_user_id}:{sandbox_data_thread_id(thread_id)}" if thread_id and self._shares_thread_data_volume() else None
        shared_mounts = self._shared_writable_mounts(
            thread_id=thread_id,
            user_id=effective_user_id,
            lark_cli_broker=sandbox.lark_cli_broker,
        )
        sandbox.set_shared_data_scope(
            scope,
            shared_mounts=shared_mounts,
            local_mounts=self._local_canonicalization_mounts(
                thread_id=thread_id,
                user_id=effective_user_id,
                shared_mounts=shared_mounts,
            ),
        )

    def _reclaim_warm_pool_sandbox(
        self,
        thread_id: str | None,
        sandbox_id: str,
        *,
        user_id: str | None = None,
        post_lock: bool = False,
    ) -> str | None:
        """Promote a warm-pool sandbox back to active tracking if available."""
        if thread_id is None:
            return None

        effective_user_id = self._effective_acquire_user_id(user_id)
        key = self._thread_key(thread_id, effective_user_id)
        with self._lock:
            if sandbox_id not in self._warm_pool:
                return None
            self._assert_warm_identity_available_locked(sandbox_id, key)
            if self._being_torn_down_locally(sandbox_id):
                # The entry deliberately stays in `_warm_pool` for the whole stop
                # (so a refused claim does not lose the container), so pool
                # membership alone does not mean it is reclaimable.
                logger.info("Warm-pool sandbox %s is being destroyed by this instance; not reclaiming it", sandbox_id)
                return None

            info, _ = self._warm_pool[sandbox_id]

        usable, observation = self._check_reusable_instance(info)
        if not usable:
            return None

        self._check_sandbox_reuse_policy(info, effective_user_id)
        if info.requires_replacement:
            if not self._destroy_warm_entry(
                sandbox_id,
                info,
                reason="incompatible provisioning policy",
                still_reapable=lambda: self._warm_pool.get(sandbox_id, (None,))[0] is info,
            ):
                raise SandboxPolicyReplacementDeferredError(sandbox_id)
            return None

        # Publish ownership before the warm → active transition: a raise here must
        # not leave the sandbox tracked as active but unowned (a peer would see an
        # orphan and reap it mid-turn). On failure the entry stays warm and this
        # instance keeps its existing lease.
        try:
            self._publish_ownership(sandbox_id)
        except SandboxBeingDestroyedError:
            logger.info("Warm-pool sandbox %s is being destroyed by another instance; not reclaiming it", sandbox_id)
            self._forget_lost_sandbox(sandbox_id)
            return None

        self._check_sandbox_reuse_policy(info, effective_user_id)
        if info.requires_replacement:
            raise SandboxPolicyReplacementDeferredError(sandbox_id)
        with contextlib.ExitStack() as rollback:
            sandbox = self._new_client(info)
            self._attach_shared_data_scope(sandbox, thread_id, effective_user_id)
            rollback.callback(sandbox.close_transport)
            with self._lock:
                if self._being_torn_down_locally(sandbox_id):
                    # Re-checked, because the first check was before the round trip.
                    # A reaper can reserve *after* our `take()` — the warm entry is
                    # still there, since its pop is deferred until the stop returns —
                    # then claim `del:` (which succeeds: the lease is ours, we just
                    # took it) and stop the container. Whichever pop lands first
                    # decides, and if ours does we install a client for a container
                    # that is already stopped.
                    logger.info("Warm-pool sandbox %s was claimed for teardown while publishing ownership; not reclaiming it", sandbox_id)
                    return None
                self._assert_warm_identity_available_locked(sandbox_id, key)
                # Leave the entry warm for shutdown's own warm-pool teardown.
                self._raise_if_shutting_down()
                warm_item = self._warm_pool.get(sandbox_id)
                if warm_item is None or warm_item[0] is not info:
                    # A different entry has not passed the reuse checks above.
                    return None
                self._accept_observation(info, observation)
                self._warm_pool.pop(sandbox_id)
                self._warm_pool_identity.pop(sandbox_id, None)
                self._sandboxes[sandbox_id] = sandbox
                self._sandbox_infos[sandbox_id] = info
                getattr(self, "_cleanup_retry_ids", set()).discard(sandbox_id)
                self._active_sandbox_identity[sandbox_id] = key
                self._last_activity[sandbox_id] = time.monotonic()
                self._thread_sandboxes[key] = sandbox_id
            rollback.pop_all()

        suffix = " (post-lock check)" if post_lock else f" at {info.sandbox_url}"
        logger.info(f"Reclaimed warm-pool sandbox {sandbox_id} for user/thread {effective_user_id}/{thread_id}{suffix}")
        return sandbox_id

    def _recheck_cached_sandbox(self, thread_id: str, sandbox_id: str, *, user_id: str) -> str | None:
        """Re-check in-memory caches after acquiring the cross-process file lock."""
        return self._reuse_in_process_sandbox(thread_id, user_id=user_id, post_lock=True) or self._reclaim_warm_pool_sandbox(
            thread_id,
            sandbox_id,
            user_id=user_id,
            post_lock=True,
        )

    def _release_failed_discovery(self, sandbox_id: str, epoch: int) -> None:
        """Release only this handoff's lease, never a local teardown or a newer acquire."""
        if not self._reserve_untracked_teardown(sandbox_id):
            return
        try:
            with self._lock:
                if sandbox_id in self._acquire_inflight or self._acquire_epoch.get(sandbox_id) != epoch:
                    return
                self._acquire_epoch.pop(sandbox_id)
            # Store release is owner-conditional. The reservation excludes a
            # same-process take or destroy while the release is in flight.
            self._release_ownership(sandbox_id)
        finally:
            self._finish_local_teardown(sandbox_id)

    def _register_discovered_sandbox(self, thread_id: str, info: SandboxInfo, *, user_id: str) -> str:
        """Track a sandbox discovered through the backend.

        Raises:
            SandboxBeingDestroyedError: discovery found the container still
                running, but a peer is stopping it. Deliberately propagated
                rather than swallowed: falling through to create would collide
                with the not-yet-removed container name, and handing this one to
                an agent is exactly the mid-turn death (#4206) the store exists to
                prevent. The window is a peer's in-flight container stop, so the
                thread's next turn discovers nothing and cold-starts cleanly.
        """
        self._check_sandbox_reuse_policy(info, user_id)
        if info.requires_replacement:
            raise SandboxPolicyReplacementDeferredError(info.sandbox_id)
        key = self._thread_key(thread_id, user_id)
        with self._lock:
            if self._being_torn_down_locally(info.sandbox_id):
                # Discovery is the fall-through once the caches miss, so it is
                # also the path a reaper's own untracking opens up. `take()` would
                # only refuse this once the reaper's `del:` claim has landed;
                # until then it succeeds against our own lease.
                raise SandboxBeingDestroyedError(info.sandbox_id)
            self._assert_active_identity_available_locked(info.sandbox_id, key)
            self._assert_warm_identity_available_locked(info.sandbox_id, key)

        remote = self._backend if isinstance(self._backend, RemoteSandboxBackend) else None
        if remote is not None:
            remote.probe_discovered(info)
        sandbox = self._new_client(info)
        self._attach_shared_data_scope(sandbox, thread_id, user_id)
        epoch = None
        try:
            # A previous owner's idle reaper can finish and release its
            # teardown marker after the probe. Only trust a subsequent read
            # once take() excludes that reaper.
            epoch = self._publish_ownership(info.sandbox_id)
            if remote is not None:
                remote.recheck_discovered(info)
            self._check_sandbox_reuse_policy(info, user_id)
            if info.requires_replacement:
                raise SandboxPolicyReplacementDeferredError(info.sandbox_id)
            # A slow read may outlive our lease. Reclaiming a lapsed lease
            # would open the same window again.
            if remote is not None and self._ownership.renew(info.sandbox_id) is not RenewOutcome.RENEWED:
                raise SandboxRecoveryDeferredError(info.sandbox_id, "ownership changed during cold adoption")
            with self._lock:
                if self._being_torn_down_locally(info.sandbox_id):
                    # The pre-publish reservation check is only an early-out: a
                    # local reaper can reserve the id during the store round
                    # trip. Do not install a client for a container that reaper
                    # has already committed to stopping.
                    raise SandboxBeingDestroyedError(info.sandbox_id)
                if remote is not None and self._acquire_epoch.get(info.sandbox_id) != epoch:
                    raise SandboxRecoveryDeferredError(info.sandbox_id, "another acquire superseded cold adoption")
                self._assert_active_identity_available_locked(info.sandbox_id, key)
                self._assert_warm_identity_available_locked(info.sandbox_id, key)
                self._raise_if_shutting_down()
                # Active and warm are exclusive states, and only this insert can
                # violate that: a warm entry for the same id is stale the moment
                # the id becomes active. Leaving it there gives the container two
                # reapers — `_reap_expired_warm` judges it by the warm timestamp
                # and never looks at `_last_activity`, so it stops a container an
                # agent is actively using while `_sandboxes` still hands out its
                # client.
                self._warm_pool.pop(info.sandbox_id, None)
                self._warm_pool_identity.pop(info.sandbox_id, None)
                self._sandboxes[info.sandbox_id] = sandbox
                self._sandbox_infos[info.sandbox_id] = info
                getattr(self, "_cleanup_retry_ids", set()).discard(info.sandbox_id)
                self._active_sandbox_identity[info.sandbox_id] = key
                self._last_activity[info.sandbox_id] = time.monotonic()
                self._thread_sandboxes[key] = info.sandbox_id
        except Exception:
            try:
                sandbox.close()
            except Exception as e:
                logger.warning(f"Error closing sandbox {info.sandbox_id} after failed discovery: {e}")
            if remote is not None and epoch is not None:
                self._release_failed_discovery(info.sandbox_id, epoch)
            raise

        logger.info(f"Discovered existing sandbox {info.sandbox_id} for user/thread {user_id}/{thread_id} at {info.sandbox_url}")
        return info.sandbox_id

    def _register_created_sandbox(self, thread_id: str | None, sandbox_id: str, info: SandboxInfo, *, user_id: str | None = None) -> str:
        """Track a newly-created sandbox in the active maps."""
        sandbox: AioSandbox | None = None
        # Everything after backend.create belongs to the same rollback boundary.
        # Creation can return an existing Pod, so cleanup must still respect
        # peer ownership and this provider's active/warm reservations.
        try:
            effective_user_id = self._effective_acquire_user_id(user_id)
            self._check_sandbox_reuse_policy(info, effective_user_id)
            if info.requires_replacement:
                raise SandboxPolicyReplacementDeferredError(sandbox_id)
            sandbox = self._new_client(info)
            self._attach_shared_data_scope(sandbox, thread_id, effective_user_id)
            key = self._thread_key(thread_id, effective_user_id) if thread_id else None
            if key is not None:
                with self._lock:
                    self._assert_active_identity_available_locked(sandbox_id, key)
                    self._assert_warm_identity_available_locked(sandbox_id, key)
            self._publish_ownership(sandbox_id)

            with self._lock:
                if key is not None:
                    self._assert_active_identity_available_locked(sandbox_id, key)
                    self._assert_warm_identity_available_locked(sandbox_id, key)
                # A create that outlived shutdown's snapshot rolls back below.
                self._raise_if_shutting_down()
                # Same exclusivity rule as the discover path.
                self._warm_pool.pop(sandbox_id, None)
                self._warm_pool_identity.pop(sandbox_id, None)
                self._sandboxes[sandbox_id] = sandbox
                self._sandbox_infos[sandbox_id] = info
                getattr(self, "_cleanup_retry_ids", set()).discard(sandbox_id)
                self._active_sandbox_identity[sandbox_id] = key
                self._last_activity[sandbox_id] = time.monotonic()
                if key is not None:
                    self._thread_sandboxes[key] = sandbox_id
        except Exception:
            logger.error(
                "Could not register new sandbox %s; attempting ownership-fenced cleanup",
                sandbox_id,
            )
            if sandbox is not None:
                try:
                    sandbox.close()
                except Exception as e:
                    logger.warning(f"Error closing sandbox {sandbox_id} during ownership rollback: {e}")
            self._destroy_unready_sandbox(sandbox_id, info)
            raise

        logger.info(f"Created sandbox {sandbox_id} for thread {thread_id} at {info.sandbox_url}")
        return sandbox_id

    def _check_tracked_sandbox_alive(self, sandbox_id: str, info: SandboxInfo) -> bool | None:
        """Return whether a tracked sandbox appears alive, or None if unknown."""
        auto_restart = self._config.get("auto_restart", True)
        restricted = isinstance(self._backend, LocalContainerBackend) and self._backend.restricted_network_enabled
        if not auto_restart and not restricted:
            return True
        try:
            if not auto_restart:
                return self._backend.is_alive(info, check_liveness=False)
            return self._backend.is_alive(info)
        except SandboxRecoveryDeferredError:
            raise
        except Exception as exc:
            logger.warning("Sandbox %s health check failed (%s)", sandbox_id, type(exc).__name__)
            if restricted:
                raise SandboxPolicyReplacementDeferredError(sandbox_id, reason="has an unverified restricted network policy; retry shortly") from None
            return None

    def check_cached_sandbox(self, ref: SandboxInstanceRef) -> bool:
        """Check the exact scope-validated client before tool reuse."""
        with self._lock:
            key = self._active_sandbox_identity.get(ref.sandbox_id)
        serializer = self._acquire_serializer.hold(key) if key is not None else contextlib.nullcontext()
        with serializer:
            return self._probe_cached_sandbox(ref, key)

    async def check_cached_sandbox_async(self, ref: SandboxInstanceRef) -> bool:
        """Wait for acquisition separately from the worker that probes health."""
        with self._lock:
            key = self._active_sandbox_identity.get(ref.sandbox_id)
        serializer = self._acquire_serializer.hold_async(key) if key is not None else contextlib.nullcontext()
        async with serializer:
            return await _run_started_acquire_worker(self._acquire_worker_executor, self._probe_cached_sandbox, ref, key)

    def _probe_cached_sandbox(self, ref: SandboxInstanceRef, key: tuple[str, str] | None) -> bool:
        self._raise_if_shutting_down()
        sandbox_id = ref.sandbox_id
        with self._lock:
            if self._active_sandbox_identity.get(sandbox_id) != key or self._being_torn_down_locally(sandbox_id):
                return False
            if self._sandboxes.get(sandbox_id) is not ref.sandbox:
                return False
            info = self._sandbox_infos.get(sandbox_id)
            if info is not None and info.pending_recovery is not None:
                return False
        if info is not None and self._check_tracked_sandbox_alive(sandbox_id, info) is False:
            # Let acquisition verify the generation and complete fenced
            # teardown. Do not replace a failure reported during the probe.
            with self._lock:
                if self._sandboxes.get(sandbox_id) is ref.sandbox and self._sandbox_infos.get(sandbox_id) is info and info.pending_recovery is None:
                    info.pending_recovery = PendingRecovery(SandboxFailureEvidence.SUSPECT)
            return False
        return self.get(sandbox_id) is ref.sandbox

    def _on_client_failure(self, sandbox: AioSandbox, evidence: SandboxFailureEvidence) -> None:
        self.report_failure(SandboxInstanceRef(sandbox.id, sandbox), evidence)

    def report_failure(self, ref: SandboxInstanceRef, evidence: SandboxFailureEvidence) -> None:
        # This callback may run on the event loop. Leave probes, socket closure
        # and remote resource teardown to the next acquire.
        with self._lock:
            if self._sandboxes.get(ref.sandbox_id) is not ref.sandbox:
                return
            info = self._sandbox_infos.get(ref.sandbox_id)
            if info is not None:
                previous = info.pending_recovery
                if previous is not None and previous.evidence is SandboxFailureEvidence.GONE:
                    evidence = previous.evidence
                info.pending_recovery = PendingRecovery(evidence, previous.retry_after if previous else 0.0, ownership_lost=previous is not None and previous.ownership_lost)

    @staticmethod
    def _accept_observation(info: SandboxInfo, observed: PendingRecovery | None) -> None:
        """Called under the registry lock immediately before admitting the client."""
        if info.pending_recovery is not observed:
            raise SandboxRecoveryDeferredError(info.sandbox_id, "another failure was reported during acquisition")
        info.pending_recovery = None

    def _check_reusable_instance(self, info: SandboxInfo) -> tuple[bool, PendingRecovery | None]:
        with self._lock:
            observation = info.pending_recovery
            teardown_started = info.recovery_teardown_started
        if observation is None:
            alive = self._check_tracked_sandbox_alive(info.sandbox_id, info)
            # An indeterminate provisioner status alone does not suspend a
            # running client. A reported failure always needs verification.
            if alive is True or (alive is None and isinstance(self._backend, RemoteSandboxBackend)):
                return True, None
            with self._lock:
                if info.pending_recovery is None:
                    info.pending_recovery = PendingRecovery(SandboxFailureEvidence.SUSPECT)
                observation = info.pending_recovery
        if observation.ownership_lost:
            # The old endpoint may now serve a different Pod. Retire only the local transport and fall through to cold admission.
            with self._lock:
                if self._sandbox_infos.get(info.sandbox_id) is not info:
                    return False, None
                epoch = self._acquire_epoch.get(info.sandbox_id, 0)
            self._forget_lost_sandbox(info.sandbox_id, expected_epoch=epoch)
            with self._lock:
                if self._sandbox_infos.get(info.sandbox_id) is info:
                    raise SandboxRecoveryDeferredError(info.sandbox_id, "the previous client is still draining after ownership loss")
            return False, None
        if observation.retry_after > time.monotonic():
            raise SandboxRecoveryDeferredError(info.sandbox_id, "runtime health remains unverified")

        if teardown_started:
            # A partial DELETE can remove the Service before the Pod. Resume
            # the fenced stop without requiring the Service-backed probe.
            self._drop_unhealthy_sandbox(info.sandbox_id, "quarantined", expected_info=info, verified=observation)
            return False, None

        if not self._claim_ownership(info.sandbox_id):
            self._defer_probe(info, "could not confirm sandbox ownership")
        started = time.monotonic()
        status = self._probe_instance(info)
        logger.info("AIO sandbox recovery id=%s evidence=%s probe=%s duration_ms=%.0f", info.sandbox_id, observation.evidence.value, status, (time.monotonic() - started) * 1000)
        if status == "ready" and observation.evidence is not SandboxFailureEvidence.GONE:
            # AIO's HTTP pool reconnects on demand. Keep its leases and session
            # fences; the caller still validates isolation before publication.
            return True, observation
        if status in ("gone", "replaced", "stopped", "incompatible"):
            self._drop_unhealthy_sandbox(info.sandbox_id, status, expected_info=info, verified=observation)
            return False, None
        self._defer_probe(info, "could not verify a usable runtime")

    def _probe_instance(self, info: SandboxInfo) -> str:
        try:
            return self._backend.probe_instance(info)
        except Exception:
            logger.warning("AIO runtime verification failed for %s", info.sandbox_id)
            return "unknown"

    def _defer_probe(self, info: SandboxInfo, reason: str) -> NoReturn:
        with self._lock:
            if info.pending_recovery is not None:
                info.pending_recovery.retry_after = time.monotonic() + 1.0
        raise SandboxRecoveryDeferredError(info.sandbox_id, reason)

    def _remove_tracked_sandbox(
        self,
        sandbox_id: str,
        *,
        expected_info: SandboxInfo | None = None,
    ) -> tuple[Sandbox | None, SandboxInfo | None, bool]:
        """Remove a sandbox from in-process tracking maps.

        When expected_info is provided, removal only happens if the currently
        tracked active or warm-pool entry is the exact info object that was
        checked. This prevents a stale health-check result from deleting a
        freshly recreated sandbox with the same deterministic id.
        """
        thread_keys_to_remove: list[tuple[str, str]] = []

        with self._lock:
            active_info = self._sandbox_infos.get(sandbox_id)
            warm_item = self._warm_pool.get(sandbox_id)
            warm_info = warm_item[0] if warm_item is not None else None
            if expected_info is not None and active_info is not expected_info and warm_info is not expected_info:
                return None, None, False

            sandbox = self._sandboxes.pop(sandbox_id, None)
            info = self._sandbox_infos.pop(sandbox_id, None)
            self._active_sandbox_identity.pop(sandbox_id, None)
            thread_keys_to_remove = [key for key, sid in self._thread_sandboxes.items() if sid == sandbox_id]
            for key in thread_keys_to_remove:
                del self._thread_sandboxes[key]
            self._last_activity.pop(sandbox_id, None)
            self._acquire_epoch.pop(sandbox_id, None)
            if info is None and sandbox_id in self._warm_pool:
                info, _ = self._warm_pool.pop(sandbox_id)
            else:
                self._warm_pool.pop(sandbox_id, None)
            self._warm_pool_identity.pop(sandbox_id, None)

        return sandbox, info, True

    def _drop_unhealthy_sandbox(self, sandbox_id: str, reason: str, *, expected_info: SandboxInfo | None = None, verified: PendingRecovery | None = None) -> None:
        """Fence a confirmed failure locally and across Gateways before retiring it."""
        with self._lock:
            info = self._sandbox_infos.get(sandbox_id)
            if info is None and (entry := self._warm_pool.get(sandbox_id)) is not None:
                info = entry[0]
            if info is None or (expected_info is not None and info is not expected_info):
                return
            sandbox = self._sandboxes.get(sandbox_id)
            ref = SandboxInstanceRef(sandbox_id, sandbox) if sandbox is not None else None
        # A live container with an incompatible network policy is inadmissible
        # for new work. Let existing execution holders drain before stopping it.
        incompatible = reason == "incompatible"
        reservation = get_sandbox_lease_manager(self).reserve_idle_teardown(ref or sandbox_id) if incompatible else contextlib.nullcontext(True)
        with reservation as reserved:
            if not reserved:
                if ref is not None and verified is not None:
                    self._require_holder_drain(ref, info, verified)
                self._defer_probe(info, "the incompatible runtime still has execution holders")
            if not self._reserve_local_teardown(sandbox_id, lambda: self._sandbox_infos.get(sandbox_id) is info or self._warm_pool.get(sandbox_id, (None,))[0] is info):
                self._defer_probe(info, "sandbox tracking changed before teardown")
            try:
                self._retire_failed_runtime(info, destroy_incompatible=incompatible)
            finally:
                self._finish_local_teardown(sandbox_id)

    def _retire_failed_runtime(self, info: SandboxInfo, *, destroy_ready: bool = False, destroy_incompatible: bool = False) -> None:
        """Caller holds the local teardown reservation. Never stop a successor by name."""
        sandbox_id = info.sandbox_id
        if not self._claim_ownership(sandbox_id, for_destroy=True):
            self._defer_probe(info, "could not reserve the runtime for teardown")
        with self._held_teardown_lease(sandbox_id):
            store = self._quarantine_store()
            resuming_teardown = info.recovery_teardown_started and store.contains_generation(info)
            status = "quarantined" if resuming_teardown else self._probe_instance(info)
            remove_runtime = status in ("quarantined", "stopped") or (status == "ready" and destroy_ready) or (status == "incompatible" and (destroy_ready or destroy_incompatible))
            if not remove_runtime and status not in ("gone", "replaced"):
                self._defer_probe(info, "runtime changed during teardown")
            if remove_runtime and not info.generation:
                self._defer_probe(info, "could not identify the physical runtime")
            with self._lock:
                client = self._sandboxes.get(sandbox_id)
                sealed = client is None or client.try_seal_for_recovery()
                if sealed:
                    info.requires_replacement = True
            if not sealed:
                # A direct SDK caller can still be active without a manager
                # lease. Drain it before deleting or publishing a successor.
                self._defer_probe(info, "the observed client still has outstanding work")
            if remove_runtime:
                if not resuming_teardown:
                    if isinstance(self._backend, RemoteSandboxBackend):
                        self._require_pod_teardown_ownership(sandbox_id)
                    store.mark(info)
                remote_generation = info.generation if isinstance(self._backend, RemoteSandboxBackend) else None
                if remote_generation is not None:
                    with self._lock:
                        info.recovery_teardown_started = True
                # Quarantine persists across failed stops and process restarts.
                # A successful DELETE alone does not prove the runtime is gone.
                if not self._complete_quarantined_teardown(
                    sandbox_id,
                    store,
                    retire_replaced=True,
                    expected_remote_generation=remote_generation,
                ):
                    self._backend.retire_replaced_instance(info)
            elif status == "gone":
                self._backend.complete_absent_teardown(sandbox_id)
            else:
                self._backend.retire_replaced_instance(info)
            sandbox, _, removed = self._remove_tracked_sandbox(sandbox_id, expected_info=info)
            if removed and sandbox is not None:
                sandbox.close_transport()
        logger.info("Retired AIO client %s after runtime verification: %s", sandbox_id, status)

    def _active_count_locked(self) -> int:
        """Return active AIO sandbox count while ``_lock`` is held."""
        return len(self._sandboxes)

    def _destroy_warm_entry(self, sandbox_id: str, entry: SandboxInfo, *, reason: str, still_reapable: Callable[[], bool]) -> bool:
        """Destroy a warm-pool sandbox using AIO-specific backend logging.

        Claiming for destroy is the exclusion against **peers**: the lease is
        marked as a teardown, so a concurrent acquire on another instance is
        refused and the container cannot be re-acquired between this decision and
        the stop. That pairing is what replaced the per-sandbox flock guard. A
        claim that fails — peer-owned or backend unavailable — fails closed and
        we do not destroy.

        It is *not* an exclusion against this process: `claim()` succeeds against
        our own `own:` lease, so a same-process reclaim that ran before it wins
        the container and this stop lands on a turn already using it. The
        reservation is that half, and it is taken before the claim — after it,
        the entry stays visible in `_warm_pool` for the whole stop, so a reclaim
        would otherwise still find it.

        ``still_reapable`` is required rather than defaulting to unconditional:
        the safe default is the one that makes a new call site think about it,
        and this signature deliberately diverges from ``WarmPoolLifecycleMixin``'s
        hook for that reason. Safe because this provider overrides both mixin
        callers (``_evict_oldest_warm`` / ``_reap_expired_warm``); if those
        overrides were ever dropped, the mixin's call would fail loudly here
        rather than silently reopen the window.

        Returns:
            ``True`` when the container was stopped and the caller should drop
            its warm-pool entry; ``False`` when it is still running.
        """
        if not self._reserve_local_teardown(sandbox_id, still_reapable):
            logger.info("Refusing to destroy warm-pool sandbox %s for %s: reclaimed by this instance", sandbox_id, reason)
            return False

        try:
            if entry.pending_recovery is not None:
                try:
                    self._retire_failed_runtime(entry, destroy_ready=True)
                except Exception:
                    logger.warning("Could not verify warm sandbox %s for %s", sandbox_id, reason)
                    return False
                return True
            if not self._claim_ownership(sandbox_id, for_destroy=True):
                logger.info("Refusing to destroy warm-pool sandbox %s for %s: owned by another instance", sandbox_id, reason)
                return False

            try:
                # The marker must outlast the stop, not the TTL it was written with,
                # and is released by the heartbeat on exit. On a failed stop that
                # release matters just as much — the container is probably still up,
                # so a marker left behind would block its thread from re-acquiring it.
                with self._held_teardown_lease(sandbox_id):
                    try:
                        self._backend.destroy(entry)
                    except Exception:
                        if reason == "shutdown":
                            # Shutdown has no later idle tick. Persist before
                            # releasing the ownership fence or dropping metadata.
                            self._remember_failed_teardown(sandbox_id, entry)
                            with self._lock:
                                current = self._warm_pool.get(sandbox_id)
                                if current is not None and current[0] is entry:
                                    self._warm_pool.pop(sandbox_id, None)
                                    self._warm_pool_identity.pop(sandbox_id, None)
                        raise
            except Exception as e:
                if reason == "idle_timeout":
                    logger.error(f"Failed to destroy idle warm-pool sandbox {sandbox_id}: {e}")
                elif reason == "replica_enforcement":
                    logger.error(f"Failed to destroy warm-pool sandbox {sandbox_id}: {e}")
                else:
                    logger.error(f"Failed to destroy warm-pool sandbox {sandbox_id} for {reason}: {e}")
                return False

            # Remove the entry here, inside the reservation, rather than leaving
            # it to the caller. Releasing the reservation when the stop returns
            # and popping afterwards leaves a gap in which the container is
            # already stopped, the entry is still in `_warm_pool`, and nothing
            # marks it — so a reclaim picks it up and hands out a dead container.
            # The pop stays deferred relative to the *stop* (a refused or failed
            # stop keeps the entry), just no longer relative to the reservation.
            with self._lock:
                current = self._warm_pool.get(sandbox_id)
                if current is not None and current[0] is entry:
                    self._warm_pool.pop(sandbox_id, None)
                    self._warm_pool_identity.pop(sandbox_id, None)
        finally:
            self._finish_local_teardown(sandbox_id)

        if reason == "idle_timeout":
            logger.info(f"Destroyed idle warm-pool sandbox {sandbox_id}")
        elif reason == "replica_enforcement":
            logger.info(f"Destroyed warm-pool sandbox {sandbox_id}")
        else:
            logger.info(f"Destroyed warm-pool sandbox {sandbox_id} for {reason}")
        return True

    # ── Core: acquire / get / release / shutdown ─────────────────────────

    def _raise_if_shutting_down(self) -> None:
        """Refuse admission once shutdown began; safe with or without ``_lock`` held."""
        if not getattr(self, "_admission_closed", False):
            return
        raise SandboxCapacityExceededError(
            "Sandbox provider is shutting down; cannot acquire sandbox",
            active=len(self._sandboxes),
            warm=len(self._warm_pool),
            replicas=int(self._config.get("replicas", DEFAULT_REPLICAS)),
            retry_after_seconds=30.0,
            reason="shutdown",
        )

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        """Acquire a sandbox environment and return its ID.

        For the same thread_id, this method will return the same sandbox_id
        across multiple turns, multiple processes, and (with shared storage)
        multiple pods.

        Thread-safe with both in-process and cross-process locking.

        Args:
            thread_id: Optional thread ID for thread-specific configurations.

        Returns:
            The ID of the acquired sandbox environment.
        """
        self._raise_if_shutting_down()
        effective_user_id = self._effective_acquire_user_id(user_id)
        if thread_id:
            with self._acquire_serializer.hold(self._thread_key(thread_id, effective_user_id)):
                return self._acquire_internal(thread_id, user_id=effective_user_id)
        return self._acquire_internal(thread_id, user_id=effective_user_id)

    async def acquire_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        """Acquire a sandbox environment without blocking the event loop.

        Mirrors ``acquire()`` while keeping blocking backend operations off the
        event loop and using async-native readiness polling for newly created
        sandboxes.
        """
        self._raise_if_shutting_down()
        effective_user_id = self._effective_acquire_user_id(user_id)
        if thread_id:
            async with self._acquire_serializer.hold_async(self._thread_key(thread_id, effective_user_id)):
                return await self._acquire_internal_async(thread_id, user_id=effective_user_id)
        return await self._acquire_internal_async(thread_id, user_id=effective_user_id)

    def acquire_instance(self, thread_id: str | None = None, *, user_id: str | None = None) -> SandboxInstanceRef:
        self._raise_if_shutting_down()
        user = self._effective_acquire_user_id(user_id)
        with self._acquire_serializer.hold(self._thread_key(thread_id, user)) if thread_id else contextlib.nullcontext():
            sandbox_id = self._acquire_internal(thread_id, user_id=user)
            return self._acquired_instance(sandbox_id, thread_id, user)

    async def acquire_instance_async(self, thread_id: str | None = None, *, user_id: str | None = None) -> SandboxInstanceRef:
        self._raise_if_shutting_down()
        user = self._effective_acquire_user_id(user_id)
        async with self._acquire_serializer.hold_async(self._thread_key(thread_id, user)) if thread_id else contextlib.nullcontext():
            sandbox_id = await self._acquire_internal_async(thread_id, user_id=user)
            return self._acquired_instance(sandbox_id, thread_id, user)

    def _acquired_instance(self, sandbox_id: str, thread_id: str | None, user_id: str) -> SandboxInstanceRef:
        sandbox = self.get_scoped(sandbox_id, thread_id=thread_id, user_id=user_id) if thread_id else self.get(sandbox_id)
        if sandbox is None:
            raise SandboxRecoveryDeferredError(sandbox_id, "the observed client became unavailable during acquisition")
        return SandboxInstanceRef(sandbox_id, sandbox)

    def _acquire_internal(self, thread_id: str | None, *, user_id: str) -> str:
        """Internal sandbox acquisition with two-layer consistency.

        Layer 1: In-process cache (fastest, covers same-process repeated access)
        Layer 2: Backend discovery (covers containers started by other processes;
                 sandbox_id is deterministic from thread_id so no shared state file
                 is needed — any process can derive the same container name)
        """
        # The serializer may have queued this caller before shutdown started.
        self._raise_if_shutting_down()
        self._ensure_skills_projection(user_id)
        cached_id = self._reuse_in_process_sandbox(thread_id, user_id=user_id)
        if cached_id is not None:
            return cached_id

        # Deterministic ID for thread-specific, random for anonymous
        sandbox_id = self._sandbox_id_for_thread(thread_id, user_id)
        if thread_id:
            key = self._thread_key(thread_id, user_id)
            with self._lock:
                self._assert_active_identity_available_locked(sandbox_id, key)

        # ── Layer 1.5: Warm pool (container still running, no cold-start) ──
        reclaimed_id = self._reclaim_warm_pool_sandbox(thread_id, sandbox_id, user_id=user_id)
        if reclaimed_id is not None:
            return reclaimed_id

        # ── Layer 2: Backend discovery + create (protected by cross-process lock) ──
        # Use a file lock so that two processes racing to create the same sandbox
        # for the same thread_id serialize here: the second process will discover
        # the container started by the first instead of hitting a name-conflict.
        if thread_id:
            return self._discover_or_create_with_lock(thread_id, sandbox_id, user_id=user_id)

        return self._create_sandbox(thread_id, sandbox_id, user_id=user_id)

    async def _acquire_internal_async(self, thread_id: str | None, *, user_id: str) -> str:
        """Async counterpart to ``_acquire_internal``."""
        self._raise_if_shutting_down()
        await asyncio.to_thread(self._ensure_skills_projection, user_id)
        cached_id = await _run_started_acquire_worker(
            self._acquire_worker_executor,
            self._reuse_in_process_sandbox,
            thread_id,
            user_id=user_id,
        )
        if cached_id is not None:
            return cached_id

        # Deterministic ID for thread-specific, random for anonymous. Deriving
        # it checks the thread's skills_view on disk through Paths.base_dir, so
        # it runs in a worker like the layers around it.
        sandbox_id = await _run_started_acquire_worker(
            self._acquire_worker_executor,
            self._sandbox_id_for_thread,
            thread_id,
            user_id,
        )
        if thread_id:
            key = self._thread_key(thread_id, user_id)
            with self._lock:
                self._assert_active_identity_available_locked(sandbox_id, key)

        # ── Layer 1.5: Warm pool (container still running, no cold-start) ──
        reclaimed_id = await _run_started_acquire_worker(
            self._acquire_worker_executor,
            self._reclaim_warm_pool_sandbox,
            thread_id,
            sandbox_id,
            user_id=user_id,
        )
        if reclaimed_id is not None:
            return reclaimed_id

        # ── Layer 2: Backend discovery + create (protected by cross-process lock) ──
        if thread_id:
            return await self._discover_or_create_with_lock_async(thread_id, sandbox_id, user_id=user_id)

        return await self._create_sandbox_async(thread_id, sandbox_id, user_id=user_id)

    def _discover_for_acquire(self, sandbox_id: str, *, user_id: str) -> SandboxInfo | None:
        """Resolve a cold miss under the thread lock, off the event loop."""
        remote = isinstance(self._backend, RemoteSandboxBackend)
        if remote:
            # Resume a known teardown before a missing Service defers discovery.
            self._resume_quarantined_pod(sandbox_id)
        info = self._backend.discover(sandbox_id)
        if info is None:
            return None
        self._check_sandbox_reuse_policy(info, user_id)
        if not info.requires_replacement:
            return info
        if not remote:
            if not self._replace_incompatible_sandbox(info, time.time()):
                raise SandboxPolicyReplacementDeferredError(sandbox_id)
            return None

        if info.pending_recovery is not None and not self._config.get("auto_restart", True):
            self._defer_probe(info, "the discovered Pod cannot be replaced yet")
        with self._cold_pod_teardown(info):
            self._replace_discovered_pod(info, user_id)

        # A same-name successor must supply its own readiness and binding proof.
        current = self._backend.discover(sandbox_id)
        if current is not None:
            self._check_sandbox_reuse_policy(current, user_id)
            if current.requires_replacement:
                self._defer_probe(current, "the discovered replacement is not usable")
        return current

    @contextlib.contextmanager
    def _cold_pod_teardown(self, info: SandboxInfo):
        """Require the same unowned grace and idle checks for new and resumed stops."""
        sandbox_id = info.sandbox_id
        with self._grace_decision(info, time.time()) as (adoptable, grace_epoch):
            if not adoptable:
                self._defer_probe(info, "the discovered Pod cannot be replaced yet")
            with get_sandbox_lease_manager(self).reserve_idle_teardown(sandbox_id) as idle:
                if not idle or not self._reserve_untracked_teardown(sandbox_id, grace_epoch=grace_epoch):
                    self._defer_probe(info, "the discovered Pod is still in use or its recovery grace was reset")
                try:
                    if not self._claim_ownership(sandbox_id, for_destroy=True):
                        self._defer_probe(info, "could not reserve the Pod for teardown")
                    with self._held_teardown_lease(sandbox_id):
                        with self._lock:
                            grace_is_current = self._grace_decision_is_valid_locked(sandbox_id, grace_epoch)
                        if not grace_is_current:
                            self._defer_probe(info, "the discovered Pod's recovery grace was reset")
                        yield
                finally:
                    self._finish_local_teardown(sandbox_id)

    def _replace_discovered_pod(self, info: SandboxInfo, user_id: str) -> None:
        """Re-establish the reason for replacement under the teardown lease."""
        backend = cast(RemoteSandboxBackend, self._backend)
        current = backend.discover(info.sandbox_id)
        if current is None or current.generation != info.generation:
            return
        failed = info.pending_recovery is not None
        if (current.pending_recovery is not None) != failed or current.sandbox_url != info.sandbox_url or current.lark_cli_broker is not info.lark_cli_broker:
            self._defer_probe(info, "Pod status or serving configuration changed before replacement")
        store = self._quarantine_store()
        self._check_sandbox_reuse_policy(current, user_id)
        # A concurrent fence also sets requires_replacement. It cannot
        # establish policy drift or authorize a deletion of this UID.
        if not current.requires_replacement or store.contains(current):
            self._defer_probe(info, "the reason for Pod replacement changed")
        if not failed:
            backend.probe_discovered(current)
            if store.contains(current):
                self._defer_probe(info, "a quarantine appeared during the endpoint probe")
        self._require_pod_teardown_ownership(info.sandbox_id)
        store.mark(current)
        self._complete_quarantined_teardown(info.sandbox_id, store, retire_replaced=True, expected_remote_generation=current.generation)

    def _require_pod_teardown_ownership(self, sandbox_id: str) -> None:
        # A reset can erase the held marker during a probe. Reclaiming it would reuse evidence from before the loss.
        try:
            owner = self._ownership.owner(sandbox_id)
        except OwnershipBackendError:
            raise SandboxRecoveryDeferredError(sandbox_id, "could not verify Pod teardown ownership") from None
        if owner != self._owner_id:
            raise SandboxRecoveryDeferredError(sandbox_id, "ownership changed during Pod teardown")

    def _resume_quarantined_pod(self, sandbox_id: str) -> None:
        """A missing Service can hide a partially deleted Pod from discovery."""
        store = self._quarantine_store()
        if not store.contains(SandboxInfo(sandbox_id, "")):
            return
        try:
            current = self._backend.inspect_runtime(sandbox_id)
        except (RuntimeError, ValueError):
            raise SandboxRecoveryDeferredError(sandbox_id, "could not verify the quarantined Pod's identity") from None
        if current is None or not store.contains(current):
            # Leave stale records alone. A live successor can already be
            # owned by another Gateway and needs no teardown claim.
            return
        if not store.contains_generation(current):
            self._defer_probe(current, "cannot verify the quarantined Pod UID")
        with self._cold_pod_teardown(current):
            self._complete_quarantined_teardown(sandbox_id, store, retire_replaced=True, expected_remote_generation=current.generation)

    def _discover_or_create_with_lock(self, thread_id: str, sandbox_id: str, *, user_id: str | None = None) -> str:
        """Discover an existing sandbox or create a new one under a cross-process file lock.

        The file lock serializes concurrent sandbox creation for the same thread_id
        across multiple processes, preventing container-name conflicts.
        """
        paths = get_paths()
        effective_user_id = self._effective_acquire_user_id(user_id)
        paths.ensure_thread_dirs(thread_id, user_id=effective_user_id)
        lock_path = paths.thread_dir(sandbox_data_thread_id(thread_id), user_id=effective_user_id) / f"{sandbox_id}.lock"

        with open(lock_path, "a", encoding="utf-8") as lock_file:
            locked = False
            try:
                _lock_file_exclusive(lock_file)
                locked = True
                # Re-check in-process caches under the file lock in case another
                # thread in this process won the race while we were waiting.
                cached_id = self._recheck_cached_sandbox(thread_id, sandbox_id, user_id=effective_user_id)
                if cached_id is not None:
                    return cached_id

                self._resume_docker_teardowns(sandbox_id)
                # Backend discovery: another process may have created the container.
                discovered = self._discover_for_acquire(sandbox_id, user_id=effective_user_id)
                if discovered is not None:
                    return self._register_discovered_sandbox(thread_id, discovered, user_id=effective_user_id)

                return self._create_sandbox(thread_id, sandbox_id, user_id=effective_user_id)
            finally:
                if locked:
                    _unlock_file(lock_file)

    async def _discover_or_create_with_lock_async(self, thread_id: str, sandbox_id: str, *, user_id: str | None = None) -> str:
        """Async counterpart to ``_discover_or_create_with_lock``."""
        paths = get_paths()
        effective_user_id = self._effective_acquire_user_id(user_id)
        await asyncio.to_thread(paths.ensure_thread_dirs, thread_id, user_id=effective_user_id)

        def _lock_path():
            # Worker thread: thread_dir() resolves through Paths.base_dir, which is
            # a syscall — the same reason ensure_thread_dirs directly above it, and
            # every later step of this coroutine, is offloaded.
            return paths.thread_dir(sandbox_data_thread_id(thread_id), user_id=effective_user_id) / f"{sandbox_id}.lock"

        lock_path = await asyncio.to_thread(_lock_path)

        lock_file = await asyncio.to_thread(_open_lock_file, lock_path)
        locked = False
        try:
            while not locked:
                locked = await run_sync_lifecycle_operation(_try_lock_file_exclusive, lock_file)
                if not locked:
                    await asyncio.sleep(0.02)
            # Re-check in-process caches under the file lock in case another
            # thread in this process won the race while we were waiting.
            cached_id = await run_sync_lifecycle_operation(self._recheck_cached_sandbox, thread_id, sandbox_id, user_id=effective_user_id)
            if cached_id is not None:
                return cached_id

            # Backend discovery is sync because local discovery may inspect
            # Docker and perform a health check; keep it off the event loop.
            if self._uses_docker:
                await run_sync_lifecycle_operation(self._resume_docker_teardowns, sandbox_id)
            discovered = await run_sync_lifecycle_operation(self._discover_for_acquire, sandbox_id, user_id=effective_user_id)
            if discovered is not None:
                # Registration publishes ownership and probes a remote endpoint.
                return await run_sync_lifecycle_operation(self._register_discovered_sandbox, thread_id, discovered, user_id=effective_user_id)

            # Keep the entire async create lifecycle under the cross-process flock.
            # Shielding only individual to_thread workers is insufficient: cancellation
            # after backend.create() would otherwise discard SandboxInfo before readiness
            # and registration/cleanup run, then finally release the flock over an
            # unregistered deterministic container.
            return await await_drained(self._create_sandbox_async(thread_id, sandbox_id, user_id=effective_user_id))
        finally:
            try:
                if locked:
                    await run_sync_lifecycle_operation(_unlock_file, lock_file)
            finally:
                await run_sync_lifecycle_operation(lock_file.close)

    def _destroy_unready_sandbox(self, sandbox_id: str, info: SandboxInfo) -> None:
        """Tear down a freshly-created container whose readiness check failed.

        The container was started by the backend but never reached ready, so it
        never entered ``_register_created_sandbox`` and the ownership store has
        no lease for it yet. For the full readiness timeout (60s) it runs
        unowned, which is exactly the window a peer gateway's startup
        reconciliation is built to adopt across (#4206). Without a claim, a peer
        that adopts the not-yet-ready Pod and then has this instance's stop land
        on it is a cross-instance kill that interrupts an active turn (#4248).

        Claim the teardown lease first so this reap path is gated by the same
        ownership guard as every other destroy (``_destroy_warm_entry``,
        ``_drop_unhealthy_reserved``); fail closed (leave the container for the
        peer to reap via its own reconciliation) if a peer already owns it or
        the ownership store cannot answer.

        The claim alone is only the cross-**instance** half: it succeeds against
        our own lease by design, so it says nothing about this process. The
        same-process half is the local teardown reservation, taken first and
        held across the whole path — between the readiness timeout and the
        claim, ``_reconcile_orphans`` (idle checker, every 60s) can see this
        container running, untracked, and past its recovery grace, and park it
        in ``_warm_pool``; the subsequent claim would still succeed and the
        stop would land on an entry this instance has just adopted, leaving a
        dead warm entry for the next reclaim to hand out. The predicate checks
        the id is absent from both the active and warm maps; the reservation
        makes that check and the teardown mark one critical section, so no
        adopt/acquire can slip between them (same pairing as
        ``_destroy_warm_entry``).
        """
        if not self._reserve_untracked_teardown(sandbox_id):
            logger.warning(
                "Not destroying unready sandbox %s: adopted or being torn down by this instance",
                sandbox_id,
            )
            return
        try:
            if not self._claim_ownership(sandbox_id, for_destroy=True):
                logger.warning(
                    "Not destroying unready sandbox %s: owned by another instance or ownership unavailable",
                    sandbox_id,
                )
                return
            try:
                with self._held_teardown_lease(sandbox_id):
                    self._backend.destroy(info)
            except Exception as e:
                logger.warning(f"Error destroying unready sandbox {sandbox_id}: {e}")
        finally:
            self._finish_local_teardown(sandbox_id)

    def _retire_absent_quarantine(self, sandbox_id: str) -> None:
        """Retry fenced cleanup and retire records only after confirmed absence."""
        info = SandboxInfo(sandbox_id, "")
        store = self._quarantine_store()
        if not store.contains(info):
            return
        if not self._reserve_untracked_teardown(sandbox_id):
            raise SandboxPolicyReplacementDeferredError(
                sandbox_id,
                reason="is quarantined and still tracked; its cleanup is deferred until the in-flight teardown finishes",
            )
        try:
            if not self._claim_ownership(sandbox_id, for_destroy=True):
                raise SandboxPolicyReplacementDeferredError(
                    sandbox_id,
                    reason="is quarantined and owned by a peer; its cleanup is deferred until that owner releases it",
                )
            with self._held_teardown_lease(sandbox_id):
                if isinstance(self._backend, RemoteSandboxBackend):
                    # Cold discovery already handles live fences. A Pod
                    # arriving just before create has had no recovery grace.
                    if not self._backend.is_absent(sandbox_id):
                        self._defer_probe(info, "a Pod appeared before creation")
                    self._finish_absent_quarantine(sandbox_id, store)
                else:
                    self._complete_quarantined_teardown(sandbox_id, store, retire_replaced=True)
        finally:
            self._finish_local_teardown(sandbox_id)

    def _remember_failed_teardown(self, sandbox_id: str, info: SandboxInfo) -> None:
        """Fence an uncertain stop before dropping its retry metadata."""
        with self._lock:
            self._cleanup_retry_ids = getattr(self, "_cleanup_retry_ids", set()) | {sandbox_id}
        info.requires_replacement = True
        self._quarantine_store().mark(info)

    def _complete_quarantined_teardown(
        self,
        sandbox_id: str,
        store: SandboxQuarantine,
        *,
        retire_replaced: bool,
        expected_remote_generation: str | None = None,
    ) -> bool:
        """Retry under the caller's local reservation and ownership heartbeat."""
        if self._backend.is_absent(sandbox_id) is not True:
            inspect_runtime = getattr(self._backend, "inspect_runtime", None)
            if not callable(inspect_runtime):
                raise RuntimeError(f"Runtime inspection is unavailable for sandbox {sandbox_id}")
            current = inspect_runtime(sandbox_id)
            if current is not None:
                if not isinstance(current, SandboxInfo) or current.sandbox_id != sandbox_id:
                    raise RuntimeError(f"Runtime inspection returned invalid identity for sandbox {sandbox_id}")
                if expected_remote_generation is not None and not current.generation:
                    raise SandboxRecoveryDeferredError(sandbox_id, "could not verify the quarantined Pod's identity")
                # A replacement can share the logical ID while its Service
                # is still unavailable. Do not stop that unquarantined
                # runtime; create can repair its endpoint and validate the
                # actual provisioning mode. The replacement itself proves
                # the fenced generations are absent (logical IDs are unique
                # per Pod/container), so prune only those stale records —
                # a full retire() would also wipe a fence a peer may have
                # just written for this live generation.
                generation_changed = expected_remote_generation is not None and current.generation != expected_remote_generation
                if generation_changed or not store.contains(current):
                    if retire_replaced:
                        store.retire_replaced_generations(current)
                        with self._lock:
                            getattr(self, "_cleanup_retry_ids", set()).discard(sandbox_id)
                    return False
                # Inspection recovers runtime identity, but replacement
                # cleanup must also remove its previous policy resources.
                current.requires_replacement = True
                if isinstance(self._backend, RemoteSandboxBackend):
                    if not store.contains_generation(current):
                        raise SandboxRecoveryDeferredError(sandbox_id, "cannot verify the quarantined Pod UID")
                    self._require_pod_teardown_ownership(sandbox_id)
                    self._backend.destroy_generation(current)
                else:
                    self._destroy_discovered_instance(current)
            # DELETE acceptance cannot prove the Pod/container vanished.
            # Also recheck when it disappeared between our observations.
            if current is not None and expected_remote_generation is not None and isinstance(self._backend, RemoteSandboxBackend):
                absent = self._backend.wait_for_pod_removal(sandbox_id, expected_uid=expected_remote_generation)
                if absent:
                    successor = self._backend.inspect_runtime(sandbox_id)
                    if successor is not None:
                        if successor.sandbox_id != sandbox_id or not successor.generation:
                            raise SandboxRecoveryDeferredError(sandbox_id, "could not verify the Pod after deletion")
                        if successor.generation != expected_remote_generation:
                            if retire_replaced:
                                store.retire_replaced_generations(successor)
                                with self._lock:
                                    getattr(self, "_cleanup_retry_ids", set()).discard(sandbox_id)
                            return False
                        absent = False
            else:
                absent = self._backend.is_absent(sandbox_id)
            if absent is not True:
                raise SandboxPolicyReplacementDeferredError(
                    sandbox_id,
                    reason="is quarantined and its previous runtime is still present; the fence is retained",
                )
        self._finish_absent_quarantine(sandbox_id, store)
        return True

    def _finish_absent_quarantine(self, sandbox_id: str, store: SandboxQuarantine) -> None:
        self._backend.complete_absent_teardown(sandbox_id)
        store.retire(SandboxInfo(sandbox_id, ""))
        with self._lock:
            getattr(self, "_cleanup_retry_ids", set()).discard(sandbox_id)

    def _create_sandbox(self, thread_id: str | None, sandbox_id: str, *, user_id: str | None = None) -> str:
        """Create a new sandbox via the backend.

        Args:
            thread_id: Optional thread ID.
            sandbox_id: The sandbox ID to use.

        Returns:
            The sandbox_id.

        Raises:
            RuntimeError: If sandbox creation or readiness check fails.
        """
        self._retire_absent_quarantine(sandbox_id)
        effective_user_id = self._effective_acquire_user_id(user_id)
        extra_mounts = self._get_extra_mounts(thread_id, user_id=effective_user_id)
        provision_lark_cli_runtime = self._lark_integration_active(effective_user_id)
        provision_lark_cli_broker = self._lark_broker_active(effective_user_id)
        config_mount_exclusion_root = self._local_config_mount_exclusion_root(
            thread_id,
            user_id=effective_user_id,
        )

        # Enforce replicas: only warm-pool containers count toward eviction budget.
        # Active sandboxes are in use by live threads and must not be forcibly stopped.
        replicas, total = self._replica_count()
        if total >= replicas:
            evicted = self._evict_oldest_warm()
            self._log_replicas_soft_cap(replicas, sandbox_id, evicted)

        create_kwargs = {}
        if config_mount_exclusion_root is not None:
            create_kwargs["config_mount_exclusion_root"] = config_mount_exclusion_root
        if isinstance(self._backend, RemoteSandboxBackend):
            create_kwargs["skills_container_path"] = self._configured_skills_container_path()
        try:
            info = self._backend.create(
                thread_id,
                sandbox_id,
                extra_mounts=extra_mounts or None,
                user_id=effective_user_id,
                provision_lark_cli_runtime=provision_lark_cli_runtime,
                provision_lark_cli_broker=provision_lark_cli_broker,
                **create_kwargs,
            )
        except SandboxCreationError as exc:
            self._destroy_unready_sandbox(sandbox_id, exc.info)
            raise

        # Wait for sandbox to be ready
        readiness_kwargs = {"headers": info.request_headers} if info.request_headers else {}
        if not wait_for_sandbox_ready(info.sandbox_url, timeout=SANDBOX_LOCAL_PROVIDER_READY_TIMEOUT, **readiness_kwargs):
            # The container is running but unowned: ownership is published by
            # ``_register_created_sandbox`` after this gate. Claim the teardown
            # lease before stopping it so a peer cannot adopt the not-yet-ready
            # Pod in the meantime (#4248).
            self._destroy_unready_sandbox(sandbox_id, info)
            raise RuntimeError(f"Sandbox {sandbox_id} failed to become ready within timeout at {info.sandbox_url}")

        return self._register_created_sandbox(thread_id, sandbox_id, info, user_id=effective_user_id)

    async def _create_sandbox_async(self, thread_id: str | None, sandbox_id: str, *, user_id: str | None = None) -> str:
        """Async counterpart to ``_create_sandbox``."""
        await run_sync_lifecycle_operation(self._retire_absent_quarantine, sandbox_id)
        effective_user_id = self._effective_acquire_user_id(user_id)
        extra_mounts = await run_sync_lifecycle_operation(self._get_extra_mounts, thread_id, user_id=effective_user_id)
        provision_lark_cli_runtime = await run_sync_lifecycle_operation(self._lark_integration_active, effective_user_id)
        provision_lark_cli_broker = await run_sync_lifecycle_operation(self._lark_broker_active, effective_user_id)
        config_mount_exclusion_root = await run_sync_lifecycle_operation(
            self._local_config_mount_exclusion_root,
            thread_id,
            user_id=effective_user_id,
        )

        # Enforce replicas: only warm-pool containers count toward eviction budget.
        # Active sandboxes are in use by live threads and must not be forcibly stopped.
        replicas, total = self._replica_count()
        if total >= replicas:
            evicted = await run_sync_lifecycle_operation(self._evict_oldest_warm)
            self._log_replicas_soft_cap(replicas, sandbox_id, evicted)

        create_kwargs = {}
        if config_mount_exclusion_root is not None:
            create_kwargs["config_mount_exclusion_root"] = config_mount_exclusion_root
        if isinstance(self._backend, RemoteSandboxBackend):
            create_kwargs["skills_container_path"] = self._configured_skills_container_path()
        try:
            info = await run_sync_lifecycle_operation(
                self._backend.create,
                thread_id,
                sandbox_id,
                extra_mounts=extra_mounts or None,
                user_id=effective_user_id,
                provision_lark_cli_runtime=provision_lark_cli_runtime,
                provision_lark_cli_broker=provision_lark_cli_broker,
                **create_kwargs,
            )
        except SandboxCreationError as exc:
            await run_sync_lifecycle_operation(self._destroy_unready_sandbox, sandbox_id, exc.info)
            raise

        # Wait for sandbox to be ready without blocking the event loop.
        readiness_kwargs = {"headers": info.request_headers} if info.request_headers else {}
        if not await wait_for_sandbox_ready_async(
            info.sandbox_url,
            timeout=SANDBOX_LOCAL_PROVIDER_READY_TIMEOUT,
            **readiness_kwargs,
        ):
            # The container is running but unowned: ownership is published by
            # ``_register_created_sandbox`` after this gate. Claim the teardown
            # lease before stopping it so a peer cannot adopt the not-yet-ready
            # Pod in the meantime (#4248).
            await run_sync_lifecycle_operation(self._destroy_unready_sandbox, sandbox_id, info)
            raise RuntimeError(f"Sandbox {sandbox_id} failed to become ready within timeout at {info.sandbox_url}")

        # Registration publishes ownership (blocking store IO), so it is offloaded
        # like every other blocking step on this path.
        return await run_sync_lifecycle_operation(self._register_created_sandbox, thread_id, sandbox_id, info, user_id=effective_user_id)

    def get(self, sandbox_id: str) -> Sandbox | None:
        """Get a sandbox by ID. Updates last activity timestamp.

        Stays a pure in-memory lookup: async tool paths call this directly on the
        event loop (``ensure_sandbox_initialized_async``), so it must not touch
        the ownership store — that is blocking filesystem or network IO depending
        on the backend. Ownership is published off the event loop on
        acquire/reclaim and refreshed by the renewal thread (see
        ``_renew_owned_leases``).

        Args:
            sandbox_id: The ID of the sandbox.

        Returns:
            The sandbox instance if found, None otherwise.
        """
        with self._lock:
            info = getattr(self, "_sandbox_infos", {}).get(sandbox_id)
            if (info is not None and info.pending_recovery is not None) or sandbox_id in getattr(self, "_cleanup_retry_ids", set()):
                return None
            sandbox = self._sandboxes.get(sandbox_id)
            if sandbox is not None:
                self._last_activity[sandbox_id] = time.monotonic()
        return sandbox

    def get_scoped(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
    ) -> Sandbox | None:
        """Return a cached client only for its recorded user/thread identity."""
        key = self._thread_key(thread_id, user_id)
        with self._lock:
            info = getattr(self, "_sandbox_infos", {}).get(sandbox_id)
            if (info is not None and info.pending_recovery is not None) or sandbox_id in getattr(self, "_cleanup_retry_ids", set()):
                return None
            if self._thread_sandboxes.get(key) != sandbox_id:
                return None
            if self._active_sandbox_identity.get(sandbox_id) != key:
                return None
            sandbox = self._sandboxes.get(sandbox_id)
            if sandbox is not None:
                self._last_activity[sandbox_id] = time.monotonic()
            return sandbox

    def release(self, sandbox_id: str) -> None:
        """Release a sandbox from active use.

        Healthy sandboxes are parked in the warm pool for fast reuse. An unsafe
        implicit shell or ambiguous session creation is quarantined by runtime
        generation before destruction, so a failed stop cannot make discovery
        or a restarted Gateway erase unresolved server-side state.

        Release is best-effort at turn teardown: recycle failures are logged
        rather than propagated to the completed agent run.

        Args:
            sandbox_id: The ID of the sandbox to release.
        """
        with get_sandbox_lease_manager(self).reserve_idle_teardown(sandbox_id) as reserved:
            if not reserved:
                logger.info("Deferring release of sandbox %s: an execution holder or another teardown is still active", sandbox_id)
                return
            self._release_idle_sandbox(sandbox_id)

    def release_instance(self, ref: SandboxInstanceRef) -> None:
        with get_sandbox_lease_manager(self).reserve_idle_teardown(ref) as reserved:
            if reserved:
                self._release_idle_sandbox(ref.sandbox_id, expected=ref.sandbox)

    def _release_idle_sandbox(self, sandbox_id: str, *, expected: Sandbox | None = None) -> None:
        """Park or recycle while new execution bindings are excluded."""
        with self._lock:
            recycle_sandbox = self._sandboxes.get(sandbox_id)
            if expected is not None and recycle_sandbox is not expected:
                return
            info = self._sandbox_infos.get(sandbox_id)
            awaiting_probe = info is not None and info.pending_recovery is not None

        if awaiting_probe:
            if recycle_sandbox is not None and (recycle_sandbox.has_pending_session_creates is True or recycle_sandbox.requires_container_recycle is True):
                self._quarantine_store().mark(info)
            return

        # At this boundary every admitted operation has drained. Any remaining
        # pending create is abandoned, so conservatively retire its runtime.
        # Read pending first so a pending -> ambiguous transition cannot slip
        # between the two checks and accidentally enter the warm pool.
        if recycle_sandbox is not None and (getattr(recycle_sandbox, "has_pending_session_creates", False) is True or recycle_sandbox.requires_container_recycle):
            logger.warning(
                "Recycling sandbox %s instead of returning it to the warm pool after an uncertain shell outcome",
                sandbox_id,
            )
            try:
                self._destroy_tracked(
                    sandbox_id,
                    still_reapable=lambda: self._sandboxes.get(sandbox_id) is recycle_sandbox,
                    ref=SandboxInstanceRef(sandbox_id, expected) if expected is not None else None,
                )
            except Exception:
                logger.error(
                    "Failed to recycle quarantined sandbox %s",
                    sandbox_id,
                    exc_info=True,
                )
            return

        info = None
        sandbox = None
        thread_keys_to_remove: list[tuple[str, str]] = []

        with self._lock:
            if self._sandboxes.get(sandbox_id) is not recycle_sandbox:
                return
            observed = self._sandbox_infos.get(sandbox_id)
            if observed is not None and observed.pending_recovery is not None:
                return
            sandbox = self._sandboxes.pop(sandbox_id, None)
            info = self._sandbox_infos.pop(sandbox_id, None)
            thread_keys_to_remove = [key for key, sid in self._thread_sandboxes.items() if sid == sandbox_id]
            for key in thread_keys_to_remove:
                del self._thread_sandboxes[key]
            active_identity = self._active_sandbox_identity.pop(sandbox_id, None)
            self._last_activity.pop(sandbox_id, None)
            # Park in warm pool — container keeps running
            if info and sandbox_id not in self._warm_pool:
                self._warm_pool[sandbox_id] = (info, time.monotonic())
                self._warm_pool_identity[sandbox_id] = thread_keys_to_remove[0] if thread_keys_to_remove else active_identity

        if sandbox is not None:
            # Defense-in-depth: close() already swallows its own errors; this
            # guard only protects against a future close() that misbehaves, so
            # host-side client cleanup can never block parking in the warm pool.
            try:
                sandbox.close()
            except Exception as e:
                logger.warning(f"Error closing sandbox {sandbox_id} during release: {e}")

        # Keep the lease while warm so a peer cannot adopt+destroy before we
        # reclaim, re-establishing it if it lapsed during a long turn. Never
        # raises: the turn is already over, so a store problem must not surface
        # through after_agent, and the renewal thread (which covers warm entries)
        # is the actual guarantee — this only narrows the window.
        if info is not None:
            # Same staleness as the renewal thread: the refresh is a store round
            # trip, and the thread's next turn can reclaim this warm entry while
            # it is in flight. Only drop it if nothing re-acquired it since.
            epoch = self._acquire_epoch_of(sandbox_id)
            if not self._refresh_ownership(sandbox_id):
                logger.warning("Sandbox %s is owned by another instance; releasing it from this warm pool", sandbox_id)
                self._forget_lost_sandbox(sandbox_id, expected_epoch=epoch)

        logger.info(f"Released sandbox {sandbox_id} to warm pool (container still running)")

    def destroy(self, sandbox_id: str, *, expected_container_id: str | None = None) -> bool:
        """Stop a sandbox. Docker callers may bind a delayed retry to its original container ID."""
        if not self._uses_docker:
            if expected_container_id is not None:
                raise ValueError("expected_container_id requires the Docker backend")
            return self._destroy_tracked(sandbox_id, still_reapable=lambda: True)

        with self._lock:
            info = self._tracked_docker_info(sandbox_id)
            observed_id = info.container_id if info is not None else None
        pending = self._pending_docker_teardowns(sandbox_id)
        if expected_container_id is None:
            if len(pending) > 1:
                raise SandboxRecoveryDeferredError(sandbox_id, "multiple Docker cleanup targets exist; specify expected_container_id", retry_action="teardown")
            if pending:
                return self._destroy_docker_target(pending[0])
            expected_container_id = observed_id
        if expected_container_id is None:
            return self._confirm_untracked_docker_absence(sandbox_id, info)
        try:
            target = DockerTeardownTarget(sandbox_id, expected_container_id)
        except ValueError as exc:
            raise SandboxRecoveryDeferredError(sandbox_id, str(exc), retry_action="teardown") from exc
        return self._destroy_docker_target(target)

    def _tracked_docker_info(self, sandbox_id: str) -> SandboxInfo | None:
        """Read the active or warm generation while the caller holds the provider lock."""
        return self._sandbox_infos.get(sandbox_id) or self._warm_pool.get(sandbox_id, (None,))[0]

    def _detach_docker_client(self, info: SandboxInfo) -> None:
        retired, _, _ = self._remove_tracked_sandbox(info.sandbox_id, expected_info=info)
        if retired is not None:
            cast(AioSandbox, retired).close_transport()

    def _confirm_untracked_docker_absence(self, sandbox_id: str, info: SandboxInfo | None) -> bool:
        # The old logical-only records cannot authorize deleting whichever container
        # currently holds the name. Keep them until legacy quarantine reconciliation.
        if info is not None:
            raise SandboxRecoveryDeferredError(sandbox_id, "the tracked Docker container has no physical ID", retry_action="teardown")
        try:
            if self._backend.is_absent(sandbox_id) and not self._quarantine_store().contains(SandboxInfo(sandbox_id, "")):
                return True
        except Exception as exc:
            raise SandboxRecoveryDeferredError(sandbox_id, f"could not confirm Docker absence: {exc}", retry_action="teardown") from exc
        raise SandboxRecoveryDeferredError(sandbox_id, "cannot identify the original Docker cleanup target", retry_action="teardown")

    def _destroy_docker_target(self, target: DockerTeardownTarget, *, force: bool = False) -> bool:
        """Retire one immutable generation under the same admission and ownership fences as destroy."""
        sid = target.sandbox_id
        if not self._reserve_local_teardown(sid, lambda: True):
            return False
        backend = cast(LocalContainerBackend, self._backend)
        try:
            store = self._quarantine_store()
            with self._lock:
                info = self._tracked_docker_info(sid)
                client = self._sandboxes.get(sid)
            saved = next((item for item in self._pending_docker_teardowns(sid) if item.container_id == target.container_id), None)
            target = saved or target
            matches = info is not None and info.container_id == target.container_id
            if not matches and backend.teardown_complete(target):
                # A delayed retry can arrive during an execution on B. Retire A's
                # record and port without claiming B's logical lease or touching its client.
                backend.retire_replaced_instance(SandboxInfo(sid, "", container_id=target.container_id))
                store.retire_teardown(target)
                return True
            if info is not None and not matches:
                raise SandboxRecoveryDeferredError(sid, "a different Docker container is tracked and the old cleanup is incomplete", retry_action="teardown")
            if not matches and saved is None:
                raise SandboxRecoveryDeferredError(sid, "no tracked container or saved teardown matches the requested physical ID", retry_action="teardown")
            reservation = contextlib.nullcontext(True) if force else get_sandbox_lease_manager(self).reserve_idle_teardown(sid)
            with reservation as reserved:
                if not reserved:
                    return False
                admission = client.reserve_for_teardown() if client is not None else contextlib.nullcontext(True)
                with admission as drained:
                    if not drained:
                        return False
                    if saved is None:
                        # Keep normal ownership if the journal write fails: the
                        # direct client stays tracked and can still have borrowers.
                        if not self._claim_ownership(sid):
                            return False
                        target = store.save_teardown(target)
                    if matches:
                        self._detach_docker_client(info)
                    if not self._claim_ownership(sid, for_destroy=True):
                        return False
                    with self._held_teardown_lease(sid):
                        if not target.resources_captured:
                            target = store.save_teardown(backend.capture_docker_resources(target))
                        backend.destroy_generation(target)
                        store.retire_teardown(target)
                        with self._lock:
                            getattr(self, "_cleanup_retry_ids", set()).discard(sid)
                        return True
        except SandboxRecoveryDeferredError:
            raise
        except Exception as exc:
            raise SandboxRecoveryDeferredError(sid, f"could not complete teardown of Docker container {target.container_id}: {exc}", retry_action="teardown") from exc
        finally:
            self._finish_local_teardown(sid)

    def _destroy_tracked(self, sandbox_id: str, *, still_reapable: Callable[[], bool], force: bool = False, ref: SandboxInstanceRef | None = None) -> bool:
        """``destroy()`` with a caller-supplied "is this still reapable" gate.

        Callers that decided to destroy *earlier* (the idle checker) pass their
        own predicate so the decision is re-validated in the same critical
        section that reserves the teardown. ``destroy()`` itself passes a
        constant: an explicit destroy is a decision made now.
        """
        reservation = contextlib.nullcontext(True) if force else get_sandbox_lease_manager(self).reserve_idle_teardown(ref or sandbox_id)
        with reservation as reserved:
            if not reserved:
                logger.info("Deferring destroy of sandbox %s: an execution holder or another teardown is still active", sandbox_id)
                return False
            if not self._reserve_local_teardown(sandbox_id, still_reapable):
                logger.info("Skipping destroy of sandbox %s: re-acquired by this instance or already being torn down", sandbox_id)
                return False
            try:
                return self._destroy_reserved(sandbox_id)
            finally:
                self._finish_local_teardown(sandbox_id)

    def _destroy_reserved(self, sandbox_id: str) -> bool:
        with self._lock:
            sandbox = self._sandboxes.get(sandbox_id)
            info = self._sandbox_infos.get(sandbox_id)
            if info is None and (warm := self._warm_pool.get(sandbox_id)) is not None:
                info = warm[0]
            pending_failure = info is not None and info.pending_recovery is not None
        if pending_failure:
            self._retire_failed_runtime(info, destroy_ready=True)
            return True
        store = self._quarantine_store()
        with self._lock:
            retry_cleanup = sandbox_id in getattr(self, "_cleanup_retry_ids", set())
        retry_cleanup = retry_cleanup or (info is None and store.contains(SandboxInfo(sandbox_id, "")))
        if getattr(sandbox, "has_pending_session_creates", False) is True or getattr(sandbox, "requires_container_recycle", False) is True or (retry_cleanup and info is not None):
            if info is None:
                raise RuntimeError(f"Cannot quarantine sandbox {sandbox_id} without its runtime metadata")
            # All destroy paths must persist before claiming/untracking. If
            # storage fails, retain the dirty client and its renewal lease so
            # a later idle/shutdown/explicit destroy retries this same fence.
            info.requires_replacement = True
            store.mark(info)

        # Keep both the local reservation and ownership fence through the stop.
        # A failed stop must preserve a generation-bound cleanup target before
        # losing its in-process metadata, or a second destroy falsely succeeds.
        if not self._claim_ownership(sandbox_id, for_destroy=True):
            logger.warning("Refusing to destroy sandbox %s: owned by another instance", sandbox_id)
            return False

        if retry_cleanup:
            # A previous failed stop may have lost its endpoint or been replaced
            # under the same logical ID. Use the existing authoritative probes.
            with self._held_teardown_lease(sandbox_id):
                if info is not None:
                    self._remove_tracked_sandbox(sandbox_id, expected_info=info)
                if sandbox is not None:
                    try:
                        sandbox.close()
                    except Exception as e:
                        logger.warning(f"Error closing sandbox {sandbox_id} during destroy: {e}")
                return self._complete_quarantined_teardown(sandbox_id, store, retire_replaced=False)

        if info:
            # The marker must outlast the stop, not the TTL it was written with,
            # and the heartbeat releases it on exit — on both outcomes. On a
            # failed stop the container is probably still up, so a marker left
            # behind would refuse its own thread's `take()` until the TTL lapses;
            # the error still propagates out of the `with` (`shutdown()` logs per
            # sandbox off it), it is just no longer this method's job to release.
            with self._held_teardown_lease(sandbox_id):
                try:
                    self._backend.destroy(info)
                except Exception:
                    self._remember_failed_teardown(sandbox_id, info)
                    self._remove_tracked_sandbox(sandbox_id, expected_info=info)
                    if sandbox is not None:
                        try:
                            sandbox.close()
                        except Exception as e:
                            logger.warning(f"Error closing sandbox {sandbox_id} after failed destroy: {e}")
                        sandbox = None
                    raise
                # A stale completion must not remove a replacement generation.
                self._remove_tracked_sandbox(sandbox_id, expected_info=info)
            logger.info(f"Destroyed sandbox {sandbox_id}")
        else:
            self._remove_tracked_sandbox(sandbox_id)
            # No container to stop, so no teardown lease was held: clear the
            # marker the claim above wrote, so an untracked id cannot leave a
            # lease stuck in `del:`.
            self._release_ownership(sandbox_id)
        if sandbox is not None:
            try:
                sandbox.close()
            except Exception as e:
                logger.warning(f"Error closing sandbox {sandbox_id} during destroy: {e}")
        return True

    def reset(self) -> None:
        """Release process-local acquire workers when this instance is detached."""
        discard_sandbox_lease_manager(self)
        self._acquire_serializer.close()
        self._acquire_worker_executor.shutdown(wait=False, cancel_futures=True)

    def shutdown(self) -> None:
        """Shutdown all sandboxes. Thread-safe and idempotent."""
        with self._lock:
            # Closed under the lock that guards every active/warm commit, so no
            # acquire can install a sandbox after the snapshot below.
            self._admission_closed = True
            if self._shutdown_called:
                return
            self._shutdown_called = True

        try:
            self._stop_idle_checker()
            # Stop renewing before detaching tracked ownership: the destroy paths
            # claim ownership themselves, and a renewal racing teardown can
            # re-publish leases we are about to drop. A bounded join timeout must
            # fail closed so a retry still owns every active and warm entry.
            self._stop_lease_renewal()
            if self._uses_docker:
                self._shutdown_docker_sandboxes()
            else:
                self._shutdown_tracked_sandboxes()
        except Exception:
            with self._lock:
                self._shutdown_called = False
            raise

        try:
            self._ownership.close()
        except Exception as e:
            logger.warning(f"Error closing sandbox ownership store during shutdown: {e}")

        discard_sandbox_lease_manager(self)
        self._acquire_serializer.close()
        self._acquire_worker_executor.shutdown(wait=False, cancel_futures=True)

    def _shutdown_docker_sandboxes(self) -> None:
        # Snapshot once. A retry must never rediscover the runtime by sandbox ID.
        if getattr(self, "_docker_shutdown_targets", None) is None:
            pending = self._quarantine_store().pending_teardowns()
            targets = {(target.sandbox_id, target.container_id) for target in pending}
            with self._lock:
                for sid in set(self._sandboxes) | set(self._warm_pool):
                    info = self._tracked_docker_info(sid)
                    targets.add((sid, info.container_id if info else None))
                covered = {sid for sid, _ in targets}
                targets.update((sid, None) for sid in getattr(self, "_cleanup_retry_ids", set()) - covered)
                self._docker_shutdown_targets = targets
        for sid, cid in list(self._docker_shutdown_targets):
            try:
                if cid is None:
                    with self._lock:
                        info = self._tracked_docker_info(sid)
                    done = self._confirm_untracked_docker_absence(sid, info)
                else:
                    done = self._destroy_docker_target(DockerTeardownTarget(sid, cid), force=True)
                if not done:
                    # A known peer owns its own shutdown. Its generation's durable
                    # teardown intent stays available to that owner.
                    owner = self._ownership.owner(sid)
                    if owner is None or owner == self._owner_id:
                        continue
                    with self._lock:
                        if sid in self._local_teardown or sid in self._acquire_inflight:
                            continue
                        info = self._tracked_docker_info(sid)
                        client = self._sandboxes.get(sid)
                        if info is not None and info.container_id == cid and client is not None and not client.try_seal_for_recovery():
                            continue
                    if info is not None and info.container_id == cid:
                        self._detach_docker_client(info)
                self._docker_shutdown_targets.discard((sid, cid))
            except Exception as exc:
                logger.error("Failed to destroy Docker sandbox %s (%s) during shutdown: %s", sid, cid, exc)
        if self._docker_shutdown_targets:
            raise RuntimeError(f"Failed to destroy {len(self._docker_shutdown_targets)} Docker sandbox(es) during AIO shutdown; retry shutdown")

    def _shutdown_tracked_sandboxes(self) -> None:
        # Do not detach tracked sandboxes before both maintenance workers are
        # known stopped. If either bounded join fails, a retry must still own
        # every active and warm entry.
        with self._lock:
            pending = getattr(self, "_cleanup_retry_ids", set())
            sandbox_ids = list(set(self._sandboxes) | pending)
            warm_items = [(sid, item) for sid, item in self._warm_pool.items() if sid not in pending]

        logger.info(f"Shutting down {len(sandbox_ids)} active + {len(warm_items)} warm-pool sandbox(es)")

        failed: set[str] = set()
        for sandbox_id in sandbox_ids:
            try:
                # Shutdown has stopped the maintenance workers and closes the
                # entire provider. Retries must also clean unfinished executions
                # whose client was already detached after a failed stop.
                destroyed = self._destroy_tracked(sandbox_id, still_reapable=lambda: True, force=True)
                if not destroyed:
                    failed.add(sandbox_id)
            except Exception as e:
                failed.add(sandbox_id)
                logger.error(f"Failed to destroy sandbox {sandbox_id} during shutdown: {e}")

        for sandbox_id, (info, _) in warm_items:
            # The helper removes successful entries under its reservation and
            # preserves failed ones in tracking or quarantine for the next attempt.
            try:
                destroyed = self._destroy_warm_entry(sandbox_id, info, reason="shutdown", still_reapable=lambda sid=sandbox_id, expected=info: self._warm_pool.get(sid, (None,))[0] is expected)
            except Exception as e:
                logger.error(f"Failed to destroy warm-pool sandbox {sandbox_id} during shutdown: {e}")
                destroyed = False
            if not destroyed:
                failed.add(sandbox_id)

        # A known peer owns its own cleanup. Unknown ownership or a failed stop
        # must retain the record, manager and backend for an explicit retry.
        for sandbox_id in list(failed):
            epoch = self._acquire_epoch_of(sandbox_id)
            try:
                owner = self._ownership.owner(sandbox_id)
            except OwnershipBackendError:
                continue
            if owner is not None and owner != self._owner_id:
                self._forget_lost_sandbox(sandbox_id, expected_epoch=epoch)
                with self._lock:
                    if sandbox_id not in self._sandboxes and sandbox_id not in self._warm_pool:
                        failed.remove(sandbox_id)
                        getattr(self, "_cleanup_retry_ids", set()).discard(sandbox_id)

        if failed:
            with self._lock:
                self._cleanup_retry_ids = getattr(self, "_cleanup_retry_ids", set()) | failed
            raise RuntimeError(f"Failed to destroy {len(failed)} sandbox(es) during AIO shutdown; retry shutdown")
