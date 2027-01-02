"""Shared warm-pool lifecycle helpers for sandbox providers."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_IDLE_TIMEOUT = 600
DEFAULT_REPLICAS = 3
IDLE_CHECK_INTERVAL = 60


class WarmPoolLifecycleMixin[WarmEntryT]:
    """Mixin for provider warm-pool expiry and replica lifecycle mechanics."""

    DEFAULT_IDLE_TIMEOUT = DEFAULT_IDLE_TIMEOUT
    DEFAULT_REPLICAS = DEFAULT_REPLICAS
    IDLE_CHECK_INTERVAL = IDLE_CHECK_INTERVAL
    _idle_checker_thread_name = "warm-pool-idle-checker"
    _idle_checker_start_lock_guard = threading.Lock()

    _lock: threading.Lock
    _warm_pool: dict[str, tuple[WarmEntryT, float]]
    _config: dict[str, Any]
    _idle_checker_stop: threading.Event
    _idle_checker_thread: threading.Thread | None
    _idle_checker_start_lock: threading.Lock

    def _active_count_locked(self) -> int:
        """Return active entry count while ``_lock`` is held."""
        raise NotImplementedError

    def _destroy_warm_entry(self, sandbox_id: str, entry: WarmEntryT, *, reason: str) -> None:
        """Destroy a warm-pool entry after it has been removed from the pool."""
        raise NotImplementedError

    def _warm_entries_retiring_locked(self, sandbox_ids: list[str]) -> None:
        """Hook while ``_lock`` is held: these entries left the pool and will be destroyed next."""

    def _pop_warm_for_retirement_locked(self, sandbox_id: str) -> tuple[str, WarmEntryT]:
        """Remove a warm entry and return the key and entry to destroy outside the lock."""
        entry, _ = self._warm_pool.pop(sandbox_id)
        self._warm_entries_retiring_locked([sandbox_id])
        return sandbox_id, entry

    def _replica_count(self) -> tuple[int, int]:
        """Return configured replicas and current active + warm entry count."""
        replicas = int(self._config.get("replicas", DEFAULT_REPLICAS))
        with self._lock:
            total = self._active_count_locked() + len(self._warm_pool)
        return replicas, total

    def _log_replicas_soft_cap(self, replicas: int, sandbox_id: str, evicted: str | None) -> None:
        """Log the result of enforcing the warm-pool replica soft cap."""
        if evicted is not None:
            logger.info("Evicted warm-pool sandbox %s to stay within replicas=%s", evicted, replicas)
            return

        logger.warning(
            "All %s replica slots are in active use; creating sandbox %s beyond the soft limit",
            replicas,
            sandbox_id,
        )

    def _evict_oldest_warm(self) -> str | None:
        """Remove and destroy the oldest warm entry by timestamp."""
        with self._lock:
            if not self._warm_pool:
                return None
            sandbox_id = min(self._warm_pool, key=lambda key: self._warm_pool[key][1])
            retiring_key, entry = self._pop_warm_for_retirement_locked(sandbox_id)

        self._destroy_warm_entry(retiring_key, entry, reason="replica_enforcement")
        return sandbox_id

    def _reap_expired_warm(self, idle_timeout: float | None = None) -> None:
        """Remove and destroy warm entries older than ``idle_timeout`` seconds."""
        timeout = float(self._config.get("idle_timeout", DEFAULT_IDLE_TIMEOUT) if idle_timeout is None else idle_timeout)
        if timeout <= 0:
            return

        # Idle age is a duration. Wall-clock steps (NTP, VM resume, manual
        # correction) must neither expire fresh entries nor preserve old ones.
        now = time.monotonic()
        with self._lock:
            expired_ids = [sandbox_id for sandbox_id, (_, timestamp) in self._warm_pool.items() if now - timestamp > timeout]
            expired = [self._pop_warm_for_retirement_locked(sandbox_id) for sandbox_id in expired_ids]

        for retiring_key, entry in expired:
            self._destroy_warm_entry(retiring_key, entry, reason="idle_timeout")

    def _get_idle_checker_start_lock(self) -> threading.Lock:
        """Return this provider's dedicated idle-checker startup lock.

        This lock must stay separate from ``self._lock``: a synchronous signal
        handler may call ``shutdown()`` (which takes ``self._lock``) while this
        thread is starting the checker, so reusing the provider lock would
        deadlock instead of returning from the handler.
        """
        lock = getattr(self, "_idle_checker_start_lock", None)
        if lock is not None:
            return lock
        with self._idle_checker_start_lock_guard:
            lock = getattr(self, "_idle_checker_start_lock", None)
            if lock is None:
                lock = threading.Lock()
                self._idle_checker_start_lock = lock
        return lock

    def _start_idle_checker(self) -> None:
        """Start the daemon thread that periodically cleans idle warm entries."""
        with self._get_idle_checker_start_lock():
            if self._idle_checker_thread is not None and self._idle_checker_thread.is_alive():
                return

            self._idle_checker_stop.clear()
            thread = threading.Thread(
                target=self._idle_checker_loop,
                name=self._idle_checker_thread_name,
                daemon=True,
            )
            self._idle_checker_thread = thread
            thread.start()
        logger.info("Started warm-pool idle checker thread (timeout: %ss)", self._config.get("idle_timeout", DEFAULT_IDLE_TIMEOUT))

    def _stop_idle_checker(self) -> None:
        """Stop the idle checker thread and fail if bounded teardown cannot own it."""
        self._idle_checker_stop.set()
        thread = self._idle_checker_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("warm-pool idle checker is still running after stop timeout")

    def _idle_checker_loop(self) -> None:
        """Run periodic idle cleanup until the stop event is set."""
        idle_timeout = float(self._config.get("idle_timeout", DEFAULT_IDLE_TIMEOUT))
        while not self._idle_checker_stop.wait(self.IDLE_CHECK_INTERVAL):
            try:
                self._cleanup_idle_resources(idle_timeout)
            except Exception:
                logger.exception("Error in warm-pool idle checker loop")

    def _cleanup_idle_resources(self, idle_timeout: float) -> None:
        """Clean resources idle longer than ``idle_timeout`` seconds."""
        self._reap_expired_warm(idle_timeout)


__all__ = [
    "DEFAULT_IDLE_TIMEOUT",
    "DEFAULT_REPLICAS",
    "IDLE_CHECK_INTERVAL",
    "WarmPoolLifecycleMixin",
]
