"""Unit tests for shared warm-pool lifecycle mechanics."""

from __future__ import annotations

import importlib
import threading
import time
from typing import Any
from unittest import mock

import pytest

from deerflow.sandbox.warm_pool import DEFAULT_IDLE_TIMEOUT, DEFAULT_REPLICAS, WarmPoolLifecycleMixin


class _Provider(WarmPoolLifecycleMixin[str]):
    _idle_checker_thread_name = "test-warm-pool-reaper"

    def __init__(self, *, replicas: int = DEFAULT_REPLICAS, idle_timeout: float = DEFAULT_IDLE_TIMEOUT, active_count: int = 0) -> None:
        self._lock = threading.Lock()
        self._warm_pool: dict[str, tuple[str, float]] = {}
        self._config: dict[str, Any] = {"replicas": replicas, "idle_timeout": idle_timeout}
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread: threading.Thread | None = None
        self.active_count = active_count
        self.destroyed: list[tuple[str, str, str]] = []

    def _active_count_locked(self) -> int:
        return self.active_count

    def _destroy_warm_entry(self, sandbox_id: str, entry: str, *, reason: str) -> None:
        self.destroyed.append((sandbox_id, entry, reason))


def test_replica_count_includes_active_and_warm_entries() -> None:
    provider = _Provider(replicas=2, active_count=1)
    provider._warm_pool["warm-1"] = ("entry-1", time.monotonic())

    assert provider._replica_count() == (2, 2)


def test_evict_oldest_warm_removes_and_destroys_oldest_entry() -> None:
    provider = _Provider()
    provider._warm_pool["new"] = ("entry-new", 200.0)
    provider._warm_pool["old"] = ("entry-old", 100.0)

    evicted = provider._evict_oldest_warm()

    assert evicted == "old"
    assert "old" not in provider._warm_pool
    assert "new" in provider._warm_pool
    assert provider.destroyed == [("old", "entry-old", "replica_enforcement")]


def test_evict_oldest_warm_returns_none_when_pool_empty() -> None:
    provider = _Provider()

    assert provider._evict_oldest_warm() is None
    assert provider.destroyed == []


def test_reap_expired_warm_destroys_only_expired_entries() -> None:
    provider = _Provider()
    now = time.monotonic()
    provider._warm_pool["expired"] = ("entry-expired", now - 100)
    provider._warm_pool["fresh"] = ("entry-fresh", now)

    provider._reap_expired_warm(idle_timeout=10)

    assert "expired" not in provider._warm_pool
    assert "fresh" in provider._warm_pool
    assert provider.destroyed == [("expired", "entry-expired", "idle_timeout")]


def test_reap_expired_warm_noops_when_timeout_disabled() -> None:
    provider = _Provider(idle_timeout=0)
    provider._warm_pool["expired"] = ("entry-expired", time.monotonic() - 100)

    provider._reap_expired_warm(idle_timeout=0)

    assert "expired" in provider._warm_pool
    assert provider.destroyed == []


def test_stop_idle_checker_rejects_live_thread_after_timeout() -> None:
    provider = _Provider()
    thread = mock.Mock()
    thread.is_alive.return_value = True
    provider._idle_checker_thread = thread

    with pytest.raises(RuntimeError, match="still running after stop timeout"):
        provider._stop_idle_checker()

    thread.join.assert_called_once_with(timeout=5)
    assert provider._idle_checker_thread is thread


@pytest.mark.parametrize(
    ("module_name", "class_name"),
    [
        ("deerflow.community.aio_sandbox.aio_sandbox_provider", "AioSandboxProvider"),
        ("deerflow.community.boxlite.provider", "BoxliteProvider"),
        # Tenki separates the permanent admission fence from cleanup completion;
        # test_tenki_lifecycle exercises its retry through the real constructor.
        ("deerflow.community.opensandbox.provider", "OpenSandboxProvider"),
    ],
)
def test_provider_shutdown_resets_guard_when_idle_checker_stop_fails(module_name: str, class_name: str) -> None:
    provider_cls = getattr(importlib.import_module(module_name), class_name)
    provider = provider_cls.__new__(provider_cls)
    provider._lock = threading.Lock()
    provider._shutdown_called = False
    warm_entry = object()
    provider._warm_pool = {"warm": (warm_entry, 1.0)}
    provider._stop_idle_checker = mock.Mock(side_effect=RuntimeError("reaper still alive"))

    with pytest.raises(RuntimeError, match="reaper still alive"):
        provider.shutdown()

    assert provider._shutdown_called is False
    assert provider._warm_pool == {"warm": (warm_entry, 1.0)}


def test_start_idle_checker_uses_monkeypatchable_interval(monkeypatch) -> None:
    provider = _Provider(idle_timeout=0.01)
    monkeypatch.setattr(_Provider, "IDLE_CHECK_INTERVAL", 0.01)
    provider._warm_pool["expired"] = ("entry-expired", time.monotonic() - 10)

    provider._start_idle_checker()
    deadline = time.time() + 1
    while "expired" in provider._warm_pool and time.time() < deadline:
        time.sleep(0.01)
    provider._stop_idle_checker()

    assert "expired" not in provider._warm_pool
    assert provider.destroyed == [("expired", "entry-expired", "idle_timeout")]
    assert provider._idle_checker_thread is not None
    assert not provider._idle_checker_thread.is_alive()


@pytest.mark.parametrize("wall_step", [10_000.0, -10_000.0])
def test_reap_expired_warm_ignores_wall_clock_steps(monkeypatch, wall_step: float) -> None:
    """NTP/VM wall-clock jumps cannot change a warm entry's monotonic idle age."""
    provider = _Provider()
    parked_at = time.monotonic() - 1
    provider._warm_pool["fresh"] = ("entry-fresh", parked_at)
    wall_now = time.time()
    monkeypatch.setattr(time, "time", lambda: wall_now + wall_step)

    provider._reap_expired_warm(idle_timeout=600)

    assert provider._warm_pool == {"fresh": ("entry-fresh", parked_at)}
    assert provider.destroyed == []


def test_reap_expired_warm_uses_elapsed_monotonic_time_when_wall_clock_moves_backward(monkeypatch) -> None:
    """A backward wall step cannot preserve an entry whose real idle age expired."""
    provider = _Provider()
    provider._warm_pool["expired"] = ("entry-expired", time.monotonic() - 601)
    wall_now = time.time()
    monkeypatch.setattr(time, "time", lambda: wall_now - 10_000)

    provider._reap_expired_warm(idle_timeout=600)

    assert provider._warm_pool == {}
    assert provider.destroyed == [("expired", "entry-expired", "idle_timeout")]


def test_legacy_warm_pool_path_reexports_the_canonical_symbols() -> None:
    """The community path stays a thin shim: same objects, not copies.

    Providers and out-of-tree code imported ``deerflow.community.warm_pool_lifecycle``
    before the promotion to ``deerflow.sandbox.warm_pool``; a copied class would
    split isinstance checks and class-attribute patches across two hierarchies.
    """
    from deerflow.community import warm_pool_lifecycle as legacy
    from deerflow.sandbox import warm_pool as canonical

    assert legacy.__all__ == canonical.__all__
    assert legacy.WarmPoolLifecycleMixin is canonical.WarmPoolLifecycleMixin
    assert legacy.DEFAULT_IDLE_TIMEOUT is canonical.DEFAULT_IDLE_TIMEOUT
    assert legacy.DEFAULT_REPLICAS is canonical.DEFAULT_REPLICAS
    assert legacy.IDLE_CHECK_INTERVAL is canonical.IDLE_CHECK_INTERVAL
