"""``RenderSandboxProvider`` — DeerFlow :class:`SandboxProvider` backed by Render.

Runs each DeerFlow sandbox as a `Render sandbox <https://render.com/docs/sandboxes>`_,
an isolated VM created from Render's base image (or an image imported into the
sandbox group). The provider creates one per ``(user, thread)`` and reuses it
within the process, parking released sandboxes in a warm pool (shared
:class:`WarmPoolLifecycleMixin` machinery) for fast reclaim.

The lifecycle (warm pool, termination ownership, shutdown fencing) follows
``community/tenki``; only the SDK calls differ.

Config is read off :class:`SandboxConfig` (``extra="allow"``), so Render keys may
appear under ``sandbox:`` in ``config.yaml`` — see this package's ``__init__``
docstring for the full set.

The Render SDK is imported lazily (``_import_client``) so the harness — and every
other provider — installs without ``render``.
"""

from __future__ import annotations

import atexit
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any

from deerflow.config import get_app_config
from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.sandbox.acquire_serialization import AcquireSerializer
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.sandbox import Sandbox, _validate_extra_env
from deerflow.sandbox.sandbox_provider import SandboxProvider

from ..warm_pool_lifecycle import WarmPoolLifecycleMixin
from .sandbox import RenderSandbox

if TYPE_CHECKING:
    from render.sandbox.client_sync import SyncSandboxClient

logger = logging.getLogger(__name__)

_SANDBOX_NAME_PREFIX = "deer-flow-"
# Render ends a sandbox at its lifetime (24 hours by default). DeerFlow owns the
# lifecycle — the warm pool's idle_timeout terminates unused sandboxes — so the
# lifetime is only a backstop for sandboxes a crashed Gateway left behind.
# Override with sandbox.max_duration (seconds); 0 uses Render's default.
DEFAULT_MAX_DURATION = 4 * 60 * 60
# How long to wait for a new sandbox to reach running.
_READY_TIMEOUT = 120.0
# Bootstrap holds the per-scope acquire lock, so bound it.
_BOOTSTRAP_TIMEOUT = 30.0
_BOOTSTRAP_SCRIPT = f"mkdir -p {VIRTUAL_PATH_PREFIX}/workspace {VIRTUAL_PATH_PREFIX}/uploads {VIRTUAL_PATH_PREFIX}/outputs && echo BOOTSTRAP_OK"


def _import_client() -> type[Any]:
    """Import the Render SDK's ``Render`` class lazily."""
    try:
        from render import Render
    except ImportError as e:  # pragma: no cover - depends on the optional dependency
        raise ImportError("RenderSandboxProvider requires the optional 'render' dependency. Install it with: pip install 'deerflow-harness[render]' or pip install render.") from e
    return Render


class _ShutdownIncompleteError(RuntimeError):
    """Cleanup still owns acquisitions or remote terminations that need retry."""


