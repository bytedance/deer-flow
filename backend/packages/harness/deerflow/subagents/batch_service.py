from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Coroutine
from concurrent.futures import Future
from datetime import UTC, datetime
from functools import partial
from typing import Any

from langchain_core.runnables.config import var_child_runnable_config
from langgraph.runtime import get_runtime

from deerflow.authz.provider import Principal
from deerflow.community.ragflow.sources import durable_source_artifact
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.extensions import LoadedExtensions, get_loaded_extensions
from deerflow.mcp_scope import THREAD_INCARNATION_CONTEXT_KEY
from deerflow.runtime.user_context import bind_authenticated_user, bind_embedded_user, resolve_runtime_owner, resolve_runtime_user_id
from deerflow.sandbox.exceptions import SandboxAuthorizationError
from deerflow.skills.projection import ThreadSkillViewPin, ThreadSkillViewRevision, pin_thread_skill_view
from deerflow.subagents.batch_acceptance import check_batch_acceptance
from deerflow.subagents.batch_lease import BatchItemLease
from deerflow.subagents.batch_manifest import BatchManifestError, expand_manifest
from deerflow.subagents.batch_runtime import BATCH_SUBMISSION_DIGEST_KEY, BATCH_SUBMISSION_KEY_PREFIX, BatchSubmitRequest, batch_execution_owner
from deerflow.subagents.capacity import SubagentExecutionCapacity
from deerflow.subagents.config import SubagentConfig, resolve_subagent_model_name
from deerflow.subagents.executor import (
    SubagentExecutor,
    SubagentStatus,
    cleanup_background_task,
    force_cleanup_background_task,
    get_background_task_result,
    request_cancel_background_task,
    run_on_isolated_subagent_loop,
)
from deerflow.subagents.provider_failures import PROVIDER_OUTAGE_REASONS
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.file_io import run_file_io

logger = logging.getLogger(__name__)

_BROWSER_EVIDENCE_FIELDS = (
    "id",
    "provider",
    "dataset_id",
    "document_id",
    "chunk_id",
    "dataset_name",
    "document_name",
    "text",
)


def _submission_digest(request: BatchSubmitRequest) -> str:
    """Fingerprint requested work independently of run metadata and service defaults."""
    payload: dict[str, Any] = {
        "title": request.title,
        "subagent_type": request.subagent_type,
    }
    if request.manifest is not None:
        # A checkpoint replays the descriptor, independent of the live file.
        payload["manifest"] = request.manifest.descriptor.model_dump()
    else:
        payload["items"] = [
            {
                "key": item["key"],
                "prompt": item["prompt"],
                "acceptance_criteria": item.get("acceptance_criteria") or [],
                "depends_on": item.get("depends_on") or [],
            }
            for item in request.items
        ]
    payload.update(max_live_items=request.max_live_items, max_running_items=request.max_running_items, continuation=request.continuation)
    # Bind retries to the caller without changing any legacy named digest.
    if request.execution_spec.get("anonymous") is True:
        payload["anonymous"] = True
    digest = hashlib.sha256()
    for chunk in json.JSONEncoder(separators=(",", ":")).iterencode(payload):
        digest.update(chunk.encode("utf-8"))
    return digest.hexdigest()


def _browser_evidence_snapshot(artifact: object) -> dict[str, Any] | None:
    """Project one persisted evidence artifact into the browser contract.

    Durable batch artifacts are already bounded at write time, but this
    projection also protects older or manually repaired rows from exposing
    arbitrary JSON fields such as provider credentials or execution metadata.
    """
    if not isinstance(artifact, dict):
        return None
    payload = artifact.get("knowledge_sources")
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    raw_sources = payload.get("sources")
    if not isinstance(raw_sources, list):
        return None
    sources: list[dict[str, Any]] = []
    read_omissions = max(0, len(raw_sources) - 100)
    for source in raw_sources[:100]:
        if not isinstance(source, dict) or source.get("provider") != "ragflow":
            continue
        if not all(isinstance(source.get(field), str) for field in _BROWSER_EVIDENCE_FIELDS):
            continue
        if any(len(source[field]) > 512 for field in ("dataset_name", "document_name")):
            read_omissions += 1
            continue
        if any(len(source[field]) > 256 for field in ("id", "dataset_id", "document_id", "chunk_id")):
            read_omissions += 1
            continue
        # Keep legacy or manually repaired rows bounded at read time too;
        # write-time limits do not protect this endpoint from old oversized text.
        if len(source["text"]) > 16_000:
            read_omissions += 1
            continue
        record = {field: source[field] for field in _BROWSER_EVIDENCE_FIELDS}
        pages = source.get("pages")
        record["pages"] = sorted({page for page in pages[:100] if isinstance(page, int) and not isinstance(page, bool) and 1 <= page <= 1_000_000}) if isinstance(pages, list) else []
        record["truncated"] = source.get("truncated") is True
        sources.append(record)
    omitted_count = payload.get("omitted_count", 0)
    if not isinstance(omitted_count, int) or isinstance(omitted_count, bool) or omitted_count < 0:
        omitted_count = 0
    return {"version": 1, "sources": sources, "omitted_count": omitted_count + read_omissions}


# Strong references to scheduled registry releases: an event loop keeps only
# weak references to its tasks.
_pending_releases: set[Future[None]] = set()

# Terminal outcomes must not keep durable attempts leased forever when resource
# teardown hangs. The execution supervisor still owns those resources afterwards.
_TERMINAL_CLEANUP_GRACE_SECONDS = 60.0
# The reason stage is shared with the item-level judgement; what makes this one
# stricter is the status code and error code checked below, not the reason set.
_NON_OUTAGE_ERROR_CODES = frozenset(
    {
        "authentication_error",
        "billing_hard_limit_reached",
        "insufficient_quota",
        "invalid_api_key",
        "limit_burst_rate",
        "permission_denied",
        "quota_exceeded",
        "rate_limit_error",
        "rate_limit_exceeded",
    }
)


def _has_provider_unavailable_fallback(result: object) -> bool:
    """Read the framework-owned failure marker from a subagent's last AI message."""
    messages = getattr(result, "ai_messages", None)
    if not isinstance(messages, list):
        return False
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("type") != "ai":
            continue
        metadata = message.get("additional_kwargs")
        if not isinstance(metadata, dict) or metadata.get("deerflow_error_fallback") is not True:
            return False
        if metadata.get("error_reason") not in PROVIDER_OUTAGE_REASONS:
            return False
        status_code = metadata.get("error_status_code")
        if isinstance(status_code, int) and not isinstance(status_code, bool) and status_code in {401, 403, 429}:
            return False
        error_code = metadata.get("error_code")
        if isinstance(error_code, str) and error_code.strip().casefold() in _NON_OUTAGE_ERROR_CODES:
            return False
        return True
    return False


def _missing_usage_by_model(records: list[dict[str, Any]] | None, model_name: str | None) -> dict[str, int]:
    """Keep incomplete prices separate from measured token summaries."""
    missing: Counter[str] = Counter()
    for row in records or ():
        if row.get("usage_missing") == 1 and not row.get("batch_retry"):
            model = row.get("model_name") or row.get("batch_model") or model_name or "unknown"
            missing[str(model)] += 1
    return missing


