"""``BoxliteProvider`` — DeerFlow :class:`SandboxProvider` backed by BoxLite.

Integrates `BoxLite <https://github.com/boxlite-ai/boxlite>`_ — a daemonless,
OCI-native micro-VM runtime — as a DeerFlow sandbox backend. See
https://github.com/bytedance/deer-flow/issues/3936.

Config is read off :class:`SandboxConfig` (``extra="allow"``), so BoxLite keys
may appear under ``sandbox:`` in ``config.yaml`` even though they are not declared
on the model — see this package's ``__init__`` docstring for the full set. The
provider creates one micro-VM per ``(user, thread)`` and reuses it within the
process.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import threading
import time
import uuid
from collections.abc import Awaitable
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar

from deerflow.config import get_app_config
from deerflow.config.paths import VIRTUAL_PATH_PREFIX
from deerflow.constants import DEFAULT_SKILLS_CONTAINER_PATH
from deerflow.sandbox.acquire_serialization import AcquireSerializer
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.sandbox import Sandbox
from deerflow.sandbox.sandbox_provider import SandboxProvider
from deerflow.sandbox.warm_pool import WarmPoolLifecycleMixin

from .box import BoxliteBox

if TYPE_CHECKING:
    from boxlite import ExecResult, SimpleBox

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_IMAGE = "python:3.12-slim"
_BOX_NAME_PREFIX = "deer-flow-boxlite-"
_NO_ACTIVE_IDENTITY = object()
# DeerFlow's virtual prefixes, materialised on the box rootfs at start so the
# Sandbox file APIs (which address /mnt/user-data/...) resolve natively.
_VIRTUAL_DIRS = (
    f"{VIRTUAL_PATH_PREFIX}/workspace",
    f"{VIRTUAL_PATH_PREFIX}/uploads",
    f"{VIRTUAL_PATH_PREFIX}/outputs",
    DEFAULT_SKILLS_CONTAINER_PATH,
)


class _BoxliteLoopShutdownTimeout(RuntimeError):
    """The private BoxLite event-loop thread outlived its shutdown join."""


class SandboxIdentityCollisionError(RuntimeError):
    """A deterministic ID is already tracked for a different user/thread."""

    def __init__(
        self,
        sandbox_id: str,
        stored_key: tuple[str, str] | None,
        requested_key: tuple[str, str],
    ) -> None:
        super().__init__(f"Sandbox ID collision for {sandbox_id}: active box belongs to {stored_key!r}, not {requested_key!r}")


def _import_simplebox() -> type[SimpleBox]:
    """Import BoxLite's async ``SimpleBox`` lazily.

    Kept out of module import so the harness (and every other provider) installs
    without BoxLite; the dependency is only needed once this provider is selected.
    """
    try:
        from boxlite import SimpleBox
    except ImportError as e:  # pragma: no cover - depends on the optional dependency
        raise ImportError("BoxliteProvider requires the optional 'boxlite' dependency. Install it with: pip install 'deerflow-harness[boxlite]' or pip install boxlite.") from e
    return SimpleBox


def _import_boxlite_runtime():
    """Import BoxLite's async runtime lazily for startup reconciliation."""
    try:
        from boxlite import Boxlite
    except ImportError as e:  # pragma: no cover - depends on the optional dependency
        raise ImportError("BoxliteProvider requires the optional 'boxlite' dependency. Install it with: pip install 'deerflow-harness[boxlite]' or pip install boxlite.") from e
    return Boxlite