class RenderSandboxProvider(WarmPoolLifecycleMixin[RenderSandbox], SandboxProvider):
    """Run each DeerFlow sandbox as a Render sandbox."""

    uses_thread_data_mounts = False
    needs_upload_permission_adjustment = True
    _idle_checker_thread_name = "render-sandbox-idle-reaper"

    @staticmethod
    def _sandbox_id(thread_id: str, user_id: str) -> str:
        """Deterministic sandbox ID from user/thread scope.

        Includes user_id so a sandbox created for one user's bucket cannot be
        reclaimed by another user's thread with the same thread_id. The warm
        pool is keyed by this id alone (``_reclaim_warm_pool`` looks it up
        directly, with no full-seed fallback), so on a hosted multi-tenant
        gateway a hash collision would let one user reclaim another's parked
        sandbox. 64 bits, like community/e2b_sandbox, keeps that negligible.
        """
        return derive_sandbox_scope_token(user_id=user_id, thread_id=thread_id)

    # ── Provider lifecycle ───────────────────────────────────────────────

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sandboxes: dict[str, RenderSandbox] = {}
        self._thread_sandboxes: dict[tuple[str, str], str] = {}
        self._warm_pool: dict[str, tuple[RenderSandbox, float]] = {}
        self._acquire_serializer: AcquireSerializer[str] = AcquireSerializer(thread_name_prefix="render-sandbox-acquire-wait")
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread: threading.Thread | None = None
        self._shutdown_called = False
        self._shutdown_complete = False
        self._shutdown_lock = threading.Lock()
        self._accepting = True
        self._acquires = 0
        # Object identity matters: a replacement can have the same logical id
        # while an older remote generation still needs termination.
        self._pending_closes: dict[int, RenderSandbox] = {}
        self._closing: set[int] = set()
        self._client: SyncSandboxClient | None = None
        self._config = self._load_config()
        atexit.register(self._shutdown_at_exit)
        self._start_idle_checker()

    def _load_config(self) -> dict[str, Any]:
        sandbox_config = get_app_config().sandbox

        def _opt(name: str, default: Any = None) -> Any:
            return getattr(sandbox_config, name, default)

        replicas = _opt("replicas")
        idle_timeout = _opt("idle_timeout")
        max_duration = _opt("max_duration")
        environment = {str(k): str(v) for k, v in dict(_opt("environment") or {}).items()}
        # Fail fast on a misconfigured key: this static env is exported before
        # every command and would otherwise only fail at exec time.
        _validate_extra_env(environment)
        return {
            "api_key": _opt("api_key"),  # None → SDK reads RENDER_API_KEY
            "workspace_id": _opt("workspace_id"),  # None → SDK reads RENDER_WORKSPACE_ID
            "base_url": _opt("base_url"),
            "plan": _opt("plan"),  # None → Render default (1c-2g)
            "image": _opt("image"),  # None → Render base image
            "sandbox_group_id": _opt("sandbox_group_id"),  # None → workspace default group
            "network_policy": _opt("network_policy"),  # None → workspace default policy
            "max_duration": int(max_duration if max_duration is not None else DEFAULT_MAX_DURATION),
            "environment": environment,
            "replicas": replicas if replicas is not None else self.DEFAULT_REPLICAS,
            "idle_timeout": idle_timeout if idle_timeout is not None else self.DEFAULT_IDLE_TIMEOUT,
        }

    def _get_client(self) -> SyncSandboxClient:
        with self._lock:
            if self._client is not None:
                return self._client
        render_cls = _import_client()
        kwargs: dict[str, Any] = {"token": self._config["api_key"], "owner_id": self._config["workspace_id"]}
        if self._config["base_url"]:
            kwargs["base_url"] = self._config["base_url"]
        client = render_cls(**kwargs).sandboxes
        with self._lock:
            if self._client is None:
                self._client = client
            return self._client

    @staticmethod
    def _thread_key(thread_id: str, user_id: str | None) -> tuple[str, str]:
        return (user_id or "", thread_id)

    @classmethod
    def _sandbox_name(cls, sandbox_id: str) -> str:
        return f"{_SANDBOX_NAME_PREFIX}{sandbox_id}"

    def _start_idle_checker(self) -> None:
        """Start idle cleanup when enabled; idle_timeout=0 keeps it disabled."""
        if self._config["idle_timeout"] <= 0:
            return
        super()._start_idle_checker()

    def _active_count_locked(self) -> int:
        return len(self._sandboxes) + len(self._pending_closes)

    def _cleanup_idle_resources(self, idle_timeout: float) -> None:
        self._retry_pending_closes()
        super()._cleanup_idle_resources(idle_timeout)

    def _destroy_warm_entry(self, sandbox_id: str, entry: RenderSandbox, *, reason: str) -> None:
        self._close_quietly(entry, context=f"warm pool, reason={reason}")

    def _invalidate_sandbox(self, sandbox_id: str, reason: str, *, expected_sandbox: RenderSandbox | None = None) -> None:
        """Destroy and deregister a sandbox after a terminal command-path failure."""
        to_close: RenderSandbox | None = None
        with self._lock:
            active = self._sandboxes.get(sandbox_id)
            warm_entry = self._warm_pool.get(sandbox_id)
            current = active or (warm_entry[0] if warm_entry is not None else None)
            if expected_sandbox is not None and current is not expected_sandbox:
                # Operations already in flight can fail after another failure
                # has removed their adapter and acquire rebuilt this scope.
                # The logical id is stable; only the originating adapter owns
                # the right to invalidate this active or warm generation.
                logger.debug("Ignoring late terminal failure from replaced Render sandbox %s: %s", sandbox_id, reason)
                return
            active = self._sandboxes.pop(sandbox_id, None)
            warm_entry = self._warm_pool.pop(sandbox_id, None)
            for key in [k for k, sid in self._thread_sandboxes.items() if sid == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
            to_close = active or (warm_entry[0] if warm_entry is not None else None)
            if to_close is not None:
                # Transfer ownership atomically with deregistration. Shutdown
                # must see this handle even before its close worker starts.
                self._pending_closes[id(to_close)] = to_close

        if to_close is None:
            logger.warning("Render sandbox %s failed terminally but was not tracked: %s", sandbox_id, reason)
            return
        logger.warning("Invalidating Render sandbox %s after terminal failure: %s", sandbox_id, reason)
        self._close_quietly(to_close, context="terminal failure")

    # ── Acquire / release ────────────────────────────────────────────────

    @contextmanager
    def _acquiring(self) -> Iterator[None]:
        with self._lock:
            if not self._accepting:
                raise RuntimeError("Render sandbox provider is retired or shutting down")
            self._acquires += 1
        try:
            yield
        finally:
            with self._lock:
                self._acquires -= 1

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        with self._acquiring():
            if thread_id is None:
                sandbox_id = str(uuid.uuid4())[:8]
                sandbox = self._create_sandbox(sandbox_id)
                return self._publish_sandbox(sandbox)

            key = self._thread_key(thread_id, user_id)
            sandbox_id = self._sandbox_id(thread_id, user_id or "")
            with self._acquire_serializer.hold(sandbox_id):
                return self._acquire_scope_locked(key, sandbox_id)

    def _publish_sandbox(self, sandbox: RenderSandbox, key: tuple[str, str] | None = None) -> str:
        with self._lock:
            if self._accepting:
                self._sandboxes[sandbox.id] = sandbox
                if key is not None:
                    self._thread_sandboxes[key] = sandbox.id
                return sandbox.id
        # The synchronous SDK worker owns its handle through this cleanup even
        # when the async caller abandoned its await while create was running.
        self._close_quietly(sandbox, context="acquired after provider retirement")
        raise RuntimeError("Render sandbox provider retired or shut down during acquire")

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

    def _acquire_scope_locked(self, key: tuple[str, str], sandbox_id: str) -> str:
        with self._lock:
            if not self._accepting:
                raise RuntimeError("Render sandbox provider is retired or shutting down")
            existing = self._thread_sandboxes.get(key)
            if existing is not None and existing in self._sandboxes:
                return existing

        reclaimed = self._reclaim_warm_pool(sandbox_id)
        if reclaimed is not None:
            with self._lock:
                if not self._accepting:
                    raise RuntimeError("Render sandbox provider retired or shut down during acquire")
                self._thread_sandboxes[key] = reclaimed
            return reclaimed

        sandbox = self._create_sandbox(sandbox_id)
        return self._publish_sandbox(sandbox, key)

    def _create_sandbox(self, sandbox_id: str) -> RenderSandbox:
        # Enforce replica soft cap: evict the oldest warm sandbox if active + warm
        # are at capacity.
        replicas, total = self._replica_count()
        if total >= replicas:
            evicted = self._evict_oldest_warm()
            self._log_replicas_soft_cap(replicas, sandbox_id, evicted)

        client = self._get_client()
        create_kwargs: dict[str, Any] = {
            "name": self._sandbox_name(sandbox_id),
            # Wait for readiness below instead of inside create(), so this
            # provider holds the new sandbox's ID before anything can fail and
            # can terminate it on a readiness failure.
            "wait": False,
        }
        # 0 leaves the lifetime to Render's default instead of sending 0.
        if self._config["max_duration"] > 0:
            create_kwargs["timeout_seconds"] = self._config["max_duration"]
        for key in ("plan", "image", "sandbox_group_id", "network_policy"):
            if self._config[key] is not None:
                create_kwargs[key] = self._config[key]
        if self._config["environment"]:
            create_kwargs["env"] = self._config["environment"]

        remote = client.create(**create_kwargs)
        sandbox = RenderSandbox(
            sandbox_id,
            client,
            remote.id,
            default_env=self._config["environment"],
            on_terminal_failure=lambda failed_id, reason: self._invalidate_sandbox(failed_id, reason, expected_sandbox=sandbox),
        )
        try:
            client.wait_until_running(remote.id, timeout_seconds=_READY_TIMEOUT)
        except Exception:
            self._close_quietly(sandbox, context="readiness failure")
            raise

        # Create DeerFlow's directory layout. Best-effort: copy_to creates
        # missing parents, so file writes still work if this fails.
        try:
            result = sandbox._sh(_BOOTSTRAP_SCRIPT, timeout=_BOOTSTRAP_TIMEOUT)
            if result.exit_code not in (0, None) or "BOOTSTRAP_OK" not in result.stdout_text:
                logger.warning("Render sandbox bootstrap for %s exited code=%s stderr=%s", sandbox_id, result.exit_code, result.stderr_text.strip())
        except Exception as e:
            logger.warning("Render sandbox bootstrap for %s raised: %s", sandbox_id, e)
        logger.info("Created Render sandbox %s (%s, name=%s)", sandbox_id, remote.id, self._sandbox_name(sandbox_id))
        return sandbox

    def _close_quietly(self, sandbox: RenderSandbox, *, context: str) -> None:
        """Own termination until accepted, retaining failures for a later sweep."""
        token = id(sandbox)
        with self._lock:
            self._pending_closes[token] = sandbox
            if token in self._closing:
                return
            self._closing.add(token)
        closed = False
        try:
            sandbox.close()
        except Exception as e:
            logger.warning("Error closing Render sandbox %s (%s): %s", sandbox.id, context, e)
        else:
            closed = True
        finally:
            with self._lock:
                if closed:
                    self._pending_closes.pop(token, None)
                self._closing.discard(token)

    def _retry_pending_closes(self) -> None:
        with self._lock:
            pending = list(self._pending_closes.values())
        for sandbox in pending:
            self._close_quietly(sandbox, context="retry termination")

    def get(self, sandbox_id: str) -> Sandbox | None:
        with self._lock:
            return self._sandboxes.get(sandbox_id)

    def release(self, sandbox_id: str) -> None:
        """Release a sandbox into the warm pool — the sandbox stays running.

        The sandbox moves from ``_sandboxes`` to ``_warm_pool`` and its
        ``_thread_sandboxes`` entries are cleared. It is NOT terminated unless
        shutdown has already begun.
        """
        close_sandbox: RenderSandbox | None = None
        with self._lock:
            sandbox = self._sandboxes.pop(sandbox_id, None)
            for key in [k for k, sid in self._thread_sandboxes.items() if sid == sandbox_id]:
                self._thread_sandboxes.pop(key, None)
            if sandbox is None:
                return
            if self._shutdown_called:
                close_sandbox = sandbox
                self._pending_closes[id(sandbox)] = sandbox
            else:
                self._warm_pool[sandbox_id] = (sandbox, time.monotonic())

        if close_sandbox is not None:
            self._close_quietly(close_sandbox, context="released during shutdown")
            logger.info("Requested termination of released Render sandbox %s because shutdown is in progress", sandbox_id)
        else:
            logger.info("Released Render sandbox %s to warm pool (sandbox still running)", sandbox_id)

    def _reclaim_warm_pool(self, sandbox_id: str) -> str | None:
        """Reclaim a warm-pool sandbox by id after a liveness health check.

        Returns sandbox_id on success, None if not present or the health check
        fails (the dead entry is destroyed).
        """
        with self._lock:
            if sandbox_id not in self._warm_pool:
                return None
            sandbox, _ = self._warm_pool[sandbox_id]

        try:
            result = sandbox.execute_command("echo ok", timeout=10)
            # Login-shell profiles can add stdout/stderr around the probe marker.
            # Keep rejecting adapter failure diagnostics even if "ok" was printed.
            lines = result.splitlines()
            healthy = "ok" in lines and not any(line.startswith(("Error:", "Exit Code:")) for line in lines)
            if not healthy:
                logger.warning("Render warm-pool sandbox %s health check failed: %s", sandbox_id, result)
        except Exception as e:
            logger.warning("Render warm-pool sandbox %s health check error: %s", sandbox_id, e)
            healthy = False

        if not healthy:
            with self._lock:
                warm_entry = self._warm_pool.pop(sandbox_id, None)
            if warm_entry is not None:
                self._destroy_warm_entry(sandbox_id, warm_entry[0], reason="health_check_failed")
            return None

        with self._lock:
            warm_entry = self._warm_pool.pop(sandbox_id, None)
            if warm_entry is None:
                return None  # Raced with another thread
            admitted = self._accepting
            if admitted:
                self._sandboxes[sandbox_id] = warm_entry[0]

        if not admitted:
            self._close_quietly(warm_entry[0], context="reclaimed after provider retirement")
            raise RuntimeError("Render sandbox provider retired or shut down during acquire")

        logger.info("Reclaimed warm-pool Render sandbox %s", sandbox_id)
        return sandbox_id

    def reset(self) -> None:
        """Park tracked sandboxes into this instance's warm pool for later cleanup.

        ``reset_sandbox_provider()`` drops the singleton and calls this so config
        changes take effect on the next construction. Teardown belongs to
        ``shutdown()``; reset leaves running sandboxes alive but visible to this
        instance's idle reaper and atexit shutdown instead of orphaning them.
        """
        with self._lock:
            self._accepting = False
            now = time.monotonic()
            for sandbox_id, sandbox in self._sandboxes.items():
                self._warm_pool.setdefault(sandbox_id, (sandbox, now))
            self._sandboxes.clear()
            self._thread_sandboxes.clear()
            self._acquire_serializer.close()

    def _shutdown_at_exit(self) -> None:
        try:
            self.shutdown()
        except _ShutdownIncompleteError as e:
            logger.warning("%s", e)

    def shutdown(self) -> None:
        # Shutdown retries cleanup but never reopens admission. An SDK call
        # cannot be forcibly cancelled: its worker retains ownership and closes
        # a late handle. Report unfinished work instead of pretending to drain
        # it or blocking shutdown on an unbounded remote call.
        with self._shutdown_lock:
            with self._lock:
                if self._shutdown_complete:
                    return
                self._shutdown_called = True
                self._accepting = False
            self._acquire_serializer.close()
            self._stop_idle_checker()
            with self._lock:
                active = list(self._sandboxes.values())
                warm = [sandbox for sandbox, _ in self._warm_pool.values()]
                self._sandboxes.clear()
                self._warm_pool.clear()
                self._thread_sandboxes.clear()
                previous_pending = list(self._pending_closes.values())
            for sandbox in {id(box): box for box in active + warm + previous_pending}.values():
                self._close_quietly(sandbox, context="shutdown")
            with self._lock:
                if self._acquires or self._pending_closes:
                    raise _ShutdownIncompleteError(f"Render sandbox shutdown incomplete: {self._acquires} acquires and {len(self._pending_closes)} terminations pending; retry shutdown")
                self._shutdown_complete = True
