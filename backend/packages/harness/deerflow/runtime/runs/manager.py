"""In-memory run registry with optional persistent RunStore backing."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import logging
import socket
import sqlite3
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError as SAIntegrityError

from deerflow.approvals.protocol import ApprovalIdentity, legacy_rejection
from deerflow.runtime.events.terminal import RecoveryTerminalPublisher
from deerflow.runtime.keyed_lock import AsyncKeyedLockTable
from deerflow.runtime.run_origin import origin_kind_of
from deerflow.runtime.user_context import AUTO, _AutoSentinel, get_current_user, resolve_user_id
from deerflow.utils.time import is_lease_expired
from deerflow.utils.time import now_iso as _now_iso

from .schemas import EVIDENCE_ORIGINS, PENDING_INPUT_RUN, DisconnectMode, RunStatus, ThreadOperationKind
from .store.base import (
    EditReplayVisibility,
    RunIdempotencyConflict,
    RunRecovery,
    RunStore,
    canonical_run_created_at,
    normalize_run_created_at_iso,
    run_is_before_cursor,
    run_sort_key,
)

if TYPE_CHECKING:
    from deerflow.config.run_ownership_config import RunOwnershipConfig
    from deerflow.runtime.events.store.base import RunEventStore
    from deerflow.scheduler.runtime import ScheduledLaunchClaim

logger = logging.getLogger(__name__)

ORPHAN_RECOVERY_STOP_REASON = "orphan_recovered"
STARTUP_ORPHAN_RECOVERY_ERROR = "Gateway restarted before this run reached a durable final state."
LEASE_ORPHAN_RECOVERY_ERROR = "Run lease expired — owning worker is unreachable."

_RETRYABLE_SQLITE_MESSAGES = (
    "database is locked",
    "database table is locked",
    "database is busy",
)

_RETRYABLE_SQLITE_ERROR_CODES = {
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
}

# Driver-native unique-constraint signals. These are stable across driver and
# SQLAlchemy versions — message text is not (SQLite says "UNIQUE constraint
# failed", Postgres says "duplicate key value violates unique constraint").
_UNIQUE_PGCODE = "23505"
_SQLITE_UNIQUE_ERRORCODE = sqlite3.SQLITE_CONSTRAINT_UNIQUE


def _generate_worker_id() -> str:
    """Generate a unique worker identifier: ``hostname:hex_uuid``."""
    return f"{socket.gethostname()}:{uuid.uuid4().hex}"


def agent_delete_operation_thread_id(owner_user_id: str, agent_name: str) -> str:
    """Deterministic synthetic thread ID (<=64 chars) for an agent-delete reservation."""
    digest = hashlib.sha256(f"{owner_user_id}\0{agent_name.lower()}".encode()).hexdigest()[:48]
    return f"agdel:{digest}"


_AGENT_RUN_HOLD_PREFIX = "agrun:"


def agent_run_hold_operation_thread_id(owner_user_id: str, agent_name: str, hold_id: str) -> str:
    """Unique synthetic thread ID (<=64 chars) for an agent-admission hold."""
    digest = hashlib.sha256(f"{owner_user_id}\0{agent_name.lower()}\0{hold_id}".encode()).hexdigest()[:48]
    return f"{_AGENT_RUN_HOLD_PREFIX}{digest}"


def _resolve_record_user_id(user_id: str | None) -> str | None:
    """Fill an omitted run owner from the ambient user, as the SQL store does.

    The SQL store stamps ``user_id=None`` with the request user, so a local
    record left at ``None`` disagrees with its own durable row: owner-scoped
    reads skip it and idempotent reuse rejects it as another user's run.
    Resolving here gives every store the same owner. Without a user in context
    the owner stays ``None``.
    """
    if user_id is not None:
        return user_id
    user = get_current_user()
    return str(user.id) if user is not None else None


def _cursor_part(value: str | None) -> str | None:
    """Treat missing/blank cursor fields as absent so a one-sided empty string fails."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _is_unique_violation(exc: BaseException) -> bool:
    """Return True when *exc* (or its cause chain) is a unique-constraint violation.

    SQLAlchemy wraps the driver's IntegrityError; the wrapped driver exception is
    reachable via ``exc.orig`` (and ``__cause__`` / ``__context__``). Prefer
    driver-native signals — psycopg ``pgcode`` / ``sqlcode`` = "23505" and
    sqlite3 ``sqlite_errorcode`` = ``SQLITE_CONSTRAINT_UNIQUE`` — over message
    matching, then fall back to message substrings for cases where the driver
    exception isn't reachable through the chain.

    Message text drifts across drivers and locales (SQLite raises
    ``UNIQUE constraint failed: <table>.<index>``; Postgres raises
    ``duplicate key value violates unique constraint``), so the code/attribute
    checks are the load-bearing path.
    """
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))

        if getattr(current, "pgcode", None) == _UNIQUE_PGCODE:
            return True
        if getattr(current, "sqlcode", None) == _UNIQUE_PGCODE:
            return True
        if getattr(current, "sqlstate", None) == _UNIQUE_PGCODE:
            return True
        if getattr(current, "sqlite_errorcode", None) == _SQLITE_UNIQUE_ERRORCODE:
            return True

        # Message fallbacks are belt-and-suspenders for drivers whose
        # native code attribute isn't reachable through the chain. Gate on
        # an IntegrityError-typed node so an unrelated application
        # exception whose ``str()`` happens to contain "duplicate key" /
        # "unique" + "violat" (CHECK constraint message, validation error,
        # arbitrary subsystem string) cannot be misclassified as a unique
        # violation and silently surface as HTTP 409 instead of 500.
        if isinstance(current, (SAIntegrityError, sqlite3.IntegrityError)):
            message = str(current).lower()
            if "unique constraint failed" in message:
                return True
            if "unique" in message and "violat" in message:
                return True
            if "duplicate key" in message:
                return True

        for attr in ("orig", "__cause__", "__context__"):
            inner = getattr(current, attr, None)
            if isinstance(inner, BaseException):
                pending.append(inner)
    return False


def _is_retryable_persistence_error(exc: BaseException) -> bool:
    """Return True for transient SQLite persistence failures.

    SQLite lock contention normally surfaces through either sqlite3 exceptions
    or SQLAlchemy wrappers.  The short bounded retry here protects run status
    finalization from transient writer pressure without hiding permanent
    failures forever.
    """

    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))

        message = str(current).lower()
        if any(fragment in message for fragment in _RETRYABLE_SQLITE_MESSAGES):
            return True
        if isinstance(current, (sqlite3.OperationalError, sqlite3.DatabaseError)):
            error_code = getattr(current, "sqlite_errorcode", None)
            if error_code in _RETRYABLE_SQLITE_ERROR_CODES:
                return True
        for chained in (getattr(current, "orig", None), current.__cause__, current.__context__):
            if isinstance(chained, BaseException):
                pending.append(chained)
    return False


@dataclass(frozen=True)
class PersistenceRetryPolicy:
    """Bounded retry policy for short run-store writes."""

    max_attempts: int = 5
    initial_delay: float = 0.05
    max_delay: float = 1.0
    backoff_factor: float = 2.0


class RunIdempotencyUnsupported(RuntimeError):
    """The configured store cannot safely persist the requested idempotency fields."""


class RunIdempotencyKeyMismatch(RuntimeError):
    """The idempotency key belongs to a run of another thread or user: a different request."""


def _store_accepts_idempotency_parameter(store: RunStore, parameter_name: str) -> bool:
    """Require an explicit keyword parameter or an opt-in owned by the method."""
    callable_ = store.create_thread_operation_atomic
    if getattr(callable_, "__func__", None) is RunStore.create_thread_operation_atomic:
        return False
    try:
        parameters = inspect.signature(callable_).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(parameter_name)
    if parameter is not None and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
        return True
    if not any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return False
    implementation_owner = next(
        (candidate for candidate in type(store).__mro__ if "create_thread_operation_atomic" in candidate.__dict__),
        None,
    )
    return bool(implementation_owner and implementation_owner.__dict__.get("supports_idempotency_request_kwargs", False))


def _store_supports_keyword(store: RunStore, method: str, keyword: str) -> bool:
    """Keep legacy store signatures unchanged unless the implementation opts in."""
    with suppress(AttributeError, TypeError, ValueError):
        parameters = inspect.signature(getattr(store, method)).parameters
        # A forwarding wrapper can accept the underlying store's explicit
        # keyword. A narrow instance override cannot.
        if keyword not in parameters and any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            parameters = inspect.signature(getattr(type(store), method)).parameters
        parameter = parameters.get(keyword)
        return parameter is not None and parameter.kind == inspect.Parameter.KEYWORD_ONLY
    return False


def _store_supports_terminal_completion(store: RunStore) -> bool:
    """Require explicit strict keywords or an opt-in on the method's owner."""
    callable_ = store.update_run_completion
    if getattr(callable_, "__func__", None) is RunStore.update_run_completion:
        return False
    try:
        parameters = inspect.signature(callable_).parameters
    except (TypeError, ValueError):
        return False
    required = [parameters.get(name) for name in ("require_terminal", "owner_worker_id")]
    if all(parameter is not None and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY) for parameter in required):
        return True
    if any(parameter is not None and parameter.kind is inspect.Parameter.POSITIONAL_ONLY for parameter in required):
        return False
    if not any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return False
    implementation_owner = next(
        (candidate for candidate in type(store).__mro__ if "update_run_completion" in candidate.__dict__),
        None,
    )
    return bool(implementation_owner and implementation_owner.__dict__.get("supports_terminal_completion_kwargs", False))


@dataclass(frozen=True)
class TerminalCommitProof:
    """Process-local proof of an acknowledged terminal transition."""

    status: RunStatus
    error: str | None
    stop_reason: str | None
    goal_verdict: dict[str, Any] | None
    final_output: dict[str, Any] | None = None


def _approval_request_ids(metadata: Mapping[str, Any]) -> ApprovalIdentity | None:
    payload = metadata.get("hitl_approval")
    if not isinstance(payload, Mapping) or not isinstance(payload.get("actions"), list):
        return None
    if legacy := legacy_rejection(payload):
        return legacy
    request_ids: dict[str, str] = {}
    for action in payload["actions"]:
        if not isinstance(action, Mapping):
            return None
        call_id = action.get("tool_call_id")
        request_id = action.get("request_id")
        if not isinstance(call_id, str) or not isinstance(request_id, str) or call_id in request_ids:
            return None
        request_ids[call_id] = request_id
    return request_ids


def _approval_request_id(metadata: Mapping[str, Any]) -> str | None:
    payload = metadata.get("hitl_approval")
    if not isinstance(payload, Mapping):
        return None
    request_id = payload.get("request_id")
    return request_id if isinstance(request_id, str) else None


@dataclass
class RunRecord:
    """Mutable record for a single run."""

    run_id: str
    thread_id: str
    assistant_id: str | None
    status: RunStatus
    on_disconnect: DisconnectMode
    operation_kind: ThreadOperationKind = ThreadOperationKind.run
    multitask_strategy: str = "reject"
    metadata: dict = field(default_factory=dict)
    kwargs: dict = field(default_factory=dict)
    user_id: str | None = None
    created_at: str = ""
    updated_at: str = ""
    task: asyncio.Task | None = field(default=None, repr=False)
    # Serializes startup if an admitted run is ever handed to more than one worker path.
    start_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    abort_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    abort_action: str = "interrupt"
    coordination_shutdown: bool = False
    error: str | None = None
    model_name: str | None = None
    store_only: bool = False
    final_checkpoint_id: str | None = field(default=None, kw_only=True)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    llm_call_count: int = 0
    lead_agent_tokens: int = 0
    subagent_tokens: int = 0
    middleware_tokens: int = 0
    # Per-model token breakdown
    token_usage_by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    message_count: int = 0
    last_ai_message: str | None = None
    first_human_message: str | None = None
    finalizing: bool = False
    owner_worker_id: str | None = None
    run_incarnation: str | None = None
    producer_epoch: str | None = None
    evidence_retention_revision: int = 0
    lease_expires_at: str | None = None
    # Process-local fencing signal. Once set, this worker must not perform
    # further durable run/thread finalization because its lease ownership is
    # either known to be lost or could not be confirmed before expiry.
    ownership_lost: bool = False
    stop_reason: str | None = None
    goal_verdict: dict[str, Any] | None = None
    final_output: dict[str, Any] | None = field(default=None, kw_only=True, repr=False)
    _pending_final_output: dict[str, Any] | None = field(default=None, init=False, repr=False)
    human_input_request: dict[str, Any] | None = None
    terminal_status_persisted: bool = True
    # Process-local finalization barrier for a worker-installed scheduled goal.
    scheduled_goal_cleanup_pending: bool = False
    # Process-local renewal barrier: the worker stages its terminal status in
    # memory and commits it only at the end of finalization, so the durable row
    # stays active and its lease must keep renewing until that commit.
    terminal_commit_pending: bool = False
    # An interrupted ACK does not authorize completion of an unfinished rollback.
    rollback_finalization_pending: bool = False
    terminal_commit_proof: TerminalCommitProof | None = field(default=None, repr=False)
    # A paused worker may still be confirming its waiting_for_input event when
    # an answered ACK supersedes that outcome. Only that active worker may use
    # this prior proof to finish its already-started finalization.
    paused_worker_terminal_proof: TerminalCommitProof | None = field(default=None, repr=False)
    terminal_status_revision: int = field(default=0, repr=False)
    idempotency_key: str | None = None
    idempotency_request: dict[str, Any] | None = None
    # True only on the caller that recovered an existing idempotent admission;
    # that caller must not attach a second worker to the durable run.
    idempotency_reused: bool = False
    evidence_origin: str = "unknown"
    evidence_agent_id: str | None = None
    agent_name: str | None = None
    agent_owner_user_id: str | None = None
    # Set by a thread deletion that arrived while this record's worker task was
    # still running its finalize tail. The record stays registered so that tail
    # keeps a target for its manager-mediated writes, but every public read
    # treats it as gone and the task's completion evicts it immediately instead
    # of waiting for ``cleanup()``'s delay.
    evicted: bool = field(default=False, repr=False)


@dataclass(frozen=True)
class ApprovalAnswerHandle:
    """The exact answered pause needed to roll back a failed worker attachment."""

    run_id: str
    original_metadata: dict[str, Any]
    answered_metadata: dict[str, Any]
    answered_updated_at: str
    record: RunRecord = field(repr=False, compare=False)
    previous_updated_at: str = field(repr=False, compare=False)
    previous_terminal_proof: TerminalCommitProof | None = field(repr=False, compare=False)
    previous_terminal_revision: int = field(repr=False, compare=False)
    previous_terminal_persisted: bool = field(repr=False, compare=False)
    previous_terminal_commit_pending: bool = field(repr=False, compare=False)
    previous_paused_worker_proof: TerminalCommitProof | None = field(repr=False, compare=False)
    answered_revision: int = field(repr=False, compare=False)


class RunStartOutcome(StrEnum):
    """Result of the pending-to-running startup barrier."""

    started = "started"
    cancelled = "cancelled"


class RunStartupError(RuntimeError):
    """Raised when durable startup cannot be resolved safely."""


OrphanRecoveryCallback = Callable[[list[RunRecord]], Awaitable[None]]


