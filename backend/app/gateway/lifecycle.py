"""Process-local admission and natural drain on the Gateway's event loop."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, replace
from enum import StrEnum

from fastapi import HTTPException

from deerflow.agents.memory.manager import MemoryDrainReport, MemoryDrainSnapshot, MemoryManager, peek_memory_manager
from deerflow.runtime.runs.manager import AdmissionState, RunManager

logger = logging.getLogger(__name__)
_MEMORY_ERROR = "Memory drain failed"


class ServiceDrainingError(HTTPException):
    def __init__(self) -> None:
        super().__init__(
            status_code=503,
            detail={"code": "gateway_draining", "message": "Gateway is draining; new runs are not admitted"},
            headers={"Retry-After": "5"},
        )


class DrainOutcome(StrEnum):
    DRAINED = "drained"
    RUNS_TIMED_OUT = "runs_timed_out"
    MEMORY_FLUSH_TIMED_OUT = "memory_flush_timed_out"
    MEMORY_FLUSH_FAILED = "memory_flush_failed"
    MEMORY_FLUSH_UNSUPPORTED = "memory_flush_unsupported"


@dataclass(frozen=True, slots=True)
class DrainStatus:
    accepting: bool
    admission_state: AdmissionState
    drain_started_at: str | None
    inflight_runs: int
    admitting_runs: int
    active_run_ids: tuple[str, ...]
    memory: MemoryDrainSnapshot
    memory_flush_supported: bool


@dataclass(frozen=True, slots=True)
class DrainResult:
    outcome: DrainOutcome
    completed: bool
    elapsed_seconds: float
    status: DrainStatus
    memory_flush: MemoryDrainReport | None


class GatewayLifecycle:
    def __init__(self, run_manager: RunManager, *, memory_timeout: float = 30.0) -> None:
        self._runs = run_manager
        self._memory_timeout = memory_timeout
        self._flush_task: asyncio.Task[MemoryDrainReport] | None = None
        self._flush_deadline = 0.0
        self._flushed_manager: MemoryManager | None = None
        self._failure: MemoryDrainReport | None = None
        self._shutting_down = False

    @property
    def admission(self) -> AdmissionState:
        return self._runs.drain_snapshot().admission_state

    async def join_memory_flush(self, timeout: float) -> float | None:
        """Fence new flushes and return the shutdown budget left after rendezvous."""
        self._shutting_down = True
        task = self._flush_task
        if task is None or task.done():
            return timeout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        done, _ = await asyncio.wait({task}, timeout=timeout)
        return max(0.0, deadline - loop.time()) if done else None

    def _memory(self) -> MemoryManager | None:
        return peek_memory_manager()

    def begin_drain(self) -> DrainStatus:
        first = not self._runs.is_draining
        self._runs.begin_drain()
        manager = self._memory()
        if first and manager is not None:
            try:
                manager.begin_drain()
            except Exception:
                logger.exception("Failed to start memory drain")
                self._failure = MemoryDrainReport(completed=False, error=_MEMORY_ERROR)
        return self.drain_status()

    def drain_status(self) -> DrainStatus:
        runs = self._runs.drain_snapshot()
        manager = self._memory()
        try:
            memory = manager.drain_snapshot() if manager is not None else MemoryDrainSnapshot()
        except Exception:
            logger.exception("Failed to inspect memory drain")
            memory = MemoryDrainSnapshot(last_error=_MEMORY_ERROR)
        if runs.admission_state == AdmissionState.open:
            memory = replace(memory, failed_since_drain=0, last_error=None)
        elif memory.last_error is not None or self._failure:
            failed = max(memory.failed_since_drain, self._failure.failed if self._failure else 0)
            memory = replace(memory, failed_since_drain=failed, last_error=_MEMORY_ERROR)
        return DrainStatus(
            accepting=runs.admission_state == AdmissionState.open,
            admission_state=runs.admission_state,
            drain_started_at=runs.drain_started_at,
            inflight_runs=runs.inflight_runs,
            admitting_runs=runs.admitting_runs,
            active_run_ids=runs.active_run_ids,
            memory=memory,
            memory_flush_supported=manager is None or manager.supports_online_drain,
        )

    async def _flush_memory(self, manager: MemoryManager, timeout: float) -> MemoryDrainReport:
        """Record failure inside the shared task, even when every waiter has left."""
        try:
            report = await asyncio.to_thread(manager.drain_pending, timeout)
            snapshot = self.drain_status().memory
            failed = max(report.failed, snapshot.failed_since_drain)
            if failed or report.error is not None or snapshot.last_error is not None:
                self._failure = replace(report, completed=False, failed=failed, error=_MEMORY_ERROR)
                return self._failure
            if snapshot.is_processing or snapshot.pending_updates or snapshot.processing_updates:
                return replace(report, completed=False, pending=snapshot.pending_updates, processing=snapshot.processing_updates)
            if report.completed and not report.pending and not report.processing:
                self._flushed_manager = manager
            return report
        except Exception:
            logger.exception("Memory drain failed")
            self._failure = MemoryDrainReport(completed=False, error=_MEMORY_ERROR)
            return self._failure

    async def wait_drained(self, *, timeout: float | None = None, flush_memory: bool = True) -> DrainResult:
        """Wait for natural completion. Neither timeout nor cancellation stops a worker."""
        if timeout is not None and (timeout < 0 or not math.isfinite(timeout)):
            raise ValueError("timeout must be finite and non-negative")
        if not self._runs.is_draining:
            raise RuntimeError("begin_drain() must be called before wait_drained()")
        loop = asyncio.get_running_loop()
        start = loop.time()

        def result(outcome: DrainOutcome, report: MemoryDrainReport | None = None) -> DrainResult:
            return DrainResult(outcome, outcome == DrainOutcome.DRAINED, loop.time() - start, self.drain_status(), report)

        if not await self._runs.wait_runs_drained(timeout=timeout):
            return result(DrainOutcome.RUNS_TIMED_OUT)
        if not flush_memory:
            return result(DrainOutcome.DRAINED)
        deadline = loop.time() + self._memory_timeout if timeout is None else start + timeout
        while True:
            if self._failure is not None:
                return result(DrainOutcome.MEMORY_FLUSH_FAILED, self._failure)
            manager = self._memory()
            if manager is None:
                return result(DrainOutcome.DRAINED)
            if not manager.supports_online_drain:
                # Its shutdown hook may close resources, so only process shutdown calls it.
                return result(DrainOutcome.MEMORY_FLUSH_UNSUPPORTED)
            if self._shutting_down:
                return result(DrainOutcome.MEMORY_FLUSH_FAILED, MemoryDrainReport(completed=False, error="Memory shutdown in progress"))
            if self._flushed_manager is manager:
                if self.drain_status().memory == MemoryDrainSnapshot():
                    return result(DrainOutcome.DRAINED, MemoryDrainReport())
                self._flushed_manager = None

            remaining = max(0.0, deadline - loop.time())
            if self._flush_task is None or self._flush_task.done():
                self._flush_deadline = deadline
                self._flush_task = asyncio.create_task(self._flush_memory(manager, remaining), name="gateway-memory-drain")
            task = self._flush_task
            flush_deadline = self._flush_deadline
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if not done:
                return result(DrainOutcome.MEMORY_FLUSH_TIMED_OUT)
            report = task.result()
            if report.failed or report.error is not None:
                return result(DrainOutcome.MEMORY_FLUSH_FAILED, report)
            if report.completed and not report.pending and not report.processing:
                return result(DrainOutcome.DRAINED, report)
            if flush_deadline >= deadline or loop.time() >= deadline:
                return result(DrainOutcome.MEMORY_FLUSH_TIMED_OUT, report)
