from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import batched
from typing import Any

from sqlalchemy import case, func, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, defer
from sqlalchemy.sql.expression import ColumnElement

from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.persistence.extension_leases.model import ExtensionExecutionLeaseRow
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.subagent_batches.model import SubagentBatchDependencyRow, SubagentBatchItemRow, SubagentBatchRow
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.runtime.runs.schemas import GOAL_RUN_HARD_STOP_REASONS
from deerflow.subagents.acceptance_checks import AcceptanceVerdict, validate_acceptance_verdict
from deerflow.subagents.batch_dependencies import batch_dependencies
from deerflow.subagents.batch_runtime import (
    BATCH_CANCEL_RUN_STATUSES,
    BATCH_CONTINUATION_NAMESPACE,
    BATCH_IGNORED_STOP_REASON,
    BATCH_SUBMISSION_DIGEST_KEY,
    BATCH_SUBMISSION_KEY_PREFIX,
    BatchItemInput,
    batch_continuation_key,
    validate_batch_preview_count,
)
from deerflow.subagents.report_contract import normalize_acceptance_criteria
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.time import coerce_iso

logger = logging.getLogger(__name__)

BATCH_ACTIVE_STATUSES = ("queued", "running", "paused")
BATCH_TERMINAL_STATUSES = ("completed", "failed", "cancelled")
ITEM_ACTIVE_STATUSES = ("queued", "leased", "running")
ITEM_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
_BATCH_PUBLIC_FIELDS = (
    "id",
    "thread_id",
    "title",
    "subagent_type",
    "status",
    "total_items",
    "max_live_items",
    "max_running_items",
    "max_attempts",
    "created_at",
    "updated_at",
    "completed_at",
)
_BATCH_TIMESTAMP_FIELDS = ("created_at", "updated_at", "completed_at")
_PROVIDER_UNAVAILABLE_STREAK_KEY = "_provider_unavailable_streak"
_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY = "_provider_unavailable_pause_reason"
_PROVIDER_UNAVAILABLE_PAUSE_THRESHOLD = 3
_PROVIDER_UNAVAILABLE_PAUSE_REASON = f"Provider unavailable after {_PROVIDER_UNAVAILABLE_PAUSE_THRESHOLD} consecutive subagent item failures. Resume after the model endpoint recovers."
_ITEM_PUBLIC_FIELDS = (
    "id",
    "batch_id",
    "item_key",
    "position",
    "status",
    "attempt",
    "attempt_id",
    "dispatch_started_at",
    "model_name",
    "result_preview",
    "result_truncated",
    "error",
    "stop_reason",
    "token_usage",
    "acceptance_criteria",
    "started_at",
    "completed_at",
    "created_at",
    "updated_at",
)
_MISSING_USAGE = "_missing_usage"
_ITEM_TIMESTAMP_FIELDS = ("started_at", "dispatch_started_at", "completed_at", "created_at", "updated_at")

# A provider outage is a property of the shared endpoint, not of the item that
# happened to be running: charging it against ``max_attempts`` is what lost 66
# items in 11 minutes (#8972). Refund the attempt if no tool ran and wait
# before promoting the item again. The delay doubles per consecutive outage
# so a short blip costs one short wait, and ``MAX_ITEM_PROVIDER_RETRIES``
# keeps a dead endpoint from parking the batch forever.
_PROVIDER_BACKOFF_BASE_SECONDS = 30
_PROVIDER_BACKOFF_MAX_SECONDS = 1800
MAX_ITEM_PROVIDER_RETRIES = 12


@cache
def _source_cancelled() -> ColumnElement[bool]:
    """Reuse the SQL expression across polls. Each statement reads the current Run."""
    source = select(RunRow.run_id).where(
        RunRow.run_id == SubagentBatchRow.run_id,
        RunRow.thread_id == SubagentBatchRow.thread_id,
        RunRow.user_id == SubagentBatchRow.user_id,
        RunRow.operation_kind == "run",
        RunRow.stop_reason.is_distinct_from(BATCH_IGNORED_STOP_REASON),
        or_(
            RunRow.status.in_(BATCH_CANCEL_RUN_STATUSES),
            # A staged pause or error can commit after the peer accepts cancellation.
            RunRow.cancel_action.in_(("interrupt", "rollback")),
            RunRow.status.in_(("success", "error")) & RunRow.stop_reason.in_(GOAL_RUN_HARD_STOP_REASONS),
        ),
    )
    linked = SubagentBatchRow.continuation_status.in_(("pending", "dispatching"))
    return SubagentBatchRow.continuation_status.is_not(None) & linked & source.correlate(SubagentBatchRow).exists()


def provider_backoff_delay(retries: int) -> timedelta:
    """Return the wait before an attempt that follows ``retries`` outages.

    Args:
        retries (`int`):
            Consecutive provider outages on this item, counting the one
            just recorded (1 for the first).

    Returns:
        `timedelta`: 30s doubling per outage, capped at 30 minutes.
    """
    exponent = min(max(retries, 1) - 1, 8)
    return timedelta(seconds=min(_PROVIDER_BACKOFF_BASE_SECONDS * 2**exponent, _PROVIDER_BACKOFF_MAX_SECONDS))


def _due(now: datetime) -> ColumnElement[bool]:
    """Only promote or claim items whose provider backoff has elapsed.

    The same predicate guards the select and the conditional update: SQLite
    does not lock readers, so the write is what actually decides ownership and
    must re-check the deadline against the row it is about to take.
    """
    return or_(SubagentBatchItemRow.not_before.is_(None), SubagentBatchItemRow.not_before <= now)


_USAGE_COUNTERS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens")
# A batch holds up to 100,000 items. Their rows are inserted in chunks of this
# many: each chunk is one awaited statement, so other streams and timers run
# between chunks instead of waiting for the whole batch.
_ITEM_INSERT_CHUNK = 1000
# Direct repository pages can exceed SQLite's bind limit. Keep the entire
# HTTP page (at most 100 batches) in one count query.
_BATCH_COUNT_CHUNK = 500