def _usage(records: list[dict[str, Any]] | None, model_name: str | None = None) -> dict[str, Any] | None:
    """One attempt's usage: totals plus ``by_model`` (records without a
    provider-reported model count for ``model_name``), keeping cache hits so
    the usage views can price each model at its own rate."""
    if not records:
        return None
    counters = ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens")
    by_model: dict[str, dict[str, int]] = {}
    for row in records:
        if not any(row.get(key) for key in counters):
            continue
        bucket = by_model.setdefault(str(row.get("model_name") or model_name or "unknown"), dict.fromkeys(counters, 0))
        for key in counters:
            bucket[key] += int(row.get(key) or 0)
    if not by_model:
        return None
    usage: dict[str, Any] = {key: sum(bucket[key] for bucket in by_model.values()) for key in counters}
    if not usage["cache_read_tokens"]:
        del usage["cache_read_tokens"]
    for bucket in by_model.values():
        if not bucket["cache_read_tokens"]:
            del bucket["cache_read_tokens"]
    usage["by_model"] = by_model
    return usage


async def _release_when_terminal(
    execution_id: str,
    *,
    poll_seconds: float,
    max_wait_seconds: float,
    view_pin: ThreadSkillViewPin | None = None,
) -> None:
    """Remove an abandoned execution's registry entry once it stops.

    Its skill view pin, if any, is released once its teardown ends too. A run
    that ignores cancellation keeps the pin until it expires.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait_seconds
    while (result := get_background_task_result(execution_id)) is not None:
        if result.status.is_terminal:
            cleanup_background_task(execution_id)
            if view_pin is not None:
                await _release_pin_after_teardown(result, view_pin, poll_seconds=poll_seconds, max_wait_seconds=max_wait_seconds)
            return
        if loop.time() >= deadline:
            # Cancellation is cooperative, so a run can ignore it. The worker
            # held the only copy of this id and the lease has moved on.
            logger.warning("Abandoned batch execution %s still %s after %.0fs; removing it from the registry", execution_id, result.status.value, max_wait_seconds)
            force_cleanup_background_task(execution_id)
            return
        await asyncio.sleep(min(poll_seconds, deadline - loop.time()))


async def _release_pin_after_teardown(result: Any, view_pin: ThreadSkillViewPin, *, poll_seconds: float, max_wait_seconds: float) -> None:
    """Release ``view_pin`` once the execution's cleanup fence opens.

    A hard timeout publishes a terminal outcome while stream and sandbox
    teardown still run on the pinned view. Waits on the result itself: the
    deferred registry cleanup removes the entry as the fence opens. Teardown
    that outlasts the wait keeps the pin until it expires.
    """
    execution_done = getattr(result, "execution_done_event", None)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait_seconds
    while execution_done is not None and not execution_done.is_set():
        if loop.time() >= deadline:
            logger.warning("Subagent teardown still running after %.0fs; the skill view pin of %s expires on its own", max_wait_seconds, view_pin.holder)
            return
        await asyncio.sleep(min(poll_seconds, deadline - loop.time()))
    await run_file_io(view_pin.release)


def defer_parent_skill_view_pin_release(execution_id: str, result: object, pin: ThreadSkillViewPin, *, poll_seconds: float, max_wait_seconds: float) -> None:
    """Release a pin on the subagent loop after execution teardown settles."""
    _schedule_release(
        _release_pin_after_teardown(result, pin, poll_seconds=poll_seconds, max_wait_seconds=max_wait_seconds),
        execution_id=execution_id,
    )


def _schedule_release(release: Coroutine[Any, Any, None], *, execution_id: str) -> None:
    try:
        pending = run_on_isolated_subagent_loop(release)
    except Exception:
        release.close()
        logger.warning("Could not schedule cleanup for subagent execution %s", execution_id, exc_info=True)
        return
    _pending_releases.add(pending)
    pending.add_done_callback(_pending_releases.discard)
    pending.add_done_callback(lambda done: _log_release_failure(done, execution_id=execution_id))


def _log_release_failure(pending: Future[None], *, execution_id: str) -> None:
    # Unlike an asyncio task, a concurrent future never reports an exception
    # nobody retrieved, so a failed release would leak its entry silently.
    if pending.cancelled():
        return
    exc = pending.exception()
    if exc is not None:
        logger.error("Deferred cleanup failed for subagent execution %s", execution_id, exc_info=exc)


_TRUSTED = object()


def pin_parent_sandbox_skill_view(
    recorded: object,
    *,
    item_skills: list[str] | None,
    thread_id: str,
    user_id: str,
    app_config: AppConfig,
    owner: str,
    holder: str,
    ttl_seconds: float,
) -> ThreadSkillViewPin | None:
    """Pin the submitting lead's skill view if the item can share it.

    The lead records its view and the projection revision it was published
    as. Items run later, after other lead runs may have rebuilt the thread
    projection, so an item shares the lead's sandbox only while it holds a pin
    on exactly that revision, and only on a provider that keeps showing the
    pinned revision (see ``SandboxProvider.can_preserve_skill_view``).
    ``None`` keeps the item's own isolated view.
    """
    if not isinstance(recorded, dict):
        return None
    skills = recorded.get("skills")
    revision = ThreadSkillViewRevision.from_json(recorded.get("revision"))
    if revision is None or not isinstance(skills, list) or not all(isinstance(name, str) for name in skills):
        return None
    if item_skills is None:
        # Without its own list a subagent is restricted only by skill
        # authorization; otherwise it shares the sandbox without a view check.
        if not getattr(getattr(app_config, "authorization", None), "enabled", False):
            return None
    elif not set(skills) <= set(item_skills):
        return None  # the item's view cannot match the lead's
    from deerflow.sandbox.sandbox_provider import get_sandbox_provider
    from deerflow.skills.storage import get_or_new_user_skill_storage

    try:
        provider = get_sandbox_provider()
        if not provider.supports_skill_view_pinning:
            return None
        storage = get_or_new_user_skill_storage(user_id, app_config=app_config)
        return pin_thread_skill_view(
            storage,
            thread_id,
            revision,
            skills=tuple(skills),
            owner=owner,
            holder=holder,
            ttl_seconds=ttl_seconds,
            preserves=lambda view_signature: provider.can_preserve_skill_view(thread_id, user_id=user_id, view_signature=view_signature),
            app_config=app_config,
        )
    except Exception:
        logger.warning("Could not pin the lead's skill view of thread %s; the batch item keeps its own view", thread_id, exc_info=True)
        return None


def _lifecycle_poll_seconds(config: SubagentBatchesConfig) -> float:
    # The poll interval may exceed the lease (60 s vs 10 s), so lifecycle
    # waits poll at least three times per lease period.
    return min(config.poll_interval_seconds, max(1.0, config.lease_seconds / 3))


def _pin_refresh_seconds(lease_seconds: float) -> float:
    # Like the lease heartbeat; the pin's TTL is two lease periods.
    return max(1.0, lease_seconds / 3)


async def _keep_view_pin(pin: ThreadSkillViewPin, *, every: float, on_lost: Callable[[], None]) -> None:
    """Refresh the pin every ``every`` seconds; call ``on_lost`` once it is lost.

    A task of its own, so a slow status poll never lets the pin lapse. It
    refreshes on the file pool, not on the assembly pool that MCP discovery
    can starve.
    """
    while True:
        await asyncio.sleep(every)
        try:
            kept = await run_file_io(pin.refresh)
        except Exception:
            logger.warning("Could not refresh a skill view pin of %s", pin.holder, exc_info=True)
            kept = pin.is_live()
        if not kept:
            on_lost()
            return


def _stop_pin_heartbeat(heartbeat: asyncio.Future[None] | None) -> None:
    # No need to wait: a refresh still running on the file pool never
    # rewrites a pin once it is released (ThreadSkillViewPin.release).
    if heartbeat is not None:
        heartbeat.cancel()


async def _release_view_pin(pin: ThreadSkillViewPin) -> None:
    # Shielded: an item cancelled at shutdown still drops its pin promptly;
    # a pin that is never released expires on its own.
    await asyncio.shield(run_file_io(pin.release))


_abandoned_pin_releases: set[asyncio.Future[None]] = set()


def _release_pin_in_background(pin: ThreadSkillViewPin) -> None:
    release = asyncio.ensure_future(run_file_io(pin.release))
    _abandoned_pin_releases.add(release)
    release.add_done_callback(_abandoned_pin_releases.discard)


def _release_abandoned_pin(pinning: asyncio.Future[ThreadSkillViewPin | None]) -> None:
    # The worker was cancelled while the pin was being taken; drop the pin
    # nobody will use once it exists.
    if pinning.cancelled() or pinning.exception() is not None or (pin := pinning.result()) is None:
        return
    _release_pin_in_background(pin)


async def _pin_for_item(**kwargs: Any) -> ThreadSkillViewPin | None:
    """Pin the lead's view on the assembly pool; a cancelled caller never leaks the pin."""
    pinning = asyncio.ensure_future(run_assembly(pin_parent_sandbox_skill_view, **kwargs))
    try:
        return await asyncio.shield(pinning)
    except asyncio.CancelledError:
        pinning.add_done_callback(_release_abandoned_pin)
        raise


