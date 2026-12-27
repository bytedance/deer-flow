import threading

from deerflow.sandbox import warm_pool
from deerflow.sandbox.warm_pool import WarmPoolLifecycleMixin


class _Provider(WarmPoolLifecycleMixin[str]):
    def _active_count_locked(self):
        return 0

    def _destroy_warm_entry(self, sandbox_id, entry, *, reason):
        return None


def test_start_idle_checker_is_atomic_across_concurrent_callers(monkeypatch):
    real_thread = threading.Thread
    constructor_barrier = threading.Barrier(2)
    created_threads = []

    def make_thread(*args, **kwargs):
        try:
            constructor_barrier.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass
        thread = real_thread(*args, **kwargs)
        created_threads.append(thread)
        return thread

    monkeypatch.setattr(warm_pool.threading, "Thread", make_thread)

    provider = _Provider()
    provider._lock = threading.Lock()
    provider._warm_pool = {}
    provider._config = {"replicas": 3, "idle_timeout": 600}
    provider._idle_checker_stop = threading.Event()
    provider._idle_checker_thread = None

    callers_barrier = threading.Barrier(2)
    errors = []

    def invoke_start():
        try:
            callers_barrier.wait(timeout=5)
            provider._start_idle_checker()
        except BaseException as exc:
            errors.append(exc)

    callers = [real_thread(target=invoke_start) for _ in range(2)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(timeout=5)

    try:
        assert errors == []
        assert len(created_threads) == 1
        assert provider._idle_checker_thread is created_threads[0]
    finally:
        provider._idle_checker_stop.set()
        for thread in created_threads:
            thread.join(timeout=1)
