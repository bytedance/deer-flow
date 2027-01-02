"""Abstract interface for run metadata storage.

RunManager depends on this interface. Implementations:
- MemoryRunStore: in-memory dict (development, tests)
- Future: RunRepository backed by SQLAlchemy ORM

All methods accept an optional user_id for user isolation.
When user_id is None, no user filtering is applied (single-user mode).
"""

from __future__ import annotations

import abc
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from deerflow.runtime.runs.schemas import LatestRunStatus
from deerflow.utils.time import coerce_iso

SETTLED_TOKEN_RUN_STATUSES: tuple[str, ...] = (
    "success",
    "error",
    "interrupted",
    "timeout",
    "waiting_for_input",
)


@dataclass(frozen=True)
class EditReplayVisibility:
    hidden_source_run_ids: set[str] = field(default_factory=set)
    hidden_attempt_run_ids: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class LeaseRenewal:
    """Result of renewing a run lease.

    ``cancel_action`` carries a durable cancellation request to the owning
    worker without transferring lease ownership.
    """

    renewed: bool
    cancel_action: str | None = None


@dataclass(frozen=True)
class StatusFinalization:
    """Result of completing a run only if cancellation has not won."""

    finalized: bool
    cancel_action: str | None = None


@dataclass(frozen=True)
class RunRecovery:
    """Identity and status to match when retrying a missing run's completion."""

    thread_id: str
    user_id: str | None
    owner_worker_id: str | None
    created_at: str
    status: str
    # A staged outcome has no confirmed timestamp yet.
    updated_at: str | None

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any], updated_at: str | None) -> RunRecovery:
        return cls(
            thread_id=snapshot["thread_id"],
            user_id=snapshot.get("user_id"),
            owner_worker_id=snapshot.get("owner_worker_id"),
            created_at=snapshot["created_at"],
            status=snapshot["status"],
            updated_at=updated_at,
        )


class RunIdempotencyConflict(RuntimeError):
    """A run with the requested process-wide idempotency key already exists."""

    def __init__(self, existing: dict[str, Any]) -> None:
        super().__init__(f"Run idempotency key already belongs to {existing.get('run_id')}")
        self.existing = existing


def normalize_run_created_at_iso(value: str) -> str:
    """Make a run timestamp parseable as ISO-8601.

    ``Z`` becomes ``+00:00``. An unencoded ``+`` in a query string arrives as a
    space (``...T00:00:00 00:00``); restore the offset ``+``.
    """
    value = value.strip().replace("Z", "+00:00")
    if "T" in value and " " in value and "+" not in value.split("T", 1)[1]:
        date, _, rest = value.partition("T")
        time_part, sep, offset = rest.rpartition(" ")
        if sep and offset.replace(":", "").isdigit():
            value = f"{date}T{time_part}+{offset}"
    return value