class RunManager:
    """In-memory run registry with optional persistent RunStore backing.

    All mutations are protected by an asyncio lock. When a ``store`` is
    provided, serializable metadata is also persisted to the store so
    that run history survives process restarts.
    """

    def __init__(
        self,
        store: RunStore | None = None,
        *,
        persistence_retry_policy: PersistenceRetryPolicy | None = None,
        worker_id: str | None = None,
        run_ownership_config: RunOwnershipConfig | None = None,
        event_store: RunEventStore | None = None,
        recovery_terminal_publisher: RecoveryTerminalPublisher | None = None,
        on_orphans_recovered: OrphanRecoveryCallback | None = None,
    ) -> None:
        self._runs: dict[str, RunRecord] = {}
        # Secondary index: thread_id -> insertion-ordered run_id set (a dict is
        # used as an ordered set), maintained in lockstep with ``_runs`` so
        # per-thread queries avoid O(total in-memory runs) full scans while
        # preserving ``_runs`` iteration order (see ``_thread_records_locked``).
        self._runs_by_thread: dict[str, dict[str, None]] = {}
        self._lock = asyncio.Lock()
        self._admission_locks = AsyncKeyedLockTable[str]()
        self._snapshot_locks = AsyncKeyedLockTable[str]()
        self._pending_admissions: dict[str, dict[str, int]] = {}
        # Only operations whose bodies have exited enter this ledger. Retain
        # their captured owner without retaining the completed request task.
        # A later same-thread admission retries release under its existing gate.
        self._pending_operation_releases: dict[str, dict[str, str | None]] = {}
        self._store = store
        self._persistence_retry_policy = persistence_retry_policy or PersistenceRetryPolicy()
        self._worker_id = worker_id or _generate_worker_id()
        self._run_ownership_config = run_ownership_config
        self._event_store = event_store
        self._recovery_terminal_publisher = recovery_terminal_publisher
        if self._recovery_terminal_publisher is None and event_store is not None and store is not None:
            self._recovery_terminal_publisher = RecoveryTerminalPublisher(event_store, store)
        self._on_orphans_recovered = on_orphans_recovered
        self._heartbeat_task: asyncio.Task | None = None
        self._heartbeat_stop: asyncio.Event | None = None
        self._orphan_recovery_task: asyncio.Task[None] | None = None
        self._terminal_attempts: dict[str, set[asyncio.Future[bool]]] = {}
        self._lease_checks: dict[str, asyncio.Task[None]] = {}
        self._lease_operations: dict[str, asyncio.Task] = {}
        self._lease_deadlines: dict[str, asyncio.TimerHandle] = {}
        # Evictions queued by a deleted thread's finishing finalize tail. Held so
        # the loop cannot garbage-collect them before they drop the record.
        self._tail_evictions: set[asyncio.Task] = set()

    @asynccontextmanager
    async def _admission_scope(self, thread_id: str, run_id: str) -> AsyncIterator[None]:
        # Manager state is owned by one event loop. Register before the first
        # await so readers of a preallocated ID also wait for its publication.
        threads = self._pending_admissions.setdefault(run_id, {})
        threads[thread_id] = threads.get(thread_id, 0) + 1
        try:
            async with self._admission_locks.hold(thread_id):
                yield
        finally:
            threads[thread_id] -= 1
            if not threads[thread_id]:
                del threads[thread_id]
            if not threads:
                self._pending_admissions.pop(run_id, None)

    @asynccontextmanager
    async def _run_scope(self, run_id: str) -> AsyncIterator[None]:
        threads = set(self._pending_admissions.get(run_id, ()))
        record = self._runs.get(run_id)
        if record is not None:
            threads.add(record.thread_id)
        async with AsyncExitStack() as stack:
            for thread_id in sorted(threads):
                await stack.enter_async_context(self._admission_locks.hold(thread_id))
            yield

    @asynccontextmanager
    async def _run_registry_lock(self, run_id: str) -> AsyncIterator[None]:
        async with self._run_scope(run_id), self._lock:
            yield

    @asynccontextmanager
    async def _thread_registry_lock(self, thread_id: str) -> AsyncIterator[None]:
        async with self._admission_locks.hold(thread_id), self._lock:
            yield

    def _index_run_locked(self, record: RunRecord) -> None:
        """Register *record* in the thread index. Caller must hold ``self._lock``."""
        self._runs_by_thread.setdefault(record.thread_id, {})[record.run_id] = None

    def _unindex_run_locked(self, run_id: str, thread_id: str) -> None:
        """Drop *run_id* from the thread index. Caller must hold ``self._lock``."""
        self._clear_lease_deadline(run_id)
        bucket = self._runs_by_thread.get(thread_id)
        if bucket is not None:
            bucket.pop(run_id, None)
            if not bucket:
                self._runs_by_thread.pop(thread_id, None)

    def _thread_records_locked(self, thread_id: str) -> list[RunRecord]:
        """Return live in-memory records for *thread_id*. Caller must hold ``self._lock``.

        Uses the ``_runs_by_thread`` index for O(runs-in-thread) lookup instead of
        scanning every in-memory run. Correctness rests on the index and ``_runs``
        being mutated in lockstep under ``self._lock`` (no ``await`` between the two
        writes), so any holder of the lock sees them agree. The ``self._runs.get``
        filter is defense-in-depth, not reconciliation: it drops a stale id still in
        the index but already gone from ``_runs``, yet it cannot recover a run that is
        in ``_runs`` but missing from the index (such a run would be silently
        omitted). It guards only that one direction, should a future refactor ever
        break the lockstep invariant.
        """
        run_ids = self._runs_by_thread.get(thread_id)
        if not run_ids:
            return []
        return [record for run_id in run_ids if (record := self._runs.get(run_id)) is not None]

    def _store_put_payload(self, record: RunRecord, *, error: str | None = None, stop_reason: str | None = None) -> dict[str, Any]:
        payload = {
            "thread_id": record.thread_id,
            "assistant_id": record.assistant_id,
            "status": record.status.value,
            "operation_kind": record.operation_kind.value,
            "multitask_strategy": record.multitask_strategy,
            "metadata": record.metadata or {},
            "kwargs": record.kwargs or {},
            "error": error if error is not None else record.error,
            "created_at": record.created_at,
            "model_name": record.model_name,
            "owner_worker_id": record.owner_worker_id,
            "lease_expires_at": record.lease_expires_at,
            "idempotency_key": record.idempotency_key,
            "goal_verdict": record.goal_verdict,
        }
        # Missing-row recovery needs the original rollback even after the
        # terminal write was acknowledged and only statistics are pending.
        if record.status == RunStatus.error and record.abort_action == "rollback" and record.abort_event.is_set() and self._store is not None and _store_supports_keyword(self._store, "put", "rolled_back"):
            payload["rolled_back"] = True
        if record.evidence_origin != "unknown":
            payload["evidence_origin"] = record.evidence_origin
        if record.evidence_agent_id is not None:
            payload["evidence_agent_id"] = record.evidence_agent_id
        if record.agent_name is not None:
            payload["agent_name"] = record.agent_name
        if record.agent_owner_user_id is not None:
            payload["agent_owner_user_id"] = record.agent_owner_user_id
        if record.idempotency_request is not None:
            payload["idempotency_request"] = record.idempotency_request
        if record.final_output is not None:
            payload["final_output"] = copy.deepcopy(record.final_output)
        if record.user_id is not None:
            payload["user_id"] = record.user_id
        if record.stop_reason is not None:
            payload["stop_reason"] = record.stop_reason
        return payload

    @staticmethod
    def _terminal_row_matches_payload(
        row: dict[str, Any],
        payload: dict[str, Any],
    ) -> bool:
        return all(
            row.get(key) == payload.get(key)
            for key in (
                "created_at",
                "thread_id",
                "user_id",
                "owner_worker_id",
                "status",
                "error",
                "stop_reason",
                "goal_verdict",
                "final_output",
            )
        )

    async def _call_store_with_retry(
        self,
        operation_name: str,
        run_id: str,
        operation: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Run a short store operation with bounded retries for SQLite pressure."""
        policy = self._persistence_retry_policy
        attempt = 1
        delay = policy.initial_delay
        while True:
            try:
                return await operation()
            except Exception as exc:
                retryable = _is_retryable_persistence_error(exc)
                if attempt >= policy.max_attempts or not retryable:
                    raise
                logger.warning(
                    "Transient persistence failure during %s for run %s (attempt %d/%d); retrying",
                    operation_name,
                    run_id,
                    attempt,
                    policy.max_attempts,
                    exc_info=True,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                delay = min(policy.max_delay, delay * policy.backoff_factor if delay else policy.initial_delay)
                attempt += 1

    def _warn_recovery_type_error(self, method: str, run_id: str) -> None:
        logger.warning(
            "TypeError calling %s.%s for run %s with the 'recovery' keyword. Check that any wrapper forwards it to a store that supports it.",
            type(self._store).__name__,
            method,
            run_id,
            exc_info=True,
        )

    async def _persist_snapshot_to_store(
        self,
        run_id: str,
        payload: dict[str, Any],
        *,
        on_persisted: Callable[[dict[str, Any] | None], None] | None = None,
        recovery: RunRecovery | None = None,
    ) -> bool:
        """Best-effort persist a previously captured run snapshot."""
        if self._store is None:
            return True
        if recovery is not None:
            # An ownerless run must not inherit an ambient request user.
            payload = {**payload, "user_id": recovery.user_id}
            if _store_supports_keyword(self._store, "put", "recovery"):
                payload["recovery"] = recovery
        try:
            admitted = await self._call_store_with_retry(
                "put",
                run_id,
                lambda: self._store.put(run_id, **payload),
            )
            # A matching row can be our own retry after a lost acknowledgement.
            # Don't apply the old counters if a different run won the insert.
            if "recovery" in payload and isinstance(admitted, dict) and not self._terminal_row_matches_payload(admitted, payload):
                return False
            if on_persisted is not None:
                on_persisted(admitted)
            return True
        except Exception as exc:
            if isinstance(exc, TypeError) and "recovery" in payload:
                self._warn_recovery_type_error("put", run_id)
            else:
                logger.warning("Failed to persist run %s to store", run_id, exc_info=True)
            return False

    async def _persist_snapshot_with_reconciliation(
        self,
        run_id: str,
        payload: dict[str, Any],
        *,
        on_persisted: Callable[[dict[str, Any] | None], None] | None = None,
    ) -> bool:
        """Persist a snapshot, repairing it if the live record advances during store I/O."""
        while True:
            if not await self._persist_snapshot_to_store(run_id, payload, on_persisted=on_persisted):
                return False
            async with self._lock:
                record = self._runs.get(run_id)
                if record is None or record.ownership_lost or self._store is None:
                    return True
                latest_payload = self._store_put_payload(record)
                if latest_payload == payload:
                    return True
                payload = latest_payload

    async def _persist_new_run_to_store(self, record: RunRecord) -> None:
        """Persist a newly created run record to the backing store.

        Initial run creation is part of the run visibility boundary: callers
        should not observe a run in memory unless its backing store row exists.
        Unlike follow-up status/model updates, failures are propagated so the
        caller can treat creation as failed. The caller keeps the record private
        until this method returns successfully.
        """
        if self._store is None:
            return
        admitted = await self._call_store_with_retry(
            "put",
            record.run_id,
            lambda: self._store.put(record.run_id, **self._store_put_payload(record)),
        )
        self._bind_admitted_producer(record, admitted)

    def _bind_admitted_producer(self, record: RunRecord, row: dict | None) -> None:
        # Bind only a successful local admission, never snapshot recreation or a
        # same-status historical row read. Unsupported stores remain legacy.
        if self._store is None or getattr(self._store, "supports_event_producer_fencing", False) is not True:
            return
        if row is None or row.get("run_id") != record.run_id or row.get("owner_worker_id") != self._worker_id or row.get("thread_id") != record.thread_id or row.get("user_id") != record.user_id:
            raise RunStartupError("Run producer admission identity could not be bound")
        record.run_incarnation = row.get("run_incarnation")
        record.producer_epoch = row.get("producer_epoch")
        record.evidence_retention_revision = row.get("evidence_retention_revision", 0)

    async def _persist_to_store(self, record: RunRecord, *, error: str | None = None) -> bool:
        """Best-effort persist run record to backing store."""
        return await self._persist_snapshot_to_store(
            record.run_id,
            self._store_put_payload(record, error=error),
        )

    @staticmethod
    def _terminal_outcome(
        record: RunRecord, status: RunStatus | None = None, *, error: str | None = None, stop_reason: str | None = None, goal_verdict: dict[str, Any] | None = None, final_output: dict[str, Any] | None = None
    ) -> TerminalCommitProof:
        status = status or record.status
        if status in (RunStatus.success, RunStatus.waiting_for_input):
            final_output = final_output or record._pending_final_output or record.final_output
        else:
            final_output = None
        return TerminalCommitProof(
            status,
            error if error is not None else record.error,
            stop_reason if stop_reason is not None else record.stop_reason,
            copy.deepcopy(goal_verdict if goal_verdict is not None else record.goal_verdict),
            copy.deepcopy(final_output),
        )

    def _has_terminal_ack(self, record: RunRecord, outcome: TerminalCommitProof | None = None) -> bool:
        return not record.ownership_lost and (outcome or self._terminal_outcome(record)) == record.terminal_commit_proof

    def _has_final_terminal_ack(self, record: RunRecord) -> bool:
        return not record.rollback_finalization_pending and self._has_terminal_ack(record)

    def _confirmed_terminal_time(self, record: RunRecord) -> str | None:
        if record.status in (RunStatus.pending, RunStatus.running):
            return None
        return record.updated_at if record.terminal_status_persisted or self._has_terminal_ack(record) else None

    @staticmethod
    def _active_paused_worker_status(record: RunRecord) -> str | None:
        proof = record.paused_worker_terminal_proof
        if proof is None or proof.status != RunStatus.waiting_for_input or record.status != RunStatus.success or record.task is None or record.task.done():
            return None
        return proof.status.value

    def terminal_event_status(self, record: RunRecord) -> str | None:
        """Return an attributable final outcome for this local worker only."""
        if self._runs.get(record.run_id) is not record or record.store_only or record.owner_worker_id != self._worker_id or record.status in (RunStatus.pending, RunStatus.running) or not self._has_final_terminal_ack(record):
            return None
        return self._active_paused_worker_status(record) or record.status.value

    def can_release_terminal_barrier(self, record: RunRecord) -> bool:
        """Keep durable ownership barriers through rollback's final error ACK."""
        return not self.heartbeat_enabled or self._store is None or record.ownership_lost or self._has_final_terminal_ack(record)

    def _begin_terminal_attempt(self, record: RunRecord) -> asyncio.Future[bool]:
        future = asyncio.get_running_loop().create_future()
        self._terminal_attempts.setdefault(record.run_id, set()).add(future)
        record.terminal_commit_pending = True
        return future

    def _end_terminal_attempt(self, record: RunRecord, future: asyncio.Future[bool], committed: bool) -> None:
        future.set_result(committed)
        attempts = self._terminal_attempts[record.run_id]
        attempts.remove(future)
        if not attempts:
            self._terminal_attempts.pop(record.run_id)

    def _acknowledge_terminal(self, record: RunRecord, outcome: TerminalCommitProof, staged_revision: int) -> None:
        if self._runs.get(record.run_id) is not record or record.ownership_lost:
            return
        # Publish the acknowledged outcome without an await. A stale durable
        # ACK must not replace a newer answered/error outcome or its persistence
        # barrier. Storeless transitions are synchronous and retain mutability.
        previous = record.terminal_commit_proof
        if self._store is not None and previous is not None and previous.status != RunStatus.interrupted and staged_revision < record.terminal_status_revision:
            return
        if self._store is None or previous is None or previous.status == RunStatus.interrupted or outcome.status != RunStatus.interrupted:
            record.terminal_commit_proof = outcome
        authoritative = record.terminal_commit_proof
        if authoritative.status != RunStatus.interrupted or record.terminal_status_revision == staged_revision:
            record.status = authoritative.status
            record.error = authoritative.error
            record.stop_reason = authoritative.stop_reason
            record.goal_verdict = copy.deepcopy(authoritative.goal_verdict)
            record.final_output = copy.deepcopy(authoritative.final_output)
            record._pending_final_output = None
        if authoritative.status == RunStatus.error:
            record.rollback_finalization_pending = False
        record.terminal_status_persisted = self._has_final_terminal_ack(record)
        if record.terminal_status_persisted:
            record.terminal_commit_pending = False
            self._clear_lease_deadline(record.run_id)
        record.updated_at = _now_iso()

    async def _terminal_operation(self, record: RunRecord, outcome: TerminalCommitProof, operation: Callable[[], Awaitable[Any]], *, cas: bool = False) -> Any:
        future = self._begin_terminal_attempt(record)
        staged_revision = record.terminal_status_revision
        committed = False
        try:
            result = await operation()
            committed = result.finalized is True if cas else result is True
            if committed:
                self._acknowledge_terminal(record, outcome, staged_revision)
            return result
        finally:
            self._end_terminal_attempt(record, future, committed)

    async def _atomic_replacement(self, candidates: list[RunRecord], action: str, operation: Callable[[], Awaitable[Any]]) -> Any:
        """Attribute returned claims while the caller holds the admission lock."""
        attempts = [(r, r.terminal_commit_pending, self._begin_terminal_attempt(r), r.terminal_status_revision) for r in candidates]
        claimed: dict[str, dict] = {}
        try:
            result = await operation()
            claimed = {row["run_id"]: row for row in result[1]}
            for record, _, _, revision in attempts:
                row = claimed.get(record.run_id)
                if row is None or row.get("status") != "interrupted" or row.get("owner_worker_id") != self._worker_id or row.get("thread_id") != record.thread_id:
                    continue
                if record.ownership_lost:
                    continue
                # The error writer may have ACKed while this older admission
                # was awaiting its response. Do not restart cancellation after
                # that final outcome, even though this claim also committed.
                if record.terminal_commit_proof is not None and record.terminal_commit_proof.status != RunStatus.interrupted:
                    continue
                task_active = record.task is not None and not record.task.done()
                # The durable row holds the winning action: a peer may have
                # accepted a different action before this claim, and first
                # action wins. The worker executes abort_action, so it must
                # observe the same winner peers read from the row.
                effective_action = row.get("cancel_action") or action
                record.rollback_finalization_pending = effective_action == "rollback" and task_active
                outcome = TerminalCommitProof(RunStatus.interrupted, row.get("error"), row.get("stop_reason"), copy.deepcopy(row.get("goal_verdict")))
                self._acknowledge_terminal(record, outcome, revision)
                record.abort_action = effective_action
                record.abort_event.set()
                if task_active and not record.finalizing:
                    record.task.cancel()
                record.finalizing = task_active
            return result
        finally:
            for record, was_pending, future, revision in attempts:
                row = claimed.get(record.run_id)
                committed = row is not None and row.get("status") == "interrupted" and row.get("owner_worker_id") == self._worker_id and row.get("thread_id") == record.thread_id
                self._end_terminal_attempt(record, future, committed)
                if not committed and not self._terminal_attempts.get(record.run_id) and record.terminal_status_revision == revision and not record.ownership_lost:
                    record.terminal_commit_pending = was_pending

    async def _fence_unconfirmed_terminal(self, record: RunRecord) -> None:
        deadline = self._parse_lease_deadline(record.lease_expires_at)
        remaining = max(0.0, (deadline - datetime.now(UTC)).total_seconds()) if deadline else 0.0
        if await self._release_confirmed_terminal_barrier(record, timeout=remaining):
            return
        await self._mark_ownership_lost(record, reason="This worker's terminal write was rejected or could not be confirmed.", require_active=False)

    @staticmethod
    def _status_fields(record: RunRecord, outcome: TerminalCommitProof) -> dict[str, Any]:
        """Snapshot optional fields before the first store attempt or retry."""
        fields: dict[str, Any] = {}
        if outcome.goal_verdict is not None:
            fields["goal_verdict"] = copy.deepcopy(outcome.goal_verdict)
        if outcome.final_output is not None:
            fields["final_output"] = copy.deepcopy(outcome.final_output)
        if outcome.status == RunStatus.waiting_for_input and record.metadata:
            # The approval answer checks the request ID on the paused row.
            fields["pause_metadata"] = copy.deepcopy(record.metadata)
        return fields

    async def _persist_status(self, record: RunRecord, status: RunStatus, *, error: str | None = None, stop_reason: str | None = None) -> bool:
        """Best-effort persist a status transition to the backing store."""
        if record.ownership_lost:
            logger.warning(
                "Skipped status update to %s for run %s after lease ownership was lost",
                status.value,
                record.run_id,
            )
            return False
        terminal = status not in (RunStatus.pending, RunStatus.running)
        outcome = self._terminal_outcome(record, status, error=error, stop_reason=stop_reason)
        staged_revision = record.terminal_status_revision
        if self._store is None:
            if terminal and not record.store_only:
                self._acknowledge_terminal(record, outcome, staged_revision)
            return True
        fields = self._status_fields(record, outcome)
        # Local rollback can settle as error without going through request_cancel.
        # Persist its cause with the terminal write so recovery can distinguish an ordinary failure.
        if status == RunStatus.error and record.abort_action == "rollback" and record.abort_event.is_set() and _store_supports_keyword(self._store, "update_status", "rolled_back"):
            fields["rolled_back"] = True
        if self.heartbeat_enabled and not record.store_only:
            if terminal and self._has_terminal_ack(record, outcome):
                return True

            async def operation():
                return await self._call_store_with_retry(
                    "update_status",
                    record.run_id,
                    lambda: self._store.update_status(
                        record.run_id,
                        status.value,
                        error=outcome.error,
                        stop_reason=outcome.stop_reason,
                        owner_worker_id=self._worker_id,
                        **fields,
                    ),
                )

            try:
                updated = await self._terminal_operation(record, outcome, operation) if terminal else await operation()
                if updated is True and not record.ownership_lost:
                    return True
            except asyncio.CancelledError:
                if terminal:
                    await self._fence_unconfirmed_terminal(record)
                raise
            except Exception:
                logger.warning("Unable to confirm owned status write for run %s", record.run_id, exc_info=True)
            if terminal:
                await self._fence_unconfirmed_terminal(record)
            return False
        row_recovery_payload = self._store_put_payload(record, error=error, stop_reason=stop_reason)
        row_recovery_payload["status"] = status.value
        if outcome.final_output is not None:
            row_recovery_payload["final_output"] = outcome.final_output
        recovered_updated_at = self._confirmed_terminal_time(record) if record.status == status else None
        try:
            updated = await self._call_store_with_retry(
                "update_status",
                record.run_id,
                lambda: self._store.update_status(record.run_id, status.value, error=error, stop_reason=stop_reason, **fields),
            )
            # Preserve legacy single-worker recovery below, but only an explicit
            # successful write can authorize a new terminal event. A matching row
            # or a legacy None return does not attribute the commit to us.
            if terminal and updated is True and not record.store_only:
                self._acknowledge_terminal(record, outcome, staged_revision)
            if updated is None and outcome.final_output is not None:
                return False
            if updated is False:
                # ``update_status`` is now guarded by ``status IN ('pending','running')``.
                # False can mean either:
                #   (a) the row was never persisted (initial ``put()`` failed) → recreate.
                #   (b) the row is terminal — either a peer takeover (``error``)
                #       or a local cancel/completion race (``interrupted`` /
                #       ``success``). The log severity branches on which.
                existing = await self._store.get(record.run_id, user_id=record.user_id)
                if existing is not None:
                    existing_status = existing.get("status")
                    if existing_status == status.value and self._terminal_row_matches_payload(
                        existing,
                        row_recovery_payload,
                    ):
                        logger.info(
                            "Run %s status update to %s was already persisted",
                            record.run_id,
                            status.value,
                        )
                    elif existing_status == "error":
                        logger.warning(
                            "Run %s status update to %s skipped: store row already at error (peer takeover)",
                            record.run_id,
                            status.value,
                        )
                        if self.heartbeat_enabled and not record.store_only:
                            await self._mark_ownership_lost(
                                record,
                                reason="A peer terminalized the run before this worker could persist its outcome.",
                                require_active=False,
                            )
                        return False
                    else:
                        logger.info(
                            "Run %s status update to %s skipped: store row already at %s (local cancel/completion race)",
                            record.run_id,
                            status.value,
                            existing_status,
                        )
                        return False
                else:
                    recovery = RunRecovery.from_snapshot(row_recovery_payload, recovered_updated_at)
                    if not await self._persist_snapshot_to_store(record.run_id, row_recovery_payload, recovery=recovery):
                        return False
                # A confirmed row can satisfy a read without authorizing a new terminal event.
                if outcome.final_output is not None and record.terminal_status_revision == staged_revision:
                    record.final_output = outcome.final_output
                    record._pending_final_output = None
            return True
        except Exception:
            logger.warning("Failed to persist status update for run %s", record.run_id, exc_info=True)
            return False

    @staticmethod
    def _record_from_store(row: dict[str, Any]) -> RunRecord:
        """Build a read-only runtime record from a serialized store row.

        The result is a detached ``store_only`` snapshot. Never register it in
        ``_runs``: only the owning worker's task lifecycle updates and removes
        local records, so a registered snapshot would never leave.

        NULL status/on_disconnect columns (e.g. from rows written before those
        columns were added) default to ``pending`` and ``cancel`` respectively.
        """
        return RunRecord(
            run_id=row["run_id"],
            thread_id=row["thread_id"],
            assistant_id=row.get("assistant_id"),
            status=RunStatus(row.get("status") or RunStatus.pending.value),
            on_disconnect=DisconnectMode(row.get("on_disconnect") or DisconnectMode.cancel.value),
            operation_kind=ThreadOperationKind(row.get("operation_kind") or ThreadOperationKind.run.value),
            multitask_strategy=row.get("multitask_strategy") or "reject",
            metadata=row.get("metadata") or {},
            kwargs=row.get("kwargs") or {},
            created_at=row.get("created_at") or "",
            updated_at=row.get("updated_at") or "",
            user_id=row.get("user_id"),
            error=row.get("error"),
            model_name=row.get("model_name"),
            store_only=True,
            total_input_tokens=row.get("total_input_tokens") or 0,
            total_output_tokens=row.get("total_output_tokens") or 0,
            total_tokens=row.get("total_tokens") or 0,
            llm_call_count=row.get("llm_call_count") or 0,
            lead_agent_tokens=row.get("lead_agent_tokens") or 0,
            subagent_tokens=row.get("subagent_tokens") or 0,
            middleware_tokens=row.get("middleware_tokens") or 0,
            token_usage_by_model=row.get("token_usage_by_model") or {},
            message_count=row.get("message_count") or 0,
            last_ai_message=row.get("last_ai_message"),
            first_human_message=row.get("first_human_message"),
            owner_worker_id=row.get("owner_worker_id"),
            run_incarnation=row.get("run_incarnation"),
            producer_epoch=row.get("producer_epoch"),
            evidence_retention_revision=row.get("evidence_retention_revision", 0),
            evidence_origin=row.get("evidence_origin") or "unknown",
            evidence_agent_id=row.get("evidence_agent_id"),
            agent_name=row.get("agent_name"),
            agent_owner_user_id=row.get("agent_owner_user_id"),
            lease_expires_at=row.get("lease_expires_at"),
            stop_reason=row.get("stop_reason"),
            goal_verdict=row.get("goal_verdict"),
            final_output=copy.deepcopy(row.get("final_output")),
            idempotency_key=row.get("idempotency_key"),
            idempotency_request=row.get("idempotency_request"),
        )

    async def update_run_completion(self, run_id: str, **kwargs) -> None:
        """Persist token usage and completion data to the backing store."""
        # Only an uncommitted single-worker transition can supply an output here.
        kwargs.pop("final_output", None)
        row_recovery_payload: dict[str, Any] | None = None
        recovered_updated_at: str | None = None
        record: RunRecord | None = None
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is not None and record.ownership_lost:
                logger.warning("Skipped completion persistence for run %s after lease ownership was lost", run_id)
                return
            paused_worker_status = self._active_paused_worker_status(record) if record is not None else None
            stale_paused_completion = paused_worker_status is not None and kwargs.get("status") == paused_worker_status
            if self.heartbeat_enabled and self._store is not None:
                if record is None or record.store_only or not self._has_final_terminal_ack(record) or (kwargs.get("status") != record.status.value and not stale_paused_completion):
                    logger.warning("Skipped completion data without an attributable terminal ack for run %s", run_id)
                    return
                if any(kwargs.get(key) is not None and kwargs[key] != getattr(record, key) for key in ("error", "stop_reason", "goal_verdict")):
                    logger.warning("Skipped completion data that changes the acknowledged outcome for run %s", run_id)
                    return
            if stale_paused_completion:
                # The answered row is already successful. The paused worker's
                # stale status only attributes its finalization; completion
                # metadata must target the acknowledged row, not resurrect it.
                kwargs["status"] = record.status.value
            if record is not None:
                if not self.heartbeat_enabled and not record.terminal_status_persisted and kwargs.get("status") == RunStatus.waiting_for_input.value:
                    # Completion can publish the pause after a failed status write.
                    kwargs["pause_metadata"] = copy.deepcopy(record.metadata)
                if record.goal_verdict is not None:
                    # This fallback can be the first successful terminal write
                    # after a transient status-store failure. Carry the verdict
                    # in that same update rather than leaving a success gap.
                    kwargs.setdefault("goal_verdict", copy.deepcopy(record.goal_verdict))
                for key, value in kwargs.items():
                    if key in ("status", "updated_at"):
                        continue
                    if hasattr(record, key) and value is not None:
                        setattr(record, key, value)
                # A staged outcome may still need its first durable write.
                # Late statistics must preserve an acknowledged terminal time.
                recovered_updated_at = self._confirmed_terminal_time(record)
                if recovered_updated_at is None:
                    record.updated_at = _now_iso()
                row_recovery_payload = self._store_put_payload(record, error=kwargs.get("error"))
                if self._store is not None and not self.heartbeat_enabled and not record.terminal_status_persisted and kwargs.get("status") == record.status.value:
                    if record.stop_reason and _store_supports_keyword(self._store, "update_run_completion", "stop_reason"):
                        kwargs["stop_reason"] = record.stop_reason
                    if record.status == RunStatus.error and record.abort_action == "rollback" and record.abort_event.is_set():
                        if _store_supports_keyword(self._store, "update_run_completion", "rolled_back"):
                            kwargs["rolled_back"] = True
                if not self.heartbeat_enabled and record._pending_final_output is not None and kwargs.get("status") == record.status.value:
                    kwargs["final_output"] = row_recovery_payload["final_output"] = copy.deepcopy(record._pending_final_output)
        if self._store is None:
            return
        if self.heartbeat_enabled:
            if record is None or record.store_only or not self._has_final_terminal_ack(record) or kwargs.get("status") != record.status.value:
                logger.warning("Skipped completion data without an attributable terminal ack for run %s", run_id)
                return
            if not _store_supports_terminal_completion(self._store):
                logger.warning(
                    "Skipped terminal completion metadata for run %s: Store %s must explicitly support require_terminal and owner_worker_id or declare supports_terminal_completion_kwargs on the class defining update_run_completion",
                    run_id,
                    type(self._store).__name__,
                )
                return
            try:
                updated = await self._call_store_with_retry(
                    "update_run_completion",
                    run_id,
                    lambda: self._store.update_run_completion(run_id, require_terminal=True, owner_worker_id=self._worker_id, **kwargs),
                )
                if updated is not True:
                    logger.warning("Terminal completion metadata was not updated for run %s", run_id)
            except Exception:
                logger.warning("Failed to persist terminal completion metadata for run %s", run_id, exc_info=True)
            return
        try:
            updated = await self._call_store_with_retry(
                "update_run_completion",
                run_id,
                lambda: self._store.update_run_completion(run_id, **kwargs),
            )
            if updated is None and "final_output" in kwargs:
                return
            if updated is False:
                if row_recovery_payload is None:
                    logger.warning("Failed to recreate missing run %s for completion persistence", run_id)
                    return
                # The request may have ended. Pass the captured owner even when it is None.
                existing = await self._store.get(run_id, user_id=row_recovery_payload.get("user_id"))
                requested_status = kwargs.get("status")
                if existing is not None and existing.get("status") != requested_status:
                    existing_status = existing.get("status")
                    logger.warning(
                        "Run completion update for %s skipped because store row is already at %s",
                        run_id,
                        existing_status,
                    )
                    if existing_status == "error" and record is not None and self.heartbeat_enabled:
                        await self._mark_ownership_lost(
                            record,
                            reason="A peer terminalized the run before completion data was persisted.",
                            require_active=False,
                        )
                    return
                if existing is not None and not self._terminal_row_matches_payload(existing, row_recovery_payload):
                    return
                recovery = RunRecovery.from_snapshot(row_recovery_payload, recovered_updated_at)
                if existing is None and not await self._persist_snapshot_to_store(run_id, row_recovery_payload, recovery=recovery):
                    return
                # Recovery included the terminal payload. Retry statistics only,
                # fenced against a replacement between recovery and this write.
                kwargs.pop("final_output", None)
                if _store_supports_keyword(self._store, "update_run_completion", "recovery"):
                    kwargs["recovery"] = recovery
                recovered = await self._call_store_with_retry(
                    "update_run_completion",
                    run_id,
                    lambda: self._store.update_run_completion(run_id, **kwargs),
                )
                if recovered is False:
                    logger.warning("Run completion update for %s affected no rows after row recreation", run_id)
                    return
            if record is not None and kwargs.get("status") in (None, record.status.value):
                record.terminal_status_persisted = True
                if row_recovery_payload is not None and record._pending_final_output is not None:
                    record.final_output = row_recovery_payload.get("final_output")
                    record._pending_final_output = None
        except Exception as exc:
            if isinstance(exc, TypeError) and "recovery" in kwargs:
                self._warn_recovery_type_error("update_run_completion", run_id)
            else:
                logger.warning("Failed to persist run completion for %s", run_id, exc_info=True)

    async def update_run_progress(self, run_id: str, **kwargs) -> None:
        """Persist a running token/message snapshot without changing status."""
        should_persist = True
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is not None:
                should_persist = record.status == RunStatus.running and not record.ownership_lost
            if record is not None and should_persist:
                for key, value in kwargs.items():
                    if hasattr(record, key) and value is not None:
                        setattr(record, key, value)
                record.updated_at = _now_iso()
        if should_persist and self._store is not None:
            try:
                await self._store.update_run_progress(run_id, **kwargs)
            except Exception:
                logger.warning("Failed to persist run progress for %s", run_id, exc_info=True)

    async def update_finalizing_progress(self, run_id: str, **kwargs) -> None:
        """Persist final fields while the durable row is deliberately active."""
        should_persist = False
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is not None and not record.ownership_lost:
                should_persist = record.status not in (RunStatus.pending, RunStatus.running)
                if should_persist:
                    for key, value in kwargs.items():
                        if hasattr(record, key) and value is not None:
                            setattr(record, key, value)
                    record.updated_at = _now_iso()
        if should_persist and self._store is not None:
            try:
                # The local status is already staged as terminal, but the store
                # row intentionally remains running until checkpoint finalization.
                await self._store.update_run_progress(run_id, **kwargs)
            except Exception:
                logger.warning("Failed to persist finalizing progress for %s", run_id, exc_info=True)

    @staticmethod
    def _validate_evidence_origin(origin: str) -> None:
        if origin not in EVIDENCE_ORIGINS:
            raise ValueError("invalid evidence origin")

    async def seal_completed_evidence(self, run_id: str, receipt) -> bool:
        """Best-effort evidence metadata is independent of business completion."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None or record.ownership_lost:
                return False
            owner_worker_id = record.owner_worker_id
        seal = getattr(self._store, "seal_evidence", None)
        if seal is None or owner_worker_id is None:
            return False
        return await seal(run_id, owner_worker_id=owner_worker_id, receipt=receipt)

    async def mark_evidence_partial(self, run_id: str, *, error: str) -> bool:
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None or record.ownership_lost:
                return False
            owner_worker_id = record.owner_worker_id
        mark_partial = getattr(self._store, "mark_evidence_partial", None)
        if mark_partial is None or owner_worker_id is None:
            return False
        return await mark_partial(run_id, owner_worker_id=owner_worker_id, error=error)

    async def create(
        self,
        thread_id: str,
        assistant_id: str | None = None,
        *,
        on_disconnect: DisconnectMode = DisconnectMode.cancel,
        metadata: dict | None = None,
        kwargs: dict | None = None,
        multitask_strategy: str = "reject",
        user_id: str | None = None,
        evidence_origin: str = "unknown",
        evidence_agent_id: str | None = None,
        agent_name: str | None = None,
        agent_owner_user_id: str | None = None,
    ) -> RunRecord:
        """Create a new pending run and register it.

        Note: this method assumes no active run exists for the thread. It
        persists via ``store.put`` (upsert) rather than the atomic
        ``create_thread_operation_atomic`` primitive, so a concurrent insert for the
        same thread will hit the partial unique index and surface as a
        raw ``IntegrityError`` instead of a ``ConflictError``. Production
        callers should use :meth:`create_or_reject`.
        """
        from deerflow.runtime.assembly_evidence import EVIDENCE_KEY

        self._validate_evidence_origin(evidence_origin)
        run_id = str(uuid.uuid4())
        now = _now_iso()
        user_id = _resolve_record_user_id(user_id)
        lease_expires_at = self._compute_lease_expires_at()
        record = RunRecord(
            run_id=run_id,
            thread_id=thread_id,
            assistant_id=assistant_id,
            status=RunStatus.pending,
            on_disconnect=on_disconnect,
            multitask_strategy=multitask_strategy,
            metadata={key: value for key, value in (metadata or {}).items() if key not in (EVIDENCE_KEY, PENDING_INPUT_RUN)},
            kwargs=kwargs or {},
            user_id=user_id,
            created_at=now,
            updated_at=now,
            owner_worker_id=self._worker_id,
            lease_expires_at=lease_expires_at,
            evidence_origin=evidence_origin,
            evidence_agent_id=evidence_agent_id,
            agent_name=agent_name.lower() if isinstance(agent_name, str) else agent_name,
            agent_owner_user_id=agent_owner_user_id,
        )
        async with self._admission_scope(thread_id, run_id):
            try:
                await self._persist_new_run_to_store(record)
            except Exception:
                logger.warning("Failed to create run %s; record was not registered", run_id, exc_info=True)
                raise
            async with self._lock:
                self._runs[run_id] = record
                self._index_run_locked(record)
        logger.info("Run created: run_id=%s thread_id=%s", run_id, thread_id)
        return record

    def _fenced_schema_run(self, record: RunRecord) -> bool:
        # A terminal write may have committed before its acknowledgement was lost.
        # Read a detached snapshot without giving the fenced worker a commit proof.
        return self._store is not None and record.ownership_lost and "schema_sha256" in (record.idempotency_request or {})

    async def get(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        raise_on_store_error: bool = False,
    ) -> RunRecord | None:
        """Return a run record by ID, or ``None``.

        Args:
            run_id: The run ID to look up.
            user_id: Optional user ID for permission filtering when hydrating from store.
            raise_on_store_error: Propagate store hydration/mapping failures so
                lifecycle callers can distinguish them from a missing run.
        """
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
        # A peer can delete the thread while this worker still caches the result.
        if record is not None and not record.evicted and (record.final_output is None or self._store is None) and not self._fenced_schema_run(record):
            return record
        # A hidden record is authoritative for "this run is deleted", so never
        # resurrect it from a stale store read. Settle that before any store call
        # so the read stays side-effect free and store-less managers stop here.
        if record is not None and record.evicted:
            return None
        if self._store is None:
            return None
        try:
            row = await self._store.get(run_id, user_id=user_id)
        except Exception:
            if raise_on_store_error:
                raise
            logger.warning("Failed to hydrate run %s from store", run_id, exc_info=True)
            return None
        # Re-check after store await: a concurrent create() may have inserted the
        # in-memory record while the store call was in flight.
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
        if record is not None and not record.evicted and record.final_output is None and not self._fenced_schema_run(record):
            return record
        if (record is not None and record.evicted) or row is None:
            return None
        # Keep local stream and task handles only for the same durable run.
        if (
            record is not None
            and not record.ownership_lost
            and row.get("thread_id") == record.thread_id
            and row.get("user_id") == record.user_id
            and row.get("run_incarnation") == record.run_incarnation
            and row.get("status") == record.status.value
            and row.get("final_output") == record.final_output
        ):
            return record
        try:
            return self._record_from_store(row)
        except Exception:
            if raise_on_store_error:
                raise
            logger.warning("Failed to map store row for run %s", run_id, exc_info=True)
            return None

    async def aget(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        raise_on_store_error: bool = False,
    ) -> RunRecord | None:
        """Return a run record by ID, checking the persistent store as fallback.

        Alias for :meth:`get` for backward compatibility.
        """
        return await self.get(
            run_id,
            user_id=user_id,
            raise_on_store_error=raise_on_store_error,
        )

    async def list_by_thread(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
        limit: int = 100,
        status: str | None = None,
        before_created_at: str | None = None,
        before_run_id: str | None = None,
    ) -> list[RunRecord]:
        """Return runs for a given thread, newest first, at most ``limit`` records.

        In-memory runs take precedence only when the same ``run_id`` exists in both
        memory and the backing store. The merged result is then sorted newest-first
        by ``(created_at, run_id)`` and trimmed to ``limit`` (default 100).
        Optional ``before_created_at`` + ``before_run_id`` is a keyset cursor for
        walking older pages; both must be provided together.

        Args:
            thread_id: The thread ID to filter by.
            user_id: Optional user ID for permission filtering when hydrating from store.
            limit: Maximum number of runs to return.
            status: Filter by status before applying the page limit.
            before_created_at: ISO timestamp of the last run on the previous page.
            before_run_id: Run id of the last run on the previous page.
        """
        before_created_at = _cursor_part(before_created_at)
        before_run_id = _cursor_part(before_run_id)
        if (before_created_at is None) != (before_run_id is None):
            raise ValueError("before_created_at and before_run_id must be provided together")
        if before_created_at is not None:
            try:
                before_created_at = normalize_run_created_at_iso(before_created_at)
                datetime.fromisoformat(before_created_at)
            except ValueError:
                raise ValueError("before_created_at must be an ISO-8601 timestamp") from None

        def _page(records: list[RunRecord]) -> list[RunRecord]:
            # Apply the filter after merging so local state overrides stale store rows.
            if status is not None:
                records = [record for record in records if record.status == status]
            return sorted(records, key=lambda record: run_sort_key(record.created_at, record.run_id), reverse=True)[:limit]

        async with self._thread_registry_lock(thread_id):
            memory_records = [
                record
                for record in self._thread_records_locked(thread_id)
                if record.operation_kind == ThreadOperationKind.run
                and not record.evicted
                and not self._fenced_schema_run(record)
                and run_is_before_cursor(
                    record.created_at,
                    record.run_id,
                    before_created_at=before_created_at,
                    before_run_id=before_run_id,
                )
            ]
        if self._store is None:
            return _page(memory_records)
        records_by_id = {record.run_id: record for record in memory_records}
        # Query enough rows to cover both the requested page and every possible
        # in-memory/store duplicate. Local records can be older than persisted
        # rows, so subtracting them from the store limit can hide the actual
        # newest run before the merge; querying only ``limit`` can still lose a
        # distinct row when that page is occupied by duplicate local records.
        store_limit = limit + len(memory_records)
        store_kwargs: dict[str, Any] = {"user_id": user_id, "limit": store_limit}
        if status is not None:
            store_kwargs["status"] = status
        if before_created_at is not None and before_run_id is not None:
            store_kwargs["before_created_at"] = before_created_at
            store_kwargs["before_run_id"] = before_run_id
        try:
            rows = await self._store.list_by_thread(thread_id, **store_kwargs)
        except Exception:
            logger.warning("Failed to hydrate runs for thread %s from store", thread_id, exc_info=True)
            return _page(memory_records)
        for row in rows:
            run_id = row.get("run_id")
            if not run_id:
                continue
            known = self._runs.get(run_id)
            # A hidden record means this thread was deleted while the record
            # still had a live finalize tail; the durable row is already gone,
            # so a store row here can only be a stale or partial read.
            if known is not None and known.evicted:
                continue
            if run_id not in records_by_id:
                try:
                    records_by_id[run_id] = self._record_from_store(row)
                except Exception:
                    logger.warning("Failed to map store row for run %s", run_id, exc_info=True)
        return _page(list(records_by_id.values()))

    async def list_successful_regenerate_sources(
        self,
        thread_id: str,
        *,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> set[str]:
        """Return all source runs superseded by successful regenerations.

        Unlike :meth:`list_by_thread`, this query is intentionally unbounded.
        Current-process records override matching persisted status: a latest
        in-memory failure must not inherit an older successful store snapshot.
        Store failures propagate because supersession filtering is required for
        correct pagination.
        """
        resolved_user_id = resolve_user_id(user_id, method_name="RunManager.list_successful_regenerate_sources")
        async with self._thread_registry_lock(thread_id):
            memory_records = [record for record in self._thread_records_locked(thread_id) if record.operation_kind == ThreadOperationKind.run and not record.evicted and (resolved_user_id is None or record.user_id == resolved_user_id)]

        sources = set(await self._store.list_successful_regenerate_sources(thread_id, user_id=resolved_user_id)) if self._store is not None else set()
        # _thread_records_locked preserves the insertion order of the thread
        # index. Applying records oldest-to-newest makes the latest in-memory
        # regeneration attempt authoritative when several attempts reference
        # the same source run (for example, a failed retry after a success).
        for record in memory_records:
            source = record.metadata.get("regenerate_from_run_id")
            if not isinstance(source, str) or not source:
                continue
            sources.discard(source)
            if record.status == RunStatus.success:
                sources.add(source)
        return sources

    @staticmethod
    def _record_status_value(record: RunRecord) -> str:
        status = record.status
        return status.value if isinstance(status, RunStatus) else str(status)

    @staticmethod
    def _compute_edit_replay_visibility(records: list[RunRecord]) -> EditReplayVisibility:
        latest_attempt_by_source: dict[str, tuple[str, str]] = {}
        failed_attempts: set[str] = set()
        for record in sorted(records, key=lambda item: item.created_at):
            metadata = record.metadata or {}
            if metadata.get("replay_kind") != "edit":
                continue
            source = metadata.get("regenerate_from_run_id")
            if not isinstance(source, str) or not source:
                continue
            status = RunManager._record_status_value(record)
            latest_attempt_by_source[source] = (record.run_id, status)
            if status in {RunStatus.error.value, RunStatus.timeout.value, RunStatus.interrupted.value}:
                failed_attempts.add(record.run_id)

        hidden_sources: set[str] = set()
        for source, (_, status) in latest_attempt_by_source.items():
            if status in {RunStatus.pending.value, RunStatus.running.value, RunStatus.waiting_for_input.value, RunStatus.success.value}:
                hidden_sources.add(source)
        return EditReplayVisibility(
            hidden_source_run_ids=hidden_sources,
            hidden_attempt_run_ids=failed_attempts,
        )

    async def list_edit_replay_visibility(
        self,
        thread_id: str,
        *,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> EditReplayVisibility:
        """Return run-id visibility rules for edit-and-rerun attempts.

        Store rows cover reload/multi-worker history. Current-process records
        override the same run ids because they may have newer terminal status
        than the persisted snapshot visible when this query started.
        """
        resolved_user_id = resolve_user_id(user_id, method_name="RunManager.list_edit_replay_visibility")
        records_by_id: dict[str, RunRecord] = {}
        if self._store is not None:
            rows = await self._store.list_edit_regenerate_runs(thread_id, user_id=resolved_user_id)
            for row in rows:
                try:
                    record = self._record_from_store(row)
                except Exception:
                    logger.warning("Failed to map edit replay run row for %s", row.get("run_id"), exc_info=True)
                    continue
                records_by_id[record.run_id] = record

        async with self._thread_registry_lock(thread_id):
            memory_records = [record for record in self._thread_records_locked(thread_id) if not record.evicted and (resolved_user_id is None or record.user_id == resolved_user_id)]
        for record in memory_records:
            records_by_id[record.run_id] = record

        return self._compute_edit_replay_visibility(list(records_by_id.values()))

    async def try_start(self, run_id: str) -> RunStartOutcome:
        """Transition an uncancelled pending run to running before building the agent."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
        if record is None:
            raise RunStartupError(f"Cannot start unknown run {run_id}")

        async with record.start_lock:
            async with self._run_registry_lock(run_id):
                if record.abort_event.is_set() or record.status != RunStatus.pending:
                    return RunStartOutcome.cancelled

            if self._store is not None:
                try:
                    if origin_kind_of(record.metadata) == "coordination_wakeup":
                        # A heartbeat must not see a retired wakeup before its worker receives the terminal acknowledgment.
                        async with self._snapshot_locks.hold(run_id):
                            outcome = await self._call_store_with_retry(
                                "start_run",
                                run_id,
                                lambda: self._store.start_run_with_outcome(run_id, owner_worker_id=self._worker_id if self.heartbeat_enabled else None),
                            )
                            if outcome == "interrupted":
                                self._acknowledge_terminal(record, self._terminal_outcome(record, RunStatus.interrupted), record.terminal_status_revision)
                                record.abort_event.set()
                                return RunStartOutcome.cancelled
                        updated = outcome == "running"
                    else:
                        updated = await self._call_store_with_retry("start_run", run_id, lambda: self._store.start_run(run_id))
                except Exception as exc:
                    raise RunStartupError(f"Failed to start run {run_id}: {exc}") from exc
                if updated is False:
                    # The row left pending under someone else's write. Read the
                    # recorded winner so the local record agrees with what peer
                    # retries see; without it a durably accepted rollback would
                    # finalize as the default interrupt and split the verdicts.
                    winning_action = None
                    try:
                        fresh = await self._store.get(run_id)
                    except Exception:
                        fresh = None
                    if fresh is not None and fresh.get("cancel_action") in ("interrupt", "rollback"):
                        winning_action = fresh["cancel_action"]
                    async with self._run_registry_lock(run_id):
                        if record.status == RunStatus.pending:
                            record.status = RunStatus.interrupted
                            record.terminal_status_persisted = False
                            if winning_action is not None:
                                record.abort_action = winning_action
                            record.abort_event.set()
                            record.updated_at = _now_iso()
                    return RunStartOutcome.cancelled

            async with self._run_registry_lock(run_id):
                if record.abort_event.is_set() or record.status != RunStatus.pending:
                    restore_status = record.status
                    restore_error = record.error
                    restore_stop_reason = record.stop_reason
                else:
                    record.status = RunStatus.running
                    record.updated_at = _now_iso()
                    logger.info("Run %s -> %s", run_id, RunStatus.running.value)
                    return RunStartOutcome.started

            if self._store is not None:
                await self._persist_status(
                    record,
                    restore_status,
                    error=restore_error,
                    stop_reason=restore_stop_reason,
                )
            return RunStartOutcome.cancelled

    async def fail_start_if_pending(self, run_id: str, *, error: str) -> bool:
        """Mark an admitted run as failed if its worker task could not be attached."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None or record.status != RunStatus.pending:
                return False
            record.status = RunStatus.error
            record.terminal_status_persisted = self._store is None
            record.error = error
            record.abort_event.set()
            record.updated_at = _now_iso()

        persisted = await self._persist_status(
            record,
            RunStatus.error,
            error=error,
        )
        async with self._run_registry_lock(run_id):
            if self._runs.get(run_id) is record:
                record.terminal_status_persisted = persisted
        return True

    async def get_many_by_thread(
        self,
        thread_id: str,
        run_ids: set[str],
        *,
        user_id: str | None | _AutoSentinel = AUTO,
    ) -> dict[str, RunRecord]:
        """Batch-load selected thread runs with in-memory records preferred."""
        if not run_ids:
            return {}
        resolved_user_id = resolve_user_id(user_id, method_name="RunManager.get_many_by_thread")
        async with self._thread_registry_lock(thread_id):
            records_by_id = {
                record.run_id: record
                for record in self._thread_records_locked(thread_id)
                if record.operation_kind == ThreadOperationKind.run and not record.evicted and not self._fenced_schema_run(record) and record.run_id in run_ids and (resolved_user_id is None or record.user_id == resolved_user_id)
            }
        if self._store is None:
            return records_by_id

        remaining = run_ids - records_by_id.keys()
        if not remaining:
            return records_by_id
        # Mirror ``list_by_thread``: a hidden record means the thread was deleted
        # while its finalize tail was live, so a store row for it can only be a
        # stale or partial read and must never be rebuilt into a visible record.
        async with self._thread_registry_lock(thread_id):
            hidden_run_ids = {record.run_id for record in self._thread_records_locked(thread_id) if record.operation_kind == ThreadOperationKind.run and record.evicted}
        remaining -= hidden_run_ids
        if not remaining:
            return records_by_id
        try:
            rows = await self._store.get_many_by_thread(thread_id, set(remaining), user_id=resolved_user_id)
        except Exception:
            logger.warning("Failed to batch-hydrate runs for thread %s", thread_id, exc_info=True)
            return records_by_id
        for run_id, row in rows.items():
            if run_id in records_by_id:
                continue
            try:
                records_by_id[run_id] = self._record_from_store(row)
            except Exception:
                logger.warning("Failed to map store row for run %s", run_id, exc_info=True)
        return records_by_id

    async def set_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
        goal_verdict: dict[str, Any] | None = None,
        final_output: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> None:
        """Transition a run to a new status."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None:
                logger.warning("set_status called for unknown run %s", run_id)
                return
            if record.ownership_lost:
                logger.warning(
                    "Skipped local status transition to %s for run %s after lease ownership was lost",
                    status.value,
                    run_id,
                )
                return
            proof = record.terminal_commit_proof
            if record.final_output is not None and final_output is not None and record.final_output != final_output:
                logger.info("Skipped replacement of committed final output for run %s", run_id)
                return
            if (
                self.heartbeat_enabled
                and self._store is not None
                and proof is not None
                and proof.status != RunStatus.interrupted
                and self._terminal_outcome(record, status, error=error, stop_reason=stop_reason, goal_verdict=goal_verdict, final_output=final_output) != proof
            ):
                logger.info("Skipped status change after acknowledged terminal outcome for run %s", run_id)
                return
            record.status = status
            record.updated_at = _now_iso()
            if status not in (RunStatus.pending, RunStatus.running):
                record.terminal_status_revision += 1
                record.terminal_status_persisted = self._store is None and "schema_sha256" not in (record.idempotency_request or {})
            if error is not None:
                record.error = error
            if stop_reason is not None:
                record.stop_reason = stop_reason
            if goal_verdict is not None:
                record.goal_verdict = copy.deepcopy(goal_verdict)
            if status not in (RunStatus.success, RunStatus.waiting_for_input):
                record._pending_final_output = None
            elif final_output is not None:
                record._pending_final_output = copy.deepcopy(final_output)
        if persist:
            persisted = await self._persist_status(record, status, error=error, stop_reason=stop_reason)
            if status not in (RunStatus.pending, RunStatus.running):
                async with self._run_registry_lock(run_id):
                    record.terminal_status_persisted = self._has_final_terminal_ack(record) if self.heartbeat_enabled and self._store is not None else persisted
            if not persisted and self.heartbeat_enabled and status == RunStatus.success and not record.ownership_lost:
                await self._mark_ownership_lost(
                    record,
                    reason="Successful completion could not be confirmed in the durable run store.",
                    require_active=False,
                )
        if record.ownership_lost:
            return
        logger.info("Run %s -> %s", run_id, status.value)

    async def persist_current_status(self, run_id: str) -> bool:
        """Persist the status already staged on the in-memory run record."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None:
                logger.warning("persist_current_status called for unknown run %s", run_id)
                return False
            status = record.status
            error = record.error
            stop_reason = record.stop_reason
        persisted = await self._persist_status(record, status, error=error, stop_reason=stop_reason)
        if status not in (RunStatus.pending, RunStatus.running):
            async with self._run_registry_lock(run_id):
                record.terminal_status_persisted = self._has_final_terminal_ack(record) if self.heartbeat_enabled and self._store is not None else persisted
        if not persisted and self.heartbeat_enabled and status == RunStatus.success and not record.ownership_lost:
            await self._mark_ownership_lost(
                record,
                reason="Successful completion could not be confirmed in the durable run store.",
                require_active=False,
            )
        return persisted

    async def mark_approval_answered(self, thread_id: str, *, expected_request_ids: ApprovalIdentity | None = None) -> ApprovalAnswerHandle | None:
        """Atomically answer the validated pause; return ``None`` for a stale response or another winner."""
        records = await self.list_by_thread(thread_id, status=RunStatus.waiting_for_input, limit=1)
        record = next((item for item in records if item.status == RunStatus.waiting_for_input), None)
        if record is None:
            return None
        if expected_request_ids is not None and _approval_request_ids(record.metadata) != expected_request_ids:
            return None

        previous_status = record.status
        previous_metadata = copy.deepcopy(record.metadata or {})
        expected_request_id = _approval_request_id(previous_metadata) if expected_request_ids is not None else None
        if expected_request_ids is not None and expected_request_id is None:
            return None
        previous_updated_at = record.updated_at
        previous_terminal_proof = record.terminal_commit_proof
        previous_terminal_revision = record.terminal_status_revision
        previous_terminal_persisted = record.terminal_status_persisted
        previous_terminal_commit_pending = record.terminal_commit_pending
        previous_paused_worker_proof = record.paused_worker_terminal_proof
        staged_revision = previous_terminal_revision + 1
        outcome = self._terminal_outcome(record, RunStatus.success)
        async with self._lock:
            if not record.store_only:
                current = self._runs.get(record.run_id)
                if current is not record or current.status != RunStatus.waiting_for_input:
                    return None
            if expected_request_ids is not None and (_approval_request_ids(record.metadata) != expected_request_ids or _approval_request_id(record.metadata) != expected_request_id):
                return None
            metadata = dict(previous_metadata)
            metadata.pop("hitl_approval", None)
            record.metadata = metadata
            record.status = RunStatus.success
            record.updated_at = _now_iso()
            record.terminal_status_revision = staged_revision
            record.terminal_status_persisted = self._store is None
            if not record.store_only:
                record.paused_worker_terminal_proof = previous_terminal_proof if previous_terminal_proof is not None and previous_terminal_proof.status == RunStatus.waiting_for_input else None
                # The paused worker may already be finalizing its terminal event,
                # evidence and usage. ACK this concrete outcome before store I/O so
                # those consumers do not mistake the answered run for an unfinished
                # terminal transition. Durability remains gated separately below.
                self._acknowledge_terminal(record, outcome, staged_revision)
                record.terminal_status_persisted = self._store is None

        async def restore_local_record() -> None:
            if record.store_only:
                return
            async with self._lock:
                if self._runs.get(record.run_id) is record and record.metadata is metadata and record.status == RunStatus.success and record.terminal_status_revision == staged_revision:
                    record.status = previous_status
                    record.metadata = previous_metadata
                    record.updated_at = previous_updated_at
                    record.terminal_commit_proof = previous_terminal_proof
                    record.paused_worker_terminal_proof = previous_paused_worker_proof
                    record.terminal_status_revision = previous_terminal_revision
                    record.terminal_status_persisted = previous_terminal_persisted
                    record.terminal_commit_pending = previous_terminal_commit_pending

        answered_updated_at = record.updated_at
        answered_payload = self._store_put_payload(record)
        try:
            if self._store is not None:
                answered = await self._call_store_with_retry(
                    "answer_approval",
                    record.run_id,
                    lambda: self._store.answer_approval(
                        record.run_id,
                        metadata=metadata,
                        answered_updated_at=answered_updated_at,
                        expected_request_id=expected_request_id,
                    ),
                )
                if not answered:
                    await restore_local_record()
                    return None
            # The fenced answer CAS atomically persists every field changed by
            # this transition: status, approval metadata, and updated_at. A
            # subsequent full-row put is redundant and could fail after the
            # durable pause has already been consumed, or overwrite a peer.
        except Exception as exc:
            await restore_local_record()
            raise RunStartupError(f"Failed to mark approval run {record.run_id} as answered") from exc
        except BaseException:
            await restore_local_record()
            raise
        if not record.store_only:
            async with self._lock:
                if self._runs.get(record.run_id) is record and record.terminal_status_revision == staged_revision and record.terminal_commit_proof == outcome:
                    record.terminal_status_persisted = self._has_final_terminal_ack(record) if self.heartbeat_enabled and self._store is not None else True
        # Reconcile a worker update made during the CAS, without replaying the
        # older answered snapshot. The approval answer itself is already durable.
        async with self._lock:
            latest_payload = self._store_put_payload(record)
        if not record.store_only and latest_payload != answered_payload:
            await self._persist_snapshot_with_reconciliation(record.run_id, latest_payload)
        return ApprovalAnswerHandle(
            run_id=record.run_id,
            original_metadata=previous_metadata,
            answered_metadata=copy.deepcopy(metadata),
            answered_updated_at=answered_updated_at,
            record=record,
            previous_updated_at=previous_updated_at,
            previous_terminal_proof=previous_terminal_proof,
            previous_terminal_revision=previous_terminal_revision,
            previous_terminal_persisted=previous_terminal_persisted,
            previous_terminal_commit_pending=previous_terminal_commit_pending,
            previous_paused_worker_proof=previous_paused_worker_proof,
            answered_revision=staged_revision,
        )

    async def restore_approval_answer(self, answer: ApprovalAnswerHandle) -> bool:
        """Restore only the exact success transition created by *answer*."""
        record = answer.record
        if not record.store_only:
            async with self._lock:
                current = self._runs.get(record.run_id)
                if current is not None and current is not record:
                    return False
                if current is record and (record.status != RunStatus.success or record.metadata != answer.answered_metadata or record.terminal_status_revision != answer.answered_revision):
                    return False
                if current is None and self._store is None:
                    return False

        if self._store is not None:
            try:
                restored = await self._call_store_with_retry(
                    "restore_approval",
                    record.run_id,
                    lambda: self._store.restore_approval(
                        record.run_id,
                        metadata=answer.original_metadata,
                        expected_updated_at=answer.answered_updated_at,
                    ),
                )
            except Exception as exc:
                raise RunStartupError(f"Failed to restore approval run {record.run_id} after worker attachment failed") from exc
            if not restored:
                return False

        if not record.store_only:
            async with self._lock:
                if self._runs.get(record.run_id) is record and record.status == RunStatus.success and record.metadata == answer.answered_metadata and record.terminal_status_revision == answer.answered_revision:
                    record.status = RunStatus.waiting_for_input
                    record.metadata = copy.deepcopy(answer.original_metadata)
                    record.updated_at = answer.previous_updated_at
                    record.terminal_commit_proof = answer.previous_terminal_proof
                    record.paused_worker_terminal_proof = answer.previous_paused_worker_proof
                    record.terminal_status_revision = answer.previous_terminal_revision
                    record.terminal_status_persisted = answer.previous_terminal_persisted
                    record.terminal_commit_pending = answer.previous_terminal_commit_pending
        return True

    async def persist_metadata(self, run_id: str) -> bool:
        """Upsert the full run record so metadata (e.g. HITL payload) is durable."""
        async with self._lock:
            record = self._runs.get(run_id)
            if record is None or record.ownership_lost:
                return False
            if self._store is None:
                return True
            payload = self._store_put_payload(record)
        return await self._persist_snapshot_with_reconciliation(run_id, payload)

    async def set_status_if_not_cancelled(
        self,
        run_id: str,
        status: RunStatus,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
        goal_verdict: dict[str, Any] | None = None,
        final_output: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> str | None:
        """Set a terminal status unless a durable cancellation won first."""
        if not persist or not self.heartbeat_enabled or self._store is None:
            await self.set_status(
                run_id,
                status,
                error=error,
                stop_reason=stop_reason,
                goal_verdict=goal_verdict,
                final_output=final_output,
                persist=persist,
            )
            return None

        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None or record.store_only or record.ownership_lost:
                return None
            outcome = self._terminal_outcome(record, status, error=error, stop_reason=stop_reason, goal_verdict=goal_verdict, final_output=final_output)
            if self._has_terminal_ack(record, outcome):
                return None
            if record.terminal_commit_proof is not None and record.terminal_commit_proof.status != RunStatus.interrupted:
                return None
            fields = self._status_fields(record, outcome)
        try:
            result = await self._terminal_operation(
                record,
                outcome,
                lambda: self._call_store_with_retry(
                    "finalize_if_not_cancelled",
                    run_id,
                    lambda: self._store.finalize_if_not_cancelled(
                        run_id,
                        status=status.value,
                        error=outcome.error,
                        stop_reason=outcome.stop_reason,
                        owner_worker_id=self._worker_id,
                        **fields,
                    ),
                ),
                cas=True,
            )
        except asyncio.CancelledError:
            await self._fence_unconfirmed_terminal(record)
            raise
        except Exception as exc:
            logger.warning(
                "Unconfirmed terminal finalization for run %s (%s); heartbeat RunStore.finalize_if_not_cancelled must support owner_worker_id and atomically enforce a live owner lease",
                run_id,
                type(exc).__name__,
            )
            await self._fence_unconfirmed_terminal(record)
            return None
        if result.finalized is True:
            return None
        if result.cancel_action is not None:
            record.abort_action = result.cancel_action
            record.abort_event.set()
            return result.cancel_action
        # Rejected CAS is never retried through a weaker status/completion path.
        await self._fence_unconfirmed_terminal(record)
        return None

    async def set_finalizing(self, run_id: str, finalizing: bool) -> None:
        """Mark whether a run is performing post-cancel cleanup."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None:
                logger.warning("set_finalizing called for unknown run %s", run_id)
                return
            record.finalizing = finalizing
            record.updated_at = _now_iso()

    async def wait_for_prior_finalizing(
        self,
        thread_id: str,
        run_id: str,
        *,
        poll_interval: float = 0.01,
        abort_event: asyncio.Event | None = None,
    ) -> None:
        """Wait until older same-thread runs have finished post-cancel cleanup."""
        while True:
            async with self._thread_registry_lock(thread_id):
                found_current = False
                prior_finalizing = False
                for record in self._thread_records_locked(thread_id):
                    if record.run_id == run_id:
                        found_current = True
                        break
                    if record.finalizing:
                        prior_finalizing = True

                if not found_current or not prior_finalizing:
                    return

            if abort_event is None:
                await asyncio.sleep(poll_interval)
                continue
            try:
                await asyncio.wait_for(abort_event.wait(), timeout=poll_interval)
            except TimeoutError:
                continue
            return

    async def has_later_run(self, thread_id: str, run_id: str) -> bool:
        """Return whether a newer in-memory run has been admitted for the thread."""
        async with self._thread_registry_lock(thread_id):
            seen_current = False
            for record in self._thread_records_locked(thread_id):
                if record.run_id == run_id:
                    seen_current = True
                    continue
                if seen_current:
                    return True
        return False

    async def has_later_started_run(self, thread_id: str, run_id: str) -> bool:
        """Return whether a newer same-thread run may have already advanced state."""
        async with self._thread_registry_lock(thread_id):
            seen_current = False
            for record in self._thread_records_locked(thread_id):
                if record.run_id == run_id:
                    seen_current = True
                    continue
                if seen_current and (record.status != RunStatus.pending or record.finalizing):
                    return True
        return False

    async def _persist_model_name(self, run_id: str, model_name: str | None) -> None:
        """Best-effort persist model_name update to the backing store."""
        if self._store is None:
            return
        try:
            await self._call_store_with_retry(
                "update_model_name",
                run_id,
                lambda: self._store.update_model_name(run_id, model_name),
            )
        except Exception:
            logger.warning("Failed to persist model_name update for run %s", run_id, exc_info=True)

    async def record_assembly_evidence(self, run_id: str, evidence: dict) -> None:
        """Publish only host assembly evidence, once, before execution."""
        from deerflow.runtime.assembly_evidence import EVIDENCE_KEY

        async with self._run_scope(run_id), self._snapshot_locks.hold(run_id):
            async with self._lock:
                record = self._runs.get(run_id)
                if record is None or evidence.get("run_id") != run_id or evidence.get("thread_id") != record.thread_id:
                    raise ValueError("Assembly/run binding mismatch")
                if record.ownership_lost:
                    raise RuntimeError("Unable to persist assembly evidence: this worker lost lease ownership of the run")
                if EVIDENCE_KEY in record.metadata:
                    if record.metadata[EVIDENCE_KEY] != evidence:
                        raise ValueError("Run assembly evidence is immutable")
                    return
                record.metadata = {**record.metadata, EVIDENCE_KEY: copy.deepcopy(evidence)}
                owned = self.heartbeat_enabled and self._store is not None and not record.store_only
            # A full snapshot would also rewrite status, owner, lease and error,
            # undoing a peer's takeover after this worker's lease expired.
            persisted = await self._merge_owned_metadata(record, {EVIDENCE_KEY: evidence}) if owned else await self._persist_to_store(record)
            if not persisted:
                record.metadata.pop(EVIDENCE_KEY, None)
                raise RuntimeError("Unable to persist assembly evidence")

    async def index_input_request(self, run_id: str) -> None:
        """Persist the structured-question marker before publishing terminal success."""
        async with self._run_scope(run_id), self._snapshot_locks.hold(run_id):
            async with self._lock:
                record = self._runs.get(run_id)
                if record is None or record.ownership_lost or record.status != RunStatus.running:
                    return
                marker = {PENDING_INPUT_RUN: run_id}
                record.metadata = {**record.metadata, **marker}
            # Never overwrite a peer's terminal state with a whole-row snapshot
            # in a multi-worker deployment: the metadata merge checks the lease.
            persisted = await self._merge_owned_metadata(record, marker) if self.heartbeat_enabled and self._store is not None else await self._persist_to_store(record)
            if not persisted:
                logger.warning("Could not index pending input for run %s", run_id)

    async def _merge_owned_metadata(self, record: RunRecord, metadata: dict[str, Any]) -> bool:
        """Write metadata keys only under this worker's live lease; fence on rejection."""
        try:
            merged = await self._call_store_with_retry(
                "merge_owned_metadata",
                record.run_id,
                lambda: self._store.merge_owned_metadata(record.run_id, copy.deepcopy(metadata), owner_worker_id=self._worker_id),
            )
        except NotImplementedError:
            logger.warning(
                "Unable to persist metadata for run %s: heartbeat RunStore.merge_owned_metadata must atomically enforce the owner and a live lease",
                record.run_id,
            )
            return False
        except Exception:
            logger.warning("Failed to persist owned metadata for run %s", record.run_id, exc_info=True)
            return False
        if merged is not True:
            await self._mark_ownership_lost(record, reason="The durable store rejected this worker's metadata write.")
            return False
        return not record.ownership_lost

    async def update_model_name(self, run_id: str, model_name: str | None) -> None:
        """Update the model name for a run."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None:
                logger.warning("update_model_name called for unknown run %s", run_id)
                return
            record.model_name = model_name
            record.updated_at = _now_iso()
        await self._persist_model_name(run_id, model_name)
        logger.info("Run %s model_name=%s", run_id, model_name)

    async def _request_durable_cancel(
        self,
        run_id: str,
        *,
        action: str,
    ) -> tuple[CancelOutcome | RollbackRejection | None, str | None]:
        """Return the outcome and winning action. Only legacy stores lack an outcome."""
        if self._store is None:
            return CancelOutcome.unknown, None
        try:
            winning_action = await self._call_store_with_retry(
                "request_cancel",
                run_id,
                lambda: self._store.request_cancel(run_id, action=action),
            )
        except NotImplementedError:
            # A legacy store can still take over an expired run, but cannot
            # notify a live owner. Keep this distinct from a failed write.
            logger.info("Run store does not support cross-worker cancellation for run %s", run_id)
            return None, None
        except Exception:
            logger.warning(
                "Failed to persist cancellation request for run %s",
                run_id,
                exc_info=True,
            )
            return CancelOutcome.unknown, None

        if winning_action is not None:
            logger.info(
                "Run %s cancellation requested (requested=%s,winner=%s)",
                run_id,
                action,
                winning_action,
            )
            return CancelOutcome.requested, winning_action

        # Completion may have won the race between the caller's read and the
        # guarded cancellation UPDATE. Re-read so the API reports that precise
        # terminal result rather than claiming the request was accepted.
        try:
            fresh = await self._store.get(run_id)
        except Exception:
            fresh = None
        if fresh is None:
            return CancelOutcome.unknown, None
        if fresh.get("status") not in ("pending", "running"):
            return self._durable_rollback_rejection(fresh, action) or CancelOutcome.not_cancellable, None
        # A legacy/partial store implementation may decline the request while
        # the owner is still live. Preserve the former lease-conflict signal.
        return CancelOutcome.lease_valid_elsewhere, None

    async def _signal_local_cancel(
        self,
        run_id: str,
        *,
        action: str,
    ) -> None:
        """Set process-local abort state without status persistence or cleanup."""
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is None or (record.status not in (RunStatus.pending, RunStatus.running) and not self._awaits_terminal_commit(record)) or record.abort_event.is_set():
                return

            record.abort_action = action
            record.abort_event.set()
            task_active = record.task is not None and not record.task.done()
            record.finalizing = task_active
            record.rollback_finalization_pending = action == "rollback" and task_active
            if task_active and record.status == RunStatus.running:
                record.task.cancel()
        logger.info("Run %s cancellation signalled locally (action=%s)", run_id, action)

    async def request_fenced_cancel(self, run_id, *, execution_fence, user_id):
        """Persist cancellation under the extension epoch; the run owner consumes it."""
        import inspect

        if not self.heartbeat_enabled or self._store is None or "execution_fence" not in inspect.signature(self._store.request_cancel).parameters:
            raise RunIdempotencyUnsupported("The configured RunStore does not support fenced cancellation")
        record = await self.get(run_id, user_id=user_id)
        if record is None:
            raise ConflictError("Run unavailable")
        await self._store.request_cancel(run_id, action="interrupt", execution_fence=execution_fence, user_id=user_id)

    def _durable_rollback_rejection(self, row: Mapping[str, Any], action: str) -> RollbackRejection | None:
        if action != "rollback" or row.get("status") != "interrupted":
            return None
        if row.get("cancel_action") != "rollback":
            return RollbackRejection.not_accepted
        if is_lease_expired(row.get("lease_expires_at"), grace_seconds=self.grace_seconds):
            return RollbackRejection.executor_unavailable
        return None

    async def cancel(self, run_id: str, *, action: str = "interrupt") -> CancelOutcome:
        """Request cancellation and return the coarse outcome."""
        outcome = await self.cancel_with_reason(run_id, action=action)
        return CancelOutcome.not_cancellable if isinstance(outcome, RollbackRejection) else outcome

    async def cancel_with_reason(self, run_id: str, *, action: str = "interrupt") -> CancelOutcome | RollbackRejection:
        """Request cancellation, preserving a confirmed reason for rollback rejection.

        When the call lands on the owning worker the run is cancelled
        locally as before (in-memory abort + status persisted to store).

        When the call lands on a non-owning worker in a multi-worker
        deployment with heartbeat enabled, persist the first cancellation
        action before deciding who will finish the run.

        - **Lease expired** — the run's lease has passed the grace
          threshold, so this worker takes ownership and marks it as
          ``error``.  The owning worker is assumed dead (its heartbeat
          stopped renewing).

        - **Lease still valid** — the owner observes the cancellation
          on its next heartbeat and performs the same
          local abort/finalization path as a directly-routed request.

        In single-worker mode (``heartbeat_enabled=False``) store-only
        hydrated runs that aren't in-memory return ``not_active_locally``,
        preserving the original 409 behaviour.

        Args:
            run_id: The run ID to cancel.
            action: ``"interrupt"`` keeps checkpoint, ``"rollback"``
                    reverts to pre-run state.

        Returns:
            The cancellation outcome or a confirmed rollback rejection reason.
        """
        # ------------------------------------------------------------------
        # Local path — this worker owns the run in-memory.
        # ------------------------------------------------------------------
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is not None:
                if record.status == RunStatus.interrupted:
                    # Idempotency covers retries of the accepted action, not a
                    # different one: a rollback cannot upgrade an interrupt
                    # after the worker captured no rollback point. Interrupt
                    # stays idempotent for any cancelled run, and a rollback
                    # retry stays idempotent while its finalization is pending.
                    if action == "rollback" and record.abort_action != "rollback":
                        return RollbackRejection.not_accepted
                    return CancelOutcome.cancelled  # idempotent
                if record.status not in (RunStatus.pending, RunStatus.running) and not record.scheduled_goal_cleanup_pending and (not self.heartbeat_enabled or self._store is None):
                    return CancelOutcome.not_cancellable

        durable_cancel_won = False
        if record is not None and self.heartbeat_enabled and self._store is not None:
            outcome, winning_action = await self._request_durable_cancel(
                run_id,
                action=action,
            )
            if outcome == CancelOutcome.requested:
                action = winning_action or action
                durable_cancel_won = True
            elif outcome == CancelOutcome.unknown:
                logger.warning(
                    "Proceeding with local cancellation for run %s after durable cancel persistence failed",
                    run_id,
                )
            elif outcome not in (None, CancelOutcome.lease_valid_elsewhere):
                return outcome

        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            if record is not None:
                if record.status == RunStatus.interrupted or record.abort_event.is_set():
                    return CancelOutcome.cancelled
                if record.status not in (RunStatus.pending, RunStatus.running) and not record.scheduled_goal_cleanup_pending:
                    return CancelOutcome.cancelled if durable_cancel_won else CancelOutcome.not_cancellable
                record.abort_action = action
                record.abort_event.set()
                task_active = record.task is not None and not record.task.done()
                record.finalizing = task_active
                record.rollback_finalization_pending = action == "rollback" and task_active
                if task_active and record.status == RunStatus.running:
                    record.task.cancel()
                record.status = RunStatus.interrupted
                record.terminal_status_persisted = self._store is None
                record.updated_at = _now_iso()

        # Persist outside the lock so store calls don't block other mutations.
        if record is not None:
            if record.scheduled_goal_cleanup_pending:
                # The worker must remove its scheduled goal before releasing
                # the real durable slot. Abort/request state already records
                # cancellation; ordinary runs retain immediate persistence.
                return CancelOutcome.cancelled
            persisted = await self._persist_status(record, RunStatus.interrupted)
            async with self._run_registry_lock(run_id):
                if self._runs.get(run_id) is record:
                    record.terminal_status_persisted = self._has_final_terminal_ack(record) if self.heartbeat_enabled and self._store is not None else persisted
            if not persisted and self._store is not None:
                # ``_persist_status`` already fetched ``existing`` internally;
                # re-check the store to see if a peer takeover flipped the
                # row to ``error`` between our in-memory cancel and the
                # guarded ``update_status``. If so, surface ``taken_over``
                # so the client sees a status consistent with the store.
                try:
                    existing = await self._store.get(run_id)
                except Exception:
                    existing = None
                if existing is not None and existing.get("status") == "error":
                    # The in-memory ``record.status`` is still ``interrupted``
                    # (set under the lock above) while the store row is now
                    # ``error``.  This transient staleness is harmless: the
                    # ``_persist_status`` guard prevents the late finalisation
                    # write from overwriting the takeover, and the store is the
                    # authoritative source for subsequent reads.
                    logger.info("Run %s local cancel superseded by peer takeover", run_id)
                    return CancelOutcome.taken_over
            logger.info("Run %s cancelled (action=%s)", run_id, action)
            return CancelOutcome.cancelled

        if durable_cancel_won:
            return CancelOutcome.cancelled

        # ------------------------------------------------------------------
        # Non-local path — no in-memory record, must consult the store.
        # ------------------------------------------------------------------

        if not self.heartbeat_enabled:
            return CancelOutcome.not_active_locally

        if self._store is None:
            return CancelOutcome.unknown

        try:
            row = await self._store.get(run_id)
        except Exception:
            logger.warning("Failed to fetch run %s from store during cancel", run_id, exc_info=True)
            return CancelOutcome.unknown

        if row is None:
            return CancelOutcome.unknown

        store_status = row.get("status")
        if store_status == "interrupted":
            # Same cross-action rule as the local path: only a rollback retry
            # of an accepted rollback keeps the idempotent acceptance, and
            # only while an executor can still finish it. A NULL action means
            # the row was not rollback-cancelled (graceful shutdown, failed
            # durable-write fallback). An expired or absent lease means the
            # owning worker is gone: terminal rows are never reclaimed, so a
            # rollback recorded there would stay "accepted" forever with
            # nobody left to restore the checkpoint. Both fail closed.
            return self._durable_rollback_rejection(row, action) or CancelOutcome.requested
        if store_status not in ("pending", "running"):
            return CancelOutcome.not_cancellable

        grace_seconds = self.grace_seconds
        lease_expires_at: str | None = row.get("lease_expires_at")

        # Both takeover and periodic recovery mark the run as an error. Persist
        # the request first so linked work can distinguish either from a crash.
        outcome, winning_action = await self._request_durable_cancel(run_id, action=action)
        if outcome is None:
            # Pending coordination wakeups require a durable cancellation fence.
            if store_status == "pending" and row.get("origin_kind") == "coordination_wakeup":
                return CancelOutcome.lease_valid_elsewhere
        elif outcome != CancelOutcome.requested:
            return outcome
        if not is_lease_expired(lease_expires_at, grace_seconds=grace_seconds):
            return outcome or CancelOutcome.lease_valid_elsewhere

        take_over_msg = f"Run reclaimed by worker {self._worker_id}: the owning worker ({row.get('owner_worker_id') or 'unknown'}) stopped renewing its lease and is presumed dead."
        try:
            taken = await self._call_store_with_retry(
                "claim_for_takeover",
                run_id,
                lambda: self._store.claim_for_takeover(
                    run_id,
                    grace_seconds=grace_seconds,
                    error=take_over_msg,
                    # The owner is presumed dead, so a cross-worker consumer's
                    # only liveness edge is the durable row. Mark the takeover
                    # like periodic orphan recovery; without this stop reason
                    # SSE/`wait` subscribers that outlive the crashed owner
                    # loop on heartbeats forever (their fallback requires it).
                    stop_reason=ORPHAN_RECOVERY_STOP_REASON,
                ),
            )
        except Exception:
            logger.warning("Take-over claim for run %s failed with exception", run_id, exc_info=True)
            if outcome is None:
                return CancelOutcome.unknown
            taken = False

        if taken:
            if self._recovery_terminal_publisher is not None:
                target = self._recovery_terminal_publisher.authorize_takeover(
                    claimed=taken,
                    thread_id=row["thread_id"],
                    run_id=run_id,
                    user_id=row.get("user_id"),
                    operation_kind=row.get("operation_kind", "run"),
                    run_incarnation=row.get("run_incarnation"),
                    retention_revision=row.get("evidence_retention_revision", 0),
                )
                if target is not None:
                    await self._recovery_terminal_publisher.publish(target)
            logger.warning("Run %s taken over by worker %s (action=%s)", run_id, self._worker_id, winning_action or action)
            return CancelOutcome.taken_over

        # Distinguish a lease renewal from a racing terminal write.
        try:
            fresh = await self._store.get(run_id)
        except Exception:
            fresh = None
        if fresh is None:
            # A failed read cannot undo a confirmed durable cancellation.
            return outcome or CancelOutcome.unknown
        fresh_status = fresh.get("status")
        if fresh_status in ("pending", "running"):
            return outcome or CancelOutcome.lease_valid_elsewhere
        if fresh_status == "error":
            return CancelOutcome.taken_over
        if fresh_status == "interrupted":
            return self._durable_rollback_rejection(fresh, action) or CancelOutcome.requested
        return CancelOutcome.not_cancellable

    def _compute_lease_expires_at(self) -> str | None:
        """Return the lease expiry ISO timestamp for a freshly created run.

        Returns ``None`` when heartbeat is disabled (single-worker mode) so
        reconciliation treats crashed runs as orphans (NULL lease) and
        reclaims them immediately, preserving pre-ownership behaviour.
        Multi-worker deployments enable heartbeat, which opts in to leases.
        """
        if self._run_ownership_config is None:
            return None
        if not self._run_ownership_config.heartbeat_enabled:
            return None
        lease_seconds = self._run_ownership_config.lease_seconds
        return (datetime.now(UTC) + timedelta(seconds=lease_seconds)).isoformat()

    async def create_or_reject(
        self,
        thread_id: str,
        assistant_id: str | None = None,
        *,
        on_disconnect: DisconnectMode = DisconnectMode.cancel,
        metadata: dict | None = None,
        kwargs: dict | None = None,
        multitask_strategy: str = "reject",
        model_name: str | None = None,
        user_id: str | None = None,
        idempotency_key: str | None = None,
        evidence_origin: str = "unknown",
        evidence_agent_id: str | None = None,
        agent_name: str | None = None,
        agent_owner_user_id: str | None = None,
        agent_caller_user_id: str | None = None,
        required_agent_hold_run_id: str | None = None,
        idempotency_request: dict[str, Any] | None = None,
        run_id: str | None = None,
        execution_fence=None,
        scheduled_launch_claim: ScheduledLaunchClaim | None = None,
    ) -> RunRecord:
        """Atomically admit a normal agent run for a thread."""

        async def admit() -> RunRecord:
            return await self._admit_thread_operation(
                thread_id,
                assistant_id,
                operation_kind=ThreadOperationKind.run,
                on_disconnect=on_disconnect,
                metadata=metadata,
                kwargs=kwargs,
                multitask_strategy=multitask_strategy,
                model_name=model_name,
                user_id=user_id,
                idempotency_key=idempotency_key,
                evidence_origin=evidence_origin,
                evidence_agent_id=evidence_agent_id,
                agent_name=agent_name,
                agent_owner_user_id=agent_owner_user_id,
                agent_caller_user_id=agent_caller_user_id,
                required_agent_hold_run_id=required_agent_hold_run_id,
                idempotency_request=idempotency_request,
                run_id=run_id,
                execution_fence=execution_fence,
                scheduled_launch_claim=scheduled_launch_claim,
            )

        try:
            return await admit()
        except (AgentDeletionInProgressError, AgentDeletedError, AgentTargetChangedError):
            raise
        except ConflictError:
            if idempotency_key is None:
                raise
            # Let the Store replay an evicted idempotent result before cleanup.
            # A new key blocked by a finished reservation gets one recovery
            # attempt, then returns through the ordinary atomic admission path.
            async with self._admission_locks.hold(thread_id):
                if not self._pending_operation_releases.get(thread_id):
                    raise
                await self._release_completed_thread_operations(thread_id)
            return await admit()

    async def _close_cancelled_admission(self, record: RunRecord) -> None:
        """Terminalize an unseen replacement and confirm its durable state."""
        await self.cancel(record.run_id)
        if self._store is None or (self.heartbeat_enabled and record.ownership_lost):
            return

        stored = await self._call_store_with_retry(
            "verify cancelled admission",
            record.run_id,
            lambda: self._store.get(record.run_id, user_id=record.user_id),
        )
        active_statuses = (RunStatus.pending.value, RunStatus.running.value)
        if stored is not None and stored.get("status") in active_statuses:
            # `_persist_status` is deliberately best-effort. This compensation
            # path needs a strict second CAS attempt because the caller never
            # receives the record and no worker can attach after it returns.
            # A peer terminal transition wins the CAS and is preserved below.
            if self.heartbeat_enabled:
                await self._persist_status(record, RunStatus.interrupted)
                if record.ownership_lost:
                    return
            else:
                await self._call_store_with_retry(
                    "terminalize cancelled admission",
                    record.run_id,
                    lambda: self._store.update_status(record.run_id, RunStatus.interrupted.value),
                )
            stored = await self._call_store_with_retry(
                "verify terminal cancelled admission",
                record.run_id,
                lambda: self._store.get(record.run_id, user_id=record.user_id),
            )
            if stored is not None and stored.get("status") in active_statuses:
                raise RuntimeError(f"Cancelled admission {record.run_id} remains active in the run store")

        if stored is None:
            async with self._run_registry_lock(record.run_id):
                if self._runs.get(record.run_id) is record:
                    self._runs.pop(record.run_id, None)
                    self._unindex_run_locked(record.run_id, record.thread_id)
            return

        stored_status = RunStatus(stored.get("status") or RunStatus.pending.value)
        async with self._run_registry_lock(record.run_id):
            if self._runs.get(record.run_id) is record:
                record.status = stored_status
                record.terminal_status_persisted = stored_status not in (
                    RunStatus.pending,
                    RunStatus.running,
                )
                record.error = stored.get("error")
                record.stop_reason = stored.get("stop_reason")
                record.updated_at = _now_iso()

    async def _admit_thread_operation(
        self,
        thread_id: str,
        assistant_id: str | None = None,
        *,
        operation_kind: ThreadOperationKind,
        on_disconnect: DisconnectMode = DisconnectMode.cancel,
        metadata: dict | None = None,
        kwargs: dict | None = None,
        multitask_strategy: str = "reject",
        model_name: str | None = None,
        user_id: str | None = None,
        idempotency_key: str | None = None,
        evidence_origin: str = "unknown",
        evidence_agent_id: str | None = None,
        agent_name: str | None = None,
        agent_owner_user_id: str | None = None,
        agent_caller_user_id: str | None = None,
        required_agent_hold_run_id: str | None = None,
        idempotency_request: dict[str, Any] | None = None,
        run_id: str | None = None,
        execution_fence=None,
        scheduled_launch_claim: ScheduledLaunchClaim | None = None,
    ) -> RunRecord:
        """Atomically check for inflight runs and create a new one.

        For ``reject`` strategy, raises ``ConflictError`` if thread
        already has a pending/running run.  For ``interrupt``/``rollback``,
        cancels inflight runs before creating.

        Lock ordering invariant: the per-thread admission gate is held across
        the local check, the store insert, and the local register, so the
        store insert can never succeed while a same-worker ConflictError
        is about to fire (which would leak a pending row in the store).
        Cross-process contention is resolved at the store level via a
        partial unique index on ``(thread_id) WHERE status IN
        ('pending','running')``.
        """
        from deerflow.runtime.assembly_evidence import EVIDENCE_KEY

        self._validate_evidence_origin(evidence_origin)
        run_id = run_id or str(uuid.uuid4())
        now = _now_iso()
        # Resolve before the idempotency checks below compare it with stored rows.
        user_id = _resolve_record_user_id(user_id)

        _supported_strategies = ("reject", "interrupt", "rollback")
        if multitask_strategy not in _supported_strategies:
            raise UnsupportedStrategyError(f"Multitask strategy '{multitask_strategy}' is not yet supported. Supported strategies: {', '.join(_supported_strategies)}")

        grace_seconds = self._run_ownership_config.grace_seconds if self._run_ownership_config else 10

        if scheduled_launch_claim is not None and (self._store is None or "scheduled_launch_claim" not in inspect.signature(self._store.create_thread_operation_atomic).parameters or multitask_strategy != "reject"):
            raise RunIdempotencyUnsupported("The configured RunStore cannot validate a scheduled launch claim")
        if idempotency_request is not None and "schema_sha256" in idempotency_request and not self.supports_final_output:
            raise RunIdempotencyUnsupported("The configured RunStore cannot commit a structured run output")
        if execution_fence is not None and (self._store is None or not _store_accepts_idempotency_parameter(self._store, "execution_fence") or multitask_strategy != "reject"):
            raise RunIdempotencyUnsupported("The configured RunStore does not support execution fencing")

        normalized_agent_name = agent_name.lower() if isinstance(agent_name, str) else agent_name
        interrupted_records: list[RunRecord] = []
        record = RunRecord(
            run_id=run_id,
            thread_id=thread_id,
            assistant_id=assistant_id,
            status=RunStatus.pending,
            on_disconnect=on_disconnect,
            operation_kind=operation_kind,
            multitask_strategy=multitask_strategy,
            metadata={key: value for key, value in (metadata or {}).items() if key not in (EVIDENCE_KEY, PENDING_INPUT_RUN)},
            kwargs=kwargs or {},
            user_id=user_id,
            created_at=now,
            updated_at=now,
            model_name=model_name,
            owner_worker_id=self._worker_id,
            idempotency_key=idempotency_key,
            evidence_origin=evidence_origin,
            evidence_agent_id=evidence_agent_id,
            agent_name=normalized_agent_name,
            agent_owner_user_id=agent_owner_user_id,
            idempotency_request=idempotency_request,
        )

        def _check_local_agent_conflicts_locked() -> None:
            if normalized_agent_name is None or agent_owner_user_id is None:
                return
            if operation_kind not in (ThreadOperationKind.run, ThreadOperationKind.agent_delete, ThreadOperationKind.agent_run_hold):
                return
            for existing in self._runs.values():
                if existing.evicted or existing.status not in (RunStatus.pending, RunStatus.running):
                    continue
                if existing.agent_name != normalized_agent_name or existing.agent_owner_user_id != agent_owner_user_id:
                    continue
                if operation_kind == ThreadOperationKind.agent_delete:
                    if existing.operation_kind in (ThreadOperationKind.run, ThreadOperationKind.agent_run_hold):
                        raise AgentActiveRunsConflictError(f"Agent '{normalized_agent_name}' has active runs")
                    if existing.operation_kind == ThreadOperationKind.agent_delete:
                        raise AgentDeletionInProgressError(f"Agent '{normalized_agent_name}' is already being deleted")
                elif existing.operation_kind == ThreadOperationKind.agent_delete:
                    raise AgentDeletionInProgressError(f"Agent '{normalized_agent_name}' is being deleted")

        async with self._admission_scope(thread_id, run_id):
            verify_cached_output = False
            async with self._lock:
                if idempotency_key is not None and execution_fence is None:
                    for existing in self._runs.values():
                        if existing.idempotency_key != idempotency_key:
                            continue
                        if existing.thread_id != thread_id or existing.user_id != user_id:
                            raise RunIdempotencyKeyMismatch("Run idempotency key resolved to a different thread or user")
                        if self._store is not None and (existing.final_output is not None or self._fenced_schema_run(existing)):
                            verify_cached_output = True
                            break
                        existing.idempotency_reused = True
                        return existing

            if idempotency_key is None:
                await self._release_completed_thread_operations(thread_id)
            if self._store is not None and operation_kind in (ThreadOperationKind.run, ThreadOperationKind.agent_run_hold) and normalized_agent_name is not None and agent_owner_user_id is not None:
                agent_delete_tid = agent_delete_operation_thread_id(agent_owner_user_id, normalized_agent_name)
                if self._pending_operation_releases.get(agent_delete_tid):
                    async with self._admission_locks.hold(agent_delete_tid):
                        await self._release_completed_thread_operations(agent_delete_tid)
            if self._store is not None and operation_kind == ThreadOperationKind.agent_delete:
                # Each hold has its own thread ID, so no later admission retries
                # its failed release. Retry here; the store check still decides.
                for hold_tid in [tid for tid in self._pending_operation_releases if tid.startswith(_AGENT_RUN_HOLD_PREFIX)]:
                    async with self._admission_locks.hold(hold_tid):
                        try:
                            await self._release_completed_thread_operations(hold_tid)
                        except ConflictError:
                            logger.warning("Failed to retry release of agent admission hold %s", hold_tid, exc_info=True)
            store_tracks_agent_scope = self._store is not None and _store_accepts_idempotency_parameter(self._store, "agent_name") and _store_accepts_idempotency_parameter(self._store, "agent_owner_user_id")
            async with self._lock:

                def reuse_idempotent_run(row: dict[str, Any]) -> RunRecord:
                    # Never register a replay handle. Its snapshot would shadow later store updates.
                    existing = self._record_from_store(row)
                    if existing.thread_id != thread_id or existing.user_id != user_id:
                        raise RunIdempotencyKeyMismatch("Run idempotency key resolved to a different thread or user")
                    existing.idempotency_reused = True
                    return existing

                # 1) Local inflight check (same-worker guard; cross-worker is the
                #    store's partial unique index below).
                local_inflight = [
                    r
                    for r in self._thread_records_locked(thread_id)
                    if r.status in (RunStatus.pending, RunStatus.running)
                    or r.scheduled_goal_cleanup_pending
                    or (r.finalizing and not (operation_kind == ThreadOperationKind.checkpoint_write and r.terminal_status_persisted and not self._awaits_terminal_commit(r)))
                ]
                # When the backing store enforces agent-scope conflicts atomically,
                # defer the check to create_thread_operation_atomic so idempotent
                # retries still resolve before agent-deletion conflicts.
                if not store_tracks_agent_scope:
                    _check_local_agent_conflicts_locked()

            if local_inflight or verify_cached_output:
                # Replay before rejecting or replacing any local operation, just
                # as for a cache hit. Hold only the thread gate during the read.
                lookup = getattr(self._store, "find_idempotent_run", None)
                if idempotency_key is not None and execution_fence is None and callable(lookup):
                    row = await self._call_store_with_retry(
                        "find_idempotent_run",
                        run_id,
                        lambda: lookup(idempotency_key, user_id=user_id),
                    )
                    if row is not None:
                        return reuse_idempotent_run(row)
                if verify_cached_output:
                    # A deleted key cannot authorize replaying a completed write.
                    raise RunIdempotencyKeyMismatch("The stored run for this key is no longer available")

                if any(r.scheduled_goal_cleanup_pending for r in local_inflight):
                    raise ConflictError(f"Thread {thread_id} has a scheduled goal awaiting finalization")

                if operation_kind == ThreadOperationKind.agent_delete and any(r.operation_kind == ThreadOperationKind.agent_delete for r in local_inflight):
                    raise AgentDeletionInProgressError(f"Agent '{normalized_agent_name}' is already being deleted")

                if multitask_strategy == "reject":
                    raise ConflictError(f"Thread {thread_id} already has an active run")

                if any(r.operation_kind != ThreadOperationKind.run for r in local_inflight):
                    raise ConflictError(f"Thread {thread_id} has an active checkpoint write")

                logger.info(
                    "Preparing to cancel %d inflight run(s) on thread %s (strategy=%s)",
                    len(local_inflight),
                    thread_id,
                    multitask_strategy,
                )

            # 2) Persist with only the same-thread admission gate held. The
            #    store is the source of truth for cross-process atomicity.
            # Gate contention and completed-operation release can consume a
            # whole lease interval. Start the new lease after those waits.
            lease_expires_at = self._compute_lease_expires_at()
            record.lease_expires_at = lease_expires_at
            if self._store is not None:
                if idempotency_request is not None and not _store_accepts_idempotency_parameter(self._store, "idempotency_request"):
                    raise RunIdempotencyUnsupported("The configured RunStore does not support keyed resume idempotency")
                if idempotency_key is not None and not _store_accepts_idempotency_parameter(self._store, "idempotency_key"):
                    raise RunIdempotencyUnsupported("The configured RunStore does not support keyed run idempotency")
                if multitask_strategy == "reject":
                    create_kwargs = {
                        "run_id": run_id,
                        "thread_id": thread_id,
                        "owner_worker_id": self._worker_id,
                        "lease_expires_at": lease_expires_at,
                        "operation_kind": operation_kind.value,
                        "multitask_strategy": "reject",
                        "assistant_id": assistant_id,
                        "user_id": user_id,
                        "model_name": model_name,
                        "metadata": metadata,
                        "kwargs": kwargs,
                        "created_at": now,
                        "grace_seconds": grace_seconds,
                    }
                    if scheduled_launch_claim is not None:
                        create_kwargs["scheduled_launch_claim"] = scheduled_launch_claim
                    if execution_fence is not None:
                        create_kwargs["execution_fence"] = execution_fence
                    if idempotency_key is not None:
                        create_kwargs["idempotency_key"] = idempotency_key
                    if evidence_origin != "unknown":
                        create_kwargs["evidence_origin"] = evidence_origin
                    if evidence_agent_id is not None:
                        create_kwargs["evidence_agent_id"] = evidence_agent_id
                    if normalized_agent_name is not None and _store_accepts_idempotency_parameter(self._store, "agent_name"):
                        create_kwargs["agent_name"] = normalized_agent_name
                    if agent_owner_user_id is not None and _store_accepts_idempotency_parameter(self._store, "agent_owner_user_id"):
                        create_kwargs["agent_owner_user_id"] = agent_owner_user_id
                    if agent_caller_user_id is not None and _store_accepts_idempotency_parameter(self._store, "agent_caller_user_id"):
                        create_kwargs["agent_caller_user_id"] = agent_caller_user_id
                    if required_agent_hold_run_id is not None and _store_accepts_idempotency_parameter(self._store, "required_agent_hold_run_id"):
                        create_kwargs["required_agent_hold_run_id"] = required_agent_hold_run_id
                    if idempotency_request is not None:
                        create_kwargs["idempotency_request"] = idempotency_request
                    try:
                        admitted, _ = await self._call_store_with_retry(
                            "create_thread_operation_atomic",
                            run_id,
                            lambda: self._store.create_thread_operation_atomic(**create_kwargs),
                        )
                    except RunIdempotencyConflict as exc:
                        return reuse_idempotent_run(exc.existing)
                    except ConflictError:
                        raise
                    except Exception as exc:
                        if _is_unique_violation(exc):
                            raise ConflictError(f"Thread {thread_id} already has an active run") from exc
                        raise
                else:
                    create_kwargs = {
                        "run_id": run_id,
                        "thread_id": thread_id,
                        "owner_worker_id": self._worker_id,
                        "lease_expires_at": lease_expires_at,
                        "operation_kind": operation_kind.value,
                        "multitask_strategy": multitask_strategy,
                        "assistant_id": assistant_id,
                        "user_id": user_id,
                        "model_name": model_name,
                        "metadata": metadata,
                        "kwargs": kwargs,
                        "created_at": now,
                        "grace_seconds": grace_seconds,
                    }
                    if idempotency_key is not None:
                        create_kwargs["idempotency_key"] = idempotency_key
                    if evidence_origin != "unknown":
                        create_kwargs["evidence_origin"] = evidence_origin
                    if evidence_agent_id is not None:
                        create_kwargs["evidence_agent_id"] = evidence_agent_id
                    if normalized_agent_name is not None and _store_accepts_idempotency_parameter(self._store, "agent_name"):
                        create_kwargs["agent_name"] = normalized_agent_name
                    if agent_owner_user_id is not None and _store_accepts_idempotency_parameter(self._store, "agent_owner_user_id"):
                        create_kwargs["agent_owner_user_id"] = agent_owner_user_id
                    if agent_caller_user_id is not None and _store_accepts_idempotency_parameter(self._store, "agent_caller_user_id"):
                        create_kwargs["agent_caller_user_id"] = agent_caller_user_id
                    if required_agent_hold_run_id is not None and _store_accepts_idempotency_parameter(self._store, "required_agent_hold_run_id"):
                        create_kwargs["required_agent_hold_run_id"] = required_agent_hold_run_id
                    if idempotency_request is not None:
                        create_kwargs["idempotency_request"] = idempotency_request
                    # Interrupt / rollback: store-side claim + insert in one
                    # transaction. Retry on IntegrityError in case another
                    # worker races us between our SELECT FOR UPDATE and INSERT.
                    max_retries = 3
                    for attempt in range(max_retries):
                        try:
                            admitted, _ = await self._atomic_replacement(
                                local_inflight,
                                multitask_strategy,
                                lambda: self._call_store_with_retry(
                                    "create_thread_operation_atomic",
                                    run_id,
                                    lambda: self._store.create_thread_operation_atomic(**create_kwargs),
                                ),
                            )
                            break
                        except RunIdempotencyConflict as exc:
                            return reuse_idempotent_run(exc.existing)
                        except ConflictError:
                            raise
                        except Exception as exc:
                            is_unique = _is_unique_violation(exc)
                            if is_unique and attempt + 1 < max_retries:
                                continue
                            if is_unique:
                                # Exhausted retries on unique violation — surface
                                # as ConflictError to match the reject branch's
                                # contract (409, not 500). Same root cause: another
                                # worker won the race for this thread.
                                raise ConflictError(f"Thread {thread_id} already has an active run") from exc
                            raise
                    # ``create_thread_operation_atomic`` already marked any claimed store
                    # rows as interrupted in the same transaction; no extra
                    # store write is needed for them.

            async with self._lock:
                # 3) Only now safe to register locally — store insert succeeded.
                if self._store is None:
                    # Without a backing store, re-check under the same lock
                    # right before registering so run admission and agent
                    # deletion remain linearizable with zero awaits in between.
                    _check_local_agent_conflicts_locked()
                if self._store is not None:
                    self._bind_admitted_producer(record, admitted)
                self._runs[run_id] = record
                self._index_run_locked(record)
                self._arm_lease_deadline(record)

                # 4) Cancel local in-memory inflight (interrupt/rollback). The
                #    store-side counterparts were already cancelled in step 2.
                if self._store is None and multitask_strategy in ("interrupt", "rollback"):
                    for r in local_inflight:
                        if r.finalizing:
                            continue
                        r.abort_action = multitask_strategy
                        r.abort_event.set()
                        task_active = r.task is not None and not r.task.done()
                        r.finalizing = task_active
                        if task_active:
                            r.task.cancel()
                        r.status = RunStatus.interrupted
                        r.terminal_status_persisted = self._store is None
                        r.updated_at = now
                        interrupted_records.append(r)

        # Outside the lock: persist interrupted status for locally-cancelled
        # runs. Store-side claimed rows are already finalised. Cancellation at
        # this point happens after the replacement was admitted, so close that
        # new run before propagating cancellation to the caller.
        try:
            # Preserve the admission cancellation boundary without repeating
            # a terminal write already acknowledged by the atomic transaction.
            await asyncio.sleep(0)
            for interrupted_record in interrupted_records:
                persisted = await self._persist_status(
                    interrupted_record,
                    RunStatus.interrupted,
                )
                async with self._lock:
                    if self._runs.get(interrupted_record.run_id) is interrupted_record:
                        interrupted_record.terminal_status_persisted = persisted
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(self._close_cancelled_admission(record))
            cleanup.set_name(f"deerflow-close-cancelled-admission-{record.run_id}")
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    break
            try:
                cleanup.result()
            except asyncio.CancelledError:
                logger.error("Cancelled admission cleanup task was itself cancelled for run %s", record.run_id)
            except Exception:
                logger.exception("Failed to close run %s after admission was cancelled", record.run_id)
            raise

        logger.info("Run created: run_id=%s thread_id=%s", run_id, thread_id)
        return record

    async def _release_completed_thread_operations(self, thread_id: str) -> None:
        """Retry known finished operations; caller holds the thread admission gate.

        This is request-driven and uses the ordinary bounded Store retry policy.
        Failed or cancelled deletes retain their exact IDs and captured owners;
        a missing row is already released, including after an uncertain commit.
        Live reservations and peer-owned work never enter this local ledger.
        """
        pending = self._pending_operation_releases.get(thread_id)
        if not pending or self._store is None:
            return
        for run_id, user_id in tuple(pending.items()):
            try:
                await self._call_store_with_retry(
                    "release thread operation",
                    run_id,
                    lambda: self._store.delete_thread_operation(run_id, user_id=user_id),
                )
            except Exception as exc:
                raise ConflictError(f"Thread {thread_id} has a completed operation awaiting cleanup") from exc
            # Remove both local ownership records only after confirmed release.
            # There is no await between unregistering and acknowledging the ID.
            async with self._lock:
                removed = self._runs.pop(run_id, None)
                if removed is not None:
                    self._unindex_run_locked(run_id, removed.thread_id)
                pending.pop(run_id, None)
        if not pending:
            self._pending_operation_releases.pop(thread_id, None)

    @asynccontextmanager
    async def _reserve_exclusive_operation(
        self,
        thread_id: str,
        *,
        kind: ThreadOperationKind,
        user_id: str | None = None,
        agent_name: str | None = None,
        agent_owner_user_id: str | None = None,
        reservation_run_id: str | None = None,
    ) -> AsyncIterator[RunRecord]:
        if kind == ThreadOperationKind.run:
            raise ValueError("Normal runs must be admitted with create_or_reject()")
        reservation_run_id = reservation_run_id or str(uuid.uuid4())
        resolved_owner = _resolve_record_user_id(user_id)
        try:
            record = await self._admit_thread_operation(
                thread_id,
                operation_kind=kind,
                multitask_strategy="reject",
                user_id=resolved_owner,
                agent_name=agent_name,
                agent_owner_user_id=agent_owner_user_id,
                run_id=reservation_run_id,
            )
        except asyncio.CancelledError:
            # Cancellation can fire after the store commits the reservation row
            # but before _admit_thread_operation registers it locally (e.g. while
            # awaiting self._lock). For agent-scoped reservations, drain removal
            # of that exact run_id so an unowned row can never wedge the agent.
            if self._store is not None and kind in (ThreadOperationKind.agent_delete, ThreadOperationKind.agent_run_hold):
                self._pending_operation_releases.setdefault(thread_id, {})[reservation_run_id] = resolved_owner
                from deerflow.utils.file_io import await_drained

                async def _cleanup_cancelled_agent_reservation() -> None:
                    async with self._admission_locks.hold(thread_id):
                        await self._release_completed_thread_operations(thread_id)

                try:
                    await await_drained(_cleanup_cancelled_agent_reservation())
                except Exception:
                    logger.warning(
                        "Failed to release cancelled agent reservation %s; retained for retry",
                        reservation_run_id,
                        exc_info=True,
                    )
            raise
        try:
            reservation_task = asyncio.current_task()
            if reservation_task is None:
                raise RuntimeError("Thread operation reservation requires an active asyncio task")
            lease_lost = True
            async with self._run_registry_lock(record.run_id):
                if self._runs.get(record.run_id) is record:
                    record.task = reservation_task
                    lease_lost = record.abort_event.is_set()
            if lease_lost:
                raise asyncio.CancelledError()
            yield record
        except asyncio.CancelledError:
            if record.abort_event.is_set():
                raise ConflictError(f"Thread {thread_id} reservation lease was lost") from None
            raise
        finally:
            if self._store is not None:
                # Register before the first cleanup await so cancellation also
                # leaves a retryable release owned by this manager.
                # The manager's event loop owns the ledger, and each ledger
                # update is synchronous. The lock in the release path protects
                # the run registry and its index.
                self._pending_operation_releases.setdefault(thread_id, {})[record.run_id] = record.user_id
            try:
                if self._store is not None:
                    try:
                        if kind in (ThreadOperationKind.agent_delete, ThreadOperationKind.agent_run_hold):
                            from deerflow.utils.file_io import await_drained

                            async def _release_agent_reservation() -> None:
                                async with self._admission_locks.hold(thread_id):
                                    await self._release_completed_thread_operations(thread_id)

                            await await_drained(_release_agent_reservation())
                        else:
                            async with self._admission_locks.hold(thread_id):
                                await self._release_completed_thread_operations(thread_id)
                    except Exception:
                        logger.warning(
                            "Failed to release persisted thread operation %s; leaving it for orphan reconciliation or same-thread admission retry",
                            record.run_id,
                            exc_info=True,
                        )
            finally:
                async with self._run_registry_lock(record.run_id):
                    removed = self._runs.pop(record.run_id, None)
                    if removed is not None:
                        self._unindex_run_locked(record.run_id, removed.thread_id)

    @asynccontextmanager
    async def reserve_thread_operation(
        self,
        thread_id: str,
        *,
        kind: ThreadOperationKind,
        user_id: str | None = None,
    ) -> AsyncIterator[RunRecord]:
        """Hold exclusive durable admission for a non-run thread operation.

        The reservation is a short-lived pending row, so the same durable
        uniqueness constraint used by ``create_or_reject`` closes both sides of
        the race across Gateway workers.
        """
        async with self._reserve_exclusive_operation(thread_id, kind=kind, user_id=user_id) as record:
            yield record

    @asynccontextmanager
    async def reserve_agent_deletion(
        self,
        agent_name: str,
        *,
        owner_user_id: str,
    ) -> AsyncIterator[RunRecord]:
        """Hold exclusive durable admission to delete one resolved custom agent.

        Atomically verifies that no nonterminal (pending/running) run is using
        ``(owner_user_id, agent_name)`` and blocks concurrent run admission for
        that same resolved agent across Gateway workers until deletion finishes.
        """
        normalized_name = agent_name.lower()
        reservation_thread_id = agent_delete_operation_thread_id(owner_user_id, normalized_name)
        async with self._reserve_exclusive_operation(
            reservation_thread_id,
            kind=ThreadOperationKind.agent_delete,
            user_id=owner_user_id,
            agent_name=normalized_name,
            agent_owner_user_id=owner_user_id,
        ) as record:
            yield record

    @asynccontextmanager
    async def fence_agent_deletion(self, reservation: RunRecord) -> AsyncIterator[Any | None]:
        """Hold ``reservation`` against a peer's reclaim through the destructive step.

        Raises :class:`ConflictError` when this worker lost the reservation. Do
        slow work before entering: a SQL store keeps a transaction open. Yields
        that transaction's session, or ``None`` without a SQL store.
        """
        if reservation.abort_event.is_set():
            raise ConflictError(f"Agent '{reservation.agent_name}' deletion reservation lease was lost")
        if self._store is None:
            yield None
            return
        async with self._store.fence_agent_deletion(reservation.run_id, owner_worker_id=self._worker_id) as session:
            yield session

    @asynccontextmanager
    async def reserve_agent_admission(
        self,
        agent_name: str,
        *,
        owner_user_id: str,
        user_id: str | None = None,
    ) -> AsyncIterator[RunRecord]:
        """Hold shared deletion-exclusion while revalidating and admitting a run.

        Multiple concurrent runs for the same resolved agent may hold distinct
        ``agent_run_hold`` rows simultaneously; any ``agent_delete`` for
        ``(owner_user_id, agent_name)`` is rejected while a hold is active.
        """
        normalized_name = agent_name.lower()
        hold_run_id = str(uuid.uuid4())
        reservation_thread_id = agent_run_hold_operation_thread_id(owner_user_id, normalized_name, hold_run_id)
        async with self._reserve_exclusive_operation(
            reservation_thread_id,
            kind=ThreadOperationKind.agent_run_hold,
            user_id=user_id or owner_user_id,
            agent_name=normalized_name,
            agent_owner_user_id=owner_user_id,
            reservation_run_id=hold_run_id,
        ) as record:
            yield record

    async def reconcile_orphaned_inflight_runs(
        self,
        *,
        error: str,
        before: str | None = None,
        stop_reason: str | None = None,
    ) -> list[RunRecord]:
        """Mark persisted active runs as failed when their lease has expired.

        In multi-worker deployments (Postgres), a run owned by Worker A that
        still shows ``pending`` / ``running`` after its lease expired means
        Worker A crashed or was partitioned. This worker (B) can safely claim
        and error it out because the lease was not renewed.

        Rows with a still-valid lease are skipped — they belong to another live
        worker. Rows with a NULL lease (pre-ownership data) are reclaimed as
        well, matching the original single-worker recovery behaviour. The
        candidate scan is only an optimization: each row is claimed with a
        lease-aware conditional update so a heartbeat renewal after the scan
        always wins over reconciliation.
        """
        if self._store is None:
            return []
        grace_seconds = self._run_ownership_config.grace_seconds if self._run_ownership_config else 10
        recover_evidence = getattr(self._store, "recover_unsealed_evidence", None)
        if callable(recover_evidence):
            try:
                evidence_before = before or _now_iso()
                while True:
                    async with self._lock:
                        local_finalizing = tuple(r.run_id for r in self._runs.values() if not r.ownership_lost and (r.finalizing or (r.task is not None and not r.task.done())))
                    recovered_count = await self._call_store_with_retry(
                        "recover_unsealed_evidence",
                        "*",
                        lambda: recover_evidence(before=evidence_before, grace_seconds=grace_seconds, exclude_run_ids=local_finalizing),
                    )
                    # Drain at startup too: single-worker mode has no heartbeat.
                    if not recovered_count:
                        break
            except Exception:
                # Evidence availability must not prevent normal run recovery.
                logger.warning("Failed to recover orphaned completed-run evidence", exc_info=True)
        try:
            rows = await self._call_store_with_retry(
                "list_inflight_with_expired_lease",
                "*",
                lambda: self._store.list_inflight_with_expired_lease(before=before, grace_seconds=grace_seconds),
            )
        except Exception:
            logger.warning("Failed to list orphaned inflight runs for reconciliation", exc_info=True)
            return []

        recovered: list[RunRecord] = []
        now = _now_iso()
        for row in rows:
            try:
                record = self._record_from_store(row)
            except Exception:
                logger.warning("Failed to map orphaned run row during reconciliation", exc_info=True)
                continue

            async with self._lock:
                live_record = self._runs.get(record.run_id)
                if live_record is not None and live_record.status in (RunStatus.pending, RunStatus.running):
                    # Still owned by a local task — skip
                    continue

            try:
                claimed = await self._call_store_with_retry(
                    "claim_for_takeover",
                    record.run_id,
                    lambda: self._store.claim_for_takeover(
                        record.run_id,
                        grace_seconds=grace_seconds,
                        error=error,
                        stop_reason=stop_reason,
                    ),
                )
            except Exception:
                logger.warning("Failed to claim orphaned run %s for reconciliation", record.run_id, exc_info=True)
                continue
            if not claimed:
                logger.info(
                    "Skipped orphaned run %s recovery because the takeover claim no longer matched",
                    record.run_id,
                )
                continue
            record.status = RunStatus.error
            record.terminal_status_persisted = True
            record.error = error
            record.stop_reason = stop_reason
            record.updated_at = now
            if record.operation_kind == ThreadOperationKind.run:
                publisher = self._recovery_terminal_publisher
                if publisher is not None:
                    target = publisher.authorize_takeover(
                        claimed=claimed,
                        thread_id=record.thread_id,
                        run_id=record.run_id,
                        user_id=record.user_id,
                        operation_kind=record.operation_kind.value,
                        run_incarnation=record.run_incarnation,
                        retention_revision=record.evidence_retention_revision,
                    )
                    if target is not None:
                        await publisher.publish(target)
                recovered.append(record)

        if recovered:
            logger.warning("Recovered %d orphaned inflight run(s) as error", len(recovered))
        return recovered

    async def has_inflight(self, thread_id: str) -> bool:
        """Return ``True`` if *thread_id* has a pending or running run."""
        async with self._thread_registry_lock(thread_id):
            return any(r.operation_kind == ThreadOperationKind.run and (r.status in (RunStatus.pending, RunStatus.running) or r.finalizing) for r in self._thread_records_locked(thread_id))

    async def discard_thread_runs(self, thread_id: str) -> int:
        """Drop this worker's in-memory run records for *thread_id*.

        A thread deletion removes the durable rows through
        ``RunStore.delete_by_thread``, but ``get()`` and ``list_by_thread()``
        answer from ``_runs`` / ``_runs_by_thread`` first. Leaving those copies
        in place makes a deleted thread's runs — including ``kwargs`` with the
        user's prompt — readable until the process restarts, even though the
        thread itself already answers 404.

        The caller must already hold the thread's exclusive admission, so no
        run for it can be admitted concurrently here. A finished record can
        still own a live finalize tail (``worker.py`` clears ``finalizing``,
        then publishes the terminal frame, closes the journal and releases the
        sandbox lease before scheduling ``cleanup()``), so records whose
        ``task`` is still running stay indexed here: the bound is one final
        tail, and later manager-mediated writes land on a record whose durable
        rows are already gone.

        This covers this worker only. A Gateway peer that admitted the same
        thread keeps its own ``_runs`` copies until its deferred
        ``cleanup(run_id)`` fires (the default 300s delay), so a DELETE served
        elsewhere bounds multi-worker residues rather than removing them.
        """
        async with self._thread_registry_lock(thread_id):
            run_ids = list(self._runs_by_thread.get(thread_id, {}))
            dropped = 0
            deferred: list[asyncio.Task] = []
            for run_id in run_ids:
                record = self._runs.get(run_id)
                if record is None or record.thread_id != thread_id:
                    self._unindex_run_locked(run_id, thread_id)
                    continue
                # Historical runs only. Internal thread-operation rows are held
                # by their own release path (this deletion holds one of them).
                if record.operation_kind != ThreadOperationKind.run:
                    continue
                task = record.task
                if task is not None and not task.done():
                    # A finalize tail still owns this record. Hide it from every
                    # public read now, and let the task's own completion evict
                    # it — otherwise the run and its prompt stay readable
                    # through the run endpoints until ``cleanup()``'s delay.
                    record.evicted = True
                    deferred.append(task)
                    continue
                self._runs.pop(run_id, None)
                self._unindex_run_locked(run_id, thread_id)
                dropped += 1
        for task in deferred:
            task.add_done_callback(lambda completed: self._evict_after_task(thread_id, completed))
        return dropped

    def _evict_after_task(self, thread_id: str, completed: asyncio.Task) -> None:
        """Evict a record shielded only by *completed*, once its tail is done.

        ``discard_thread_runs`` flags a record instead of popping it so the
        finalize tail keeps a write target. The tail is the record's ``task``,
        so its completion is the earliest point at which popping is safe;
        ``cleanup()``'s 300s delay is far too late for a deleted thread.

        Eviction runs as its own task because this callback cannot await the
        registry lock. The loop holds only weak references to tasks, so the
        eviction is tracked here until it settles.
        """
        try:
            task = asyncio.get_running_loop().create_task(self._evict_completed_tail(thread_id))
        except RuntimeError:
            # Fail-closed: the record stays hidden from reads because it is
            # still flagged, and the next discard pass evicts it outright.
            logger.debug("No running loop to evict the thread %s finalize tail", thread_id, exc_info=True)
            return
        self._tail_evictions.add(task)
        task.add_done_callback(self._tail_evictions.discard)

    async def _evict_completed_tail(self, thread_id: str) -> None:
        """Drop records a deletion marked ``evicted`` once their tail is done."""
        async with self._thread_registry_lock(thread_id):
            for run_id, record in list(self._runs.items()):
                if record.thread_id != thread_id or not record.evicted:
                    continue
                if record.operation_kind != ThreadOperationKind.run:
                    continue
                if record.task is not None and not record.task.done():
                    continue
                self._runs.pop(run_id, None)
                self._unindex_run_locked(run_id, thread_id)

    async def cleanup(self, run_id: str, *, delay: float = 300) -> None:
        """Remove a run record after an optional delay.

        Eviction is only safe when a ``RunStore`` backs this manager: history
        then stays readable through the store fallback in ``get()`` /
        ``list_by_thread()``. Without one, dropping the record would erase the
        run's history entirely, so a store-less manager keeps the previous
        retain-forever behaviour and this returns immediately.
        """
        if self._store is None:
            return
        if delay > 0:
            await asyncio.sleep(delay)
        # A terminal worker can still own queued user turns. Retain it in
        # the registry so shutdown drains it before closing shared storage.
        async with self._run_registry_lock(run_id):
            record = self._runs.get(run_id)
            task = record.task if record is not None else None
        if task is not None and task is not asyncio.current_task() and not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            except Exception:
                logger.warning("Worker for run %s failed before record cleanup", run_id, exc_info=True)
        async with self._run_registry_lock(run_id):
            record = self._runs.pop(run_id, None)
            if record is not None:
                self._unindex_run_locked(run_id, record.thread_id)
        logger.debug("Run record %s cleaned up", run_id)

    # ------------------------------------------------------------------
    # Lease heartbeat
    # ------------------------------------------------------------------

    @property
    def worker_id(self) -> str:
        """Return this worker's unique identifier."""
        return self._worker_id

    @property
    def supports_final_output(self) -> bool:
        """Require explicit output support before a tool-capable run starts."""
        if self._store is None:
            return True
        if self.heartbeat_enabled and getattr(type(self._store), "finalize_if_not_cancelled", None) is RunStore.finalize_if_not_cancelled:
            return False
        methods = ("finalize_if_not_cancelled",) if self.heartbeat_enabled else ("put", "update_status", "update_run_completion")
        return all(_store_supports_keyword(self._store, method, "final_output") for method in methods)

    @property
    def input_store(self):
        """The existing store, only when it supports atomic Run inputs."""
        return self._store if getattr(self._store, "supports_run_inputs", False) is True else None

    async def owns_active_admission(self, record: RunRecord, *, reason: str = "The active admission lease is missing or expired.") -> bool:
        """Confirm a run or thread operation still owns its slot without holding a SQL writer transaction."""
        async with self._run_registry_lock(record.run_id):
            if self._runs.get(record.run_id) is not record or record.ownership_lost:
                return False
        if self._store is None:
            return True
        row = await self._store.get(record.run_id, user_id=record.user_id)
        rollback_owned = (
            record.rollback_finalization_pending
            and record.operation_kind == ThreadOperationKind.run
            and row is not None
            and row.get("status") == "interrupted"
            and row.get("cancel_action") == "rollback"
            and row.get("run_incarnation") == record.run_incarnation
            and row.get("producer_epoch") == record.producer_epoch
        )
        if row is None or row.get("thread_id") != record.thread_id or row.get("user_id") != record.user_id or (row.get("status") not in ("pending", "running") and not rollback_owned) or row.get("owner_worker_id") != record.owner_worker_id:
            return False
        if self.heartbeat_enabled:
            deadline = self._parse_lease_deadline(row.get("lease_expires_at"))
            if deadline is None or deadline <= datetime.now(UTC):
                await self._mark_ownership_lost(record, reason=reason, require_active=False)
                return False
        return not record.ownership_lost

    async def scheduled_goal_source(self, thread_id: str, *, user_id: str, created_at: str, objective: str) -> RunRecord | None:
        """Resolve an exact durable scheduled-goal instance, never a history page."""
        from deerflow.runtime.goal import normalize_goal_objective

        if self._store is None:
            return None
        rows = await self._store.list_by_thread_created_at(thread_id, user_id=user_id, created_at=created_at)
        matches = []
        for row in rows:
            if row.get("thread_id") != thread_id or row.get("user_id") != user_id or canonical_run_created_at(row.get("created_at", "")) != canonical_run_created_at(created_at):
                continue
            metadata = row.get("metadata") or {}
            candidate = metadata.get("scheduled_goal_objective")
            if (
                row.get("status") not in {"success", "error", "timeout", "interrupted"}
                or row.get("operation_kind", "run") != "run"
                or not isinstance(metadata.get("scheduled_task_id"), str)
                or not metadata["scheduled_task_id"]
                or not isinstance(metadata.get("scheduled_task_run_id"), str)
                or not metadata["scheduled_task_run_id"]
                or not isinstance(candidate, str)
            ):
                continue
            if normalize_goal_objective(candidate) == objective:
                matches.append(row)
        if len(matches) > 1:
            raise RuntimeError("Scheduled goal source identity is ambiguous")
        return self._record_from_store(matches[0]) if matches else None

    @property
    def heartbeat_enabled(self) -> bool:
        """Return ``True`` when the heartbeat background task should run."""
        if self._run_ownership_config is None:
            return False
        return self._run_ownership_config.heartbeat_enabled

    @property
    def grace_seconds(self) -> int:
        """Return the configured grace seconds.

        All current callers are downstream of ``heartbeat_enabled``, which
        is False whenever ``_run_ownership_config`` is None.  The fallback
        matches the Pydantic model default and is defensive against future
        callers that might reach this property without that guard.
        """
        return self._run_ownership_config.grace_seconds if self._run_ownership_config else 10

    @staticmethod
    def _parse_lease_deadline(lease_expires_at: str | None) -> datetime | None:
        """Parse the last durably confirmed lease expiry.

        Missing or malformed deadlines are unsafe in heartbeat mode: the local
        worker has no bounded interval during which it can prove ownership.
        """
        if lease_expires_at is None:
            return None
        try:
            deadline = datetime.fromisoformat(lease_expires_at)
        except (TypeError, ValueError):
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        return deadline

    async def _mark_ownership_lost(
        self,
        record: RunRecord,
        *,
        reason: str,
        require_active: bool = True,
    ) -> bool:
        """Fence one local run and cancel its execution task.

        No store write is attempted here: once the last confirmed lease has
        expired, this worker is no longer authorized to publish a terminal
        outcome. A peer reconciler owns durable terminalization.
        """
        return self._fence_local_record(record, reason=reason, require_active=require_active)

    def _fence_local_record(self, record: RunRecord, *, reason: str, require_active: bool = False) -> bool:
        # Event-loop-local state transition, with no await. In particular this
        # must not wait behind an admission holding _lock across Store I/O.
        task_to_cancel: asyncio.Task | None = None
        current = self._runs.get(record.run_id)
        if current is not record:
            return False
        if require_active:
            if record.status not in (RunStatus.pending, RunStatus.running):
                return False
            if record.task is not None and record.task.done():
                return False
        if record.ownership_lost:
            return True
        if self._has_final_terminal_ack(record):
            record.terminal_commit_pending = False
            return False
        self._clear_lease_deadline(record.run_id)
        record.ownership_lost = True
        record.terminal_status_persisted = False
        # A fenced worker must not keep the peer-recoverable row alive.
        record.terminal_commit_pending = False
        record.abort_event.set()
        record.status = RunStatus.error
        record.error = reason
        record.updated_at = _now_iso()
        if record.task is not None and not record.task.done() and record.task is not asyncio.current_task():
            task_to_cancel = record.task

        if task_to_cancel is not None:
            task_to_cancel.cancel()
        logger.error("Run %s lost lease ownership; local execution was fenced: %s", record.run_id, reason)
        return True

    async def start_heartbeat(self) -> None:
        """Start the background lease-renewal task.

        No-op when ``heartbeat_enabled`` is ``False`` or the task is already running.
        """
        if not self.heartbeat_enabled:
            return
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._heartbeat_stop = asyncio.Event()
        task = asyncio.create_task(self._heartbeat_loop())
        task.set_name("deerflow-run-lease-heartbeat")
        self._heartbeat_task = task
        logger.info("Run lease heartbeat started for worker %s", self._worker_id)

    async def stop_heartbeat(self, *, timeout: float = 5.0) -> None:
        """Stop scheduling and boundedly drain owned lease checks and Store I/O."""
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        if self._heartbeat_stop is not None:
            self._heartbeat_stop.set()

        def owned_tasks() -> set[asyncio.Task]:
            tasks = set(self._lease_checks.values()) | set(self._lease_operations.values())
            if self._heartbeat_task is not None:
                tasks.add(self._heartbeat_task)
            return {task for task in tasks if not task.done()}

        tasks = owned_tasks()
        while tasks and asyncio.get_running_loop().time() < deadline:
            await asyncio.wait(tasks, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            # A check/heartbeat already in progress can register child I/O
            # after the first snapshot. Include it in the same drain budget.
            tasks = owned_tasks()
        if tasks:
            for task in tasks:
                task.cancel()
            # One scheduling turn delivers cooperative cancellations, without
            # awaiting a Store that suppresses them beyond the drain deadline.
            await asyncio.sleep(0)
            unfinished = sum(not task.done() for task in tasks)
            if unfinished:
                logger.warning("Heartbeat stopped with %d lease task(s) still draining", unfinished)
        self._heartbeat_task = None
        self._heartbeat_stop = None
        logger.info("Run lease heartbeat stopped for worker %s", self._worker_id)

    async def _heartbeat_loop(self) -> None:
        """Periodically renew leases and reclaim orphaned runs from dead peers.

        Lease renewal runs every ``lease_seconds / 3``. Reconciliation
        (sweeping for expired leases owned by dead workers) runs every
        ``lease_seconds`` (every 3rd cycle) so orphaned runs are recovered
        without waiting for a pod restart.

        Both operations are guarded so a transient failure cannot take the
        heartbeat task down — a dead heartbeat means no lease is renewed
        again, and every active run eventually looks orphaned to peers.
        """
        if self._run_ownership_config is None or self._heartbeat_stop is None:
            return
        lease_seconds = self._run_ownership_config.lease_seconds
        interval = max(1, lease_seconds // 3)
        stop = self._heartbeat_stop
        cycle = 0

        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                break  # stop event was set
            except TimeoutError:
                pass  # interval elapsed

            cycle += 1
            try:
                await self._renew_leases(wait=False)
            except Exception:
                logger.warning("Heartbeat renewal cycle failed", exc_info=True)

            # Reconcile every 3rd cycle (= every lease_seconds). Startup
            # reconciliation (in langgraph_runtime) covers the initial
            # sweep; this periodic pass catches orphans whose lease
            # expires between restarts — e.g. Worker A crashes, its
            # replacement starts before the lease expires, and the
            # startup pass skips the still-valid lease.
            if cycle % 3 == 0:
                self._schedule_orphan_reconciliation()

    @staticmethod
    def _awaits_terminal_commit(record: RunRecord) -> bool:
        """Whether a run keeps its active durable row until a deferred terminal commit."""
        return record.scheduled_goal_cleanup_pending or record.terminal_commit_pending or record.rollback_finalization_pending

    async def _release_confirmed_terminal_barrier(self, record: RunRecord, *, timeout: float) -> bool:
        """Wait only for local attempts, never infer attribution from a row read."""
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        while not record.ownership_lost:
            if self._has_final_terminal_ack(record):
                record.scheduled_goal_cleanup_pending = False
                record.terminal_commit_pending = False
                return True
            attempts = set(self._terminal_attempts.get(record.run_id, ()))
            remaining = deadline - asyncio.get_running_loop().time()
            if not attempts or remaining <= 0:
                return False
            done, _ = await asyncio.wait(attempts, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                # Check proof once more before treating the elapsed wait as
                # unknown; an ACK can arrive on the timeout scheduling turn.
                continue
        return False

    def _clear_lease_deadline(self, run_id: str) -> None:
        handle = self._lease_deadlines.pop(run_id, None)
        if handle is not None:
            handle.cancel()

    def _arm_lease_deadline(self, record: RunRecord) -> None:
        self._clear_lease_deadline(record.run_id)
        if not self.heartbeat_enabled or self._store is None or record.ownership_lost or self._has_final_terminal_ack(record):
            return
        expiry = self._parse_lease_deadline(record.lease_expires_at)
        remaining = max(0.0, (expiry - datetime.now(UTC)).total_seconds()) if expiry else 0.0

        def expired() -> None:
            self._lease_deadlines.pop(record.run_id, None)
            if self._runs.get(record.run_id) is not record or record.ownership_lost or self._has_final_terminal_ack(record):
                return
            current = self._parse_lease_deadline(record.lease_expires_at)
            if current is not None and current > datetime.now(UTC):
                self._arm_lease_deadline(record)
                return
            self._fence_local_record(record, reason="The last confirmed lease expired without a final terminal acknowledgment.")

        # This local-only guard survives stopped/failed heartbeat I/O. Shutdown
        # is not authority to continue execution past the last confirmed lease.
        self._lease_deadlines[record.run_id] = asyncio.get_running_loop().call_later(remaining, expired)

    def _supervise_lease_task(self, registry: dict, run_id: str, task: asyncio.Task) -> None:
        registry[run_id] = task

        def settled(completed: asyncio.Task) -> None:
            if registry.get(run_id) is completed:
                registry.pop(run_id, None)
            if not completed.cancelled():
                exc = completed.exception()
                if exc is not None:
                    logger.warning("Lease task for run %s failed (%s)", run_id, type(exc).__name__)

        task.add_done_callback(settled)

    async def _renew_leases(self, *, wait: bool = True) -> None:
        """Give every run an independent renewal decision and monotonic budget.

        The heartbeat starts checks without joining them, so its next tick can
        renew healthy runs while a different run is still waiting for Store I/O.
        Explicit callers may join the bounded decisions for one snapshot.
        """
        if self._store is None or self._run_ownership_config is None:
            return
        async with self._lock:
            records = [
                record
                for record in self._runs.values()
                if not record.ownership_lost
                and record.owner_worker_id == self._worker_id
                and (record.status in (RunStatus.pending, RunStatus.running) or self._awaits_terminal_commit(record))
                and (self._awaits_terminal_commit(record) or record.task is None or not record.task.done())
            ]
        checks = []
        for record in records:
            task = self._lease_checks.get(record.run_id)
            if task is None or task.done():
                task = asyncio.create_task(self._renew_one_lease(record), name=f"run-lease-check:{record.run_id}")
                self._supervise_lease_task(self._lease_checks, record.run_id, task)
            checks.append(task)
        if wait and checks:
            # Cancellation of a cycle must not detach or cancel another caller's
            # still-owned per-run decision. Shutdown drains the registries.
            await asyncio.wait(checks)

    def _rollback_retry_authorized(self, record: RunRecord, *, initial_allow_interrupted: bool) -> bool:
        """Whether an active-only rejection may be retried for this rollback."""
        proof = record.terminal_commit_proof
        return (
            not initial_allow_interrupted
            and record.rollback_finalization_pending
            and proof is not None
            and proof.status == RunStatus.interrupted
            and record.owner_worker_id == self._worker_id
            and self._runs.get(record.run_id) is record
            and not record.ownership_lost
            and not self._has_final_terminal_ack(record)
        )

    async def _await_rollback_retry_authority(self, record: RunRecord, *, initial_allow_interrupted: bool, deadline: float) -> bool:
        """Wait for an in-flight admission ACK, never infer it from the row."""
        loop = asyncio.get_running_loop()
        while loop.time() < deadline:
            if self._rollback_retry_authorized(record, initial_allow_interrupted=initial_allow_interrupted):
                return True
            attempts = set(self._terminal_attempts.get(record.run_id, ()))
            remaining = deadline - loop.time()
            if not attempts or remaining <= 0:
                break
            await asyncio.wait(attempts, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        return loop.time() < deadline and self._rollback_retry_authorized(record, initial_allow_interrupted=initial_allow_interrupted)

    async def _renew_one_lease(self, record: RunRecord) -> None:
        # Assembly publication writes a complete snapshot. Keep the Store
        # renewal and its local ACK together so that snapshot cannot restore
        # the previous lease. Waiting for this gate retains the expiry timer.
        self._arm_lease_deadline(record)
        async with self._snapshot_locks.hold(record.run_id):
            action = await self._renew_one_lease_locked(record)
        if action is not None:
            # Do not acquire the thread gate while holding the snapshot gate:
            # assembly publication takes them in the opposite order.
            await self._signal_local_cancel(record.run_id, action=action)

    async def _renew_one_lease_locked(self, record: RunRecord) -> str | None:
        assert self._store is not None and self._run_ownership_config is not None
        if self._has_final_terminal_ack(record):
            await self._release_confirmed_terminal_barrier(record, timeout=0)
            return
        self._arm_lease_deadline(record)
        confirmed = self._parse_lease_deadline(record.lease_expires_at)
        remaining = max(0.0, (confirmed - datetime.now(UTC)).total_seconds()) if confirmed else 0.0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + remaining

        async def fence(reason: str) -> None:
            if not await self._release_confirmed_terminal_barrier(record, timeout=max(0.0, deadline - loop.time())):
                await self._mark_ownership_lost(record, reason=reason, require_active=False)

        if remaining <= 0:
            await fence("Lease ownership could not be confirmed before the last confirmed lease expired.")
            return
        if self._awaits_terminal_commit(record) and record.task is not None and record.task.done() and not self._terminal_attempts.get(record.run_id):
            await fence("The worker exited without an attributable terminal acknowledgment.")
            return
        if record.run_id in self._lease_operations:
            # A cancellation-resistant operation is still owned and observed.
            # Never start another renewal for this run while it is in flight.
            await fence("A previous lease renewal is still unconfirmed.")
            return

        initial_allow_interrupted = record.rollback_finalization_pending and record.terminal_commit_proof is not None and record.terminal_commit_proof.status == RunStatus.interrupted
        for retry_index in range(2):
            allow_interrupted = record.rollback_finalization_pending and record.terminal_commit_proof is not None and record.terminal_commit_proof.status == RunStatus.interrupted
            new_expiry = (datetime.now(UTC) + timedelta(seconds=self._run_ownership_config.lease_seconds)).isoformat()
            operation = asyncio.create_task(
                self._call_store_with_retry(
                    "renew_lease",
                    record.run_id,
                    lambda: self._store.renew_lease(
                        record.run_id,
                        owner_worker_id=self._worker_id,
                        lease_expires_at=new_expiry,
                        **({"allow_interrupted": True} if allow_interrupted else {}),
                    ),
                ),
                name=f"run-lease-io:{record.run_id}",
            )
            self._supervise_lease_task(self._lease_operations, record.run_id, operation)
            try:
                done, _ = await asyncio.wait({operation}, timeout=max(0.0, deadline - loop.time()))
                if not done:
                    operation.cancel()
                    # Do not join cancellation-resistant I/O. Its late result is
                    # observed by the supervisor and cannot mutate local authority.
                    await fence("Lease renewal exceeded the last confirmed lease deadline.")
                    return
                try:
                    renewal = operation.result()
                except (Exception, asyncio.CancelledError):
                    if loop.time() >= deadline:
                        await fence("Lease renewal failed through the last confirmed lease deadline.")
                    else:
                        logger.warning("Lease renewal failed for run %s; will retry before expiry", record.run_id)
                    return
                if self._has_final_terminal_ack(record):
                    await self._release_confirmed_terminal_barrier(record, timeout=0)
                    return
                if record.ownership_lost or self._runs.get(record.run_id) is not record:
                    return
                if loop.time() >= deadline:
                    await fence("Lease renewal completed after the last confirmed lease had already expired.")
                    return
                if renewal.renewed is True:
                    record.lease_expires_at = new_expiry
                    self._arm_lease_deadline(record)
                    if renewal.cancel_action is not None:
                        action = renewal.cancel_action if renewal.cancel_action in ("interrupt", "rollback") else "interrupt"
                        # Signal here, before joining any other run's decision.
                        return action
                    return
                if (
                    retry_index == 0
                    and not initial_allow_interrupted
                    and await self._await_rollback_retry_authority(
                        record,
                        initial_allow_interrupted=initial_allow_interrupted,
                        deadline=deadline,
                    )
                ):
                    # The first request raced atomic rollback admission. Re-check
                    # the interrupted row once under the same per-run decision,
                    # with owner and live-lease predicates still enforced in Store.
                    continue
                await fence("The durable store rejected lease renewal for this worker.")
                return
            except asyncio.CancelledError:
                operation.cancel()
                raise

    async def _reconcile_orphans_periodic(self) -> None:
        """Sweep for expired leases owned by dead peers.

        Scheduled as a single-flight background task by ``_heartbeat_loop``.
        This keeps both the store scan/status writes and the Gateway callback
        off the lease-renewal loop. Startup reconciliation handles the initial
        sweep; this periodic pass catches orphans whose lease expires between
        restarts.
        """
        recovered = await self.reconcile_orphaned_inflight_runs(
            error=LEASE_ORPHAN_RECOVERY_ERROR,
            stop_reason=ORPHAN_RECOVERY_STOP_REASON,
        )
        if recovered:
            logger.warning(
                "Periodic reconciliation recovered %d orphaned run(s) as error",
                len(recovered),
            )
            if self._on_orphans_recovered is not None:
                try:
                    await self._on_orphans_recovered(recovered)
                except Exception:
                    logger.warning(
                        "Periodic orphan recovery callback failed for %d run(s): run_ids=%s",
                        len(recovered),
                        [record.run_id for record in recovered],
                        exc_info=True,
                    )

    def _schedule_orphan_reconciliation(self) -> None:
        """Start one supervised recovery pass unless one is already running."""
        task = self._orphan_recovery_task
        if task is not None and not task.done():
            logger.debug("Skipping periodic orphan reconciliation: previous pass is still running")
            return
        task = asyncio.create_task(self._reconcile_orphans_periodic())
        task.set_name("deerflow-periodic-orphan-recovery")
        self._orphan_recovery_task = task
        task.add_done_callback(self._orphan_reconciliation_done)

    def _orphan_reconciliation_done(self, task: asyncio.Task[None]) -> None:
        """Clear and inspect the supervised single-flight recovery task."""
        if self._orphan_recovery_task is task:
            self._orphan_recovery_task = None
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.warning("Periodic orphan reconciliation failed", exc_info=True)

    async def _drain_orphan_recovery_task(self, *, timeout: float) -> None:
        """Boundedly await the supervised recovery pass during shutdown."""
        task = self._orphan_recovery_task
        if task is None or task.done():
            return
        _, pending = await asyncio.wait((task,), timeout=max(0.0, timeout))
        if pending:
            task.cancel()
            await asyncio.sleep(0)  # Deliver cancellation without joining I/O.
            if task.done():
                self._orphan_reconciliation_done(task)
            # Retain the single-flight reference and done callback. Cancellation
            # is a request; a Store may keep using its resources after return.
            logger.warning(
                "Orphan recovery drain exceeded %.1fs on shutdown; cancellation requested, Store I/O may still be active",
                timeout,
            )

    @staticmethod
    def _log_abandoned_read_failure(task: asyncio.Task) -> None:
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.warning("Shutdown winner read failed during drain: %r", error)

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        """Cancel and bounded-await all in-flight runs on process shutdown.

        Signals active runs first so their cancellation/cleanup can overlap a
        bounded heartbeat stop. The heartbeat may perform one final benign
        lease renewal before it observes the stop event.

        Chat runs execute in fire-and-forget background ``asyncio`` tasks that
        write checkpoints through a shared checkpointer. On shutdown the
        checkpointer's resources (e.g. the postgres connection pool owned by the
        gateway's ``AsyncExitStack``) are torn down; if a run task is still
        mid-graph at that point, langgraph's
        ``AsyncPregelLoop._checkpointer_put_after_previous`` runs its
        ``finally: await checkpointer.aput(...)`` against the closed pool. Because
        that put runs in a langgraph-internal task (not on ``run_agent``'s call
        stack), the resulting ``psycopg_pool.PoolClosed`` is not catchable by the
        worker and surfaces as an unhandled exception during ``asyncio.run()``
        shutdown (bytedance/deer-flow issue #3373).

        Draining in-flight runs *before* the checkpointer is closed lets each
        run that settles within ``timeout`` flush its final checkpoint while
        resources are still open. Only runs that do **not** settle on their own
        are marked ``interrupted`` — a run that completes (e.g. ``success``)
        during the drain keeps its real terminal status instead of being
        blanket-overwritten. Runs whose terminal status is staged in memory with
        a deferred commit are still writing their final duration checkpoint and
        then commit that status. Committed terminal workers may still be running
        hooks, publishing END or closing resources. Both remain visible in this
        bounded drain and are awaited without cancellation (#5542). The whole
        drain, including the trailing status persistence, is bounded by ``timeout`` so a run stuck in cleanup (or a
        slow store under DB pressure) cannot hang worker shutdown — the
        precondition for the signal-reentrancy deadlock guarded by
        ``app.gateway.app._SHUTDOWN_HOOK_TIMEOUT_SECONDS``. Runs still active
        after ``timeout`` are logged and may still race teardown.
        """
        from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, WORKER_SHUTDOWN

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        async with self._lock:
            candidates = [record for record in self._runs.values() if record.task is not None and not record.task.done()]
            unsignalled = [record.run_id for record in candidates if record.status in (RunStatus.pending, RunStatus.running) and not record.abort_event.is_set()]

        # Read a cancellation the store accepted before shutdown but the
        # heartbeat never surfaced locally, outside the registry lock (store
        # I/O must not block local mutations). The worker executes
        # abort_action, so it must match the durable winner: overwriting an
        # accepted rollback with interrupt would advertise a restore to peer
        # retries that this drain then never performs. The lookup only reads:
        # graceful shutdown is not a user cancel request and must not enter
        # first-action-wins arbitration — claiming the cancel slot would
        # reject the completion CAS of a run still finishing its terminal
        # tail inside this drain.
        pending_winners: dict[str, str] = {}
        abandoned_reads: list[asyncio.Task] = []
        if self._store is not None and self.heartbeat_enabled and unsignalled:
            # A bounded fraction of the drain budget keeps a slow store from
            # starving cancellation while still reading a winner the store can
            # deliver within the drain: an absolute cap below the store's
            # latency would degrade an accepted rollback to interrupt and
            # re-open the false-acceptance window this drain must close.
            # Per-run tasks let a timeout harvest the winners that already
            # returned instead of discarding them with the whole batch.
            lookup_budget = max(0.0, deadline - loop.time()) / 2
            reads = {run_id: asyncio.create_task(self._store.get(run_id)) for run_id in unsignalled}
            try:
                done, _ = await asyncio.wait(reads.values(), timeout=lookup_budget)
            except BaseException:
                for task in reads.values():
                    task.add_done_callback(self._log_abandoned_read_failure)
                    task.cancel()
                raise
            for run_id, task in reads.items():
                if task not in done:
                    # Collect failures even if cancellation cleanup outlasts shutdown.
                    task.add_done_callback(self._log_abandoned_read_failure)
                    task.cancel()
                    # A timed-out read still owns store resources (an async
                    # SQL session). Keep it in the bounded drain below so
                    # teardown cannot dispose the engine under its cleanup.
                    abandoned_reads.append(task)
                    continue
                if task.cancelled():
                    continue
                error = task.exception()
                if error is not None:
                    # An unreadable row falls back to interrupt signalling,
                    # the same degradation as an unread row on timeout.
                    continue
                fresh = task.result()
                if isinstance(fresh, dict) and fresh.get("cancel_action") in ("interrupt", "rollback"):
                    pending_winners[run_id] = fresh["cancel_action"]

        async with self._lock:
            # Reclassify under the lock after the store await: a worker that
            # staged its terminal status during the lookup owns its
            # finalization and must be drained, not cancelled from the stale
            # pre-read snapshot.
            inflight = [record for record in candidates if record.status in (RunStatus.pending, RunStatus.running) and not record.task.done()]
            inflight_ids = {record.run_id for record in inflight}
            # Tasks that finished during the lookup stay in the drain so a
            # crashed terminal tail still gets its exception retrieved and
            # its finalization failure warned with the run_id.
            finalizing = [record for record in candidates if record.run_id not in inflight_ids]
            finalizing_ids = {record.run_id for record in finalizing}
            for record in inflight:
                unstarted_wakeup = record.status == RunStatus.pending and origin_kind_of(record.metadata) == "coordination_wakeup"
                if not record.abort_event.is_set() and ((record.metadata or {}).get(RUN_GRANT_METADATA) or unstarted_wakeup):
                    record.coordination_shutdown = True
                if not record.abort_event.is_set():
                    record.abort_action = pending_winners.get(record.run_id, "interrupt")
                record.abort_event.set()
                record.task.cancel()  # type: ignore[union-attr]  # filtered above
                # Status is decided AFTER the drain (below), not here: a run that
                # completes on its own during the drain must keep its real status.
            inflight += finalizing

        await self.stop_heartbeat(timeout=max(0.0, deadline - loop.time()))

        if not inflight:
            await self._drain_orphan_recovery_task(timeout=max(0.0, deadline - loop.time()))
            return

        _, pending = await asyncio.wait([record.task for record in inflight], timeout=max(0.0, deadline - loop.time()))

        # Only mark/persist ``interrupted`` for runs that did not settle on their
        # own (still pending after the timeout, or ended cancelled). A run that
        # finished normally during the drain keeps the status it set for itself.
        to_persist: list[RunRecord] = []
        async with self._lock:
            for record in inflight:
                task = record.task
                if task not in pending and not task.cancelled():
                    # Completed on its own — retrieve any surfaced exception so it
                    # is not reported as "never retrieved", and keep its status.
                    error = task.exception()  # type: ignore[union-attr]  # done & not cancelled
                    if error is not None and record.run_id in finalizing_ids:
                        logger.warning(
                            "Run %s failed during terminal finalization on shutdown; staged status %s may not be committed",
                            record.run_id,
                            record.status.value,
                            exc_info=(type(error), error, error.__traceback__),
                        )
                    continue
                if record.run_id in finalizing_ids:
                    # The staged terminal status is committed by the run's own
                    # finalizer; shutdown must not overwrite it with interrupted.
                    continue
                if record.status in (RunStatus.pending, RunStatus.running):
                    record.status = RunStatus.interrupted
                    if record.coordination_shutdown:
                        record.stop_reason = WORKER_SHUTDOWN
                    record.terminal_status_persisted = self._store is None
                    record.updated_at = _now_iso()
                to_persist.append(record)

        # Bound the trailing status persistence within the remaining budget so a
        # slow store (``_call_store_with_retry`` can back off under DB pressure)
        # cannot push shutdown past ``timeout``.
        if to_persist:
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("Run drain budget exhausted before persisting %d interrupted run(s) on shutdown", len(to_persist))
            else:
                try:
                    results = await asyncio.wait_for(
                        asyncio.gather(*(self._persist_status(record, RunStatus.interrupted, stop_reason=record.stop_reason) for record in to_persist), return_exceptions=True),
                        timeout=remaining,
                    )
                except TimeoutError:
                    logger.warning("Run drain status persistence exceeded the %.1fs budget; %d record(s) may not be persisted", timeout, len(to_persist))
                else:
                    # ``_persist_status`` is best-effort: it catches and logs its
                    # own failures, returning ``False``. Inspect the aggregate so a
                    # partial failure is surfaced at shutdown level (with the
                    # run_id) instead of being silently swallowed by the gather.
                    for record, result in zip(to_persist, results):
                        if isinstance(result, Exception):
                            logger.warning("Unexpected error persisting interrupted status for run %s during shutdown: %r", record.run_id, result)
                        elif result is False:
                            logger.warning("Could not persist interrupted status for run %s during shutdown", record.run_id)
                        record.terminal_status_persisted = result is True

        if pending:
            logger.warning("Run drain exceeded %.1fs on shutdown; %d run task(s) still active and may race checkpointer teardown", timeout, len(pending))
        logger.info("Drained %d in-flight run(s) on shutdown (%d settled within %.1fs)", len(inflight), len(inflight) - len(pending), timeout)

        # Timed-out winner reads drain AFTER the status persistence: a
        # cancellation-resistant read cleanup (a session closing on a wedged
        # pooled connection) must not burn the budget the trailing
        # interrupted-status writes need, or a healthy store loses the
        # terminal row to orphan reconciliation. The wait stays bounded and
        # still precedes shutdown's return, so read sessions finish closing
        # before the Gateway disposes the persistence engine.
        if abandoned_reads:
            _, reads_pending = await asyncio.wait(abandoned_reads, timeout=max(0.0, deadline - loop.time()))
            for _ in reads_pending:
                logger.warning("Shutdown winner read still active after the drain budget; its store session may close during teardown")
        await self._drain_orphan_recovery_task(timeout=max(0.0, deadline - loop.time()))


class CancelOutcome(StrEnum):
    """Result of a :meth:`RunManager.cancel` call."""

    cancelled = "cancelled"
    requested = "requested"
    taken_over = "taken_over"
    lease_valid_elsewhere = "lease_valid_elsewhere"
    not_cancellable = "not_cancellable"
    not_active_locally = "not_active_locally"
    unknown = "unknown"


class RollbackRejection(StrEnum):
    """A confirmed reason that a rollback retry cannot proceed."""

    not_accepted = "not_accepted"
    executor_unavailable = "executor_unavailable"


class ConflictError(Exception):
    """Raised when multitask_strategy=reject and thread has inflight runs."""


class AgentActiveRunsConflictError(ConflictError):
    """Raised when deleting a custom agent that still has nonterminal runs."""


class AgentDeletionInProgressError(ConflictError):
    """Raised when a run or delete collides with an active deletion of the same agent."""


class AgentDeletedError(ConflictError):
    """Raised when the target custom agent no longer exists at atomic admission time."""


class AgentTargetChangedError(ConflictError):
    """Raised when the agent name resolves to another owner at atomic admission time."""


class UnsupportedStrategyError(Exception):
    """Raised when a multitask_strategy value is not yet implemented."""