class SubagentBatchService:
    """Lease, execute, and recover durable native-subagent batch items."""

    # cancel_batch enforces runs:cancel for follow-ups with the caller's authority.
    accepts_continuation_authority = True
    accepts_manifest = True

    def __init__(
        self,
        *,
        repository,
        config: SubagentBatchesConfig,
        runtime_config: SubagentRuntimeConfig,
        app_config: AppConfig | None = None,
        execution_capacity: SubagentExecutionCapacity | None = None,
        extensions: LoadedExtensions | None = None,
        prepare_continuation=None,
        dispatch_continuation=None,
        cancel_continuation=None,
        resolve_principal: Callable[[dict[str, Any]], Awaitable[Principal]] | None = None,
    ) -> None:
        self._repository = repository
        self._config = config
        self._runtime_config = runtime_config
        self._app_config = app_config
        self._execution_capacity = execution_capacity
        # One worker owns one generation, including recovered durable items.
        # Never persist this Python object in the serializable execution_spec.
        self._extensions = extensions if extensions is not None else get_loaded_extensions()
        self._lease_owner = f"{socket.gethostname()}:{uuid.uuid4().hex}"
        self._stop = asyncio.Event()
        self._poller: asyncio.Task[None] | None = None
        self._stopping = False
        self._stop_drains = 0
        self._stop_epoch = 0
        self._stop_cleanup_task: asyncio.Task[None] | None = None
        self._stop_cancelled_execution_ids: set[str] = set()
        self._stop_active_passes: list[asyncio.Event] = []
        self._active_passes: set[asyncio.Event] = set()
        self._executions: dict[str, asyncio.Task[None]] = {}
        self._unstarted_claims: set[tuple[str, str]] = set()
        self._execution_ids: dict[str, str] = {}
        self._item_batches: dict[str, str] = {}
        self._prepare_continuation = prepare_continuation
        self._dispatch_continuation = dispatch_continuation
        self._cancel_continuation = cancel_continuation
        self._resolve_principal = resolve_principal
        self._continuations: dict[str, asyncio.Task] = {}

    async def start(self) -> None:
        if self._stopping:
            raise RuntimeError("cannot start subagent batch poller before stop completes")
        cleanup_task = getattr(self, "_stop_cleanup_task", None)
        if cleanup_task is not None:
            cleanup_task.result()
            self._stop_cleanup_task = None
        if self._poller is not None:
            return
        self._stop.clear()
        self._poller = asyncio.create_task(self._run(), name="subagent-batch-poller")

    async def stop(self) -> None:
        cleanup_task = getattr(self, "_stop_cleanup_task", None)
        if cleanup_task is None:
            # Fence start() before taking the owned-work snapshot. All stop
            # callers then join this one cleanup generation instead of issuing
            # competing cancellations and clearing one another's state.
            self._stopping = True
            self._stop.set()
            self._stop_epoch = getattr(self, "_stop_epoch", 0) + 1
            poller = self._poller

            # Issue every owned-work cancellation before the first await. The
            # Gateway wraps this stop hook in a deadline; if poller teardown is
            # slow, cancellation of this caller must not prevent native/item
            # cancellation from being requested.
            execution_ids = list(self._execution_ids.values())
            self._stop_cancelled_execution_ids = set(execution_ids)
            for execution_id in execution_ids:
                request_cancel_background_task(execution_id)
            tasks = [*self._executions.values(), *getattr(self, "_continuations", {}).values()]
            self._stop_active_passes = list(getattr(self, "_active_passes", ()))

            if poller is not None:
                poller.cancel()
            for task in tasks:
                task.cancel()

            self._stop_drains = 1
            cleanup_task = asyncio.create_task(
                self._drain_stop(poller, tasks),
                name="subagent-batch-stop-cleanup",
            )
            self._stop_cleanup_task = cleanup_task

        await asyncio.shield(cleanup_task)

    async def _drain_stop(
        self,
        poller: asyncio.Task[None] | None,
        tasks: list[asyncio.Task[None]],
    ) -> None:
        # A task cancelled before its first turn never reaches _execute_item's
        # cleanup. Return those claims before waiting for slower shutdown work.
        unstarted, self._unstarted_claims = self._unstarted_claims, set()
        await self._release_unstarted_claims(unstarted)
        if poller is not None:
            await asyncio.gather(poller, return_exceptions=True)
        drained_passes: set[asyncio.Event] = set()
        pending_passes: list[asyncio.Event] = list(getattr(self, "_stop_active_passes", ()))
        while True:
            for pass_done in list(getattr(self, "_active_passes", ())):
                if pass_done not in drained_passes and pass_done not in pending_passes:
                    pending_passes.append(pass_done)
            if not pending_passes:
                break
            batch_passes, pending_passes = pending_passes, []
            drained_passes.update(batch_passes)
            await asyncio.gather(*(pass_done.wait() for pass_done in batch_passes))
        cancelled_execution_ids = getattr(self, "_stop_cancelled_execution_ids", None)
        if cancelled_execution_ids is None:
            cancelled_execution_ids = set()
        cancelled_tasks: set[asyncio.Task[Any]] = set(tasks)
        gathered: set[asyncio.Task[Any]] = set()
        pending: list[asyncio.Task[Any]] = list(tasks)
        while True:
            continuations = getattr(self, "_continuations", {})
            for execution_id in list(self._execution_ids.values()):
                if execution_id not in cancelled_execution_ids:
                    cancelled_execution_ids.add(execution_id)
                    request_cancel_background_task(execution_id)
            for task in (*self._executions.values(), *continuations.values()):
                if task not in cancelled_tasks:
                    cancelled_tasks.add(task)
                    if not task.done():
                        task.cancel()
                if task not in gathered and task not in pending:
                    pending.append(task)
            if not pending:
                break
            batch, pending = pending, []
            gathered.update(batch)
            await asyncio.gather(*batch, return_exceptions=True)
        self._executions.clear()
        self._execution_ids.clear()
        self._item_batches.clear()
        getattr(self, "_continuations", {}).clear()
        self._stop_cancelled_execution_ids = set()
        self._stop_active_passes = []
        if self._poller is poller:
            self._poller = None
        self._stop_drains = 0
        self._stopping = False

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_once(now=datetime.now(UTC))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Subagent batch scheduler pass failed")
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=self._config.poll_interval_seconds,
                )
            except TimeoutError:
                pass

    async def run_once(self, *, now: datetime) -> None:
        # Only the catalog selector may follow a matching named item.
        try:
            runtime = get_runtime()
        except (RuntimeError, KeyError):
            # Standalone workers and plain runnables may have no graph runtime.
            runtime = None
        catalog_owner = resolve_runtime_owner(runtime)
        # A host may poll from inside an unrelated graph. Detach its server
        # identity, callbacks and checkpoint before any child task is created.
        token = var_child_runnable_config.set({})
        try:
            with bind_authenticated_user(None):
                await self._poll_once(now=now, catalog_owner=catalog_owner)
        finally:
            var_child_runnable_config.reset(token)

    async def _poll_once(self, *, now: datetime, catalog_owner: str | None) -> None:
        if self._stopping or self._stop.is_set():
            return
        pass_epoch = getattr(self, "_stop_epoch", 0)
        active_passes = getattr(self, "_active_passes", None)
        pass_done: asyncio.Event | None = None
        if active_passes is not None:
            pass_done = asyncio.Event()
            active_passes.add(pass_done)
        try:
            if self._dispatch_continuation is not None:
                owner = f"{self._lease_owner[:80]}:{uuid.uuid4().hex}"
                batches, continuation_cancelled = await self._await_claim(
                    self._repository.claim_continuations(
                        now=now,
                        lease_owner=owner,
                        lease_seconds=self._config.lease_seconds,
                        exclude_batch_ids=tuple(self._continuations),
                    ),
                    name="subagent-batch-claim-continuations",
                )
                if continuation_cancelled is not None or self._stopping or self._stop.is_set() or getattr(self, "_stop_epoch", 0) != pass_epoch:
                    await self._release_unstarted_continuations(batches, lease_owner=owner)
                    if continuation_cancelled is not None:
                        raise continuation_cancelled
                    return
                for batch in batches:
                    batch_id = batch["id"]
                    if batch_id in self._continuations:
                        continue
                    # A follow-up resolves its own principal from the batch.
                    # Clear both implicit repository and SDK storage ownership
                    # before asyncio copies the context into the child task.
                    with bind_embedded_user(None, None, None):
                        task = asyncio.create_task(self._continue_batch(batch, owner), name=f"subagent-batch-followup-{batch_id}")
                    self._continuations[batch_id] = task
                    task.add_done_callback(lambda done, key=batch_id: self._continuations.pop(key, None) if self._continuations.get(key) is done else None)
            if self._stopping or self._stop.is_set() or getattr(self, "_stop_epoch", 0) != pass_epoch:
                return
            available = max(0, self._runtime_config.max_running - len(self._executions))
            if available <= 0:
                return
            # A process identity is not a fence for a later claim by that process.
            claim_owner = f"{self._lease_owner[:80]}:{uuid.uuid4().hex}"
            items, claim_cancelled = await self._await_claim(
                self._repository.claim_items(
                    now=now,
                    lease_owner=claim_owner,
                    lease_seconds=self._config.lease_seconds,
                    limit=available,
                    exclude_item_ids=tuple(self._executions),
                ),
                name="subagent-batch-claim-items",
            )
            if claim_cancelled is not None or self._stopping or self._stop.is_set() or getattr(self, "_stop_epoch", 0) != pass_epoch:
                await self._release_unstarted_claims([(item["id"], claim_owner) for item in items if item.get("id")])
                if claim_cancelled is not None:
                    raise claim_cancelled
                return
            for item in items:
                item_id = item["id"]
                if item_id in self._executions:
                    continue
                # Register before create_task, which can start the coroutine eagerly.
                self._unstarted_claims.add((item_id, claim_owner))
                task = asyncio.create_task(
                    self._execute_item(item, lease_owner=claim_owner, catalog_owner=catalog_owner),
                    name=f"subagent-batch-item-{item_id}",
                )
                self._executions[item_id] = task
                task.add_done_callback(lambda done, current_id=item_id: self._executions.pop(current_id, None) if self._executions.get(current_id) is done else None)
        finally:
            if pass_done is not None and active_passes is not None:
                active_passes.discard(pass_done)
                pass_done.set()

    async def _await_claim(
        self,
        coro: Coroutine[Any, Any, list[dict[str, Any]]],
        *,
        name: str,
    ) -> tuple[list[dict[str, Any]], asyncio.CancelledError | None]:
        """Let an in-flight durable claim finish so shutdown can release committed leases."""
        claim_task = asyncio.create_task(coro, name=name)
        cancellation: asyncio.CancelledError | None = None
        while not claim_task.done():
            try:
                await asyncio.wait({claim_task})
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
        try:
            claimed = claim_task.result()
        except Exception:
            if cancellation is not None:
                logger.warning("In-flight %s failed during shutdown", name, exc_info=True)
                raise cancellation from None
            raise
        return claimed, cancellation

    async def _drain_unstarted_release(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        name: str,
        failure_message: str,
        target_id: str,
    ) -> asyncio.CancelledError | None:
        release_task = asyncio.create_task(coro, name=name)
        cancellation: asyncio.CancelledError | None = None
        while not release_task.done():
            try:
                await asyncio.wait({release_task})
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
        if not release_task.cancelled():
            try:
                release_task.result()
            except Exception:
                logger.warning(failure_message, target_id, exc_info=True)
        return cancellation

    async def _release_unstarted_claims(self, claims: Collection[tuple[str, str]]) -> None:
        requeue = getattr(self._repository, "requeue_item_after_admission_failure", None)
        if not callable(requeue) or not claims:
            return
        released_at = datetime.now(UTC)
        cancellation: asyncio.CancelledError | None = None
        for item_id, lease_owner in claims:
            deferred = await self._drain_unstarted_release(
                requeue(item_id, lease_owner=lease_owner, error=None, now=released_at),
                name=f"subagent-batch-requeue-{item_id}",
                failure_message="Failed to release unstarted batch claim on shutdown (item_id=%s)",
                target_id=item_id,
            )
            if cancellation is None and deferred is not None:
                cancellation = deferred
        if cancellation is not None:
            raise cancellation

    async def _release_unstarted_continuations(self, batches: list[dict[str, Any]], *, lease_owner: str) -> None:
        finish = getattr(self._repository, "finish_continuation", None)
        if not callable(finish) or not batches:
            return
        cancellation: asyncio.CancelledError | None = None
        for batch in batches:
            batch_id = batch.get("id")
            if not batch_id:
                continue
            deferred = await self._drain_unstarted_release(
                finish(batch_id, lease_owner=lease_owner, status="pending"),
                name=f"subagent-batch-release-followup-{batch_id}",
                failure_message="Failed to release unstarted batch continuation on shutdown (batch_id=%s)",
                target_id=batch_id,
            )
            if cancellation is None and deferred is not None:
                cancellation = deferred
        if cancellation is not None:
            raise cancellation

    @property
    def max_items_per_batch(self) -> int:
        """The configured item limit; batch_task checks a template's count against it before building items."""
        return self._config.max_items_per_batch

    async def has_submission(self, *, user_id: str, thread_id: str, submission_key: str) -> bool:
        """Whether a batch already exists for this submission key; ``submit`` still verifies its digest."""
        has_submission = getattr(self._repository, "has_submission", None)
        if not callable(has_submission):
            return False
        return await has_submission(user_id=user_id, thread_id=thread_id, submission_key=submission_key)

    async def _capture_continuation(self, request: BatchSubmitRequest) -> dict[str, Any] | None:
        if not request.continuation:
            return None
        if self._prepare_continuation is None or self._dispatch_continuation is None:
            raise ValueError("Automatic follow-up requires an authorized Gateway runtime")
        return await self._prepare_continuation(request)

    async def submit(self, request: BatchSubmitRequest) -> dict[str, Any]:
        owner = batch_execution_owner(request.user_id, request.execution_spec)
        if owner is None and (self._resolve_principal is not None or request.continuation):
            raise ValueError("Account verification and automatic follow-up require a named batch owner")
        manifest = request.manifest
        dispatch_scoped = request.submission_key.startswith(BATCH_SUBMISSION_KEY_PREFIX)
        find_submission = getattr(self._repository, "find_submission", None)
        if manifest is not None and (request.items or not dispatch_scoped or not callable(find_submission)):
            raise ValueError("Batch manifests require a dispatch-scoped submission with no listed items and replay support.")

        continuation = await self._capture_continuation(request) if manifest is None else None
        execution_spec = request.execution_spec
        lookup_submission = None
        if dispatch_scoped:
            digest = await run_assembly(_submission_digest, request)
            # The existing execution snapshot carries the fingerprint through SDK adapters.
            execution_spec = {**execution_spec, BATCH_SUBMISSION_DIGEST_KEY: digest}
            if callable(find_submission):
                lookup_submission = partial(find_submission, user_id=request.user_id, thread_id=request.thread_id, submission_key=request.submission_key, digest=digest)
                if (existing := await lookup_submission()) is not None:
                    return existing

        items = request.items
        if manifest is None and not 1 <= len(items) <= self._config.max_items_per_batch:
            raise ValueError(f"Batch item count must be between 1 and {self._config.max_items_per_batch}")
        # `or` would read an explicit 0 as "unset", substitute the configured
        # default, and hide the caller's value from the range guards below --
        # a negative already fails there, so 0 was the asymmetric case.
        max_live = self._config.default_max_live_items if request.max_live_items is None else request.max_live_items
        max_running = self._config.default_max_running_items if request.max_running_items is None else request.max_running_items
        if not 1 <= max_live <= self._config.max_live_items_per_batch:
            raise ValueError(f"max_live_items must be between 1 and {self._config.max_live_items_per_batch}")
        if not 1 <= max_running <= self._config.max_running_items_per_batch:
            raise ValueError(f"max_running_items must be between 1 and {self._config.max_running_items_per_batch}")
        if max_running > max_live:
            raise ValueError("max_running_items must not exceed max_live_items")
        if manifest is not None:
            continuation = await self._capture_continuation(request)
            try:
                data = await manifest.read()
                items = await run_assembly(expand_manifest, manifest.descriptor, data, max_items=self._config.max_items_per_batch)
            except BatchManifestError:
                # A peer may have committed while this read or validation failed.
                if lookup_submission is not None and (existing := await lookup_submission()) is not None:
                    return existing
                raise
        return await self._repository.create_batch(
            batch_id=f"subagent-batch-{uuid.uuid4().hex}",
            user_id=request.user_id,
            thread_id=request.thread_id,
            run_id=request.run_id,
            tool_call_id=request.tool_call_id,
            submission_key=request.submission_key,
            title=request.title,
            subagent_type=request.subagent_type,
            items=items,
            max_live_items=max_live,
            max_running_items=max_running,
            max_attempts=self._config.max_attempts,
            recovery_policy=self._config.recovery_policy,
            execution_spec=execution_spec,
            **({"continuation": continuation} if continuation is not None else {}),
        )

    async def _continue_batch(self, batch, owner):
        try:
            outcome = await self._dispatch_continuation(batch)
            if outcome and outcome.get("status") == "waiting":
                # A question can stay open for hours: keep the claim until its
                # lease expires instead of rereading the conversation every poll.
                return
            status = outcome.get("status", "dispatched") if outcome else "pending"
            run_id = outcome.get("run_id") if outcome else None
            saved = await self._repository.finish_continuation(batch["id"], lease_owner=owner, status=status, run_id=run_id)
            if not saved and run_id and self._cancel_continuation is not None:
                current = await self._repository.get_batch(batch["id"], user_id=batch["user_id"])
                if current is None or current.get("continuation_status") in ("cancelled", "suppressed"):
                    await self._cancel_continuation(batch["id"], batch["user_id"])
        except asyncio.CancelledError:
            raise
        except Exception:
            # The lease will expire. Re-admission uses the same immutable key,
            # so an unknown launch outcome never creates a second follow-up.
            logger.warning("Batch follow-up remains unconfirmed: %s", batch["id"], exc_info=True)

    async def get_batch(
        self,
        *,
        batch_id: str,
        user_id: str,
    ) -> dict[str, Any] | None:
        return await self._repository.get_batch(batch_id, user_id=user_id)

    async def read_batch_item(self, *, batch_id: str, user_id: str, thread_id: str, position: int) -> dict[str, Any] | None:
        """Read one current-thread result; never expose worker execution context."""
        if position < 0:
            return None
        batch = await self._repository.get_batch(batch_id, user_id=user_id)
        if batch is None or batch["thread_id"] != thread_id:
            return None
        items = await self._repository.list_items(batch_id, user_id=user_id, offset=position, limit=1, include_result=True)
        # ``list_items(offset=position)`` only lands on ``position`` while item
        # rows are dense; after any retention gap it returns the next surviving
        # row. Serving it would attribute one item's report to another item key
        # (``next_position`` advances from the wrong base too). Verify the row's
        # position, same as the browser projection below.
        if not items or items[0].get("position") != position:
            return None
        fields = ("id", "item_key", "position", "status", "attempt", "result", "result_truncated", "error", "stop_reason", "acceptance_criteria", "acceptance_verdict")
        return {key: items[0].get(key) for key in fields}

    async def read_browser_batch_item(
        self,
        *,
        batch_id: str,
        user_id: str,
        thread_id: str,
        position: int,
    ) -> dict[str, Any] | None:
        """Read a fixed, owner-scoped projection for browser result review.

        This path intentionally reads the stored report and evidence snapshot
        only. It never invokes a provider, exposes the original prompt or
        execution specification, or depends on the batch worker being alive.
        """
        if position < 0:
            return None
        batch = await self._repository.get_batch(batch_id, user_id=user_id)
        if batch is None or batch["thread_id"] != thread_id:
            return None
        items = await self._repository.list_items(
            batch_id,
            user_id=user_id,
            offset=position,
            limit=1,
            include_result=True,
        )
        if not items or items[0].get("position") != position:
            return None
        item = items[0]
        return {
            "id": item.get("id"),
            "item_key": item.get("item_key"),
            "position": item.get("position"),
            "status": item.get("status"),
            "attempt": item.get("attempt"),
            "attempt_id": item.get("attempt_id"),
            "dispatch_started_at": item.get("dispatch_started_at"),
            "model_name": item.get("model_name"),
            "report": item.get("result"),
            "report_truncated": item.get("result_truncated") is True,
            "error": item.get("error"),
            "stop_reason": item.get("stop_reason"),
            "acceptance_criteria": item.get("acceptance_criteria"),
            "acceptance_verdict": item.get("acceptance_verdict"),
            "evidence": _browser_evidence_snapshot(item.get("result_artifact")),
            "started_at": item.get("started_at"),
            "completed_at": item.get("completed_at"),
            "updated_at": item.get("updated_at"),
        }

    async def cancel_batch(
        self,
        *,
        batch_id: str,
        user_id: str,
        continuation_authority: Any = _TRUSTED,
        linked_only: bool = False,
    ) -> dict[str, Any] | None:
        if continuation_authority is not _TRUSTED:
            current = await self._repository.get_batch(batch_id, user_id=user_id)
            if current is None:
                return None
            if current.get("continuation_status") is not None:
                if self._cancel_continuation is None:
                    raise ValueError("Automatic follow-up requires an authorized Gateway runtime")
                await self._cancel_continuation(
                    batch_id,
                    user_id,
                    thread_id=current["thread_id"],
                    authority=continuation_authority,
                    authorize_only=True,
                )
        if linked_only:
            batch = await self._repository.cancel_batch(batch_id, user_id=user_id, linked_only=True)
        else:
            batch = await self._repository.cancel_batch(batch_id, user_id=user_id)
        if batch is None:
            return None
        for item_id, execution_id in list(self._execution_ids.items()):
            if batch["status"] == "cancelled" and self._item_batches.get(item_id) == batch_id:
                request_cancel_background_task(execution_id)
        if batch.get("continuation_status") == "cancelled" and self._cancel_continuation is not None:
            await self._cancel_continuation(batch_id, user_id)
        # Normal ids are not prefixed; the renew loop observes the durable
        # cancellation within lease_seconds/3. Keeping cancellation durable is
        # what lets another worker own the HTTP control request safely.
        return batch

    async def _execute_item(self, item: dict[str, Any], *, lease_owner: str, catalog_owner: str | None = None) -> None:
        self._unstarted_claims.discard((item["id"], lease_owner))
        entered = False
        try:
            async with BatchItemLease(self._repository, item_id=item["id"], owner=lease_owner, seconds=self._config.lease_seconds) as lease:
                entered = True
                if lease.valid:
                    await self._execute_leased_item(item, lease, catalog_owner)
        except asyncio.CancelledError:
            if not entered:
                await self._release_unstarted_claims([(item["id"], lease_owner)])
            raise

    def _bind_principal_resolver(self, batch: dict[str, Any]) -> Callable[[], Awaitable[Principal]] | None:
        if self._resolve_principal is None:
            return None

        async def resolve() -> Principal:
            principal = await self._resolve_principal(batch)
            if not isinstance(principal, Principal) or principal.user_id != batch["user_id"]:
                raise PermissionError("Batch principal does not match its owner")
            return principal

        return self._on_owner_loop(resolve)

    @staticmethod
    def _on_owner_loop[T](resolve: Callable[[], Coroutine[Any, Any, T]]) -> Callable[[], Awaitable[T]]:
        owner_loop = asyncio.get_running_loop()

        async def resolve_on_owner_loop() -> T:
            # Native executors use a separate loop; the host's async database
            # pool must stay on the Gateway loop, including after capacity waits.
            if asyncio.get_running_loop() is owner_loop:
                return await resolve()
            coro = resolve()
            try:
                pending = asyncio.run_coroutine_threadsafe(coro, owner_loop)
            except BaseException:
                coro.close()
                raise
            return await asyncio.wrap_future(pending)

        return resolve_on_owner_loop

    async def _execute_leased_item(self, item: dict[str, Any], lease: BatchItemLease, catalog_owner: str | None = None) -> None:
        # Preserve the graphless worker's fallback for an unrelated poller.
        # Anonymous execution skips personal discovery even in the default bucket.
        personal_owner = catalog_owner if catalog_owner == item["batch"]["user_id"] else resolve_runtime_user_id(None)
        with bind_embedded_user(None, item["batch"]["user_id"], None):
            await self._run_leased_item(item, lease, personal_owner)

    async def _run_leased_item(self, item: dict[str, Any], lease: BatchItemLease, personal_owner: str) -> None:
        item_id = item["id"]
        execution_id: str | None = None
        conservative = item["batch"].get("recovery_policy") == "conservative"
        dispatch_attempted = False
        view_pin: ThreadSkillViewPin | None = None
        pin_heartbeat: asyncio.Future[None] | None = None
        result = None
        effective_model: str | None = None
        try:
            batch = item["batch"]
            self._item_batches[item_id] = batch["id"]
            spec = batch["execution_spec"]
            owner = batch_execution_owner(batch["user_id"], spec)
            # A different worker may claim the item after submission or restart.
            if owner is None and self._resolve_principal is not None:
                raise PermissionError("Batch requires a named execution owner")
            principal_resolver = self._bind_principal_resolver(batch)
            principal = await principal_resolver() if principal_resolver is not None else None
            config_data = spec["subagent_config"]
            if "prompt_overlay" in config_data:
                from deerflow.config.prompt_overlay import PromptOverlay

                config_data = {**config_data, "prompt_overlay": PromptOverlay.model_validate(config_data["prompt_overlay"])}
            config = SubagentConfig(**config_data)
            app_config = self._app_config or await run_assembly(get_app_config)
            from deerflow.tools import get_available_tools

            effective_model = resolve_subagent_model_name(
                config,
                spec.get("parent_model"),
                app_config=app_config,
            )
            # Assemble off-loop: tool assembly may block on MCP cache
            # initialization, which must not stall the calling event loop (issue #5172).
            tools = await run_assembly(
                get_available_tools,
                groups=spec.get("tool_groups"),
                mcp_plugins=spec.get("mcp_plugins"),
                model_name=effective_model,
                subagent_enabled=False,
                include_upload_tool=False,
                app_config=app_config,
                extensions=self._extensions,
                mcp_user_id=owner,
                # Only named batches retain the worker's legacy personal catalog.
                personal_mcp_user_id=personal_owner if owner is not None else None,
            )
            # The last awaited assembly step, so the lease check below covers
            # it: pin the lead's sandbox skill view for this item, if the
            # thread still shows the revision the lead submitted with.
            view_pin = await _pin_for_item(
                recorded=spec.get("parent_sandbox_skill_view"),
                item_skills=config.skills,
                thread_id=batch["thread_id"],
                user_id=batch["user_id"],
                app_config=app_config,
                owner=f"{item_id}:{lease.owner}",
                holder=f"batch {batch['id']}",
                # Two lease periods, refreshed every third of one: a slow
                # refresh or clock skew between workers must not let it lapse.
                ttl_seconds=2 * self._config.lease_seconds,
            )
            # Revalidate durable state before launching: cancel_batch may have
            # terminalized this item (or its lease may have been lost) while
            # assembly blocked in the worker thread — the poll loop's checks
            # only start after execute_async(), so launching without this
            # check would run work the user already cancelled. Conservative
            # dispatch also fences ownership when it records intent below.
            if not await lease.renew():
                logger.info(
                    "Durable batch item %s cancelled or lease lost during tool assembly; skipping launch",
                    item_id,
                )
                return
            if self._stopping or self._stop.is_set():
                raise asyncio.CancelledError
            if conservative:
                # Record intent before selecting the executor's skill view:
                # a database lock wait can outlive the pin. Even a lost commit
                # acknowledgement is uncertain; only the repository can
                # determine whether dispatch was recorded.
                dispatch_attempted = True
                if not await self._repository.mark_item_dispatch_started(item_id, lease_owner=lease.owner, now=datetime.now(UTC)):
                    return
                # Cancellation can commit after dispatch intent but before its
                # acknowledgement returns, when no execution id exists to stop.
                if not await lease.renew():
                    logger.info("Durable batch item %s cancelled or lease lost during dispatch; skipping launch", item_id)
                    return
                # Shutdown can begin while either database write is in flight.
                if self._stopping or self._stop.is_set():
                    raise asyncio.CancelledError
            # Keep this view check through execute_async() await-free.
            if view_pin is not None and not view_pin.is_live():
                # The pin lapsed during renewal or dispatch intent, so another
                # run may already rebuild the view: launch on the item's own view.
                # Released in the background to keep the launch await-free.
                logger.info("Skill view pin of durable batch item %s lapsed before launch; the item keeps its own view", item_id)
                _release_pin_in_background(view_pin)
                view_pin = None
            executor_kwargs = {}
            if batch.get("check_source"):
                executor_kwargs["admission_check"] = self._on_owner_loop(lease.renew)
            if principal_resolver is not None:
                executor_kwargs["principal_resolver"] = principal_resolver
            if owner is not None and "mcp_agent_auth" in spec:
                from deerflow.mcp.agent_auth import restore_agent_authority

                executor_kwargs["agent_mcp_authority"] = restore_agent_authority(owner, spec["mcp_agent_auth"])
            if THREAD_INCARNATION_CONTEXT_KEY in spec:
                executor_kwargs[THREAD_INCARNATION_CONTEXT_KEY] = spec[THREAD_INCARNATION_CONTEXT_KEY]
            if view_pin is not None:
                executor_kwargs["parent_sandbox_skills"] = view_pin.skills
            executor = SubagentExecutor(
                config=config,
                tools=tools,
                app_config=app_config,
                parent_model=spec.get("parent_model"),
                thread_id=batch["thread_id"],
                user_id=owner,
                user_role=principal.role if principal is not None else spec.get("user_role"),
                oauth_provider=principal.oauth_provider if principal is not None else spec.get("oauth_provider"),
                oauth_id=principal.oauth_id if principal is not None else spec.get("oauth_id"),
                run_id=batch.get("run_id"),
                channel_user_id=principal.channel_user_id if principal is not None else spec.get("channel_user_id"),
                is_internal=principal.is_internal if principal is not None else spec.get("is_internal") is True,
                authz_attributes=principal.attributes if principal is not None else spec.get("authz_attributes"),
                knowledge_scope=spec.get("knowledge_scope"),
                execution_capacity=self._execution_capacity,
                extensions=self._extensions,
                acceptance_criteria=item.get("acceptance_criteria"),
                **executor_kwargs,
            )
            item_key = json.dumps(item["item_key"])
            prompt = f"Durable batch item key: {item_key}\nThis item may be retried after a worker crash. Keep side effects idempotent and use the item key as the idempotency identity.\n\n{item['prompt']}"
            execution_id = executor.execute_async(prompt, task_id=item_id)
            self._execution_ids[item_id] = execution_id
            marked_running = False
            status_poll_every = _lifecycle_poll_seconds(self._config)
            cleanup_deadline: float | None = None
            loop = asyncio.get_running_loop()
            if view_pin is not None:
                running_id = execution_id

                def pin_lost() -> None:
                    # The pin lapsed or a pinned skill was revoked: stop the
                    # item instead of letting it run on that view. The pin is
                    # kept, unrefreshed, until the item stops.
                    logger.warning("Durable batch item %s lost its skill view pin; cancelling it", item_id)
                    request_cancel_background_task(running_id)

                pin_heartbeat = asyncio.ensure_future(_keep_view_pin(view_pin, every=_pin_refresh_seconds(self._config.lease_seconds), on_lost=pin_lost))
            while True:
                result = get_background_task_result(execution_id)
                if result is None:
                    raise RuntimeError("Native subagent execution disappeared")
                if view_pin is not None and not result.status.is_terminal and getattr(executor, "shares_parent_sandbox_view", None) is False:
                    # The subagent does not depend on the lead's view.
                    pinned, view_pin = view_pin, None
                    _stop_pin_heartbeat(pin_heartbeat)
                    await _release_view_pin(pinned)
                if result.status is SubagentStatus.RUNNING and not marked_running:
                    marked_running = await self._repository.mark_item_running(
                        item_id,
                        lease_owner=lease.owner,
                        now=datetime.now(UTC),
                    )
                    if not marked_running:
                        request_cancel_background_task(execution_id)
                status_wait = status_poll_every
                execution_done = getattr(result, "execution_done_event", None)
                if result.status.is_terminal:
                    if execution_done is None or execution_done.is_set():
                        break
                    if cleanup_deadline is None:
                        cleanup_deadline = loop.time() + _TERMINAL_CLEANUP_GRACE_SECONDS
                    remaining = cleanup_deadline - loop.time()
                    if remaining <= 0:
                        logger.warning(
                            "Batch execution %s cleanup exceeded %.0fs; finalizing its published %s outcome while resource cleanup remains supervised",
                            execution_id,
                            _TERMINAL_CLEANUP_GRACE_SECONDS,
                            result.status.value,
                        )
                        break
                    status_wait = min(status_wait, remaining)
                if not lease.valid:
                    request_cancel_background_task(execution_id)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=status_wait)
                    if self._stop.is_set():
                        raise asyncio.CancelledError
                except TimeoutError:
                    pass

            if view_pin is not None and (execution_done is None or execution_done.is_set()):
                # The run has stopped; acceptance and finalizing need no view.
                pinned, view_pin = view_pin, None
                _stop_pin_heartbeat(pin_heartbeat)
                await _release_view_pin(pinned)
            if not lease.valid:
                return
            raw_result = result.result or ""
            if getattr(result, "admission_failure", False):
                await self._repository.requeue_item_after_admission_failure(
                    item_id,
                    lease_owner=lease.owner,
                    error=result.error,
                    now=datetime.now(UTC),
                )
                return
            records = getattr(result, "token_usage_records", None)
            usage = _usage(records, effective_model)
            missing_usage = _missing_usage_by_model(records, effective_model)
            if conservative and result.status is SubagentStatus.TIMED_OUT:
                await self._repository.mark_item_outcome_unknown(
                    item_id,
                    lease_owner=lease.owner,
                    error="Execution timed out after dispatch; external effects may have occurred. Automatic replay is blocked.",
                    token_usage=usage,
                    missing_usage=missing_usage,
                    model_name=effective_model,
                    now=datetime.now(UTC),
                )
                return
            if not conservative and getattr(result, "provider_outage", False):
                # The endpoint, not this item, ended the attempt: hand the
                # attempt back and let the item wait instead of spending the
                # rest of its tries on a service that is down (#8972).
                await self._repository.requeue_item_after_provider_outage(
                    item_id,
                    lease_owner=lease.owner,
                    error=result.error,
                    now=datetime.now(UTC),
                    token_usage=usage,
                    missing_usage=missing_usage,
                    model_name=effective_model,
                    # Waiting out a rate limit is about this item; pausing the
                    # batch is a claim the endpoint is down for everyone, and it
                    # uses the same classification as the pause below.
                    pauses_batch=_has_provider_unavailable_fallback(result),
                    # Handing the attempt back is only safe while nothing ran:
                    # a tool that already executed had side effects, and the
                    # item's remaining budget still has to bound how often it
                    # runs. A 502 before the first tool keeps the refund.
                    refund_attempt=not getattr(result, "tool_executed", False),
                )
                return
            truncated = len(raw_result) > self._config.max_result_chars
            stored_result = raw_result[: self._config.max_result_chars] if raw_result else None
            preview = raw_result[: self._config.result_preview_max_chars] if raw_result else None
            result_artifact = durable_source_artifact(
                getattr(result, "ai_messages", None) or [],
                stored_result or "",
                max_chars=self._config.max_result_chars,
            )
            acceptance_verdict = None
            if result.status is SubagentStatus.COMPLETED and item.get("acceptance_criteria"):
                try:
                    valid, acceptance_verdict = await self._check_acceptance_with_lease(item, result, app_config, lease, principal_resolver=principal_resolver)
                    if not valid:
                        return
                except (PermissionError, SandboxAuthorizationError) as exc:
                    # Advisory like ordinary task acceptance, but log authorization
                    # denials separately from unexpected checker failures so mid-run
                    # revocations remain distinguishable in logs.
                    logger.warning(
                        "Batch acceptance check denied by authorization; result remains unchecked (item_id=%s, batch_id=%s, user_id=%s, error=%s)",
                        item_id,
                        batch["id"],
                        batch["user_id"],
                        type(exc).__name__,
                    )
                except Exception:
                    # Advisory like ordinary task acceptance: an unavailable
                    # checker must not discard useful work or trigger a retry.
                    logger.warning("Batch acceptance check failed; result remains unchecked (item_id=%s)", item_id, exc_info=True)
            await self._repository.finalize_item(
                item_id,
                lease_owner=lease.owner,
                succeeded=result.status is SubagentStatus.COMPLETED,
                result=stored_result,
                result_preview=preview,
                result_truncated=truncated,
                error=result.error,
                stop_reason=result.stop_reason,
                token_usage=usage,
                missing_usage=missing_usage,
                model_name=effective_model,
                completed_at=datetime.now(UTC),
                acceptance_verdict=acceptance_verdict,
                result_artifact=result_artifact,
                provider_unavailable=(result.status is not SubagentStatus.COMPLETED and _has_provider_unavailable_fallback(result)),
            )
        except asyncio.CancelledError:
            # Cancellation can race the dispatch commit acknowledgement.
            # Only release a claim that has not attempted a durable dispatch.
            if execution_id is None and lease.valid and not dispatch_attempted:
                await self._release_unstarted_claims([(item_id, lease.owner)])
            # Do not finalize on process shutdown. The durable lease expires and
            # recovery applies the batch's persisted retry/conservative policy.
            raise
        except Exception as exc:
            logger.exception(
                "Durable subagent batch item failed (item_id=%s)",
                item_id,
            )
            # A failed acknowledgement may follow a rollback. Both writes below
            # fence on the lease, so an already committed attempt cannot count twice.
            records = getattr(result, "token_usage_records", None)
            usage = _usage(records, effective_model)
            missing_usage = _missing_usage_by_model(records, effective_model)
            if conservative and dispatch_attempted:
                # Do not convert missing execution state or a failed result
                # acknowledgement into an ordinary retry. A committed result
                # wins: this write cannot replace a terminal or newer attempt.
                await self._repository.mark_item_outcome_unknown(
                    item_id,
                    lease_owner=lease.owner,
                    error="Execution outcome could not be recorded after dispatch; external effects may have occurred. Automatic replay is blocked.",
                    token_usage=usage,
                    missing_usage=missing_usage,
                    model_name=effective_model if usage else None,
                    now=datetime.now(UTC),
                )
                return
            await self._repository.finalize_item(
                item_id,
                lease_owner=lease.owner,
                succeeded=False,
                result=None,
                result_preview=None,
                result_truncated=False,
                error=str(exc)[:4_000],
                stop_reason=None,
                token_usage=usage,
                missing_usage=missing_usage,
                model_name=effective_model if usage else None,
                completed_at=datetime.now(UTC),
            )
        finally:
            self._execution_ids.pop(item_id, None)
            self._item_batches.pop(item_id, None)
            _stop_pin_heartbeat(pin_heartbeat)
            stopped = True
            if execution_id is not None:
                stopped = self._release_execution(execution_id, view_pin=view_pin)
            if view_pin is not None and stopped:
                await _release_view_pin(view_pin)

    def _release_execution(self, execution_id: str, *, view_pin: ThreadSkillViewPin | None = None) -> bool:
        """Remove a finished execution, or cancel one nothing supervises now.

        Cancellation and polling errors leave this worker while the subagent is
        still running, and the registry only removes terminal entries, so the
        removal waits on the subagent loop for the run to stop. Waiting past
        the lease is pointless: another worker has reclaimed the item by then.

        Returns whether the execution has stopped, its teardown included. A
        running one keeps ``view_pin`` until it stops, or until the pin
        expires; a terminal one whose teardown still runs (a hard timeout
        publishes its outcome first) keeps it until the teardown ends.
        """
        result = get_background_task_result(execution_id)
        if result is None:
            return True
        if result.status.is_terminal:
            # The registry defers the removal itself until teardown ends.
            cleanup_background_task(execution_id)
            execution_done = getattr(result, "execution_done_event", None)
            if view_pin is None or execution_done is None or execution_done.is_set():
                return True
            defer_parent_skill_view_pin_release(execution_id, result, view_pin, poll_seconds=_lifecycle_poll_seconds(self._config), max_wait_seconds=self._config.lease_seconds)
            return False
        request_cancel_background_task(execution_id)
        _schedule_release(
            _release_when_terminal(
                execution_id,
                poll_seconds=_lifecycle_poll_seconds(self._config),
                max_wait_seconds=self._config.lease_seconds,
                view_pin=view_pin,
            ),
            execution_id=execution_id,
        )
        return False

    async def _check_acceptance_with_lease(
        self,
        item,
        result,
        app_config,
        lease: BatchItemLease,
        *,
        principal_resolver: Callable[[], Awaitable[Principal]] | None = None,
    ):
        """Keep a completed execution leased until its advisory check drains."""

        if not await lease.renew():
            return False, None
        check = asyncio.create_task(
            check_batch_acceptance(
                item["acceptance_criteria"],
                batch=item["batch"],
                app_config=app_config,
                bash_executions=getattr(result, "bash_executions", None),
                principal_resolver=principal_resolver,
            )
        )
        try:
            while True:
                done, _ = await asyncio.wait({check}, timeout=max(1.0, self._config.lease_seconds / 3))
                if done:
                    return lease.valid, check.result()
                if not lease.valid:
                    return False, None
        finally:
            if not check.done():
                check.cancel()
            cancellation: asyncio.CancelledError | None = None
            # The checklist's sandbox offload drains before releasing its
            # holder, even when shutdown or a lost lease cancels this task.
            while not check.done():
                try:
                    await asyncio.wait({check})
                except asyncio.CancelledError as error:
                    if cancellation is None:
                        cancellation = error
            if not check.cancelled():
                check.exception()
            if cancellation is not None:
                raise cancellation