def canonical_run_created_at(value: str) -> str:
    """Canonical UTC microseconds for durable goal-instance matching."""
    parsed = datetime.fromisoformat(normalize_run_created_at_iso(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="microseconds")


def format_run_cursor_created_at(value: str) -> str:
    """UTC keyset cursor using ``Z`` so ``+`` is not decoded as space in query strings."""
    dt = datetime.fromisoformat(normalize_run_created_at_iso(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.isoformat().replace("+00:00", "Z")


def execution_created_at(value: object) -> str | None:
    """UTC admission time for comparing the latest run with a schedule change."""
    try:
        return format_run_cursor_created_at(coerce_iso(value))
    except (ValueError, OverflowError):
        return None


def parse_run_created_at(value: object) -> datetime:
    """Parse a stored run timestamp into an aware UTC datetime for keyset order."""
    iso = coerce_iso(value)
    if not iso:
        return datetime.min.replace(tzinfo=UTC)
    try:
        dt = datetime.fromisoformat(normalize_run_created_at_iso(iso))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def run_sort_key(created_at: object, run_id: str) -> tuple[datetime, str]:
    """Total order for newest-first run listings: ``created_at`` then ``run_id``."""
    return (parse_run_created_at(created_at), run_id)


def run_is_before_cursor(
    created_at: object,
    run_id: str,
    *,
    before_created_at: str | None,
    before_run_id: str | None,
) -> bool:
    """Return True when ``(created_at, run_id)`` is older than the keyset cursor."""
    if not before_created_at or not before_run_id:
        return True
    return run_sort_key(created_at, run_id) < run_sort_key(before_created_at, before_run_id)


class RunStore(abc.ABC):
    supports_run_inputs = False

    async def mutate_run_inputs(self, run_id, change, *, user_id=None, owner_worker_id=None):
        """Atomically mutate a bounded input state with the current run row.

        ``change`` is a synchronous host callback, never client-supplied code.
        Serialize against status/cancellation; reject a foreign or expired owner.
        """
        raise NotImplementedError("Run inputs are unavailable in this store")

    async def list_input_runs(self, thread_id, *, user_id=None, limit=10, ignore_scope_case=False):
        """List runs with input receipts, newest first. None removes the limit.

        Filesystem reconciliation can ignore ASCII case in path identifiers to
        preserve receipts that alias the same directory on some volumes.
        """
        raise NotImplementedError("Run inputs are unavailable in this store")

    async def latest_statuses(self, thread_ids: list[str], *, user_id: str) -> dict[str, LatestRunStatus]:
        """Latest agent run per visible thread; optional for third-party stores."""
        return {}

    async def active_input_run(self, thread_id, *, user_id=None):
        raise NotImplementedError("Run inputs are unavailable in this store")

    # Explicit idempotency_key / idempotency_request keyword parameters each
    # declare support for that field. An override accepting them only through
    # **kwargs must opt in below and persist both the key and resume identity.
    # The flag must be declared on the class that literally defines
    # create_thread_operation_atomic: a flag-only child or mixin cannot opt in
    # another class's method, and a new override cannot inherit a parent's opt-in.
    # Inheriting the opted-in method unchanged preserves its capability.
    supports_idempotency_request_kwargs = False

    # Strict completion requires explicit require_terminal and owner_worker_id
    # keywords, or this opt-in on the class defining update_run_completion.
    # Inheriting that method preserves support; overriding it must opt in again.
    # Accepting **kwargs alone never promises the atomic terminal/owner guards.
    supports_terminal_completion_kwargs = False

    async def list_changed(
        self,
        *,
        after_change_seq: int,
        after_run_id: str,
        user_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List public run-record changes in stable ascending cursor order."""
        raise NotImplementedError

    @abc.abstractmethod
    async def put(
        self,
        run_id: str,
        *,
        thread_id: str,
        assistant_id: str | None = None,
        user_id: str | None = None,
        model_name: str | None = None,
        status: str = "pending",
        operation_kind: str = "run",
        multitask_strategy: str = "reject",
        metadata: dict[str, Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        error: str | None = None,
        stop_reason: str | None = None,
        created_at: str | None = None,
        goal_verdict: dict[str, Any] | None = None,
        final_output: dict[str, Any] | None = None,
        owner_worker_id: str | None = None,
        lease_expires_at: str | None = None,
        idempotency_key: str | None = None,
        evidence_origin: str = "unknown",
        evidence_agent_id: str | None = None,
        agent_name: str | None = None,
        agent_owner_user_id: str | None = None,
        idempotency_request: dict[str, Any] | None = None,
    ) -> None:
        pass

    @abc.abstractmethod
    async def get(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        pass

    async def find_idempotent_run(self, idempotency_key: str, *, user_id: str | None) -> dict[str, Any] | None:
        """Look up a retry by key and exact resolved owner, including a NULL owner.

        RunManager checks the thread so a redelivery after /new still reports
        a key mismatch. Stores without this lookup keep their local conflict handling.
        """
        return None

    @abc.abstractmethod
    async def list_by_thread(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
        limit: int = 100,
        status: str | None = None,
        before_created_at: str | None = None,
        before_run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        pass

    async def list_by_thread_created_at(self, thread_id: str, *, user_id: str, created_at: str) -> list[dict[str, Any]]:
        """Return all exact owner/thread/timestamp matches, without pagination.

        Used to identify a worker-installed scheduled goal after a restart.
        Missing support must fail closed rather than guess from bounded history.
        """
        raise NotImplementedError

    async def list_successful_regenerate_sources(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
    ) -> set[str]:
        """Return source run IDs superseded by successful regenerations.

        Implementations must inspect the complete thread and must not apply the
        normal bounded run-list limit.
        """
        raise NotImplementedError

    async def list_edit_regenerate_runs(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return all edit-regenerate attempt runs for one thread, oldest first."""
        raise NotImplementedError

    async def get_many_by_thread(
        self,
        thread_id: str,
        run_ids: set[str],
        *,
        user_id: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Batch-load selected runs belonging to one thread."""
        raise NotImplementedError

    @abc.abstractmethod
    async def update_status(
        self,
        run_id: str,
        status: str,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
        goal_verdict: dict[str, Any] | None = None,
        final_output: dict[str, Any] | None = None,
        pause_metadata: dict[str, Any] | None = None,
        owner_worker_id: str | None = None,
    ) -> bool | None:
        """Update a run status.

        Commit the full ``pause_metadata`` snapshot with ``waiting_for_input``
        so a reader can answer the approval as soon as it observes the pause.
        With ``owner_worker_id``, atomically require that owner and an unexpired
        lease. Return True only after this operation commits. False means no
        update; None from legacy stores is unconfirmed in heartbeat mode.
        """
        pass

    async def answer_approval(
        self,
        run_id: str,
        *,
        metadata: dict[str, Any],
        answered_updated_at: str,
        expected_request_id: str | None = None,
    ) -> bool:
        """Atomically answer one ``waiting_for_input`` run.

        Implementations must condition the write on the row still being paused,
        remove the consumed approval through *metadata*, and return ``True`` only
        for the single winning transition. When supplied, *expected_request_id*
        fences the transition to the exact validated pause. Legacy stores fail closed.
        """
        raise NotImplementedError("Store must implement atomic approval answering")

    async def restore_approval(self, run_id: str, *, metadata: dict[str, Any], expected_updated_at: str) -> bool:
        """Restore only the answered transition stamped with *expected_updated_at*."""
        raise NotImplementedError("Store must implement conditional approval restoration")

    @abc.abstractmethod
    async def start_run(self, run_id: str) -> bool:
        """Atomically transition a pending run to running.

        Returns ``False`` when the row is missing, no longer pending or retired.
        """
        pass

    async def start_run_with_outcome(self, run_id: str, *, owner_worker_id: str | None) -> str | None:
        """Return the status committed by this start, or None if another writer won."""
        return "running" if await self.start_run(run_id) else None

    @abc.abstractmethod
    async def delete(self, run_id: str) -> None:
        pass

    async def delete_thread_operation(self, run_id: str, *, user_id: str | None) -> None:
        """Release an admitted thread operation for its recorded owner.

        The default keeps legacy stores compatible: older implementations only
        accepted ``run_id``. User-aware stores should override this method so
        cleanup never depends on ambient request context.
        """
        await self.delete(run_id)

    @abc.abstractmethod
    async def update_model_name(
        self,
        run_id: str,
        model_name: str | None,
    ) -> None:
        """Update the model_name field for an existing run."""
        pass

    @abc.abstractmethod
    async def update_run_completion(
        self,
        run_id: str,
        *,
        status: str,
        require_terminal: bool = False,
        owner_worker_id: str | None = None,
        total_input_tokens: int = 0,
        total_output_tokens: int = 0,
        total_tokens: int = 0,
        llm_call_count: int = 0,
        lead_agent_tokens: int = 0,
        subagent_tokens: int = 0,
        middleware_tokens: int = 0,
        token_usage_by_model: dict[str, dict[str, int]] | None = None,
        message_count: int = 0,
        last_ai_message: str | None = None,
        first_human_message: str | None = None,
        error: str | None = None,
        goal_verdict: dict[str, Any] | None = None,
        final_output: dict[str, Any] | None = None,
        pause_metadata: dict[str, Any] | None = None,
    ) -> bool | None:
        """Persist final completion fields.

        When this write first publishes a pause, commit ``pause_metadata``
        with it, just as in ``update_status``.

        Implementations must not replace a different terminal status. Returns
        ``False`` when the row is missing or already has a conflicting terminal
        outcome. With ``require_terminal``, require the exact requested terminal
        status and owner atomically: metadata must not transition active rows or
        change error/goal_verdict. Unsupported strict calls must fail closed.

        In both modes, filling in statistics for the same terminal status
        preserves ``updated_at`` so retries cannot extend the run duration.
        """
        pass

    async def update_run_progress(
        self,
        run_id: str,
        *,
        total_input_tokens: int | None = None,
        total_output_tokens: int | None = None,
        total_tokens: int | None = None,
        llm_call_count: int | None = None,
        lead_agent_tokens: int | None = None,
        subagent_tokens: int | None = None,
        middleware_tokens: int | None = None,
        token_usage_by_model: dict[str, dict[str, int]] | None = None,
        message_count: int | None = None,
        last_ai_message: str | None = None,
        first_human_message: str | None = None,
    ) -> None:
        """Persist a best-effort running snapshot without changing run status."""
        return None

    @abc.abstractmethod
    async def list_pending(self, *, before: str | None = None) -> list[dict[str, Any]]:
        pass

    @abc.abstractmethod
    async def list_inflight(self, *, before: str | None = None) -> list[dict[str, Any]]:
        """Return persisted runs that are still ``pending`` or ``running``."""
        pass

    @abc.abstractmethod
    async def aggregate_tokens_by_thread(self, thread_id: str, *, include_active: bool = False, user_id: str | None = None) -> dict[str, Any]:
        """Aggregate token usage for settled runs in a thread.

        Settled statuses (``success``, ``error``, ``interrupted``, ``timeout``,
        ``waiting_for_input``) are always included; ``include_active=True``
        additionally includes ``running`` progress snapshots (``pending`` runs
        are excluded).

        Returns a dict with keys: total_tokens, total_input_tokens,
        total_output_tokens, total_runs, by_model (model_name → {tokens, runs}),
        by_caller ({lead_agent, subagent, middleware}).
        """
        pass

    @abc.abstractmethod
    async def update_lease(
        self,
        run_id: str,
        *,
        owner_worker_id: str,
        lease_expires_at: str,
        allow_interrupted: bool = False,
    ) -> bool:
        """Renew only an active, owned, unexpired lease to a future deadline.

        The explicit allow_interrupted option also permits an interrupted row
        while its owning Worker finishes rollback. Never renew success/error.
        Return False when no row satisfies these atomic conditions.
        """
        pass

    async def renew_lease(
        self,
        run_id: str,
        *,
        owner_worker_id: str,
        lease_expires_at: str,
        allow_interrupted: bool = False,
    ) -> LeaseRenewal:
        """Renew ownership and return any durable cancellation request.

        The default wraps the legacy ``update_lease`` method and returns no
        cancellation action, so third-party stores remain source-compatible
        without adding a background read. Stores that support multi-process
        cancellation must override this method to renew and observe the
        request atomically, retaining the live-lease/owner conditions. The
        allow_interrupted option must retain those predicates; unsupported
        implementations fail closed rather than silently relaxing status guards.
        """
        renewed = await self.update_lease(
            run_id,
            owner_worker_id=owner_worker_id,
            lease_expires_at=lease_expires_at,
            **({"allow_interrupted": True} if allow_interrupted else {}),
        )
        return LeaseRenewal(renewed=renewed)

    async def request_cancel(self, run_id: str, *, action: str) -> str | None:
        """Persist the first cancellation action for an active run.

        Implementations must update only ``pending`` or ``running`` rows and
        return the winning action, or ``None`` when no active row matched.
        """
        raise NotImplementedError

    async def merge_owned_metadata(
        self,
        run_id: str,
        metadata: dict[str, Any],
        *,
        owner_worker_id: str,
    ) -> bool:
        """Merge top-level keys into an active run's metadata under a live owner lease.

        Atomically require ``owner_worker_id``, an unexpired lease and a
        ``pending``/``running`` row; change no other field. Return True only
        after the write commits. False means a peer took over, the lease
        expired or the run is no longer active. Legacy stores cannot enforce
        these conditions and fail closed instead of writing a full snapshot.
        """
        raise NotImplementedError("Store must implement owner/lease-fenced metadata merge")

    async def finalize_if_not_cancelled(
        self,
        run_id: str,
        *,
        status: str,
        error: str | None = None,
        stop_reason: str | None = None,
        goal_verdict: dict[str, Any] | None = None,
        final_output: dict[str, Any] | None = None,
        pause_metadata: dict[str, Any] | None = None,
        owner_worker_id: str | None = None,
    ) -> StatusFinalization:
        """Atomically finalize an active run unless cancellation won.

        Include ``pause_metadata`` and ``final_output`` in the winning transition only.
        With an owner, atomically require a live owner lease and return an
        explicit commit acknowledgment. Rejection without cancel_action is final,
        not permission to retry a weaker write. Exceptions/cancellation are unknown.
        The legacy default cannot enforce this and rejects owned calls.
        """
        if owner_worker_id is not None:
            raise NotImplementedError("Store must implement owner/lease-fenced finalization")
        updated = await self.update_status(
            run_id,
            status,
            error=error,
            stop_reason=stop_reason,
            **({"goal_verdict": goal_verdict} if goal_verdict is not None else {}),
            **({"final_output": final_output} if final_output is not None else {}),
            **({"pause_metadata": pause_metadata} if pause_metadata is not None else {}),
        )
        return StatusFinalization(finalized=updated is True)

    @abc.abstractmethod
    async def claim_for_takeover(
        self,
        run_id: str,
        *,
        grace_seconds: int,
        error: str,
        stop_reason: str | None = None,
    ) -> bool:
        """Atomically mark an expired-lease active run as ``error``.

        Only rows whose lease has expired past *grace_seconds* (or whose
        lease is NULL — pre-ownership data) are updated.  The conditional
        WHERE closes the race between the caller's stale read of the lease
        and a concurrent heartbeat renewal by the owning worker. When
        provided, *stop_reason* is persisted in the same atomic update.

        Returns ``False`` when:
          - the run is no longer ``pending`` / ``running``,
          - the lease is still valid (owner heartbeat is alive), or
          - the row doesn't exist.
        """
        pass

    @abc.abstractmethod
    async def list_inflight_with_expired_lease(
        self,
        *,
        before: str | None = None,
        grace_seconds: int = 10,
    ) -> list[dict[str, Any]]:
        """Return active runs whose lease has expired (or is NULL for pre-ownership rows)."""
        pass

    async def create_thread_operation_atomic(
        self,
        run_id: str,
        *,
        thread_id: str,
        owner_worker_id: str,
        lease_expires_at: str | None,
        operation_kind: str = "run",
        multitask_strategy: str = "reject",
        assistant_id: str | None = None,
        user_id: str | None = None,
        model_name: str | None = None,
        metadata: dict[str, Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        created_at: str | None = None,
        grace_seconds: int = 10,
        idempotency_key: str | None = None,
        evidence_origin: str = "unknown",
        evidence_agent_id: str | None = None,
        agent_name: str | None = None,
        agent_owner_user_id: str | None = None,
        agent_caller_user_id: str | None = None,
        required_agent_hold_run_id: str | None = None,
        idempotency_request: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Atomically create an active thread operation with cross-process uniqueness.

        The default implementation preserves compatibility with stores that
        still implement the former ``create_run_atomic`` interface. Legacy
        stores support only normal run rows; internal operation kinds require
        an implementation of this method.

        Returns ``(new_run_dict, claimed_run_dicts)``.
        Raises ``IntegrityError`` on conflict for ``reject`` strategy.
        """
        legacy_impl = type(self).create_run_atomic
        if legacy_impl is RunStore.create_run_atomic:
            raise NotImplementedError("RunStore must implement create_thread_operation_atomic() or create_run_atomic()")
        if operation_kind != "run":
            raise NotImplementedError("Legacy RunStore.create_run_atomic() cannot create non-run thread operations")
        if idempotency_key is not None or idempotency_request is not None:
            raise NotImplementedError("Legacy RunStore.create_run_atomic() cannot guarantee idempotent admission")
        return await self.create_run_atomic(
            run_id,
            thread_id=thread_id,
            owner_worker_id=owner_worker_id,
            lease_expires_at=lease_expires_at,
            multitask_strategy=multitask_strategy,
            assistant_id=assistant_id,
            user_id=user_id,
            model_name=model_name,
            metadata=metadata,
            kwargs=kwargs,
            created_at=created_at,
            grace_seconds=grace_seconds,
        )

    @asynccontextmanager
    async def fence_agent_deletion(self, run_id: str, *, owner_worker_id: str) -> AsyncIterator[Any | None]:
        """Keep a live ``agent_delete`` reservation from being reclaimed while the body runs.

        Raises ``ConflictError`` when ``owner_worker_id`` no longer holds the
        reservation. A SQL store yields the session of its fencing transaction,
        so the caller can delete in the same transaction; others yield ``None``.

        This default only checks ownership on entry. A store that several
        workers share must override it to hold the reservation through the body.
        """
        from deerflow.runtime.runs.manager import ConflictError
        from deerflow.utils.time import is_lease_expired

        row = await self.get(run_id, user_id=None)
        lease = row.get("lease_expires_at") if row is not None else None
        if row is None or row.get("operation_kind") != "agent_delete" or row.get("status") not in ("pending", "running") or row.get("owner_worker_id") != owner_worker_id or (lease is not None and is_lease_expired(lease, grace_seconds=0)):
            raise ConflictError("Agent deletion reservation is no longer held")
        yield None

    async def create_run_atomic(
        self,
        run_id: str,
        *,
        thread_id: str,
        owner_worker_id: str,
        lease_expires_at: str | None,
        multitask_strategy: str = "reject",
        assistant_id: str | None = None,
        user_id: str | None = None,
        model_name: str | None = None,
        metadata: dict[str, Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        created_at: str | None = None,
        grace_seconds: int = 10,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Deprecated compatibility alias for normal-run admission."""
        operation_impl = type(self).create_thread_operation_atomic
        if operation_impl is RunStore.create_thread_operation_atomic:
            raise NotImplementedError("RunStore must implement create_thread_operation_atomic() or create_run_atomic()")
        return await self.create_thread_operation_atomic(
            run_id,
            thread_id=thread_id,
            owner_worker_id=owner_worker_id,
            lease_expires_at=lease_expires_at,
            operation_kind="run",
            multitask_strategy=multitask_strategy,
            assistant_id=assistant_id,
            user_id=user_id,
            model_name=model_name,
            metadata=metadata,
            kwargs=kwargs,
            created_at=created_at,
            grace_seconds=grace_seconds,
        )
