"""Dedicated async offload helper for agent/tool assembly work."""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager

logger = logging.getLogger(__name__)


def _default_assembly_workers() -> int:
    raw = os.getenv("DEER_FLOW_ASSEMBLY_WORKERS")
    if raw:
        try:
            workers = int(raw)
            if workers > 0:
                return workers
        except ValueError:
            pass
        logger.warning("Invalid DEER_FLOW_ASSEMBLY_WORKERS value; using default assembly worker count")
    return 8


_ASSEMBLY_WORKERS = _default_assembly_workers()
_ASSEMBLY_EXECUTOR = ThreadPoolExecutor(max_workers=_ASSEMBLY_WORKERS, thread_name_prefix="assembly")

# Pending (submitted, unfinished) assembly count. Increments on the event
# loop before dispatch and decrements from the dispatched work item's
# `finally` on a pool thread; guarded for multi-loop test environments.
_pending_assemblies = 0
_pending_lock = threading.Lock()
_last_starvation_log = 0.0
_STARVATION_LOG_INTERVAL_SECONDS = 30.0
_assembly_cancellation: contextvars.ContextVar[tuple[threading.Event, ...]] = contextvars.ContextVar("assembly_cancellation", default=())


@contextmanager
def cancel_assembly_when(event: threading.Event) -> Iterator[None]:
    """Carry an external stop signal into a synchronous assembly worker."""
    token = _assembly_cancellation.set((*_assembly_cancellation.get(), event))
    try:
        yield
    finally:
        _assembly_cancellation.reset(token)


def has_assembly_cancellation() -> bool:
    return bool(_assembly_cancellation.get())


def check_assembly_cancelled() -> None:
    """Stop new work when the owning assembly's async waiter has cancelled."""
    if any(event.is_set() for event in _assembly_cancellation.get()):
        raise asyncio.CancelledError


async def await_assembly_work[T](work: Awaitable[T]) -> T:
    """Cancel and drain an owned async operation when its assembly stops."""
    events = _assembly_cancellation.get()
    if not events:
        return await work

    async def watch_stop() -> None:
        while not any(event.is_set() for event in events):
            await asyncio.sleep(0.05)

    task = asyncio.ensure_future(work)
    watcher = asyncio.create_task(watch_stop())
    try:
        check_assembly_cancelled()
        await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
        check_assembly_cancelled()
        return await task
    finally:
        task.cancel()
        watcher.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


def _shutdown_assembly_executor() -> None:
    _ASSEMBLY_EXECUTOR.shutdown(wait=False, cancel_futures=True)


atexit.register(_shutdown_assembly_executor)


async def run_assembly[**P, T](func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """Run blocking agent/tool assembly on the dedicated assembly pool.

    Tool and agent assembly re-enters ``get_available_tools()``, which may
    block for the full MCP discovery duration (a slow or hung stdio server
    parks a worker until the MCP timeout). Dispatching those hops onto the
    loop's **default** executor lets a few parked assemblies queue every other
    ``asyncio.to_thread`` / ``run_in_executor(None, ...)`` caller behind them
    and reintroduce a loop-wide stall through a different door; this pool
    keeps the capacity explicit and bounds the blast radius, mirroring
    ``utils/file_io.py`` and ``tools/sync.py``.

    ``asyncio.to_thread`` copies ``ContextVar`` values automatically; raw
    ``loop.run_in_executor`` does not. Copy the current context explicitly so
    agent-assembly helpers such as ``bind_agent_build_extensions`` keep
    working inside the worker thread.
    """
    global _pending_assemblies, _last_starvation_log

    with _pending_lock:
        _pending_assemblies += 1
        pending = _pending_assemblies
        # Saturation is invisible otherwise: workers parked on a hung MCP
        # server leave later assemblies queued indefinitely while the loop
        # stays healthy. Warn at most once per interval while starved.
        warn = pending > _ASSEMBLY_WORKERS and (time.monotonic() - _last_starvation_log) > _STARVATION_LOG_INTERVAL_SECONDS
        if warn:
            _last_starvation_log = time.monotonic()
    if warn:
        logger.warning(
            "Assembly pool saturated: %d pending assemblies on %d workers; agent assembly is starved (likely a hung MCP server)",
            pending,
            _ASSEMBLY_WORKERS,
        )

    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    cancellation = threading.Event()
    ctx.run(_assembly_cancellation.set, (*_assembly_cancellation.get(), cancellation))

    def _work() -> T:
        # The decrement must ride the dispatched work item, not the asyncio
        # future: if the submitting loop is closed while the worker is still
        # running, the future never resolves and an asyncio-future callback
        # would never fire, ratcheting the count up permanently and eventually
        # firing the starvation warning with no starvation behind it.
        global _pending_assemblies
        try:
            return ctx.run(func, *args, **kwargs)
        finally:
            with _pending_lock:
                _pending_assemblies -= 1

    try:
        executor_future = _ASSEMBLY_EXECUTOR.submit(_work)
    except Exception:
        # Nothing was dispatched, so the work item's finally will never run;
        # release the slot claimed above or the count wedges.
        with _pending_lock:
            _pending_assemblies -= 1
        raise

    def _release_if_cancelled(future: Future[T]) -> None:
        # Exactly-once cleanup for jobs cancelled while still queued:
        # ``Future.cancel`` only succeeds before the executor starts the
        # item, so ``cancelled()`` is true precisely when ``_work()`` never
        # ran and its finally-block decrement never will. Runs in whichever
        # thread cancels or completes the job — loop-independent.
        global _pending_assemblies
        if future.cancelled():
            with _pending_lock:
                _pending_assemblies -= 1

    executor_future.add_done_callback(_release_if_cancelled)
    try:
        return await asyncio.wrap_future(executor_future, loop=loop)
    except asyncio.CancelledError:
        cancellation.set()
        raise