def _item_insert_values(batch_id: str, items: list[BatchItemInput], now: datetime, preview_count: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the item rows and dependency edges of a new batch as insert values.

    Linear in the item count, so ``create_batch`` runs it on the assembly pool
    rather than on the event loop. Raises ``ValueError`` for invalid dependencies.
    """
    dependencies = batch_dependencies(items)
    if preview_count is not None and dependencies:
        raise ValueError("A batch preview cannot have item dependencies.")
    rows = [
        {
            "id": f"batch-item-{uuid.uuid4().hex}",
            "batch_id": batch_id,
            "item_key": item["key"],
            "position": position,
            "prompt": item["prompt"],
            "acceptance_criteria": normalize_acceptance_criteria(item.get("acceptance_criteria")) or None,
            "status": "held" if preview_count is not None and position >= preview_count else "pending",
            "attempt": 0,
            "result_truncated": False,
            "created_at": now,
            "updated_at": now,
        }
        for position, item in enumerate(items)
    ]
    identities = {row["item_key"]: row["id"] for row in rows} if dependencies else {}
    edges = [{"item_id": identities[key], "prerequisite_id": identities[dependency]} for key, required in dependencies.items() for dependency in required]
    return rows, edges


def _usage_count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _accumulate_token_usage(
    stored: dict[str, Any] | None,
    attempt: dict[str, Any] | None,
    *,
    at: datetime | None = None,
    model_name: str | None = None,
    missing_usage: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """Add one attempt's token counts to the item's stored total.

    An item can run several attempts (automatic retries, a manual retry), and
    each one spends tokens. Replacing the stored value would keep only the last
    attempt; an attempt without usage (e.g. the exception path) keeps it as is.

    The top-level counters stay the item's running total. Each attempt is also
    kept under ``attempts`` with the time its usage was written and its tokens
    per model (``by_model``; counters without one belong to ``model_name``), so
    the usage views can price every model at its own rate and date the tokens
    by the attempt that spent them, not by later item activity.
    """
    # A missing report affects pricing on the attempt's date, but must
    # never create a token summary or count as a measured attempt.
    if missing_usage and at is not None:
        stored = dict(stored or {})
        previous = stored.get(_MISSING_USAGE)
        stored[_MISSING_USAGE] = [*(previous if isinstance(previous, list) else []), {"at": coerce_iso(at), "by_model": missing_usage}]
    if not attempt:
        return stored
    attempt = dict(attempt)
    by_model = attempt.pop("by_model", None)
    if not isinstance(by_model, dict) or not by_model:
        by_model = {model_name or "unknown": {key: attempt[key] for key in _USAGE_COUNTERS if key in attempt}}
    total = dict(stored) if stored else {}
    for key, value in attempt.items():
        if isinstance(value, int) and not isinstance(value, bool):
            previous = total.get(key)
            total[key] = (previous if isinstance(previous, int) and not isinstance(previous, bool) else 0) + value
        else:
            total[key] = value
    if at is not None:
        attempts = total.get("attempts")
        total["attempts"] = [*(attempts if isinstance(attempts, list) else []), {"at": coerce_iso(at), "by_model": by_model}]
    return total


def _attempt_models(attempts: Any, fallback_at: datetime | None) -> Iterator[tuple[datetime | None, dict[str, Any]]]:
    for attempt in attempts if isinstance(attempts, list) else []:
        if not isinstance(attempt, dict) or not isinstance(attempt.get("by_model"), dict):
            continue
        try:
            at = datetime.fromisoformat(str(attempt.get("at")))
        except ValueError:
            at = fallback_at
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        yield at, attempt["by_model"]


def _item_usage_entries(model_name: str | None, token_usage: dict[str, Any], fallback_at: datetime | None, *, include_missing: bool = False) -> list[dict[str, Any]]:
    """Split one item's stored usage into (time, model) entries for the usage views.

    Attempts recorded with their time and models come first. Whatever the
    top-level totals hold beyond them (usage stored before attempts were
    recorded) is one entry at the item's model and ``fallback_at``.
    """
    entries: list[dict[str, Any]] = []
    for at, by_model in _attempt_models(token_usage.get("attempts"), fallback_at):
        for model, usage in by_model.items():
            if isinstance(usage, dict):
                entries.append({"model_name": model or model_name, "at": at, **{key: _usage_count(usage.get(key)) for key in _USAGE_COUNTERS}})
    rest = {key: _usage_count(token_usage.get(key)) - sum(entry[key] for entry in entries) for key in _USAGE_COUNTERS}
    if any(rest[key] > 0 for key in ("input_tokens", "output_tokens", "total_tokens")):
        entries.append({"model_name": model_name, "at": fallback_at, **{key: max(value, 0) for key, value in rest.items()}})
    if include_missing:
        for at, by_model in _attempt_models(token_usage.get(_MISSING_USAGE), fallback_at):
            for model, value in by_model.items():
                if count := _usage_count(value):
                    entries.append({"model_name": model or model_name, "at": at, "missing_usage_calls": count})
    return entries


class SubagentBatchRepository:
    """Durable batch/item state with lease-based multi-worker claiming."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory
        # Local scheduling hints only. The durable source check fences work
        # even if a worker restarts or concurrent polls revisit the same page.
        self._item_recovery_cursor: str | None = None
        self._continuation_recovery_cursor: str | None = None

    @staticmethod
    def _batch_dict(row: SubagentBatchRow, counts: Counter[str]) -> dict[str, Any]:
        """Return the stable owner-facing projection, never execution context."""
        data = {key: getattr(row, key) for key in _BATCH_PUBLIC_FIELDS}
        data["recovery_policy"] = row.recovery_policy or "retry"
        data["counts"] = {status: counts.get(status, 0) for status in ("pending", "queued", "leased", "running", "succeeded", "failed", "cancelled")}
        if counts["outcome_unknown"]:
            data["counts"]["outcome_unknown"] = counts["outcome_unknown"]
        if row.preview_count is not None:
            data["preview_count"] = row.preview_count
            data["preview_approved_at"] = coerce_iso(row.preview_approved_at) if row.preview_approved_at is not None else None
            data["counts"]["held"] = counts["held"]
        for key in _BATCH_TIMESTAMP_FIELDS:
            if data.get(key) is not None:
                data[key] = coerce_iso(data[key])
        if row.continuation_status is not None:
            data.update(continuation_status=row.continuation_status, continuation_run_id=row.continuation_run_id)
        spec = row.execution_spec if isinstance(row.execution_spec, dict) else {}
        pause_reason = spec.get(_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY)
        if row.status == "paused" and isinstance(pause_reason, str):
            data["pause_reason"] = pause_reason
        return data

    @staticmethod
    def _execution_batch_dict(row: SubagentBatchRow) -> dict[str, Any]:
        """Return worker-only fields required to reconstruct an execution."""
        return {
            "id": row.id,
            "user_id": row.user_id,
            "thread_id": row.thread_id,
            "run_id": row.run_id,
            "check_source": row.continuation_status in ("pending", "dispatching"),
            "execution_spec": row.execution_spec,
            "recovery_policy": row.recovery_policy or "retry",
        }

    @staticmethod
    def _item_dict(row: SubagentBatchItemRow, *, include_result: bool = False) -> dict[str, Any]:
        data = {key: getattr(row, key) for key in _ITEM_PUBLIC_FIELDS}
        usage = row.token_usage
        if isinstance(usage, dict) and _MISSING_USAGE in usage:
            data["token_usage"] = {k: v for k, v in usage.items() if k != _MISSING_USAGE} or None
        data["acceptance_verdict"] = validate_acceptance_verdict(row.acceptance_verdict)
        if include_result:
            data["result"] = row.result
            data["result_artifact"] = row.result_artifact
        for key in _ITEM_TIMESTAMP_FIELDS:
            if data.get(key) is not None:
                data[key] = coerce_iso(data[key])
        return data

    async def has_submission(self, *, user_id: str, thread_id: str, submission_key: str) -> bool:
        """Whether a batch exists for this submission key, without loading or verifying it."""
        async with self._sf() as session:
            query = select(SubagentBatchRow.id).filter_by(user_id=user_id, thread_id=thread_id, submission_key=submission_key)
            return await session.scalar(query.limit(1)) is not None

    async def find_submission(self, *, user_id: str, thread_id: str, submission_key: str, digest: str) -> dict[str, Any] | None:
        """Return the receipt for an exact replay before applying new-batch limits."""
        async with self._sf() as session:
            existing = await session.scalar(select(SubagentBatchRow).filter_by(user_id=user_id, thread_id=thread_id, submission_key=submission_key))
            if existing is None:
                return None
            return await self._submission_receipt(session, existing, thread_id=thread_id, digest=digest)

    async def _submission_receipt(self, session: AsyncSession, existing: SubagentBatchRow, *, thread_id: str, digest: str | None) -> dict[str, Any]:
        if existing.submission_key.startswith(BATCH_SUBMISSION_KEY_PREFIX) and (existing.thread_id != thread_id or digest is None or existing.execution_spec.get(BATCH_SUBMISSION_DIGEST_KEY) != digest):
            raise ValueError("Batch submission conflict: this model call already submitted different work.")
        return await self._with_counts(session, existing)

    async def _check_legacy_submission(self, *, user_id: str, thread_id: str, tool_call_id: str, incarnation: str | None) -> None:
        # The old key has no AI message ID. It can collide across runs when a
        # checkpoint replays a call, so the current run ID cannot rule it out.
        row_incarnation = SubagentBatchRow.execution_spec[THREAD_INCARNATION_CONTEXT_KEY].as_string()
        query = select(SubagentBatchRow.id).filter_by(user_id=user_id, thread_id=thread_id, tool_call_id=tool_call_id)
        query = query.where(SubagentBatchRow.submission_key == func.coalesce(SubagentBatchRow.run_id, SubagentBatchRow.thread_id) + f":{tool_call_id}")
        if incarnation is not None:
            query = query.where(or_(row_incarnation.is_(None), row_incarnation == incarnation))
        async with self._sf() as session:
            if await session.scalar(query.limit(1)) is not None:
                raise ValueError("Batch submission conflict: an older batch may already contain this work. Check the existing batches on this thread before submitting again.")

    async def create_batch(
        self,
        *,
        batch_id: str,
        user_id: str,
        thread_id: str,
        run_id: str | None,
        tool_call_id: str | None,
        submission_key: str,
        title: str,
        subagent_type: str,
        items: list[BatchItemInput],
        max_live_items: int,
        max_running_items: int,
        max_attempts: int,
        execution_spec: dict[str, Any],
        continuation: dict[str, Any] | None = None,
        recovery_policy: str = "retry",
        preview_count: int | None = None,
    ) -> dict[str, Any]:
        if recovery_policy not in ("retry", "conservative"):
            raise ValueError("Unknown batch recovery policy")
        if preview_count is not None:
            validate_batch_preview_count(preview_count, len(items))
            if continuation is not None:
                raise ValueError("preview_count cannot be combined with continuation.")
        digest = execution_spec.get(BATCH_SUBMISSION_DIGEST_KEY)
        if submission_key.startswith(BATCH_SUBMISSION_KEY_PREFIX):
            if not tool_call_id or not isinstance(digest, str) or not digest:
                raise ValueError("A dispatch-scoped batch requires a tool call ID and a submission digest.")
            await self._check_legacy_submission(user_id=user_id, thread_id=thread_id, tool_call_id=tool_call_id, incarnation=execution_spec.get(THREAD_INCARNATION_CONTEXT_KEY))
        now = datetime.now(UTC)
        rows, edges = await run_assembly(_item_insert_values, batch_id, items, now, preview_count)
        values = dict(
            id=batch_id,
            user_id=user_id,
            thread_id=thread_id,
            run_id=run_id,
            tool_call_id=tool_call_id,
            submission_key=submission_key,
            title=title,
            subagent_type=subagent_type,
            status="queued",
            total_items=len(items),
            max_live_items=max_live_items,
            max_running_items=max_running_items,
            max_attempts=max_attempts,
            recovery_policy=recovery_policy,
            preview_count=preview_count,
            execution_spec=execution_spec,
            continuation_json=continuation,
            continuation_status="pending" if continuation is not None else None,
            created_at=now,
            updated_at=now,
        )
        async with self._sf() as session, session.begin():
            insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            statement = insert(SubagentBatchRow).values(**values).on_conflict_do_nothing(index_elements=["user_id", "submission_key"]).returning(SubagentBatchRow)
            batch = await session.scalar(statement)
            if batch is None:
                # The unique constraint waits for the concurrent winner to commit.
                existing = await session.scalar(select(SubagentBatchRow).filter_by(user_id=user_id, submission_key=submission_key))
                if existing is None:
                    raise RuntimeError("Conflicting batch submission disappeared before it could be read")
                return await self._submission_receipt(session, existing, thread_id=thread_id, digest=digest)

            # Core inserts in bounded chunks: building and flushing one ORM
            # object per item would hold the event loop for the whole batch.
            # Items go first, since the dependency edges reference them.
            for table, values in ((SubagentBatchItemRow.__table__, rows), (SubagentBatchDependencyRow.__table__, edges)):
                for start in range(0, len(values), _ITEM_INSERT_CHUNK):
                    await session.execute(table.insert(), values[start : start + _ITEM_INSERT_CHUNK])
            return await self._with_counts(session, batch)

    async def _counts(self, session: AsyncSession, batch_id: str) -> Counter[str]:
        rows = await session.execute(select(SubagentBatchItemRow.status, func.count()).where(SubagentBatchItemRow.batch_id == batch_id).group_by(SubagentBatchItemRow.status))
        return Counter({status: int(count) for status, count in rows})

    async def _with_counts(self, session: AsyncSession, batch: SubagentBatchRow) -> dict[str, Any]:
        counts = await self._counts(session, batch.id)
        return self._batch_dict(batch, counts)

    async def get_batch(self, batch_id: str, *, user_id: str) -> dict[str, Any] | None:
        async with self._sf() as session:
            batch = await session.get(SubagentBatchRow, batch_id)
            if batch is None or batch.user_id != user_id:
                return None
            return await self._with_counts(session, batch)

    async def list_by_thread(self, thread_id: str, *, user_id: str, limit: int = 20, before: str | None = None) -> list[dict[str, Any]]:
        batch = SubagentBatchRow
        scope = (batch.thread_id == thread_id, batch.user_id == user_id)
        async with self._sf() as session:
            query = select(batch).where(*scope)
            if before is not None:
                created_at = await session.scalar(select(batch.created_at).where(*scope, batch.id == before))
                if created_at is None:
                    return []
                query = query.where(or_(batch.created_at < created_at, (batch.created_at == created_at) & (batch.id < before)))
            rows = (await session.scalars(query.order_by(batch.created_at.desc(), batch.id.desc()).limit(limit))).all()
            if not rows:
                return []

            # Aggregate only the owner-scoped page and preserve its order.
            counts = {row.id: Counter() for row in rows}
            item = SubagentBatchItemRow
            for ids in batched(counts, _BATCH_COUNT_CHUNK):
                grouped = await session.execute(select(item.batch_id, item.status, func.count()).where(item.batch_id.in_(ids)).group_by(item.batch_id, item.status))
                for batch_id, status, count in grouped:
                    counts[batch_id][status] = count
            return [self._batch_dict(row, counts[row.id]) for row in rows]

    async def list_items(
        self,
        batch_id: str,
        *,
        user_id: str,
        offset: int = 0,
        limit: int = 100,
        status: str | None = None,
        include_prompt: bool = False,
        include_result: bool = False,
    ) -> list[dict[str, Any]] | None:
        async with self._sf() as session:
            batch = await session.get(SubagentBatchRow, batch_id)
            if batch is None or batch.user_id != user_id:
                return None
            stmt = select(SubagentBatchItemRow).where(SubagentBatchItemRow.batch_id == batch_id)
            # Full reports and evidence reach max_result_chars each; the polled
            # item list returns only previews, so leave them out of the SELECT.
            if not include_result:
                stmt = stmt.options(defer(SubagentBatchItemRow.result, raiseload=True), defer(SubagentBatchItemRow.result_artifact, raiseload=True))
            if not include_prompt:
                stmt = stmt.options(defer(SubagentBatchItemRow.prompt, raiseload=True))
            if status is not None:
                stmt = stmt.where(SubagentBatchItemRow.status == status)
            stmt = stmt.order_by(SubagentBatchItemRow.position).offset(offset).limit(limit)
            rows = list((await session.execute(stmt)).scalars())
            values = []
            for row in rows:
                value = self._item_dict(row, include_result=include_result)
                if include_prompt:
                    value["prompt"] = row.prompt
                values.append(value)
            return values

    async def list_export_page(
        self,
        batch_id: str,
        *,
        user_id: str,
        thread_id: str,
        after_position: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Recheck ownership on each page without holding a connection while streaming."""
        stmt = (
            select(SubagentBatchItemRow)
            .join(SubagentBatchRow)
            .where(SubagentBatchItemRow.batch_id == batch_id, SubagentBatchRow.user_id == user_id, SubagentBatchRow.thread_id == thread_id)
            .options(defer(SubagentBatchItemRow.prompt, raiseload=True))
            .order_by(SubagentBatchItemRow.position)
            .limit(limit)
        )
        if after_position is not None:
            stmt = stmt.where(SubagentBatchItemRow.position > after_position)
        async with self._sf() as session:
            return [self._item_dict(row, include_result=True) for row in (await session.scalars(stmt))]

    async def list_item_token_usage(
        self,
        *,
        user_id: str | None,
        thread_id: str | None = None,
        updated_since: datetime | None = None,
        include_missing: bool = False,
    ) -> list[dict[str, Any]]:
        """Token usage stored on batch items, for the usage views.

        With include_missing, pricing also receives separate attempt/model
        entries with missing_usage_calls instead of token counters.

        Batch items are not runs, so the run-based usage views miss them. Each
        entry is one model's tokens of one item attempt: ``item_id``, the model,
        ``at`` (when that attempt's usage was written) and its input, output,
        total and cache-read tokens. Usage stored before attempts were recorded
        is one entry at the item's model, dated ``completed_at`` else
        ``updated_at``. ``updated_since`` keeps entries written at or after it.
        ``user_id=None`` means no owner filter (the caller decides who may see
        all users).
        """
        stmt = (
            select(
                SubagentBatchItemRow.id,
                SubagentBatchItemRow.model_name,
                SubagentBatchItemRow.token_usage,
                SubagentBatchItemRow.completed_at,
                SubagentBatchItemRow.updated_at,
            )
            .join(SubagentBatchRow, SubagentBatchRow.id == SubagentBatchItemRow.batch_id)
            .where(SubagentBatchItemRow.token_usage.is_not(None))
        )
        if user_id is not None:
            stmt = stmt.where(SubagentBatchRow.user_id == user_id)
        if thread_id is not None:
            stmt = stmt.where(SubagentBatchRow.thread_id == thread_id)
        if updated_since is not None:
            # Every usage write also sets updated_at, so this keeps all candidates;
            # the entries are filtered by their own time below.
            stmt = stmt.where(SubagentBatchItemRow.updated_at >= updated_since)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).all()
        since = updated_since.replace(tzinfo=UTC) if updated_since is not None and updated_since.tzinfo is None else updated_since
        usage = []
        for item_id, model_name, token_usage, completed_at, updated_at in rows:
            if not isinstance(token_usage, dict):
                continue
            fallback_at = completed_at or updated_at
            if fallback_at is not None and fallback_at.tzinfo is None:
                fallback_at = fallback_at.replace(tzinfo=UTC)
            for entry in _item_usage_entries(model_name, token_usage, fallback_at, include_missing=include_missing):
                if since is not None and (entry["at"] is None or entry["at"] < since):
                    continue
                usage.append({"item_id": item_id, **entry})
        return usage

    @staticmethod
    def _dependencies_ready():
        prerequisite = aliased(SubagentBatchItemRow)
        return (
            ~select(SubagentBatchDependencyRow.item_id)
            .join(prerequisite, prerequisite.id == SubagentBatchDependencyRow.prerequisite_id)
            .where(
                SubagentBatchDependencyRow.item_id == SubagentBatchItemRow.id,
                or_(prerequisite.status != "succeeded", prerequisite.stop_reason.is_not(None)),
            )
            .exists()
        )

    async def _fail_blocked_dependencies(self, session, batch, *, now) -> bool:
        prerequisite = aliased(SubagentBatchItemRow)
        blocked = (
            select(SubagentBatchDependencyRow.item_id)
            .join(prerequisite, prerequisite.id == SubagentBatchDependencyRow.prerequisite_id)
            .where(
                prerequisite.batch_id == batch.id,
                or_(prerequisite.status.in_(("failed", "cancelled")), (prerequisite.status == "succeeded") & prerequisite.stop_reason.is_not(None)),
            )
            .cte("blocked_batch_dependencies", recursive=True)
        )
        blocked = blocked.union(select(SubagentBatchDependencyRow.item_id).join(blocked, SubagentBatchDependencyRow.prerequisite_id == blocked.c.item_id))
        if (await session.execute(select(blocked.c.item_id).limit(1))).first() is None:
            return False
        changed = await session.execute(
            update(SubagentBatchItemRow)
            .where(
                SubagentBatchItemRow.batch_id == batch.id,
                SubagentBatchItemRow.status.in_(("pending", "queued")),
                SubagentBatchItemRow.id.in_(select(blocked.c.item_id)),
            )
            .values(status="failed", error="A prerequisite did not complete successfully", completed_at=now, updated_at=now)
            .returning(SubagentBatchItemRow.id)
            .execution_options(synchronize_session=False)
        )
        return changed.first() is not None

    async def claim_continuations(self, *, now: datetime, lease_owner: str, lease_seconds: int, limit: int = 8, exclude_batch_ids: tuple[str, ...] = ()) -> list[dict]:
        """Claim one follow-up after terminal results commit; retries retain the batch ID."""
        live_claim = (
            select(ExtensionExecutionLeaseRow.resource_id)
            .where(
                ExtensionExecutionLeaseRow.namespace == BATCH_CONTINUATION_NAMESPACE,
                ExtensionExecutionLeaseRow.resource_id == SubagentBatchRow.id,
                ExtensionExecutionLeaseRow.expires_at >= now.timestamp(),
            )
            .exists()
        )
        ready = or_(SubagentBatchRow.continuation_status == "pending", (SubagentBatchRow.continuation_status == "dispatching") & ~live_claim)
        ready = ready & ~_source_cancelled()
        claimed = []
        async with self._sf() as session:
            # Probe only linked terminal batches. Skip the locking cleanup scan
            # when this page covers every candidate and none need recovery.
            pending = (
                select(_source_cancelled())
                .select_from(SubagentBatchRow)
                .where(
                    SubagentBatchRow.continuation_status.in_(("pending", "dispatching")),
                    SubagentBatchRow.status.in_(("completed", "failed")),
                )
                .limit(limit + 1)
            )
            flags = (await session.scalars(pending)).all()
            if not flags:
                return []
            if len(flags) > limit or any(flags):
                self._continuation_recovery_cursor = await self._recover_stopped_page(session, ("completed", "failed"), self._continuation_recovery_cursor, now, limit)
            rows = (
                (
                    await session.execute(
                        select(SubagentBatchRow)
                        .where(SubagentBatchRow.status.in_(("completed", "failed")), SubagentBatchRow.id.not_in(exclude_batch_ids), ready)
                        .order_by(SubagentBatchRow.updated_at, SubagentBatchRow.completed_at, SubagentBatchRow.id)
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for batch in rows:
                changed = await session.execute(
                    update(SubagentBatchRow).where(SubagentBatchRow.id == batch.id, SubagentBatchRow.status.in_(("completed", "failed")), ready).values(continuation_status="dispatching").execution_options(synchronize_session=False)
                )
                if changed.rowcount == 1:
                    await session.refresh(batch)
                    fence = await session.get(ExtensionExecutionLeaseRow, (BATCH_CONTINUATION_NAMESPACE, batch.id), with_for_update=True)
                    expires = (now + timedelta(seconds=lease_seconds)).timestamp()
                    if fence is None:
                        fence = ExtensionExecutionLeaseRow(namespace=BATCH_CONTINUATION_NAMESPACE, resource_id=batch.id, user_id=batch.user_id, holder_id=lease_owner, epoch=1, expires_at=expires)
                        session.add(fence)
                    else:
                        fence.holder_id, fence.epoch, fence.expires_at = lease_owner, fence.epoch + 1, expires
                    claimed.append(
                        {
                            **self._execution_batch_dict(batch),
                            "status": batch.status,
                            "continuation": batch.continuation_json,
                            "execution_fence": {"namespace": BATCH_CONTINUATION_NAMESPACE, "resource_id": batch.id, "holder_id": lease_owner, "epoch": fence.epoch},
                        }
                    )
            await session.commit()
        return claimed

    async def finish_continuation(self, batch_id: str, *, lease_owner: str, status: str, run_id: str | None = None) -> bool:
        if status not in ("pending", "dispatched", "suppressed"):
            raise ValueError("Invalid continuation outcome")
        async with self._sf() as session:
            changed = await session.execute(
                update(SubagentBatchRow)
                .where(
                    SubagentBatchRow.id == batch_id,
                    SubagentBatchRow.continuation_status == "dispatching",
                    ~_source_cancelled(),
                    select(ExtensionExecutionLeaseRow.resource_id)
                    .where(
                        ExtensionExecutionLeaseRow.namespace == BATCH_CONTINUATION_NAMESPACE,
                        ExtensionExecutionLeaseRow.resource_id == batch_id,
                        ExtensionExecutionLeaseRow.holder_id == lease_owner,
                    )
                    .exists(),
                )
                .values(continuation_status=status, continuation_run_id=run_id, updated_at=datetime.now(UTC))
            )
            await session.commit()
            return changed.rowcount == 1

    async def list_continuation_batches_for_run(self, run_id: str) -> list[dict]:
        async with self._sf() as session:
            # A late hook must stop local children after recovery, but leave manual retries alone.
            recovered = (SubagentBatchRow.status == "cancelled") & (SubagentBatchRow.continuation_status == "cancelled")
            rows = (await session.execute(select(SubagentBatchRow).where(SubagentBatchRow.run_id == run_id, or_(SubagentBatchRow.continuation_status.in_(("pending", "dispatching")), recovered)))).scalars().all()
            return [self._execution_batch_dict(row) for row in rows]

    async def continuation_run_id(self, batch_id: str, *, user_id: str) -> str | None:
        async with self._sf() as session:
            return await session.scalar(select(RunRow.run_id).where(RunRow.user_id == user_id, RunRow.idempotency_key == batch_continuation_key(batch_id)))

    async def suppress_thread_continuations(self, thread_id: str, *, goal_created_at: str | None = None) -> None:
        """Called while the host owns the thread's Goal/deletion operation."""
        scope = SubagentBatchRow.thread_id == thread_id
        if goal_created_at is not None:
            scope = scope & (SubagentBatchRow.continuation_json["goal"]["created_at"].as_string() == goal_created_at) & (SubagentBatchRow.continuation_json["goal"]["status"].as_string() == "active")
        await self._suppress_continuations(scope)

    async def suppress_run_continuations(self, run_id: str) -> list[tuple[str, str]]:
        """Revoke follow-up leases and return the affected batch and owner IDs for reconciliation."""
        return await self._suppress_continuations(SubagentBatchRow.run_id == run_id)

    async def _suppress_continuations(self, scope: ColumnElement[bool]) -> list[tuple[str, str]]:
        async with self._sf() as session:
            batches = select(SubagentBatchRow.id).where(scope, SubagentBatchRow.continuation_status.in_(("pending", "dispatching")))
            # Match claim/cancel lock order: batch first, then execution fence.
            ids = list((await session.scalars(batches.order_by(SubagentBatchRow.completed_at, SubagentBatchRow.id).with_for_update())).all())
            if not ids:
                return []
            suppressed = await session.execute(
                update(SubagentBatchRow)
                .where(SubagentBatchRow.id.in_(ids), SubagentBatchRow.continuation_status.in_(("pending", "dispatching")), ~_source_cancelled())
                .values(continuation_status="suppressed")
                .returning(SubagentBatchRow.id, SubagentBatchRow.user_id)
            )
            affected = [(batch_id, user_id) for batch_id, user_id in suppressed.tuples()]
            await session.execute(
                update(ExtensionExecutionLeaseRow)
                .where(ExtensionExecutionLeaseRow.namespace == BATCH_CONTINUATION_NAMESPACE, ExtensionExecutionLeaseRow.resource_id.in_([batch_id for batch_id, _ in affected]))
                .values(expires_at=0, epoch=ExtensionExecutionLeaseRow.epoch + 1)
            )
            # Cancel before thread deletion removes the source. Include these
            # batches so the host also stops any already admitted follow-up.
            if len(affected) < len(ids):
                stopped = select(SubagentBatchRow).where(SubagentBatchRow.id.in_(ids), _source_cancelled())
                for batch in await session.scalars(stopped):
                    if await self._apply_control(session, batch.id, batch.user_id, "recover", datetime.now(UTC)):
                        affected.append((batch.id, batch.user_id))
            await session.commit()
            return affected

    async def latest_run_state(self, thread_id: str, *, user_id: str) -> dict | None:
        async with self._sf() as session:
            row = (
                (
                    await session.execute(
                        select(RunRow.status, RunRow.stop_reason).where(RunRow.thread_id == thread_id, RunRow.user_id == user_id, RunRow.operation_kind == "run").order_by(RunRow.created_at.desc(), RunRow.run_id.desc()).limit(1)
                    )
                )
                .mappings()
                .one_or_none()
            )
            return dict(row) if row is not None else None

    async def claim_items(
        self,
        *,
        now: datetime,
        lease_owner: str,
        lease_seconds: int,
        limit: int,
        exclude_item_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """Recover expired attempts, then promote and claim only runnable work."""
        if limit <= 0:
            return []
        claimed: list[dict[str, Any]] = []
        async with self._sf() as session:
            batch_items = select(SubagentBatchItemRow.id).where(SubagentBatchItemRow.batch_id == SubagentBatchRow.id)
            expired_items = batch_items.where(
                SubagentBatchItemRow.status.in_(("leased", "running")),
                SubagentBatchItemRow.lease_expires_at < now,
                SubagentBatchItemRow.id.not_in(exclude_item_ids),
            )
            ready_items = batch_items.where(self._dependencies_ready(), SubagentBatchItemRow.cancel_requested_at.is_(None), _due(now))
            queued_items = ready_items.where(SubagentBatchItemRow.status == "queued", SubagentBatchItemRow.id.not_in(exclude_item_ids))
            pending_items = ready_items.where(SubagentBatchItemRow.status == "pending")
            item_count = select(func.count()).select_from(SubagentBatchItemRow).where(SubagentBatchItemRow.batch_id == SubagentBatchRow.id)
            running_count = item_count.where(SubagentBatchItemRow.status.in_(("leased", "running"))).scalar_subquery()
            live_count = item_count.where(SubagentBatchItemRow.status.in_(ITEM_ACTIVE_STATUSES)).scalar_subquery()
            prerequisite = aliased(SubagentBatchItemRow)
            blocked_items = (
                batch_items.join(SubagentBatchDependencyRow, SubagentBatchDependencyRow.item_id == SubagentBatchItemRow.id)
                .join(prerequisite, prerequisite.id == SubagentBatchDependencyRow.prerequisite_id)
                .where(
                    SubagentBatchItemRow.status.in_(("pending", "queued")),
                    or_(prerequisite.status.in_(("failed", "cancelled")), (prerequisite.status == "succeeded") & prerequisite.stop_reason.is_not(None)),
                )
            )
            # Unknown outcomes and their waiting dependents cannot advance on a
            # timer. Filter before locking parents, so idle batches cost no
            # per-batch reads or locks while other batches continue normally.
            advanceable = or_(
                queued_items.exists() & (running_count < SubagentBatchRow.max_running_items),
                pending_items.exists() & (live_count < SubagentBatchRow.max_live_items),
                blocked_items.exists(),
            )
            eligible = or_(expired_items.exists(), SubagentBatchRow.status.in_(("queued", "running")) & advanceable)
            # Reconcile stopped sources in the existing poll, including paused
            # parents and live leases that otherwise have no runnable work.
            stopped = _source_cancelled()
            if self._item_recovery_cursor is None:
                ready = or_(eligible, stopped)
            else:
                # Only split recovery out of the FIFO scan after a failed write.
                self._item_recovery_cursor = await self._recover_stopped_page(session, BATCH_ACTIVE_STATUSES, self._item_recovery_cursor, now, limit)
                ready = eligible & ~stopped
            candidates = select(SubagentBatchRow, stopped).where(SubagentBatchRow.status.in_(BATCH_ACTIVE_STATUSES), ready).order_by(SubagentBatchRow.created_at, SubagentBatchRow.id)
            batches = None
            if session.get_bind().dialect.name == "postgresql":
                candidates = candidates.limit(1).with_for_update(skip_locked=True)
            else:
                batches = iter(await session.execute(candidates))

            cursor = None
            cancellations = 0
            while len(claimed) < limit:
                if batches is None:
                    # Skip locked parents in PostgreSQL. Advance past each
                    # visited parent, including full or delayed ones, without
                    # locking unvisited parents.
                    stmt = candidates
                    if cursor is not None:
                        stmt = stmt.where(tuple_(SubagentBatchRow.created_at, SubagentBatchRow.id) > cursor)
                    row = (await session.execute(stmt)).first()
                else:
                    row = next(batches, None)
                if row is None:
                    break
                batch, cancelled = row
                cursor = (batch.created_at, batch.id)
                if cancelled:
                    if cancellations < limit:
                        if not await self._recover_stopped_batch(session, batch, now):
                            self._item_recovery_cursor = cursor[1]
                        cancellations += 1
                    if cancellations == limit and batches is None:
                        candidates = candidates.where(~stopped)
                    continue
                runnable_batch = select(SubagentBatchRow.id).where(SubagentBatchRow.id == batch.id, SubagentBatchRow.status.in_(("queued", "running")), ~stopped)

                expired = list(
                    (
                        await session.execute(
                            select(SubagentBatchItemRow)
                            .where(
                                SubagentBatchItemRow.batch_id == batch.id,
                                SubagentBatchItemRow.status.in_(("leased", "running")),
                                SubagentBatchItemRow.lease_expires_at < now,
                                SubagentBatchItemRow.id.not_in(exclude_item_ids),
                            )
                            .with_for_update(skip_locked=True)
                        )
                    ).scalars()
                )
                recovered_expired = False
                for item in expired:
                    values = {"lease_owner": None, "lease_expires_at": None, "updated_at": now}
                    if item.cancel_requested_at is not None:
                        values.update(status="cancelled", completed_at=now)
                    elif batch.recovery_policy == "conservative" and item.dispatch_started_at is not None:
                        # The intent commits before executor admission. A missing
                        # result cannot establish that its tools had no effect,
                        # even if the running-status acknowledgement was lost.
                        values.update(status="outcome_unknown", error="Execution lease expired after dispatch; outcome unknown. Automatic replay is blocked.")
                    elif item.attempt >= batch.max_attempts:
                        values.update(status="failed", error=item.error or "Execution lease expired after the maximum retry count", completed_at=now)
                    else:
                        values.update(status="queued", error="Previous worker lease expired; retrying")
                    recovered = await session.execute(
                        update(SubagentBatchItemRow)
                        .where(
                            SubagentBatchItemRow.id == item.id,
                            SubagentBatchItemRow.status.in_(("leased", "running")),
                            SubagentBatchItemRow.lease_owner == item.lease_owner,
                            SubagentBatchItemRow.lease_expires_at == item.lease_expires_at,
                            SubagentBatchItemRow.dispatch_started_at == item.dispatch_started_at,
                        )
                        .values(**values)
                        .execution_options(synchronize_session=False)
                    )
                    if recovered.rowcount == 1:
                        # A heartbeat may have renewed after SQLite's unlocked
                        # expiry read. Only the unchanged expired claim is ours.
                        await session.refresh(item)
                        recovered_expired = True

                # Propagate expired failures even when the batch is paused.
                blocked = await self._fail_blocked_dependencies(session, batch, now=now)
                if recovered_expired or blocked:
                    await session.refresh(batch)
                    await self._refresh_batch_status(session, batch, now=now)

                # Pausing blocks new work, not recovery of an abandoned attempt.
                # Retryable items remain queued until an explicit resume.
                if batch.status == "paused":
                    continue

                # Delayed retries stay pending. A deadline makes them eligible
                # for promotion, so they share the same window as new work.
                counts = await self._counts(session, batch.id)
                live = sum(counts[status] for status in ITEM_ACTIVE_STATUSES)
                promote_count = max(0, batch.max_live_items - live)
                if promote_count:
                    pending = (
                        select(SubagentBatchItemRow)
                        .where(
                            SubagentBatchItemRow.batch_id == batch.id,
                            SubagentBatchItemRow.status == "pending",
                            _due(now),
                            self._dependencies_ready(),
                        )
                        .order_by(SubagentBatchItemRow.position)
                        .limit(promote_count)
                        .with_for_update(skip_locked=True)
                    )
                    promote = (
                        update(SubagentBatchItemRow)
                        .where(
                            SubagentBatchItemRow.status == "pending",
                            _due(now),
                            self._dependencies_ready(),
                            SubagentBatchItemRow.cancel_requested_at.is_(None),
                        )
                        .values(status="queued", not_before=None, updated_at=now)
                        .execution_options(synchronize_session=False)
                    )
                    if session.get_bind().dialect.name == "sqlite":
                        # SQLite leaves the parent unlocked. Recheck the live
                        # cap at each write in case a peer took a slot.
                        live_count = select(func.count()).where(SubagentBatchItemRow.batch_id == batch.id, SubagentBatchItemRow.status.in_(ITEM_ACTIVE_STATUSES))
                        promotable_batch = runnable_batch.where(live_count.scalar_subquery() < batch.max_live_items)
                        for item in (await session.execute(pending)).scalars():
                            promoted = await session.execute(promote.where(SubagentBatchItemRow.id == item.id, SubagentBatchItemRow.batch_id.in_(promotable_batch)))
                            if promoted.rowcount == 1:
                                await session.refresh(item)
                    else:
                        # PostgreSQL holds the parent lock. Freeze the locked IDs
                        # once so a rescan cannot promote beyond the live window.
                        pending_ids = pending.with_only_columns(SubagentBatchItemRow.id).cte("pending_items")
                        await session.execute(promote.where(SubagentBatchItemRow.id == pending_ids.c.id, SubagentBatchItemRow.batch_id.in_(runnable_batch)))

                counts = await self._counts(session, batch.id)
                batch_available = max(0, batch.max_running_items - counts["leased"] - counts["running"])
                take = min(limit - len(claimed), batch_available)
                if take <= 0:
                    continue
                runnable = list(
                    (
                        await session.execute(
                            select(SubagentBatchItemRow)
                            .where(
                                SubagentBatchItemRow.batch_id == batch.id,
                                SubagentBatchItemRow.status == "queued",
                                self._dependencies_ready(),
                                SubagentBatchItemRow.cancel_requested_at.is_(None),
                                SubagentBatchItemRow.id.not_in(exclude_item_ids),
                                _due(now),
                            )
                            .order_by(SubagentBatchItemRow.position)
                            .limit(take)
                            .with_for_update(skip_locked=True)
                        )
                    ).scalars()
                )
                expires_at = now + timedelta(seconds=lease_seconds)
                leasable_batch = runnable_batch
                if session.get_bind().dialect.name == "sqlite":
                    # SQLite leaves the batch read unlocked. A peer may have
                    # taken a running slot since the count above.
                    running_count = select(func.count()).where(
                        SubagentBatchItemRow.batch_id == batch.id,
                        SubagentBatchItemRow.status.in_(("leased", "running")),
                    )
                    leasable_batch = runnable_batch.where(running_count.scalar_subquery() < batch.max_running_items)
                batch_claimed = False
                for item in runnable:
                    # SQLite's SELECT FOR UPDATE is unlocked: only a successful
                    # conditional write grants this pass ownership of the item.
                    won = await session.execute(
                        update(SubagentBatchItemRow)
                        .where(
                            SubagentBatchItemRow.id == item.id,
                            SubagentBatchItemRow.status == "queued",
                            self._dependencies_ready(),
                            SubagentBatchItemRow.cancel_requested_at.is_(None),
                            SubagentBatchItemRow.batch_id.in_(leasable_batch),
                            _due(now),
                        )
                        .values(
                            status="leased",
                            attempt=SubagentBatchItemRow.attempt + 1,
                            attempt_id=uuid.uuid4().hex,
                            dispatch_started_at=None,
                            lease_owner=lease_owner,
                            lease_expires_at=expires_at,
                            started_at=now,
                            updated_at=now,
                            error=None,
                            not_before=None,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if won.rowcount != 1:
                        continue
                    await session.refresh(item)
                    value = self._item_dict(item)
                    value["prompt"] = item.prompt
                    value["batch"] = self._execution_batch_dict(batch)
                    claimed.append(value)
                    batch_claimed = True
                if batch_claimed:
                    await session.refresh(batch)
                    batch.status = "running"
                    batch.updated_at = now
            await session.commit()
        return claimed

    async def _owned_item_for_update(self, session: AsyncSession, item_id: str, lease_owner: str, *, statuses: tuple[str, ...] = ("leased", "running")) -> tuple[SubagentBatchItemRow | None, SubagentBatchRow | None]:
        # Match claim/control paths' parent-before-item lock order on PostgreSQL.
        batch_id = await session.scalar(select(SubagentBatchItemRow.batch_id).where(SubagentBatchItemRow.id == item_id))
        if batch_id is None:
            return None, None
        batch = await session.get(SubagentBatchRow, batch_id, with_for_update=True)
        item = (
            await session.execute(
                select(SubagentBatchItemRow)
                .where(
                    SubagentBatchItemRow.id == item_id,
                    SubagentBatchItemRow.lease_owner == lease_owner,
                    SubagentBatchItemRow.status.in_(statuses),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        return item, batch

    @staticmethod
    async def _write_owned_item(session: AsyncSession, item_id: str, lease_owner: str, values: dict[str, Any], *, statuses: tuple[str, ...] = ("leased", "running")) -> bool:
        # SQLite ignores FOR UPDATE. Fence at the write itself, not only the
        # earlier SELECT; never flush a dirty ORM snapshot over a newer claim.
        result = await session.execute(
            update(SubagentBatchItemRow)
            .where(
                SubagentBatchItemRow.id == item_id,
                SubagentBatchItemRow.lease_owner == lease_owner,
                SubagentBatchItemRow.status.in_(statuses),
                ~select(SubagentBatchRow.id).where(SubagentBatchRow.id == SubagentBatchItemRow.batch_id, _source_cancelled()).exists(),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def renew_item_lease(self, item_id: str, *, lease_owner: str, lease_seconds: int, now: datetime) -> dict[str, bool]:
        async with self._sf() as session:
            item, batch = await self._owned_item_for_update(session, item_id, lease_owner)
            if item is None or batch is None:
                cancel_requested = batch is not None and (batch.status == "cancelled" or await session.scalar(select(SubagentBatchItemRow.cancel_requested_at).where(SubagentBatchItemRow.id == item_id)) is not None)
                return {"valid": False, "cancel_requested": cancel_requested}
            if item.cancel_requested_at is not None or batch.status == "cancelled":
                return {"valid": False, "cancel_requested": True}
            valid = await self._write_owned_item(session, item_id, lease_owner, {"lease_expires_at": now + timedelta(seconds=lease_seconds), "updated_at": now})
            cancel_requested = False
            if not valid:
                if batch.continuation_status in ("pending", "dispatching"):
                    await self._apply_control(session, batch.id, batch.user_id, "recover", now)
                await session.refresh(item)
                await session.refresh(batch)
                cancel_requested = item.cancel_requested_at is not None or batch.status == "cancelled"
            await session.commit()
            return {"valid": valid, "cancel_requested": cancel_requested}

    async def mark_item_running(self, item_id: str, *, lease_owner: str, now: datetime) -> bool:
        async with self._sf() as session:
            item, _batch = await self._owned_item_for_update(session, item_id, lease_owner, statuses=("leased",))
            if item is None or item.cancel_requested_at is not None:
                return False
            valid = await self._write_owned_item(session, item_id, lease_owner, {"status": "running", "started_at": now, "updated_at": now}, statuses=("leased",))
            await session.commit()
            return valid

    async def mark_item_dispatch_started(self, item_id: str, *, lease_owner: str, now: datetime) -> bool:
        """Commit the one-shot dispatch intent before calling the child executor."""
        async with self._sf() as session:
            # Use the same parent-before-item lock order as recovery and control.
            item, batch = await self._owned_item_for_update(session, item_id, lease_owner, statuses=("leased",))
            if item is None or batch is None:
                return False
            live_parent = select(SubagentBatchRow.id).where(SubagentBatchRow.id == batch.id, SubagentBatchRow.status.in_(BATCH_ACTIVE_STATUSES), ~_source_cancelled())
            result = await session.execute(
                update(SubagentBatchItemRow)
                .where(
                    SubagentBatchItemRow.id == item_id,
                    SubagentBatchItemRow.lease_owner == lease_owner,
                    SubagentBatchItemRow.status == "leased",
                    SubagentBatchItemRow.lease_expires_at >= now,
                    SubagentBatchItemRow.cancel_requested_at.is_(None),
                    SubagentBatchItemRow.dispatch_started_at.is_(None),
                    SubagentBatchItemRow.batch_id.in_(live_parent),
                )
                .values(dispatch_started_at=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return result.rowcount == 1

    async def mark_item_outcome_unknown(
        self,
        item_id: str,
        *,
        lease_owner: str,
        error: str,
        now: datetime,
        token_usage: dict[str, Any] | None = None,
        missing_usage: dict[str, int] | None = None,
        model_name: str | None = None,
    ) -> bool:
        """Quarantine an unconfirmed dispatched attempt without replaying it."""
        async with self._sf() as session:
            item, batch = await self._owned_item_for_update(session, item_id, lease_owner)
            if item is None or batch is None or batch.recovery_policy != "conservative" or item.dispatch_started_at is None:
                return False
            if not await self._write_owned_item(
                session,
                item_id,
                lease_owner,
                {
                    "status": "outcome_unknown",
                    "error": error,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "updated_at": now,
                    "model_name": model_name or item.model_name,
                    "token_usage": _accumulate_token_usage(item.token_usage, token_usage, at=now, model_name=model_name or item.model_name, missing_usage=missing_usage),
                },
            ):
                return False
            await session.refresh(batch)
            await self._refresh_batch_status(session, batch, now=now)
            await session.commit()
            return True

    async def finalize_item(
        self,
        item_id: str,
        *,
        lease_owner: str,
        succeeded: bool,
        result: str | None,
        result_preview: str | None,
        result_truncated: bool,
        error: str | None,
        stop_reason: str | None,
        token_usage: dict[str, Any] | None,
        model_name: str | None,
        completed_at: datetime,
        missing_usage: dict[str, int] | None = None,
        acceptance_verdict: AcceptanceVerdict | None = None,
        result_artifact: dict[str, Any] | None = None,
        provider_unavailable: bool = False,
    ) -> bool:
        async with self._sf() as session:
            item, batch = await self._owned_item_for_update(session, item_id, lease_owner)
            if item is None:
                return False
            cancelled = item.cancel_requested_at is not None or batch is None or batch.status == "cancelled"
            values = {
                "lease_owner": None,
                "lease_expires_at": None,
                "model_name": model_name,
                "stop_reason": stop_reason,
                "token_usage": _accumulate_token_usage(item.token_usage, token_usage, at=completed_at, model_name=model_name, missing_usage=missing_usage),
                "updated_at": completed_at,
                "acceptance_verdict": None,
                "result_artifact": None,
                # A finished attempt is not a provider outage: any backoff the
                # item carried is over, whatever this attempt turned out to be.
                "not_before": None,
                "provider_retries": 0,
            }
            if cancelled:
                values.update(status="cancelled", error="Cancelled by user", completed_at=completed_at)
            elif succeeded:
                values.update(
                    status="succeeded",
                    acceptance_verdict=validate_acceptance_verdict(acceptance_verdict),
                    result=result,
                    result_artifact=result_artifact,
                    result_preview=result_preview,
                    result_truncated=result_truncated,
                    error=None,
                    completed_at=completed_at,
                )
            elif item.attempt < batch.max_attempts and not (batch.recovery_policy == "conservative" and item.dispatch_started_at is not None):
                values.update(status="queued", error=error, started_at=None)
            else:
                values.update(status="failed", error=error, completed_at=completed_at)
            if not await self._write_owned_item(session, item_id, lease_owner, values):
                return False
            if batch is not None:
                # SQLite ignores FOR UPDATE. The item write serializes writers;
                # refresh the parent before reading a peer's committed streak.
                await session.refresh(batch)
                if not cancelled:
                    self._record_provider_unavailability(batch, provider_unavailable=provider_unavailable, succeeded=succeeded)
                await session.flush()
                # A retry can erase a failure before the next poll. A paused batch
                # with a capped result and no expired leases may never get that poll.
                if values["status"] == "failed" or (values["status"] == "succeeded" and stop_reason is not None):
                    await self._fail_blocked_dependencies(session, batch, now=completed_at)
                await self._refresh_batch_status(session, batch, now=completed_at)
            await session.commit()
            return True

    async def requeue_item_after_admission_failure(self, item_id: str, *, lease_owner: str, error: str | None, now: datetime) -> bool:
        """Release unadmitted work without consuming its execution attempt."""
        async with self._sf() as session:
            item, batch = await self._owned_item_for_update(session, item_id, lease_owner)
            if item is None:
                return False
            cancelled = item.cancel_requested_at is not None or batch is None or batch.status == "cancelled"
            values = {"lease_owner": None, "lease_expires_at": None, "updated_at": now}
            if cancelled:
                values.update(status="cancelled", error="Cancelled by user", completed_at=now)
            else:
                values.update(status="queued", attempt=max(0, item.attempt - 1), attempt_id=None, dispatch_started_at=None, started_at=None, error=error)
            if not await self._write_owned_item(session, item_id, lease_owner, values):
                return False
            if batch is not None:
                await session.refresh(batch)
                await self._refresh_batch_status(session, batch, now=now)
            await session.commit()
            return True

    @staticmethod
    def _record_provider_unavailability(batch: SubagentBatchRow, *, provider_unavailable: bool, succeeded: bool) -> None:
        """Count one attempt against the batch's outage streak, or clear it.

        The count and the pause live in one place so both paths that can end an
        attempt record them the same way: ``finalize_item``, and the requeue an
        outage goes through instead, which hands the attempt back. One batch
        therefore keeps one streak whichever path saw the outage.
        """
        spec = dict(batch.execution_spec or {})
        previous_streak = spec.get(_PROVIDER_UNAVAILABLE_STREAK_KEY, 0)
        if not isinstance(previous_streak, int) or isinstance(previous_streak, bool) or previous_streak < 0:
            previous_streak = 0
        provider_streak = previous_streak + 1 if provider_unavailable and not succeeded else 0
        if provider_streak:
            spec[_PROVIDER_UNAVAILABLE_STREAK_KEY] = provider_streak
        else:
            spec.pop(_PROVIDER_UNAVAILABLE_STREAK_KEY, None)
        if provider_streak >= _PROVIDER_UNAVAILABLE_PAUSE_THRESHOLD and batch.status in ("queued", "running"):
            spec[_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY] = _PROVIDER_UNAVAILABLE_PAUSE_REASON
            batch.status = "paused"
        elif batch.status != "paused":
            spec.pop(_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY, None)
        batch.execution_spec = spec

    @staticmethod
    def _clear_provider_outage(batch: SubagentBatchRow) -> None:
        """Drop the streak after an attempt that says the provider is back."""
        spec = dict(batch.execution_spec or {})
        spec.pop(_PROVIDER_UNAVAILABLE_STREAK_KEY, None)
        spec.pop(_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY, None)
        batch.execution_spec = spec

    async def requeue_item_after_provider_outage(
        self,
        item_id: str,
        *,
        lease_owner: str,
        error: str | None,
        now: datetime,
        token_usage: dict[str, Any] | None = None,
        missing_usage: dict[str, int] | None = None,
        model_name: str | None = None,
        pauses_batch: bool = True,
        refund_attempt: bool = True,
    ) -> bool:
        """Release an attempt the shared provider outage ended, and back off.

        A failing provider is not evidence about the item: the same endpoint
        fails for every item in the batch, so retrying immediately only spends
        the remaining attempts against a dead service (#8972). A retry waits in
        ``pending`` until its deadline passes and a live slot is available.

        The wait doubles per consecutive outage. Once
        ``MAX_ITEM_PROVIDER_RETRIES`` consecutive outages land on the same
        item, the provider is not coming back within any useful window and the
        item fails normally, so a batch cannot stay open forever.

        ``token_usage`` is what the attempt spent before the endpoint went away
        — a tool call that ran, then a 502 on the next turn. Returning before
        ``finalize_item`` would otherwise drop it: no other write records it,
        and the usage views would price the batch as if that turn never ran.

        ``pauses_batch`` is separate from the backoff on purpose. A rate limit
        is worth waiting out on this item, but it is not evidence the endpoint
        is down for the batch — the caller passes the same classification it
        uses for its own pause decision, so only a real outage counts here.
        That cuts both ways: a rate limit must not *clear* the streak either.
        Under a mixed outage every 429 would wipe what the preceding 502s
        built, the pause would never fire, and the batch would keep handing
        items to a struggling endpoint. Only an attempt that ends normally —
        one that reaches ``finalize_item`` — says the endpoint recovered.

        ``refund_attempt`` is the third judgement. The admission-refusal path
        this mirrors has no work behind it, so it can hand the attempt back
        freely; here the attempt may already have run tools. When it has, the
        caller passes ``refund_attempt=False`` and the attempt is charged — and
        if that exhausts ``max_attempts`` the item fails, exactly as it would
        have without the outage. Otherwise a side-effecting item would run its
        tools more often than the batch allows.
        """
        async with self._sf() as session:
            item, batch = await self._owned_item_for_update(session, item_id, lease_owner)
            if item is None:
                return False
            cancelled = item.cancel_requested_at is not None or batch is None or batch.status == "cancelled"
            values: dict[str, Any] = {"lease_owner": None, "lease_expires_at": None, "updated_at": now}
            if token_usage or missing_usage:
                values["token_usage"] = _accumulate_token_usage(item.token_usage, token_usage, at=now, model_name=model_name, missing_usage=missing_usage)
            if cancelled:
                values.update(status="cancelled", error="Cancelled by user", completed_at=now, not_before=None, provider_retries=0)
            else:
                retries = (item.provider_retries or 0) + 1
                attempt = max(0, item.attempt - 1) if refund_attempt else item.attempt
                # A batch-less item was already classified as cancelled above,
                # so the guard is only here to keep the read obviously safe.
                spent = not refund_attempt and batch is not None and attempt >= batch.max_attempts
                if retries > MAX_ITEM_PROVIDER_RETRIES or spent:
                    values.update(status="failed", error=error, completed_at=now, not_before=None, provider_retries=retries)
                else:
                    values.update(
                        status="pending",
                        attempt=attempt,
                        attempt_id=None,
                        dispatch_started_at=None,
                        started_at=None,
                        error=error,
                        not_before=now + provider_backoff_delay(retries),
                        provider_retries=retries,
                    )
            if not await self._write_owned_item(session, item_id, lease_owner, values):
                return False
            if batch is not None:
                # A SQLite parent read has no row lock: preserve a concurrent
                # pause before deriving the batch projection under our write lock.
                await session.refresh(batch)
                if not cancelled and pauses_batch:
                    self._record_provider_unavailability(batch, provider_unavailable=True, succeeded=False)
                if values["status"] == "failed":
                    await self._fail_blocked_dependencies(session, batch, now=now)
                await self._refresh_batch_status(session, batch, now=now)
            await session.commit()
            return True

    async def _refresh_batch_status(self, session: AsyncSession, batch: SubagentBatchRow, *, now: datetime) -> None:
        counts = await self._counts(session, batch.id)
        terminal = sum(counts[state] for state in ITEM_TERMINAL_STATUSES)
        spec = batch.execution_spec if isinstance(batch.execution_spec, dict) else {}
        outage_pause = batch.status == "paused" and isinstance(spec.get(_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY), str)
        if terminal >= batch.total_items:
            if batch.status != "cancelled" and not outage_pause:
                batch.status = "failed" if counts["failed"] > 0 and counts["succeeded"] == 0 else "completed"
                batch.completed_at = now
        elif batch.status not in ("paused", "cancelled"):
            batch.status = "running"
        batch.updated_at = now

    async def pause_batch(self, batch_id: str, *, user_id: str) -> dict[str, Any] | None:
        return await self._set_control(batch_id, user_id=user_id, action="pause")

    async def resume_batch(self, batch_id: str, *, user_id: str) -> dict[str, Any] | None:
        return await self._set_control(batch_id, user_id=user_id, action="resume")

    async def approve_preview(self, batch_id: str, *, user_id: str) -> dict[str, Any] | None:
        """Release held items after every sample succeeds, in the control transaction."""
        return await self._set_control(batch_id, user_id=user_id, action="approve_preview")

    async def _approve_preview(self, session: AsyncSession, batch: SubagentBatchRow) -> SubagentBatchRow | None:
        if batch.preview_count is None or batch.status == "cancelled":
            return None
        incarnation = batch.execution_spec.get(THREAD_INCARNATION_CONTEXT_KEY)
        if not incarnation or incarnation != await session.scalar(select(ThreadMetaRow.incarnation).where(ThreadMetaRow.thread_id == batch.thread_id, ThreadMetaRow.user_id == batch.user_id)):
            return None
        if batch.preview_approved_at is not None:
            return batch
        succeeded = await session.scalar(
            select(func.count())
            .select_from(SubagentBatchItemRow)
            .where(
                SubagentBatchItemRow.batch_id == batch.id,
                SubagentBatchItemRow.position < batch.preview_count,
                SubagentBatchItemRow.status == "succeeded",
            )
        )
        if succeeded != batch.preview_count:
            return None
        now = datetime.now(UTC)
        batch.preview_approved_at = batch.updated_at = now
        await session.flush()
        await session.execute(update(SubagentBatchItemRow).where(SubagentBatchItemRow.batch_id == batch.id, SubagentBatchItemRow.status == "held").values(status="pending", updated_at=now).execution_options(synchronize_session=False))
        return batch

    async def cancel_batch(self, batch_id: str, *, user_id: str, linked_only: bool = False) -> dict[str, Any] | None:
        return await self._set_control(batch_id, user_id=user_id, action="cancel_linked" if linked_only else "cancel")

    async def cancel_thread_previews(self, thread_id: str, *, user_id: str) -> None:
        """Cancel preview work before removing the owning thread's metadata."""
        batch = SubagentBatchRow
        async with self._sf() as session, session.begin():
            if session.get_bind().dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            rows = await session.scalars(select(batch).where(batch.thread_id == thread_id, batch.user_id == user_id, batch.preview_count.is_not(None), batch.status.not_in(BATCH_TERMINAL_STATUSES)).order_by(batch.id).with_for_update())
            now = datetime.now(UTC)
            for row in rows:
                await self._cancel_items(session, row, now, reason="Thread deleted")

    async def _cancel_items(self, session: AsyncSession, batch: SubagentBatchRow, now: datetime, *, reason: str) -> None:
        batch.status = "cancelled"
        batch.completed_at = batch.updated_at = now
        unknown = SubagentBatchItemRow.status == "outcome_unknown"
        if batch.recovery_policy == "conservative":
            unknown = or_(unknown, SubagentBatchItemRow.dispatch_started_at.is_not(None))
        await session.execute(
            update(SubagentBatchItemRow)
            .where(SubagentBatchItemRow.batch_id == batch.id, SubagentBatchItemRow.status.not_in(ITEM_TERMINAL_STATUSES))
            .values(
                status="cancelled",
                error=case((unknown, f"{reason}; previous execution outcome remains unknown"), else_=reason),
                cancel_requested_at=now,
                completed_at=now,
                updated_at=now,
                lease_owner=None,
                lease_expires_at=None,
            )
            .execution_options(synchronize_session=False)
        )

    async def _recover_stopped_page(self, session: AsyncSession, statuses: tuple[str, ...], after: str | None, now: datetime, limit: int) -> str | None:
        """Rotate a bounded cleanup budget past failures without delaying runnable work."""
        stmt = select(SubagentBatchRow).where(SubagentBatchRow.status.in_(statuses), _source_cancelled())
        if after is not None:
            # Visit larger IDs first, wrapping to the beginning in the same poll.
            stmt = stmt.order_by(SubagentBatchRow.id <= after)
        rows = (await session.scalars(stmt.order_by(SubagentBatchRow.id).limit(limit).with_for_update(skip_locked=True))).all()
        # A failed savepoint may expire the ORM row.
        last_id = rows[-1].id if rows else None
        failed = False
        for batch in rows:
            if not await self._recover_stopped_batch(session, batch, now):
                failed = True
        return last_id if failed or (after is not None and len(rows) == limit) else None

    async def _recover_stopped_batch(self, session: AsyncSession, batch: SubagentBatchRow, now: datetime) -> bool:
        batch_id = batch.id
        try:
            await self._apply_control(session, batch_id, batch.user_id, "recover", now)
            return True
        except Exception:
            logger.exception("Failed to recover stopped source for batch %s", batch_id)
            return False

    async def _set_control(self, batch_id: str, *, user_id: str, action: str) -> dict[str, Any] | None:
        async with self._sf() as session:
            batch = await self._apply_control(session, batch_id, user_id, action, datetime.now(UTC))
            return await self._with_counts(session, batch) if batch is not None else None

    async def _apply_control(self, session: AsyncSession, batch_id: str, user_id: str, action: str, now: datetime) -> SubagentBatchRow | None:
        # Recovery joins a transaction that already locked the parent. Isolate
        # each cancellation so a failure cannot roll back unrelated claims.
        recovering = action == "recover"
        async with session.begin_nested() if recovering else session.begin():
            if action in ("approve_preview", "cancel") and session.get_bind().dialect.name == "sqlite":
                # SQLite does not lock on SELECT FOR UPDATE. Serialize both
                # sides before reading the parent, so approval sees a prior cancel.
                await session.execute(text("BEGIN IMMEDIATE"))
            batch = await session.get(SubagentBatchRow, batch_id, with_for_update=not recovering)
            if batch is None or batch.user_id != user_id:
                return None
            if action == "approve_preview":
                return await self._approve_preview(session, batch)
            if action == "cancel_linked" and batch.status == "cancelled":
                return batch
            if action in ("cancel_linked", "recover") or (action == "cancel" and batch.continuation_status is not None):
                revoke = update(SubagentBatchRow).where(SubagentBatchRow.id == batch.id, SubagentBatchRow.user_id == user_id)
                if recovering:
                    # SQLite ignores FOR UPDATE. Recheck the source at the write.
                    revoke = revoke.where(_source_cancelled())
                elif action == "cancel_linked":
                    revoke = revoke.where(SubagentBatchRow.continuation_status.in_(("pending", "dispatching")))
                changed = await session.execute(revoke.values(continuation_status="cancelled").execution_options(synchronize_session=False))
                if not changed.rowcount:
                    return None
                await session.refresh(batch)
                await session.execute(
                    update(ExtensionExecutionLeaseRow)
                    .where(ExtensionExecutionLeaseRow.namespace == BATCH_CONTINUATION_NAMESPACE, ExtensionExecutionLeaseRow.resource_id == batch.id)
                    .values(expires_at=0, epoch=ExtensionExecutionLeaseRow.epoch + 1)
                )
            outage_pause = False
            if action == "pause" and batch.status in ("queued", "running"):
                batch.status = "paused"
            elif action == "resume" and batch.status == "paused":
                batch.status = "queued"
                spec = dict(batch.execution_spec or {})
                outage_pause = isinstance(spec.get(_PROVIDER_UNAVAILABLE_PAUSE_REASON_KEY), str)
                # A resume is a statement that the endpoint is expected back:
                # start the streak over instead of re-pausing on the next blip.
                self._clear_provider_outage(batch)
            elif action in ("cancel", "cancel_linked", "recover") and batch.status not in BATCH_TERMINAL_STATUSES:
                await self._cancel_items(session, batch, now, reason="Cancelled by user")
            if action == "resume" and outage_pause:
                counts = await self._counts(session, batch.id)
                terminal = sum(counts[state] for state in ITEM_TERMINAL_STATUSES)
                if terminal >= batch.total_items:
                    await self._refresh_batch_status(session, batch, now=now)
            batch.updated_at = now
            return batch

    async def retry_item(self, batch_id: str, item_id: str, *, user_id: str) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        async with self._sf() as session:
            batch = await session.get(SubagentBatchRow, batch_id, with_for_update=True)
            if batch is None or batch.user_id != user_id:
                return None
            item = await session.get(SubagentBatchItemRow, item_id, with_for_update=True)
            if item is None or item.batch_id != batch_id or item.status != "failed":
                return None
            # SQLite ignores FOR UPDATE. Advance the generation with the reset
            # so a stale read stays stale even if the next attempt fails again.
            generation = item.retry_generation
            changed = await session.execute(
                update(SubagentBatchItemRow)
                .where(
                    SubagentBatchItemRow.id == item_id,
                    SubagentBatchItemRow.batch_id == batch_id,
                    SubagentBatchItemRow.status == "failed",
                    SubagentBatchItemRow.retry_generation == generation,
                )
                .values(
                    status="pending",
                    attempt=0,
                    retry_generation=(generation or 0) + 1,
                    attempt_id=None,
                    dispatch_started_at=None,
                    error=None,
                    result=None,
                    result_artifact=None,
                    result_preview=None,
                    result_truncated=False,
                    acceptance_verdict=None,
                    completed_at=None,
                    cancel_requested_at=None,
                    not_before=None,
                    provider_retries=0,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if changed.rowcount != 1:
                return None
            await session.refresh(item)
            # The write lock now protects the parent cancellation recheck.
            await session.refresh(batch)
            # Cancellation is final; reopening the batch would run work the user
            # stopped. Returning without commit discards the item reset.
            if batch.status == "cancelled":
                return None
            if batch.continuation_status in ("pending", "dispatching"):
                # Match recovery-before-retry. A terminal batch can reopen
                # without its old follow-up. Never release stopped siblings.
                stopped = await session.scalar(select(_source_cancelled()).select_from(SubagentBatchRow).where(SubagentBatchRow.id == batch_id))
                if stopped and batch.status in BATCH_ACTIVE_STATUSES:
                    return None
                batch.continuation_status = "cancelled" if stopped else "pending"
                await session.flush()
                await session.execute(
                    update(ExtensionExecutionLeaseRow)
                    .where(ExtensionExecutionLeaseRow.namespace == BATCH_CONTINUATION_NAMESPACE, ExtensionExecutionLeaseRow.resource_id == batch.id)
                    .values(expires_at=0, epoch=ExtensionExecutionLeaseRow.epoch + 1)
                )
            if batch.status != "paused":
                batch.status = "queued"
                batch.completed_at = None
                batch.updated_at = now
            await session.commit()
            return self._item_dict(item)