class _EventLoopThread:
    """A private asyncio event loop running on a dedicated daemon thread.

    BoxLite is async-native and its box handles are loop-affine, while DeerFlow's
    ``Sandbox`` contract is synchronous and may be invoked from arbitrary
    ``asyncio.to_thread`` workers. Owning one loop here and marshalling every
    coroutine onto it via ``run_coroutine_threadsafe`` gives a stable, thread-safe
    bridge without BoxLite's greenlet sync facade (which refuses to run inside an
    async context and is thread-affine).
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run_forever, name="boxlite-loop", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def _run_forever(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.call_soon(self._ready.set)
        self._loop.run_forever()

    def run(self, coro: Awaitable[T], *, timeout: float | None = None) -> T:
        if self._loop is None:
            raise RuntimeError("BoxLite event loop is not ready")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout)
        except TimeoutError:
            # If the bridge wait itself timed out, stop the loop-affine
            # operation instead of letting it keep mutating the sandbox after
            # the synchronous caller has already observed a timeout. A
            # coroutine that completed by raising its own TimeoutError is
            # already done and must not be reclassified here.
            if not future.done():
                future.cancel()
            raise

    def close(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(loop.stop)
        wake = getattr(loop, "_write_to_self", None)
        if wake is not None:
            wake()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            raise _BoxliteLoopShutdownTimeout("BoxLite event-loop thread is still running after stop timeout")
        if not loop.is_running():
            loop.close()


class _AsyncBoxAdapter:
    """Expose SimpleBox command results for an existing async Box without creating a VM."""

    def __init__(self, box: Any) -> None:
        self._box = box

    async def exec(
        self,
        cmd: str,
        *args: str,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: float | None = None,
        cwd: str | None = None,
    ) -> ExecResult:
        from boxlite import ExecResult

        execution = await self._box.exec(
            cmd,
            list(args) or None,
            list(env.items()) if env else None,
            user=user,
            timeout_secs=timeout,
            cwd=cwd,
        )

        async def collect(stream_name: str) -> str:
            chunks: list[str] = []
            try:
                stream = getattr(execution, stream_name)()
                if stream is not None:
                    async for chunk in stream:
                        chunks.append(chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk)
            except Exception:
                logger.exception("Failed to collect recovered BoxLite %s", stream_name)
            return "".join(chunks)

        # Like SimpleBox.exec, drain both streams before waiting, retaining partial output on stream errors.
        stdout, stderr = await asyncio.gather(collect("stdout"), collect("stderr"))
        error_message = None
        try:
            result = await execution.wait()
            exit_code = result.exit_code
            error_message = result.error_message
        except Exception:
            logger.exception("Failed to wait for recovered BoxLite execution")
            exit_code = -1
        return ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr, error_message=error_message)

    async def stop(self) -> None:
        await self._box.stop()


class BoxliteProvider(WarmPoolLifecycleMixin[BoxliteBox], SandboxProvider):
    """Run each DeerFlow sandbox as a BoxLite micro-VM."""

    uses_thread_data_mounts = False
    needs_upload_permission_adjustment = True
    _idle_checker_thread_name = "boxlite-idle-reaper"

    @staticmethod
    def _sandbox_id(thread_id: str, user_id: str) -> str:
        """Deterministic sandbox ID from user/thread scope.

        Includes user_id so a box created for one user's bucket cannot be
        reclaimed by another user's thread with the same thread_id.

        The 8-to-16-character change intentionally causes one cold start during
        a mixed-version rollout. Older 8-character boxes remain in the warm pool
        until the normal orphan cleanup removes them; they are never reused
        under a new 16-character identity.
        """
        return derive_sandbox_scope_token(user_id=user_id, thread_id=thread_id)

    # ── Provider ────────────────────────────────────────────────────────

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._acquire_condition = threading.Condition(self._lock)
        self._pending_acquires = 0
        self._boxes: dict[str, BoxliteBox] = {}
        self._thread_boxes: dict[tuple[str, str], str] = {}
        self._warm_pool: dict[str, tuple[BoxliteBox, float]] = {}
        self._active_box_identity: dict[str, tuple[str, str] | None] = {}
        self._warm_pool_identity: dict[str, tuple[str, str] | None] = {}
        self._skip_health_check_warm_ids: set[str] = set()
        self._acquire_serializer: AcquireSerializer[str] = AcquireSerializer(thread_name_prefix="boxlite-acquire-wait")
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread: threading.Thread | None = None
        self._shutdown_called = False
        self._loop_cleanup_pending = False
        self._config = self._load_config()
        self._loop = _EventLoopThread()
        atexit.register(self.shutdown)
        self._reconcile_orphans()
        self._start_idle_checker()

    def _load_config(self) -> dict[str, Any]:
        sandbox_config = get_app_config().sandbox

        def _opt(name: str, default: Any = None) -> Any:
            return getattr(sandbox_config, name, default)

        # $VARS in config.yaml are already resolved by AppConfig.resolve_env_variables
        # (which raises on a missing var), so the environment dict is used as-is.
        replicas = _opt("replicas")
        idle_timeout = _opt("idle_timeout")
        health_check_skip_seconds = _opt("health_check_skip_seconds")
        return {
            "image": _opt("image") or DEFAULT_IMAGE,
            "memory_mib": _opt("memory_mib"),
            "cpus": _opt("cpus"),
            "environment": dict(_opt("environment") or {}),
            "replicas": replicas if replicas is not None else self.DEFAULT_REPLICAS,
            "idle_timeout": idle_timeout if idle_timeout is not None else self.DEFAULT_IDLE_TIMEOUT,
            "health_check_skip_seconds": float(health_check_skip_seconds if health_check_skip_seconds is not None else 0.0),
        }

    @staticmethod
    def _thread_key(thread_id: str, user_id: str | None) -> tuple[str, str]:
        return (user_id or "", thread_id)

    @staticmethod
    def _box_name(sandbox_id: str) -> str:
        return f"{_BOX_NAME_PREFIX}{sandbox_id}"

    @staticmethod
    def _sandbox_id_from_box_name(name: str | None) -> str | None:
        if not name or not name.startswith(_BOX_NAME_PREFIX):
            return None
        sandbox_id = name[len(_BOX_NAME_PREFIX) :]
        return sandbox_id or None

    def _start_idle_checker(self) -> None:
        """Start idle cleanup when enabled; idle_timeout=0 keeps it disabled."""
        if self._config["idle_timeout"] <= 0:
            return
        super()._start_idle_checker()

    def _active_count_locked(self) -> int:
        """Return active BoxLite box count while ``_lock`` is held."""
        return len(self._boxes)

    def _destroy_warm_entry(self, sandbox_id: str, entry: BoxliteBox, *, reason: str) -> None:
        """Close a removed warm-pool entry and log with context."""
        with self._lock:
            if sandbox_id not in self._warm_pool:
                self._skip_health_check_warm_ids.discard(sandbox_id)
                self._warm_pool_identity.pop(sandbox_id, None)
        try:
            entry.close()
            if reason == "idle_timeout":
                logger.info("Idle reaper destroyed expired warm-pool box %s", sandbox_id)
            elif reason == "replica_enforcement":
                logger.info("Replica enforcement evicted oldest warm-pool box %s", sandbox_id)
            else:
                logger.info("Destroyed warm-pool box %s (reason=%s)", sandbox_id, reason)
        except Exception as e:
            if reason == "idle_timeout":
                logger.warning("Error closing expired BoxLite box %s: %s", sandbox_id, e)
            elif reason == "replica_enforcement":
                logger.warning("Error closing evicted BoxLite box %s: %s", sandbox_id, e)
            else:
                logger.warning("Error closing BoxLite box %s (reason=%s): %s", sandbox_id, reason, e)

    def _wrap_box(self, sandbox_id: str, box: SimpleBox | _AsyncBoxAdapter) -> BoxliteBox:
        """Bind the terminal-failure callback to this adapter instance."""
        wrapped = BoxliteBox(
            sandbox_id,
            box,
            self._loop.run,
            default_env=self._config["environment"],
            on_terminal_failure=lambda failed_id, reason: self._invalidate_box(failed_id, reason, expected_box=wrapped),
        )
        return wrapped

    def _invalidate_box(self, sandbox_id: str, reason: str, *, expected_box: BoxliteBox | None = None) -> None:
        """Destroy and deregister a box after a terminal command-path failure."""
        box_to_close: BoxliteBox | None = None
        with self._lock:
            active_box = self._boxes.get(sandbox_id)
            warm_entry = self._warm_pool.get(sandbox_id)
            current = active_box or (warm_entry[0] if warm_entry is not None else None)
            if expected_box is not None and current is not expected_box:
                # Operations already in flight can fail after another failure
                # has removed their adapter and acquire rebuilt this scope.
                # The logical id is stable; only the originating adapter owns
                # the right to invalidate this active or warm generation.
                logger.debug("Ignoring late terminal failure from replaced BoxLite box %s: %s", sandbox_id, reason)
                return
            active_box = self._boxes.pop(sandbox_id, None)
            warm_entry = self._warm_pool.pop(sandbox_id, None)
            self._active_box_identity.pop(sandbox_id, None)
            self._warm_pool_identity.pop(sandbox_id, None)
            self._skip_health_check_warm_ids.discard(sandbox_id)
            for key in [k for k, sid in self._thread_boxes.items() if sid == sandbox_id]:
                self._thread_boxes.pop(key, None)
            box_to_close = active_box or (warm_entry[0] if warm_entry is not None else None)

        if box_to_close is None:
            logger.warning("BoxLite box %s failed terminally but was not tracked: %s", sandbox_id, reason)
            return

        logger.warning("Invalidating BoxLite box %s after terminal failure: %s", sandbox_id, reason)
        box_to_close.close()

    def _reconcile_orphans(self) -> None:
        """Adopt DeerFlow-owned BoxLite boxes left by a previous provider/process.

        BoxLite boxes are discovered by a DeerFlow-specific name prefix. Adopted
        boxes enter the warm pool so the normal idle reaper can reclaim them.
        """
        try:
            adopted = self._adopt_existing_boxes()
        except ImportError:
            logger.debug("BoxLite is not installed; skipping startup reconciliation")
            return
        except Exception as e:
            logger.warning("Failed to reconcile existing BoxLite boxes: %s", e)
            return

        if adopted:
            logger.info("Startup reconciliation adopted %s BoxLite box(es)", adopted)

    def _adopt_existing_boxes(self) -> int:
        runtime_cls = _import_boxlite_runtime()

        async def adopt() -> int:
            runtime = runtime_cls.default()
            infos = await runtime.list_info()
            adopted = 0
            for info in infos:
                name = getattr(info, "name", None)
                sandbox_id = self._sandbox_id_from_box_name(name)
                if sandbox_id is None:
                    continue
                with self._lock:
                    if sandbox_id in self._boxes or sandbox_id in self._warm_pool:
                        continue
                try:
                    box = await runtime.get(name)
                except Exception as e:
                    logger.warning("Failed to retrieve existing BoxLite box %s: %s", name, e)
                    continue
                if box is None:
                    continue
                wrapped = self._wrap_box(sandbox_id, _AsyncBoxAdapter(box))
                with self._lock:
                    if sandbox_id in self._boxes or sandbox_id in self._warm_pool:
                        continue
                    self._warm_pool[sandbox_id] = (wrapped, time.monotonic())
                    self._warm_pool_identity[sandbox_id] = None
                    adopted += 1
                logger.info("Adopted existing BoxLite box %s (%s) into warm pool", sandbox_id, name)
            return adopted

        return self._loop.run(adopt())

    # ── Acquire / release ────────────────────────────────────────────────

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        with self._acquire_condition:
            if self._shutdown_called:
                raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
            self._pending_acquires += 1

        try:
            if thread_id is None:
                sandbox_id = str(uuid.uuid4())[:8]
                box = self._create_box(sandbox_id)
                with self._lock:
                    shutting_down = self._shutdown_called
                    if not shutting_down:
                        self._boxes[box.id] = box
                        self._active_box_identity[box.id] = None
                if shutting_down:
                    box.close()
                    raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
                return box.id

            key = self._thread_key(thread_id, user_id)
            sandbox_id = self._sandbox_id(thread_id, user_id)
            with self._acquire_serializer.hold(sandbox_id):
                return self._acquire_scope_locked(key, sandbox_id)
        finally:
            with self._acquire_condition:
                self._pending_acquires -= 1
                self._acquire_condition.notify_all()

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
            if self._shutdown_called:
                raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
            existing = self._thread_boxes.get(key)
            if existing is not None and existing in self._boxes:
                return existing
            if sandbox_id in self._boxes:
                owner = self._active_box_identity.get(sandbox_id)
                if owner != key:
                    raise SandboxIdentityCollisionError(
                        sandbox_id,
                        owner,
                        key,
                    )
                self._thread_boxes[key] = sandbox_id
                return sandbox_id

        reclaimed = self._reclaim_warm_pool(sandbox_id, key)
        if reclaimed is not None:
            with self._lock:
                if self._shutdown_called:
                    raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
                self._thread_boxes[key] = reclaimed
            return reclaimed

        box = self._create_box(sandbox_id)
        conflict: tuple[str, str] | None | object = _NO_ACTIVE_IDENTITY
        with self._lock:
            shutting_down = self._shutdown_called
            if not shutting_down:
                if box.id in self._boxes:
                    conflict = self._active_box_identity.get(box.id)
                    if conflict == key:
                        self._thread_boxes[key] = box.id
                else:
                    self._boxes[box.id] = box
                    self._active_box_identity[box.id] = key
                    self._thread_boxes[key] = box.id
        if shutting_down:
            box.close()
            raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
        if conflict is not _NO_ACTIVE_IDENTITY:
            box.close()
            if conflict != key:
                raise SandboxIdentityCollisionError(
                    sandbox_id,
                    conflict,
                    key,
                )
        return box.id

    def _create_box(self, sandbox_id: str) -> BoxliteBox:
        # Enforce replica limit: evict oldest warm-pool box if active + warm boxes are at capacity.
        replicas, total = self._replica_count()
        if total >= replicas:
            evicted = self._evict_oldest_warm()
            self._log_replicas_soft_cap(replicas, sandbox_id, evicted)
        simplebox_cls = _import_simplebox()
        mkdir_cmd = "mkdir -p " + " ".join(_VIRTUAL_DIRS)

        async def _make() -> SimpleBox:
            box = simplebox_cls(
                name=self._box_name(sandbox_id),
                image=self._config["image"],
                memory_mib=self._config["memory_mib"],
                cpus=self._config["cpus"],
            )
            await box.start()
            try:
                # Materialise DeerFlow's virtual prefixes so file ops resolve natively.
                result = await box.exec("sh", "-lc", mkdir_cmd)
                if result.exit_code != 0:
                    raise RuntimeError(f"BoxLite workspace setup failed for {sandbox_id} (mkdir exit code {result.exit_code})")
            except BaseException:
                # The provider cannot reclaim this VM until acquire registers it.
                try:
                    await box.stop()
                except (Exception, asyncio.CancelledError):
                    logger.exception("Failed to stop BoxLite box %s after workspace setup failed", sandbox_id)
                raise
            return box

        box = self._loop.run(_make())
        logger.info("Created BoxLite box %s (name=%s, image=%s)", sandbox_id, self._box_name(sandbox_id), self._config["image"])
        return self._wrap_box(sandbox_id, box)

    def get(self, sandbox_id: str) -> Sandbox | None:
        with self._lock:
            return self._boxes.get(sandbox_id)

    def release(self, sandbox_id: str) -> None:
        """Release a sandbox into the warm pool — VM stays running.

        The box is moved from _boxes to _warm_pool; _thread_boxes entries are
        cleared so the thread no longer holds an active reference. The VM is
        NOT stopped unless shutdown has already begun.
        """
        close_box: BoxliteBox | None = None
        with self._lock:
            box = self._boxes.pop(sandbox_id, None)
            released_keys = [k for k, sid in self._thread_boxes.items() if sid == sandbox_id]
            for key in released_keys:
                self._thread_boxes.pop(key, None)
            active_identity = self._active_box_identity.pop(sandbox_id, None)
            if box is None:
                return
            if self._shutdown_called:
                close_box = box
                self._skip_health_check_warm_ids.discard(sandbox_id)
                self._warm_pool_identity.pop(sandbox_id, None)
            else:
                self._warm_pool[sandbox_id] = (box, time.monotonic())
                self._warm_pool_identity[sandbox_id] = released_keys[0] if released_keys else active_identity
                self._skip_health_check_warm_ids.add(sandbox_id)

        if close_box is not None:
            close_box.close()
            logger.info("Closed released sandbox %s because shutdown is in progress", sandbox_id)
        else:
            logger.info("Released sandbox %s to warm pool (VM still running)", sandbox_id)

    def _reclaim_warm_pool(self, sandbox_id: str, expected_key: tuple[str, str]) -> str | None:
        """Try to reclaim a warm-pool box by sandbox_id.

        Returns sandbox_id on success, None if not found or dead.

        Only boxes that *this provider instance* placed in the warm pool via
        ``release()`` may skip the health check when reclaimed shortly after
        release; startup-adopted/orphaned boxes always validate before reuse.
        """

        with self._lock:
            if sandbox_id not in self._warm_pool:
                return None
            # Startup-adopted entries have unknown identity until their first reclaim.
            stored_key = self._warm_pool_identity.get(sandbox_id)
            if stored_key is not None and stored_key != expected_key:
                raise SandboxIdentityCollisionError(
                    sandbox_id,
                    stored_key,
                    expected_key,
                )
            box, released_at = self._warm_pool[sandbox_id]
            skip_eligible = sandbox_id in self._skip_health_check_warm_ids

        skip_seconds = self._config.get("health_check_skip_seconds", 0.0)
        if skip_eligible and skip_seconds > 0 and (time.monotonic() - released_at) < skip_seconds:
            # Recently released by this provider — promote directly without a
            # health-check round trip, but never return an adapter that this
            # process already knows is closed.
            with self._lock:
                if self._shutdown_called:
                    raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
                current = self._warm_pool.get(sandbox_id)
                stored_key = self._warm_pool_identity.get(sandbox_id)
                if stored_key is not None and stored_key != expected_key:
                    raise SandboxIdentityCollisionError(
                        sandbox_id,
                        stored_key,
                        expected_key,
                    )
                if current is None or current[0] is not box:
                    return None
                warm_entry = self._warm_pool.pop(sandbox_id, None)
                if warm_entry is None:
                    return None  # Raced with another thread
                self._skip_health_check_warm_ids.discard(sandbox_id)
                self._warm_pool_identity.pop(sandbox_id, None)
                box, _ = warm_entry
                if box.is_closed:
                    logger.warning("Warm-pool box %s was closed before skipped health check reclaim", sandbox_id)
                    close_box = box
                else:
                    close_box = None
                    self._boxes[sandbox_id] = box
                    self._active_box_identity[sandbox_id] = expected_key
            if close_box is not None:
                close_box.close()
                return None
            logger.debug(
                "Reclaimed warm-pool box %s (skipped health check, age=%.1fs)",
                sandbox_id,
                time.monotonic() - released_at,
            )
            return sandbox_id

        # Health check: run a simple command to verify the VM is alive
        try:
            result = box.execute_command("echo ok", timeout=5)
            if "ok" not in result:
                logger.warning("Warm pool box %s health check failed: %s", sandbox_id, result)
                with self._lock:
                    current = self._warm_pool.get(sandbox_id)
                    stored_key = self._warm_pool_identity.get(sandbox_id)
                    if current is not None and current[0] is not box and stored_key is not None and stored_key != expected_key:
                        raise SandboxIdentityCollisionError(
                            sandbox_id,
                            stored_key,
                            expected_key,
                        )
                    warm_entry = self._warm_pool.pop(sandbox_id, None) if current is not None and current[0] is box else None
                    if warm_entry is not None:
                        self._warm_pool_identity.pop(sandbox_id, None)
                if warm_entry is not None:
                    self._destroy_warm_entry(sandbox_id, warm_entry[0], reason="health_check_failed")
                return None
        except SandboxIdentityCollisionError:
            raise
        except Exception as e:
            logger.warning("Warm pool box %s health check error: %s", sandbox_id, e)
            with self._lock:
                current = self._warm_pool.get(sandbox_id)
                stored_key = self._warm_pool_identity.get(sandbox_id)
                if current is not None and current[0] is not box and stored_key is not None and stored_key != expected_key:
                    raise SandboxIdentityCollisionError(
                        sandbox_id,
                        stored_key,
                        expected_key,
                    )
                warm_entry = self._warm_pool.pop(sandbox_id, None) if current is not None and current[0] is box else None
                if warm_entry is not None:
                    self._warm_pool_identity.pop(sandbox_id, None)
            if warm_entry is not None:
                self._destroy_warm_entry(sandbox_id, warm_entry[0], reason="health_check_failed")
            return None

        # Promote from warm pool to active
        with self._lock:
            if self._shutdown_called:
                raise RuntimeError("BoxLite provider is shutting down; cannot acquire sandbox")
            current = self._warm_pool.get(sandbox_id)
            stored_key = self._warm_pool_identity.get(sandbox_id)
            if stored_key is not None and stored_key != expected_key:
                raise SandboxIdentityCollisionError(
                    sandbox_id,
                    stored_key,
                    expected_key,
                )
            if current is None or current[0] is not box:
                return None
            warm_entry = self._warm_pool.pop(sandbox_id, None)
            if warm_entry is None:
                return None  # Raced with another thread
            self._skip_health_check_warm_ids.discard(sandbox_id)
            self._warm_pool_identity.pop(sandbox_id, None)
            box, _ = warm_entry
            self._boxes[sandbox_id] = box
            self._active_box_identity[sandbox_id] = expected_key

        logger.info("Reclaimed warm-pool box %s", sandbox_id)
        return sandbox_id

    def reset(self) -> None:
        """Release tracked BoxLite VMs to this instance's warm-pool cleanup.

        ``reset_sandbox_provider()`` drops the provider singleton and calls this
        lightweight hook so config changes take effect on the next provider
        construction. Teardown belongs to ``shutdown()``; reset intentionally
        leaves running VMs alive, but keeps them visible to this instance's idle
        reaper and atexit shutdown instead of orphaning them.
        """
        with self._lock:
            now = time.monotonic()
            for sandbox_id, box in self._boxes.items():
                self._warm_pool.setdefault(sandbox_id, (box, now))
                self._warm_pool_identity.setdefault(sandbox_id, self._active_box_identity.get(sandbox_id))
                self._skip_health_check_warm_ids.discard(sandbox_id)
            self._boxes.clear()
            self._active_box_identity.clear()
            self._thread_boxes.clear()
            self._acquire_serializer.close()

    def _close_loop_for_shutdown(self) -> None:
        try:
            self._loop.close()
        except _BoxliteLoopShutdownTimeout:
            with self._lock:
                self._loop_cleanup_pending = True
            raise
        with self._lock:
            self._loop_cleanup_pending = False

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown_called:
                retry_loop_cleanup = self._loop_cleanup_pending
                if not retry_loop_cleanup:
                    return
            else:
                self._shutdown_called = True
                retry_loop_cleanup = False

        if retry_loop_cleanup:
            self._close_loop_for_shutdown()
            return

        try:
            self._stop_idle_checker()
            # In-flight acquires own late-created boxes until they can reject
            # registration and stop them on the still-running private loop.
            with self._acquire_condition:
                if not self._acquire_condition.wait_for(lambda: self._pending_acquires == 0, timeout=5):
                    raise RuntimeError("BoxLite in-flight acquisitions did not finish before shutdown timeout")
        except Exception:
            with self._lock:
                self._shutdown_called = False
            raise

        with self._lock:
            active = list(self._boxes.values())
            warm = [box for box, _ in self._warm_pool.values()]
            self._boxes.clear()
            self._warm_pool.clear()
            self._active_box_identity.clear()
            self._warm_pool_identity.clear()
            self._thread_boxes.clear()
            self._acquire_serializer.close()
            self._skip_health_check_warm_ids.clear()

        for box in active + warm:
            try:
                box.close()
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("Error closing BoxLite box %s during shutdown: %s", box.id, e)
        self._close_loop_for_shutdown()
