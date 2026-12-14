"""Run lifecycle service layer.

Centralizes the business logic for creating runs, formatting SSE
frames, and consuming stream bridge events.  Router modules
(``thread_runs``, ``runs``) are thin HTTP handlers that delegate here.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from deerflow_extension_api import PROVENANCE_KEYS
from fastapi import HTTPException, Request
from langchain_core.messages import BaseMessage, ChatMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import convert_to_messages
from langgraph.types import Command
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.gateway.auth.session_cookie import ACCESS_TOKEN_COOKIE_NAME
from app.gateway.auth_disabled import AUTH_DISABLED_USER_ID, AUTH_SOURCE_INTERNAL, AUTH_SOURCE_SESSION, get_auth_disabled_user, is_auth_disabled
from app.gateway.authz import require_cancel_permission_if, resolve_route_permissions
from app.gateway.checkpoint_lineage import CheckpointLineageError, CheckpointLineageTimeoutError, checkpoint_exists, find_checkpoint_introducing_message, replay_lineage_lookup_deadline, replay_lineage_timeout_http_error
from app.gateway.checkpoint_mode_errors import CHECKPOINT_MODE_ERRORS, checkpoint_mode_http_error
from app.gateway.conversation_reader import default_history_hidden_run_ids
from app.gateway.deps import get_checkpointer, get_local_provider, get_run_context, get_run_event_store, get_run_manager, get_run_store, get_stream_bridge, is_admin_user
from app.gateway.history_seed import reserve_history_seed, write_history_seed
from app.gateway.internal_auth import (
    INTERNAL_OWNER_USER_ID_HEADER_NAME,
    INTERNAL_SYSTEM_ROLE,
    get_internal_user,
    get_trusted_internal_owner_user_id,
    thread_ownership_established,
)
from app.gateway.knowledge_scope_admission import admit_message_knowledge_scope
from app.gateway.run_models import RunCreateRequest
from app.gateway.run_origin import resolve_request_origin
from app.gateway.thread_mode import selected_mode, state_has_attachments, thread_mode
from app.gateway.utils import sanitize_log_param
from app.mcp_tasks.errors import PermanentNotificationError
from deerflow.agents.chat_mode import CHAT_MODE_KEY, has_attachment_fields
from deerflow.agents.human_input import HumanInputResponse, extract_unanswered_human_input_request, read_human_input_response
from deerflow.agents.interaction_policy import resolve_run_interaction_policy
from deerflow.agents.language import ui_locale
from deerflow.agents.middlewares.dynamic_context_middleware import _DYNAMIC_CONTEXT_REMINDER_KEY, _REMINDER_DATE_KEY
from deerflow.agents.middlewares.input_sanitization_middleware import frame_untrusted_text
from deerflow.agents.middlewares.loop_detection_middleware import LOOP_CAP_STATE_KEY
from deerflow.agents.middlewares.message_utils import _SUMMARY_MESSAGE_NAME, is_genuine_user_message, latest_genuine_user_message
from deerflow.agents.middlewares.model_length_finish_reason_middleware import MODEL_LENGTH_CAPPED_NOTICE, MODEL_LENGTH_TERMINATION_MARKER, MODEL_STREAM_INTERRUPTED_NOTICE
from deerflow.agents.middlewares.skill_usage import SKILL_USAGE_KEY, SKILL_USAGES_KEY
from deerflow.agents.middlewares.tool_output_budget_middleware import TOOL_OUTPUT_BLOB_KEY
from deerflow.agents.middlewares.tool_receipt import TOOL_RECEIPT_KEY, TOOL_RECEIPT_LEDGER_KEY
from deerflow.agents.middlewares.tool_transform_meta import TOOL_TRANSFORMS_KEY
from deerflow.agents.middlewares.view_image_middleware import _IMAGE_CONTEXT_MESSAGE_MARKER_KEY
from deerflow.computer.middleware import COMPUTER_OBSERVATION_MARKER_KEY, COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY
from deerflow.config.agents_config import load_agent_config
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.config.database_config import resolve_checkpoint_graph_cache_max
from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_KEY, KNOWLEDGE_SCOPE_RUNTIME_KEY
from deerflow.mcp_scope import (
    THREAD_INCARNATION_METADATA_GUARD_KEY,
    is_valid_thread_incarnation,
)
from deerflow.projects.context import PROJECT_CONTEXT_MESSAGE_MARKER, resolve_project_context
from deerflow.runtime import (
    END_SENTINEL,
    HEARTBEAT_SENTINEL,
    ORPHAN_RECOVERY_STOP_REASON,
    CheckpointStateAccessor,
    ConflictError,
    DisconnectMode,
    RunContext,
    RunIdempotencyKeyMismatch,
    RunIdempotencyUnsupported,
    RunManager,
    RunRecord,
    RunStatus,
    StreamBridge,
    StreamGap,
    StreamProducerLeaseState,
    ThreadOperationKind,
    UnsupportedStrategyError,
    build_state_mutation_graph,
    run_agent,
    serialize_channel_values_for_api,
)
from deerflow.runtime.checkpoint_mode import (
    INTERNAL_CHECKPOINT_MODE_KEY,
    CheckpointModeMismatchError,
    checkpoint_tuple_uses_delta,
    inject_checkpoint_mode,
)
from deerflow.runtime.checkpoint_state import graph_state_schema
from deerflow.runtime.client_context import sanitize_client_context
from deerflow.runtime.context_keys import AGENT_AUTH_CONTEXT_KEY, MCP_BROWSER_USER_CONTEXT_KEY, PROJECT_CONTEXT_KEY
from deerflow.runtime.events.message_identity import MESSAGE_SEQ_KEY
from deerflow.runtime.events.store.base import IncompleteMessageRunLookupError
from deerflow.runtime.goal import goal_thread_lock
from deerflow.runtime.journal import RUN_ANSWER_SUMMARY_LIMIT, build_checkpoint_history_seed_events
from deerflow.runtime.keyed_lock import KeyedLockTable
from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY, make_origin
from deerflow.runtime.runs.manager import IncompleteRunPageError
from deerflow.runtime.runs.naming import resolve_root_run_name
from deerflow.runtime.runs.schemas import EVIDENCE_ORIGINS
from deerflow.runtime.secret_context import (
    LegacyRunMetadataSecretError,
    redact_config_secrets,
    validate_run_metadata_secrets,
)
from deerflow.runtime.stream_modes import normalize_stream_modes
from deerflow.runtime.user_context import get_current_user, reset_current_user, set_current_user
from deerflow.sandbox.lease import SANDBOX_SERVER_OWNED_CONTEXT_KEYS
from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY, SHARED_THREAD_SKILL_VIEW_STATE_KEY
from deerflow.scheduler.runtime import ScheduledLaunchClaim, scheduler_tools_enabled
from deerflow.scheduler.schedules import validate_timezone
from deerflow.subagents.status_contract import SUBAGENT_ACCEPTANCE_VERDICT_KEY, SUBAGENT_RECEIPT_VERDICT_KEY, SUBAGENT_STATUS_VALUES, SUBAGENT_STOP_REASON_VALUES, SUBAGENT_TOOL_RECEIPTS_KEY
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY, ensure_trace_context, ensure_trace_id
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.file_io import await_drained
from deerflow.utils.goal_objective import normalize_goal_objective
from deerflow.utils.llm_text import strip_leading_think_blocks
from deerflow.utils.messages import IMPORTED_HISTORY_CHANNEL, IMPORTED_HISTORY_KEY, ORIGINAL_USER_CONTENT_KEY, UNTRUSTED_INPUT_KEY, message_to_text
from deerflow.utils.thread_id import validate_thread_id

if TYPE_CHECKING:
    from app.gateway.project_rules import ProjectRuleSources

logger = logging.getLogger(__name__)

_MISSING_BRIDGE_METHOD = object()


def _declared_bridge_method(bridge: Any, name: str) -> Any | None:
    """Return a real bridge method without triggering dynamic mock attributes."""
    if inspect.getattr_static(bridge, name, _MISSING_BRIDGE_METHOD) is _MISSING_BRIDGE_METHOD:
        return None
    method = getattr(bridge, name, None)
    return method if callable(method) else None


class BusyThreadConflict(HTTPException):
    """A retryable run-manager admission conflict exposed as HTTP 409."""

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=409, detail=detail)


@asynccontextmanager
async def reserve_checkpoint_write(
    request: Request,
    thread_id: str,
    *,
    user_id: str | None = None,
) -> AsyncIterator[RunRecord]:
    """Serialize an out-of-run checkpoint writer against all thread operations."""
    run_manager = get_run_manager(request)
    async with goal_thread_lock(thread_id):
        async with run_manager.reserve_thread_operation(
            thread_id,
            kind=ThreadOperationKind.checkpoint_write,
            user_id=user_id,
        ) as reservation:
            yield reservation


_TERMINAL_RUN_STATUSES = {
    RunStatus.success,
    RunStatus.waiting_for_input,
    RunStatus.error,
    RunStatus.timeout,
    RunStatus.interrupted,
}
_TERMINAL_STREAM_RECOVERED = "recovered"
_TERMINAL_STREAM_PRODUCER_EXPIRED = "producer_expired"

# Includes same-thread create admission and metadata I/O; timeout rejects strict
# starts and leaves non-strict starts without verified metadata (MCP fails closed).
_THREAD_METADATA_SETUP_TIMEOUT_SECONDS = 5.0

# Message metadata a scheduled launch puts on its prompt: the task, run and the
# user-language parts (instructions, stop condition, notes) the run thread shows
# instead of the launched text. A cross-language contract
# (contracts/scheduled_goal_notes_contract.json "scheduled_origin_key").
SCHEDULED_ORIGIN_KEY = "deerflow_scheduled_origin"

_TURN_MODE_OPTIONS = "deerflow_mode_options"
_MODE_OPTIONS = ("mode", "mode_default_fields", "thinking_enabled", "reasoning_effort", "is_plan_mode", "subagent_enabled")

_SERVER_OWNED_MESSAGE_METADATA_KEYS = (
    frozenset(
        {
            # Only the scheduler's internal launch may mark a message as a
            # scheduled run prompt.
            SCHEDULED_ORIGIN_KEY,
            CHAT_MODE_KEY,
            _TURN_MODE_OPTIONS,
            # Framework-written durable projections are not caller-owned metadata.
            "durable_context_data",
            "durable_context_sections",
            _DYNAMIC_CONTEXT_REMINDER_KEY,
            _REMINDER_DATE_KEY,
            _IMAGE_CONTEXT_MESSAGE_MARKER_KEY,
            COMPUTER_OBSERVATION_MARKER_KEY,
            COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY,
            KNOWLEDGE_SCOPE_RUNTIME_KEY,
            TOOL_RECEIPT_KEY,
            TOOL_RECEIPT_LEDGER_KEY,
            TOOL_OUTPUT_BLOB_KEY,
            TOOL_TRANSFORMS_KEY,
            SKILL_USAGE_KEY,
            SKILL_USAGES_KEY,
            # Attached when a values frame is serialized, for display ordering only.
            # A replayed message carrying it back would write a thread-scoped seq
            # into the checkpoint, which a fork then re-seeds and reassigns (#4380).
            MESSAGE_SEQ_KEY,
            # The transient project-context request message marker (spec §12):
            # a client-supplied copy must never survive into a run, where the
            # renderer would treat the message as its own.
            PROJECT_CONTEXT_MESSAGE_MARKER,
            SUBAGENT_TOOL_RECEIPTS_KEY,
            SUBAGENT_RECEIPT_VERDICT_KEY,
            SUBAGENT_ACCEPTANCE_VERDICT_KEY,
            UNTRUSTED_INPUT_KEY,
            # Only a share import marks history as someone else's; what a
            # caller sends is its own and stays eligible for memory.
            IMPORTED_HISTORY_KEY,
            "run_input_id",
            "run_input_source",
            "origin_task_id",
            "subagent_pending",
        }
    )
    | PROVENANCE_KEYS
)


# ---------------------------------------------------------------------------
# SSE formatting
# ---------------------------------------------------------------------------


def format_sse(event: str, data: Any, *, event_id: str | None = None) -> str:
    """Format a single SSE frame.

    Field order: ``event:`` -> ``data:`` -> ``id:`` (optional) -> blank line.
    This matches the LangGraph Platform wire format consumed by the
    ``useStream`` React hook and the Python ``langgraph-sdk`` SSE decoder.
    """
    payload = json.dumps(data, default=str, ensure_ascii=False)
    parts = [f"event: {event}", f"data: {payload}"]
    if event_id:
        parts.append(f"id: {event_id}")
    parts.append("")
    parts.append("")
    return "\n".join(parts)


def _run_is_terminal(record: RunRecord) -> bool:
    return record.status in _TERMINAL_RUN_STATUSES


def _consume_task_result(task: asyncio.Task) -> None:
    """Retrieve a detached task's exception without propagating cancellation."""
    if not task.cancelled():
        task.exception()


def _log_thread_metadata_task_result(task: asyncio.Task, *, thread_id: str) -> None:
    """Log detached metadata setup failures while ignoring cancellation."""
    if task.cancelled():
        return
    try:
        task.result()
    except asyncio.CancelledError:
        return
    except Exception:
        logger.warning(
            "Failed to ensure thread_meta for %s after worker detached (non-fatal)",
            sanitize_log_param(thread_id),
            exc_info=True,
        )


async def _ensure_thread_metadata(
    run_ctx: RunContext,
    record: RunRecord,
    *,
    owner_user_id: str | None,
    require_existing_thread: bool = False,
) -> dict[str, Any] | None:
    """Ensure an admitted run's thread exists without delaying task attachment."""
    async with goal_thread_lock(record.thread_id):
        return await _ensure_thread_metadata_locked(run_ctx, record, owner_user_id=owner_user_id, require_existing_thread=require_existing_thread)


async def _ensure_thread_metadata_locked(
    run_ctx: RunContext,
    record: RunRecord,
    *,
    owner_user_id: str | None,
    require_existing_thread: bool,
    sync_file_mode: bool = False,
) -> dict[str, Any] | None:
    """Share create admission with HTTP while retaining detached task ownership."""
    thread_store = run_ctx.thread_store
    existing = await thread_store.get(record.thread_id)
    if existing is None and (owner_user_id or sync_file_mode):
        unscoped = await thread_store.get(record.thread_id, user_id=None)
        if unscoped is not None and owner_user_id:
            if unscoped.get("user_id") != owner_user_id:
                await thread_store.update_owner(record.thread_id, owner_user_id, user_id=None)
            existing = await thread_store.get(record.thread_id)
        elif unscoped is not None and unscoped.get("user_id") is None:
            # Shared pre-auth rows pass ordinary thread ownership checks.
            # A mode selection must neither recreate nor claim such a thread.
            existing = unscoped
        elif unscoped is not None:
            raise HTTPException(404, "Thread not found")
    if existing is None and require_existing_thread:
        raise LookupError(f"Thread {record.thread_id} was deleted during run admission")
    fresh_mode = selected_mode(record.metadata)
    if sync_file_mode and fresh_mode != "chat":
        # Ordinary selections are per run. Only leaving Chat or repairing a
        # legacy unsupported selection changes an existing thread preference.
        metadata = (existing or {}).get("metadata") or {}
        if metadata.get("mode") is None or selected_mode(metadata) not in (None, "chat"):
            return existing
    if existing is None:
        from deerflow.persistence.thread_meta import THREAD_PROJECT_METADATA_KEY

        run_metadata = record.metadata or {}
        metadata = {
            key: value
            for key, value in run_metadata.items()
            # Strip the run-scoped trace id (existing) and the reserved
            # membership key: run admission never modifies project membership —
            # the column is written only by POST /api/threads and
            # /threads/{id}/move — so the key must not persist either.
            if key not in (DEERFLOW_TRACE_METADATA_KEY, THREAD_PROJECT_METADATA_KEY, "mode")
        }
        if selected_mode(run_metadata) == "chat":
            metadata["mode"] = "chat"
        # A run that names its thread in the input (a scheduled run) creates it
        # named: the worker copies the title to the thread list only when the
        # run ends, and a server-created thread is listed as soon as it exists.
        run_input = (record.kwargs or {}).get("input")
        title = run_input.get("title") if isinstance(run_input, dict) else None
        existing = await thread_store.create(
            record.thread_id,
            assistant_id=record.assistant_id,
            display_name=title if isinstance(title, str) and title.strip() else None,
            metadata=metadata,
        )
    elif sync_file_mode and (existing.get("metadata") or {}).get("mode") != fresh_mode:
        shared = existing.get("user_id") is None
        await thread_store.update_metadata(record.thread_id, {"mode": fresh_mode}, touch=False, **({"allow_unowned": True} if shared else {}))
        if shared and await thread_mode(thread_store, record.thread_id, user_id=record.user_id) != fresh_mode:
            raise HTTPException(409, "Thread mode changed during run admission")
    return existing


async def _stream_producer_lease_state(
    bridge: StreamBridge,
    run_id: str,
) -> StreamProducerLeaseState | None:
    producer_lease_state = getattr(bridge, "producer_lease_state", None)
    if producer_lease_state is None:
        return StreamProducerLeaseState.untracked
    try:
        state = await producer_lease_state(run_id)
        return StreamProducerLeaseState(state)
    except (TypeError, ValueError):
        return StreamProducerLeaseState.untracked
    except Exception:
        logger.debug(
            "Failed to inspect stream producer lease for run %s",
            sanitize_log_param(run_id),
            exc_info=True,
        )
        return None


async def _cleanup_expired_stream_producer(
    bridge: StreamBridge,
    run_id: str,
) -> bool:
    cleanup = _declared_bridge_method(
        bridge,
        "cleanup_expired_producer",
    )
    if cleanup is None:
        return True
    try:
        return bool(await cleanup(run_id))
    except Exception:
        logger.warning(
            "Failed to clean expired stream producer marker for run %s",
            sanitize_log_param(run_id),
            exc_info=True,
        )
        return False


async def _terminal_record_stream_missing(bridge: StreamBridge, record: RunRecord) -> bool:
    """True when a terminal run has no retained stream on bridges that can tell."""
    if not _run_is_terminal(record):
        return False
    if not getattr(record, "terminal_status_persisted", True):
        return False
    stream_exists = getattr(bridge, "stream_exists", None)
    if stream_exists is None:
        return False
    try:
        missing = not bool(await stream_exists(record.run_id))
    except Exception:
        logger.debug(
            "Failed to probe stream existence for terminal run %s",
            sanitize_log_param(record.run_id),
            exc_info=True,
        )
        return False
    if not missing:
        return False
    if getattr(bridge, "producer_lease_recovery_enabled", False) is not True:
        return True
    state = await _stream_producer_lease_state(bridge, record.run_id)
    if state == StreamProducerLeaseState.untracked:
        return True
    if state != StreamProducerLeaseState.expired:
        return False
    try:
        # The producer may have appended its tail and released the lease after
        # the first EXISTS. Recheck after observing expiry before synthesizing.
        still_missing = not bool(await stream_exists(record.run_id))
    except Exception:
        logger.debug(
            "Failed to recheck stream existence for terminal run %s",
            sanitize_log_param(record.run_id),
            exc_info=True,
        )
        return False
    if not still_missing:
        return False
    return await _cleanup_expired_stream_producer(
        bridge,
        record.run_id,
    )


async def _orphan_recovery_observed_after_heartbeat(
    record: RunRecord,
    run_mgr: RunManager,
    bridge: StreamBridge,
    *,
    check_missing_stream: bool = False,
) -> str | None:
    """Return why durable state proves that the stream producer is gone.

    A normal terminal status is not sufficient: the producer persists status
    before publishing its final error/data frames and END. Orphan recovery is
    different because the producer is known to be gone and the durable
    ``stop_reason`` is written atomically with the terminal status by run or
    scheduled-task reconciliation.

    Redis producers additionally hold a short cross-process lease from before
    durable admission until END publication. A durable terminal row
    plus an explicitly expired producer lease closes the crash window where the
    row committed but the process died before publishing END. Untracked streams
    retain the historical conservative behavior.
    """
    refreshed = await run_mgr.get(record.run_id, user_id=record.user_id)
    if check_missing_stream:
        # A peer's admission snapshot can still say running after the owner
        # finished and cleaned up. Reuse this heartbeat's owner-scoped read.
        current = refreshed if record.store_only and refreshed is not None else record
        if await _terminal_record_stream_missing(bridge, current):
            return _TERMINAL_STREAM_RECOVERED
    if refreshed is None or not _run_is_terminal(refreshed):
        return None
    if refreshed.stop_reason in (
        ORPHAN_RECOVERY_STOP_REASON,
        "scheduled_task_orphan_recovered",
    ):
        if getattr(bridge, "producer_lease_recovery_enabled", False) is True:
            state = await _stream_producer_lease_state(
                bridge,
                record.run_id,
            )
            if state in (
                None,
                StreamProducerLeaseState.active,
            ):
                return None
            if state == StreamProducerLeaseState.expired:
                return _TERMINAL_STREAM_PRODUCER_EXPIRED
        return _TERMINAL_STREAM_RECOVERED
    if not getattr(refreshed, "terminal_status_persisted", True):
        return None
    if getattr(bridge, "producer_lease_recovery_enabled", False) is not True:
        return None
    state = await _stream_producer_lease_state(bridge, record.run_id)
    if state == StreamProducerLeaseState.expired:
        return _TERMINAL_STREAM_PRODUCER_EXPIRED
    return None


# ---------------------------------------------------------------------------
# Input / config helpers
# ---------------------------------------------------------------------------


def _skips_input_guardrail(additional_kwargs: dict[str, Any], name: Any) -> bool:
    """Whether these markers would make ``InputSanitizationMiddleware`` skip a message.

    Mirrors ``is_genuine_user_message`` exactly, truthiness included: a
    ``summary`` name, or a truthy ``hide_from_ui`` without a valid human-input
    reply. Keying off key presence instead would mark ``hide_from_ui: False``,
    which never skipped the guardrail and so needs no mark.
    """
    if name == _SUMMARY_MESSAGE_NAME:
        return True
    return bool(additional_kwargs.get("hide_from_ui")) and read_human_input_response(additional_kwargs) is None


def _mark_untrusted_framework_markers(additional_kwargs: dict[str, Any], name: Any) -> dict[str, Any]:
    """Mark a caller's message whose markers would skip the input guardrail.

    ``is_genuine_user_message`` reads ``hide_from_ui`` and a human
    ``name="summary"`` as proof the framework wrote the message, and the guardrail
    skips those — so a caller able to set either one placed raw
    ``<system-reminder>`` text outside the user-input boundary markers, which the
    lead-agent prompt declares trusted internal framework data.

    The markers are deliberately *kept*. ``hide_from_ui`` has a second,
    legitimate role: three frontend senders (quoted conversation context, sidecar
    context, the agent save command) set it purely to keep a context message out
    of the transcript, carry no ``human_input_response``, and are hidden by
    nothing else — removing it would render all three as chat bubbles. Only the
    guardrail-skipping role is a vulnerability, so the two are separated here
    instead: the message stays hidden, and ``requires_input_sanitization`` reads
    this mark and sanitizes it anyway. Marking rather than removing also keeps
    this boundary from silently changing behaviour that reads the marker for
    presentation, persistence, or memory filtering.

    HumanInputCard replies need no mark: a valid ``human_input_response`` already
    makes them genuine, so they are sanitized on that path.
    """
    if not _skips_input_guardrail(additional_kwargs, name):
        return additional_kwargs
    return {**additional_kwargs, UNTRUSTED_INPUT_KEY: True}


def _is_human_message_like(message: Any) -> bool:
    """Whether *message* is the human role ``is_genuine_user_message`` acts on.

    Only that role reads ``name`` as a framework marker, and ``name`` on a
    ToolMessage is the tool's own name — reserving it there would rename tools.

    Matched by ``isinstance``, exactly as the predicate this defends does: a
    ``HumanMessageChunk`` is a ``HumanMessage`` whose ``type`` is not ``"human"``,
    so a ``type``-based check would leave that subclass's marker settable.
    """
    if isinstance(message, BaseMessage):
        return isinstance(message, HumanMessage)
    if isinstance(message, dict):
        return (message.get("type") or message.get("role")) in {"human", "user"}
    return False


def _strip_external_message_metadata(message: Any) -> Any:
    """Remove server-owned metadata from an untrusted input message.

    Also stamps ``untrusted_input`` on a human message whose caller-owned markers
    would skip the input guardrail — see ``_mark_untrusted_framework_markers``.
    The stamp is applied after the strip loop, so a caller cannot preset it.
    """
    if not isinstance(message, BaseMessage):
        return message
    additional_kwargs = dict(message.additional_kwargs)
    additional_kwargs.pop(ORIGINAL_USER_CONTENT_KEY, None)
    for key in _SERVER_OWNED_MESSAGE_METADATA_KEYS:
        additional_kwargs.pop(key, None)
    from deerflow.knowledge.sources import strip_source_artifact

    artifact = getattr(message, "artifact", None)
    clean_artifact = strip_source_artifact(artifact)
    if _is_human_message_like(message):
        additional_kwargs = _mark_untrusted_framework_markers(additional_kwargs, message.name)
    if additional_kwargs == message.additional_kwargs and clean_artifact is artifact:
        return message
    update = {"additional_kwargs": additional_kwargs}
    if clean_artifact is not artifact:
        update["artifact"] = clean_artifact
    return message.model_copy(update=update)


def _strip_external_metadata_from_message_like(item: Any) -> Any:
    """Strip server-owned keys from message-like values outside ``messages``.

    The top-level ``messages`` channel is canonicalized and role-checked by
    ``_normalize_input_messages``. Other middleware-contributed channels may
    still carry either ``BaseMessage`` objects or raw dictionaries, so this
    helper preserves those shapes while stripping metadata and stamping
    ``untrusted_input`` where caller-owned markers would skip the guardrail.
    """
    if isinstance(item, BaseMessage):
        return _strip_external_message_metadata(item)
    if not isinstance(item, dict):
        return item
    from deerflow.knowledge.sources import strip_source_artifact

    artifact = item.get("artifact")
    clean_artifact = strip_source_artifact(artifact)
    if clean_artifact is not artifact:
        item = {**item, "artifact": clean_artifact}
    # A missing (or non-dict) ``additional_kwargs`` is the most natural request
    # shape, and it still needs the mark: the messages reducer coerces the dict
    # with ``convert_to_messages``, which supplies ``additional_kwargs={}``, so an
    # unmarked ``name="summary"`` would reach the model on the guardrail's
    # genuine-user fallback. Treat it as empty for both steps rather than
    # returning early.
    raw_kwargs = item.get("additional_kwargs")
    source_kwargs = raw_kwargs if isinstance(raw_kwargs, dict) else {}
    additional_kwargs = {key: value for key, value in source_kwargs.items() if key not in _SERVER_OWNED_MESSAGE_METADATA_KEYS and key != ORIGINAL_USER_CONTENT_KEY}
    if _is_human_message_like(item):
        additional_kwargs = _mark_untrusted_framework_markers(additional_kwargs, item.get("name"))
    if additional_kwargs == raw_kwargs:
        # Nothing to change — including the ordinary key-omitted message, which
        # must not gain an empty dict just by passing through here.
        return item
    if "additional_kwargs" not in item and not additional_kwargs:
        return item
    return {**item, "additional_kwargs": additional_kwargs}


#: Server-owned verdict keys on a delegation-ledger entry: runtime-stamped
#: execution evidence (citation verdict PR2, acceptance checklist PR4) that a
#: caller must never supply.
_SERVER_OWNED_DELEGATION_VERDICT_KEYS = frozenset({"receipt_verdict", "acceptance_verdict"})


def _strip_external_delegation_verdict(entry: Any) -> Any:
    """Remove runtime-stamped verdicts from a caller-supplied ledger entry.

    ``receipt_verdict``/``acceptance_verdict`` are server-owned execution
    evidence stamped at task write-back. Ledger entries are plain dicts, not
    messages, so the message-metadata stripper never sees them; without this
    a caller can persist a forged verdict that ``render_delegation_ledger``
    would present as fact.
    """
    if isinstance(entry, dict) and _SERVER_OWNED_DELEGATION_VERDICT_KEYS & entry.keys():
        return {key: value for key, value in entry.items() if key not in _SERVER_OWNED_DELEGATION_VERDICT_KEYS}
    return entry


def _normalize_input_messages(
    value: Any,
    *,
    location: str,
    trusted_internal: bool = False,
) -> list[BaseMessage]:
    """Coerce once, then check the actual role before any checkpoint write.

    Match add_messages' list-or-single convention. Checking raw ``role`` keys
    misses type aliases, (role, content) pairs, constructor envelopes and chunks.
    The normalized objects are also the ones forwarded to the graph: there is
    no second, unchecked interpretation of an accepted wire representation.
    """
    messages = value if isinstance(value, list) else [value]
    converted: list[BaseMessage] = []
    for index, item in enumerate(messages):
        try:
            message = convert_to_messages([item])[0]
        except (ValueError, TypeError, NotImplementedError, KeyError, AttributeError) as exc:
            # LangChain's error may contain the complete caller message. Its
            # message validators raise AttributeError for some wrong-typed
            # fields, e.g. a string ``tool_calls`` on an AI message.
            raise HTTPException(
                status_code=400,
                detail=f"Invalid message at {location}[{index}]",
            ) from exc
        if not trusted_internal:
            if isinstance(message, SystemMessage) or (isinstance(message, ChatMessage) and message.role.strip().lower() in {"system", "developer"}):
                raise HTTPException(
                    status_code=400,
                    detail=(f"External system/developer messages are not allowed at {location}[{index}]"),
                )
            message = _strip_external_message_metadata(message)
        converted.append(message)
    return converted


#: State channels only the server writes. ``goal_outcome`` is the "goal met"
#: record that clearing a satisfied goal writes; a caller copy would forge one.
#: ``durable_context_snapshot`` is the durable-context anchor; a caller copy
#: would forge the prefix the cache key is derived from.
#: Older checkpoints can contain loop detection's record of frequency-capped
#: tools. Reserve its channel for server-owned state.
#: ``shared_thread_skill_view`` and its revision are written by
#: ``SandboxMiddleware``; a caller copy could make a restricted subagent reuse
#: the lead's thread sandbox, or forge the revision that gates that reuse.
SERVER_OWNED_STATE_CHANNELS = frozenset(
    {"sandbox", "thread_data", "viewed_images", "goal_outcome", "applied_run_inputs", LOOP_CAP_STATE_KEY, IMPORTED_HISTORY_CHANNEL, "durable_context_snapshot", SHARED_THREAD_SKILL_VIEW_STATE_KEY, SHARED_THREAD_SKILL_VIEW_REVISION_STATE_KEY}
)

#: The ``write_todos`` status contract the todo middleware renders.
_TODO_STATUSES = frozenset({"pending", "in_progress", "completed", "blocked", "waiting"})


def _normalize_external_todos(value: Any, *, location: str) -> list[dict[str, Any]] | None:
    """Reject todo lists the middleware cannot render.

    ``todos`` is a reducer channel a caller may Overwrite directly, and the todo
    middleware reads it on every model call. A value that is not a list of
    objects with string content would fail those calls on every turn instead of
    being refused here, so validate the shape at the boundary the same way
    ``goal`` is.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail=f"{location} must be a list of todo objects")
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail=f"{location}[{index}] must be an object")
        content = entry.get("content")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail=f"{location}[{index}].content must be a string")
        status = entry.get("status", "pending")
        if not isinstance(status, str) or status not in _TODO_STATUSES:
            raise HTTPException(status_code=400, detail=f"{location}[{index}].status must be pending, in_progress, completed, blocked, or waiting")
        normalized.append({**entry, "content": content, "status": status})
    return normalized


def _normalize_external_skill_context(value: Any, *, location: str) -> list[dict[str, Any]] | None:
    """Reject skill references the durable-context reducer cannot read.

    ``skill_context`` is a checkpointed reducer channel a caller may Overwrite.
    ``merge_skill_context`` normalizes each entry with ``entry.get(...)`` and
    ``str(entry["path"])``, so a non-object entry or a missing path raises while
    the state update merges — failing the run with an unhandled
    ``AttributeError``/``KeyError`` instead of a 400 at this boundary. The other
    fields are optional: the reducer coerces ``name``/``description`` and
    ``loaded_at`` itself, so only the path needs to be usable here.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail=f"{location} must be a list of skill reference objects")
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail=f"{location}[{index}] must be an object")
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise HTTPException(status_code=400, detail=f"{location}[{index}].path must be a non-empty string")
        normalized.append({**entry, "name": str(entry.get("name") or "")})
    return normalized


def _reject_overwrite_marker(value: Mapping[str, Any], *, location: str) -> None:
    """Refuse a value LangGraph would apply with ``Overwrite`` semantics.

    ``Overwrite`` reaches the validator in two dict spellings: the sentinel form
    ``{"__overwrite__": value}`` and the dataclass-erased form an orjson round
    trip produces, ``{"type": "__overwrite__", "value": value}``. Either one
    bypasses the channel reducer and stores the caller's value directly on an
    initialized channel, so a shape check alone cannot catch it.
    """
    if "__overwrite__" in value or value.get("type") == "__overwrite__":
        raise HTTPException(status_code=400, detail=f"{location} cannot contain an Overwrite marker")


def _normalize_external_promoted(value: Any, *, location: str) -> dict[str, Any] | None:
    """Reject deferred-tool promotion records the reducer cannot merge.

    ``promoted`` is a checkpointed reducer channel a caller may Overwrite even
    though only the server writes it. ``merge_promoted`` calls ``new.get(...)``
    and indexes ``new["catalog_hash"]``/``new["names"]``, so a string, a missing
    key or a non-list ``names`` raises while the state update merges — failing
    the run with an unhandled ``AttributeError``/``KeyError``/``TypeError``
    instead of a 400 at this boundary. On the thread-state route the bad shape
    would also be persisted, so every later promotion write on that thread would
    keep failing on it.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise HTTPException(status_code=400, detail=f"{location} must be an object with a catalog_hash and a names list")
    _reject_overwrite_marker(value, location=location)
    catalog_hash = value.get("catalog_hash")
    if not isinstance(catalog_hash, str) or not catalog_hash:
        raise HTTPException(status_code=400, detail=f"{location}.catalog_hash must be a non-empty string")
    names = value.get("names")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise HTTPException(status_code=400, detail=f"{location}.names must be a list of strings")
    turn_id = value.get("turn_id")
    if turn_id is not None and not isinstance(turn_id, str):
        raise HTTPException(status_code=400, detail=f"{location}.turn_id must be a string")
    return {**value, "catalog_hash": catalog_hash, "names": names}


def _normalize_external_tool_artifacts(value: Any, *, location: str) -> list[dict[str, Any]] | None:
    """Reject artifact-registry entries the reducer cannot key.

    ``tool_artifacts`` is a checkpointed reducer channel a caller may Overwrite.
    ``merge_tool_artifacts`` keys each entry by its ``handle``, so an entry whose
    handle is missing or unhashable raises while the state update merges — a 500
    instead of a 400 at this boundary. The thread-state route persists the value
    with ``Overwrite`` before any reducer sees it, so the thread stays broken for
    every later artifact capture. Require the registry's list-of-objects shape
    with a non-empty string handle; the reducer also tolerates an already-poisoned
    checkpoint.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail=f"{location} must be a list of artifact objects")
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail=f"{location}[{index}] must be an object")
        handle = entry.get("handle")
        if not isinstance(handle, str) or not handle:
            raise HTTPException(status_code=400, detail=f"{location}[{index}].handle must be a non-empty string")
        normalized.append(dict(entry))
    return normalized


def _normalize_external_artifacts(value: Any, *, location: str) -> list[str] | None:
    """Reject artifact lists the reducer cannot merge.

    ``artifacts`` and ``tool_artifact_processed`` are checkpointed reducer
    channels a caller may Overwrite. ``merge_artifacts`` concatenates the stored
    list with the new one, so a caller-supplied non-list value fails the next
    artifact-producing run with an unhandled ``TypeError``. The thread-state
    route persists the value with ``Overwrite`` before any reducer sees it, so
    without this boundary the thread stays broken across runs. Require the
    declared ``list[str]`` shape; the reducer also tolerates an already-poisoned
    checkpoint.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail=f"{location} must be a list of strings")
    for index, entry in enumerate(value):
        if not isinstance(entry, str):
            raise HTTPException(status_code=400, detail=f"{location}[{index}] must be a string")
    return list(value)


def _normalize_external_goal(value: Any, *, location: str) -> dict[str, Any] | None:
    """Require usable goal text without rebuilding caller-supplied goal state."""
    if value is None:
        return None
    if not isinstance(value, Mapping) or not isinstance(value.get("objective"), str):
        raise HTTPException(status_code=400, detail=f"{location} must be an object with a string objective")
    _reject_overwrite_marker(value, location=location)
    try:
        objective = normalize_goal_objective(value["objective"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{location}: {exc}") from None
    for field in ("continuation_count", "max_continuations", "no_progress_count", "max_no_progress_continuations"):
        if field in value and (type(value[field]) is not int or value[field] < 0):
            raise HTTPException(status_code=400, detail=f"{location}.{field} must be a non-negative integer")
    return {**{key: item for key, item in value.items() if key != "last_batch_wakeup_run_id"}, "objective": objective}


#: Statuses the ledger reducer and renderer understand: the runtime's terminal
#: values plus the in-progress marker a live delegation carries.
_DELEGATION_STATUSES = frozenset({"in_progress", *SUBAGENT_STATUS_VALUES})


def _normalize_external_delegations(value: Any, *, location: str) -> list[dict[str, Any]] | None:
    """Reject ledger entries the reducer and renderer cannot read.

    ``delegations`` is a reducer channel a caller may Overwrite. ``merge_delegations``
    keys on ``id`` and indexes ``status``, and the ledger renderer reads
    ``description``/``subagent_type`` on every model call. A non-list value, a
    non-object entry or a missing field raises while the state update merges —
    failing the run with an unhandled ``TypeError``/``KeyError`` instead of a
    400 at this boundary. On the thread-state route the bad shape would also be
    persisted, so every later genuine ledger write would keep failing on it.

    The id must be non-empty because it is the reducer's identity key (an empty
    id can never be matched by the runtime's write-back), and the status must be
    one the runtime produces so a caller cannot inject its own steering line into
    the model-visible ledger. Optional fields the reducer and renderer read as
    text are validated when present: an unhashable ``run_id`` breaks the
    reducer's identity key, a non-string ``result_brief`` breaks the renderer's
    length bound, and an unknown ``stop_reason`` renders guardrail-cap guidance
    the runtime never stamped.
    """
    if value is None:
        return None
    if isinstance(value, Mapping):
        _reject_overwrite_marker(value, location=location)
        raise HTTPException(status_code=400, detail=f"{location} must be a list of delegation objects")
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail=f"{location} must be a list of delegation objects")
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail=f"{location}[{index}] must be an object")
        for field in ("id", "description", "subagent_type"):
            if not isinstance(entry.get(field), str):
                raise HTTPException(status_code=400, detail=f"{location}[{index}].{field} must be a string")
        if not entry["id"]:
            raise HTTPException(status_code=400, detail=f"{location}[{index}].id must be non-empty")
        status = entry.get("status")
        if not isinstance(status, str) or status not in _DELEGATION_STATUSES:
            raise HTTPException(status_code=400, detail=f"{location}[{index}].status must be one of {', '.join(sorted(_DELEGATION_STATUSES))}")
        for field in ("run_id", "result_brief"):
            optional_text = entry.get(field)
            if optional_text is not None and not isinstance(optional_text, str):
                raise HTTPException(status_code=400, detail=f"{location}[{index}].{field} must be a string or null")
        stop_reason = entry.get("stop_reason")
        if stop_reason is not None and (not isinstance(stop_reason, str) or stop_reason not in SUBAGENT_STOP_REASON_VALUES):
            raise HTTPException(status_code=400, detail=f"{location}[{index}].stop_reason must be one of {', '.join(SUBAGENT_STOP_REASON_VALUES)}")
        normalized.append(dict(entry))
    return normalized


def strip_server_owned_state_metadata(values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and sanitize caller-supplied state values before checkpointing.

    The ``SERVER_OWNED_STATE_CHANNELS`` are rejected. The ``messages`` channel
    is canonicalized to a list of ``BaseMessage``
    objects, rejects external system/developer roles with HTTP 400, and strips
    server-owned metadata. Other channels keep their existing shapes while
    forged metadata and delegation verdicts are removed. ``normalize_input``
    applies the same message boundary to run input.

    The thread-state mutation route writes values straight into a checkpoint,
    so an authenticated client must not be able to persist forged provenance,
    transform trails, or privileged message roles. Every channel is walked
    because middleware-contributed channels can also carry message-like values.
    """
    rejected = SERVER_OWNED_STATE_CHANNELS.intersection(values)
    if rejected:
        raise HTTPException(
            status_code=400,
            detail=f"External {sorted(rejected)[0]} state is not allowed",
        )

    stripped: dict[str, Any] = {}
    for channel, value in values.items():
        if channel == "goal":
            stripped[channel] = _strip_external_metadata_from_message_like(_normalize_external_goal(value, location="values.goal"))
        elif channel == "todos":
            normalized_todos = _normalize_external_todos(value, location="values.todos")
            # Todos keep their extra fields, but they are still caller-supplied
            # channel values: a dedicated validator must not bypass the
            # per-entry metadata strip the generic list branch applies.
            stripped[channel] = None if normalized_todos is None else [_strip_external_metadata_from_message_like(item) for item in normalized_todos]
        elif channel == "messages" and value is not None:
            stripped[channel] = _normalize_input_messages(value, location="values.messages")
        elif channel == "delegations":
            normalized_delegations = _normalize_external_delegations(value, location="values.delegations")
            stripped[channel] = None if normalized_delegations is None else [_strip_external_delegation_verdict(item) for item in normalized_delegations]
        elif channel == "skill_context":
            normalized_skill_context = _normalize_external_skill_context(value, location="values.skill_context")
            stripped[channel] = None if normalized_skill_context is None else [_strip_external_metadata_from_message_like(item) for item in normalized_skill_context]
        elif channel == "promoted":
            # A dedicated validator must not bypass the metadata strip the
            # generic branches apply to caller-supplied channel values.
            stripped[channel] = _strip_external_metadata_from_message_like(_normalize_external_promoted(value, location="values.promoted"))
        elif channel == "tool_artifacts":
            normalized_tool_artifacts = _normalize_external_tool_artifacts(value, location="values.tool_artifacts")
            # Registry entries are rich dicts, so keep the per-entry metadata
            # strip the generic list branch applied: a caller-crafted entry must
            # not smuggle server-owned message metadata into the checkpoint.
            stripped[channel] = None if normalized_tool_artifacts is None else [_strip_external_metadata_from_message_like(item) for item in normalized_tool_artifacts]
        elif channel in ("artifacts", "tool_artifact_processed"):
            # Entries are display paths, so the generic list branch's
            # message-metadata strip is a no-op for them; the shape check
            # replaces that pass rather than skipping a real sanitizer.
            stripped[channel] = _normalize_external_artifacts(value, location=f"values.{channel}")
        elif isinstance(value, list):
            stripped[channel] = [_strip_external_metadata_from_message_like(item) for item in value]
        else:
            stripped[channel] = _strip_external_metadata_from_message_like(value)
    return stripped


def normalize_input(raw_input: dict[str, Any] | None, *, trusted_internal: bool = False) -> dict[str, Any]:
    """Convert LangGraph Platform input format to LangChain state dict.

    Delegates dict→message coercion to ``langchain_core.messages.utils.convert_to_messages``
    so that ``additional_kwargs`` (e.g. uploaded-file metadata — gh #3132), ``id``,
    ``name``, and history roles (ai/tool) survive unchanged. System/developer
    messages require authenticated internal admission; ordinary API credentials
    (including admin and PAT callers) do not grant system-prompt authority. An earlier
    hand-rolled version only forwarded ``content`` and collapsed every role to
    ``HumanMessage``, which silently stripped frontend-supplied attachments.

    Malformed message dicts (missing ``role``/``type``/``content``, unsupported
    role, etc.) raise ``HTTPException(400)`` with the offending index, instead
    of bubbling up as a 500.  The gateway is a system boundary, so per-entry
    validation errors are the right shape for clients to retry against.

    The ``SERVER_OWNED_STATE_CHANNELS`` are also rejected. External callers
    cannot select a provider resource by id, supply host image paths, or forge a
    met goal; trusted internal run admission may carry restored values. A caller
    ``goal`` replaces the goal, so it also clears the previous ``goal_outcome``.

    ``original_user_content``, dynamic-context reminder markers, the transient
    view-image context marker, the execution-only knowledge-scope marker, tool
    receipts, delegated receipt metadata/verdicts, and ``untrusted_input`` are
    server-owned. External callers cannot supply them; trusted internal channel
    calls may preserve metadata they added before invoking this boundary. The
    same applies to the ``delegations`` channel: a caller-supplied ledger entry's
    ``receipt_verdict`` is a forgery and is stripped before the graph runs.

    ``hide_from_ui`` and a human ``summary`` name are the exception: they stay
    caller-owned and are deliberately preserved, because ``hide_from_ui`` is also
    how three frontend senders (quoted conversation context, sidecar context, the
    agent save command) keep a context message out of the transcript, and nothing
    else hides those. What they must not do is tell
    ``is_genuine_user_message`` the framework authored the message, which would
    skip input sanitization — so a caller's message carrying either marker is
    stamped with ``untrusted_input`` instead, and
    ``requires_input_sanitization`` sanitizes it anyway. That key is stripped
    first, so a caller can neither forge nor clear it. HumanInputCard replies need
    no stamp: a valid ``human_input_response`` already makes them genuine.
    """
    if raw_input is None:
        return {}
    if not trusted_internal:
        rejected = SERVER_OWNED_STATE_CHANNELS.intersection(raw_input)
        if rejected:
            raise HTTPException(
                status_code=400,
                detail=f"External {sorted(rejected)[0]} state is not allowed",
            )
    result = raw_input
    messages = raw_input.get("messages")
    if messages is not None:
        converted = _normalize_input_messages(messages, location="input.messages", trusted_internal=trusted_internal)
        result = {**raw_input, "messages": converted}
    if not trusted_internal:
        if "delegations" in result:
            normalized_delegations = _normalize_external_delegations(result["delegations"], location="input.delegations")
            result = {
                **result,
                "delegations": None if normalized_delegations is None else [_strip_external_delegation_verdict(entry) for entry in normalized_delegations],
            }
        if "skill_context" in result:
            result = {**result, "skill_context": _normalize_external_skill_context(result["skill_context"], location="input.skill_context")}
        if "promoted" in result:
            result = {**result, "promoted": _normalize_external_promoted(result["promoted"], location="input.promoted")}
        if "tool_artifacts" in result:
            result = {**result, "tool_artifacts": _normalize_external_tool_artifacts(result["tool_artifacts"], location="input.tool_artifacts")}
        for artifact_channel in ("artifacts", "tool_artifact_processed"):
            if artifact_channel in result:
                result = {**result, artifact_channel: _normalize_external_artifacts(result[artifact_channel], location=f"input.{artifact_channel}")}
        # merge_goal ignores None, so only a goal value replaces the goal.
        if result.get("goal") is not None:
            normalized_goal = _normalize_external_goal(result["goal"], location="input.goal")
            result = {
                **result,
                "goal": _strip_external_metadata_from_message_like(normalized_goal),
                "goal_outcome": None,
            }
        if "todos" in result:
            normalized_todos = _normalize_external_todos(result["todos"], location="input.todos")
            result = {
                **result,
                "todos": None if normalized_todos is None else [_strip_external_metadata_from_message_like(item) for item in normalized_todos],
            }
    return result


def _assign_missing_run_input_message_ids(graph_input: dict[str, Any], *, thread_id: str, idempotency_key: str | None) -> dict[str, Any]:
    """Give the run record and graph the same IDs before add_messages runs.

    Keyed retries must produce the same IDs before run admission compares their
    input. Unkeyed runs get fresh IDs so repeated text remains a new turn.
    Caller-supplied IDs and the original request objects are left untouched.
    """
    messages = graph_input.get("messages")
    if not isinstance(messages, list):
        return graph_input

    used_ids = {message.id for message in messages if isinstance(message, BaseMessage) and message.id}
    assigned = []
    changed = False
    for index, message in enumerate(messages):
        if not isinstance(message, BaseMessage) or message.id:
            assigned.append(message)
            continue
        attempt = 0
        while True:
            if idempotency_key is None:
                message_id = str(uuid.uuid4())
            else:
                name = f"deerflow:run-input:{thread_id}:{idempotency_key}:{index}:{attempt}"
                message_id = str(uuid.uuid5(uuid.NAMESPACE_URL, name))
            if message_id not in used_ids:
                break
            attempt += 1
        used_ids.add(message_id)
        assigned.append(message.model_copy(update={"id": message_id}))
        changed = True
    return {**graph_input, "messages": assigned} if changed else graph_input


def _canonical_run_record_input(
    raw_input: dict[str, Any] | None,
    graph_input: object,
) -> dict[str, Any] | None:
    """Persist the same normalized messages, goal, and todos that cross run admission.

    The run record is a client-visible audit surface. Keeping the original raw
    message or state metadata there would preserve a non-canonical scope even
    though the graph receives the validated form.
    """
    if not isinstance(graph_input, dict):
        return raw_input
    canonical = dict(raw_input or {})
    messages = graph_input.get("messages")
    if isinstance(messages, list):
        canonical["messages"] = [message.model_dump(mode="json") if isinstance(message, BaseMessage) else message for message in messages]
    for key in ("goal", "goal_outcome", "todos", "delegations"):
        if key in graph_input:
            canonical[key] = graph_input[key]
    return canonical


RUN_IDEMPOTENCY_REQUEST_VERSION = 1


def _strict_json_identity(value: Any, active: set[int] | None = None) -> Any:
    """Return a type-preserving, order-stable identity for a JSON value."""
    value_type = type(value)
    if value is None:
        return ["null"]
    if value_type is bool:
        return ["bool", value]
    if value_type is int:
        return ["int", str(value)]
    if value_type is float:
        if not math.isfinite(value):
            raise ValueError("non-finite number")
        return ["float", value.hex()]
    if value_type is str:
        return ["string", value]
    if value_type not in {list, dict}:
        raise TypeError(f"unsupported {value_type.__name__}")

    active = active if active is not None else set()
    identity = id(value)
    if identity in active:
        raise ValueError("cyclic value")
    active.add(identity)
    try:
        if value_type is list:
            return ["array", [_strict_json_identity(item, active) for item in value]]
        if not all(type(key) is str for key in value):
            raise TypeError("object keys must be strings")
        return [
            "object",
            [[key, _strict_json_identity(value[key], active)] for key in sorted(value)],
        ]
    finally:
        active.remove(identity)


def _run_idempotency_request(body: RunCreateRequest) -> dict[str, Any]:
    """Build the versioned request identity persisted for keyed admissions."""
    command = getattr(body, "command", None)
    if not command or command.get("resume") is None:
        return {"version": RUN_IDEMPOTENCY_REQUEST_VERSION, "kind": "input"}
    try:
        identity = _strict_json_identity(command["resume"])
        encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (RecursionError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="command.resume must be a finite, acyclic strict JSON value") from exc
    return {
        "version": RUN_IDEMPOTENCY_REQUEST_VERSION,
        "kind": "resume",
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _legacy_stored_idempotency_request(kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """Read only the exact private identity shape emitted by the old writer."""
    identity = kwargs.get("idempotency_request")
    if not isinstance(identity, dict) or set(identity) != {"version", "kind", "sha256"}:
        return None
    if identity.get("version") != RUN_IDEMPOTENCY_REQUEST_VERSION or identity.get("kind") != "resume":
        return None
    digest = identity.get("sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        return None
    return identity


async def _find_admitted_run_for_idempotency_key(
    run_mgr: RunManager,
    thread_id: str,
    idempotency_key: str,
    *,
    user_id: str | None,
) -> RunRecord | None:
    """Resolve an existing key on this thread and owner before pause checks."""
    before_created_at: str | None = None
    before_run_id: str | None = None
    while True:
        records = await run_mgr.list_by_thread(
            thread_id,
            user_id=user_id,
            limit=100,
            before_created_at=before_created_at,
            before_run_id=before_run_id,
        )
        for record in records:
            if record.idempotency_key == idempotency_key and record.user_id == user_id:
                return record
        if len(records) < 100:
            return None
        cursor = records[-1]
        before_created_at = cursor.created_at
        before_run_id = cursor.run_id


def _is_retryable_resume_start_failure(record: RunRecord | None) -> bool:
    """Whether admission failed before a resume worker could attach."""
    return record is not None and record.status == RunStatus.error and isinstance(record.error, str) and record.error.startswith("Failed to attach run worker:")


async def _discard_failed_resume_admission(request: Request, run_mgr: RunManager, record: RunRecord) -> None:
    """Release a failed admission's key so an identical retry can start work."""
    await get_run_store(request).delete(record.run_id, user_id=record.user_id)
    await run_mgr.cleanup(record.run_id, delay=0)


_DEFAULT_ASSISTANT_ID = "lead_agent"


# Whitelist of run-context keys that the langgraph-compat layer forwards from
# ``body.context`` into the run config. ``config["context"]`` exists in
# LangGraph >=0.6, but these values must be written to both ``configurable``
# (for legacy ``_get_runtime_config`` consumers) and ``context`` because
# LangGraph >=1.1.9 no longer makes ``ToolRuntime.context`` fall back to
# ``configurable`` for consumers like ``setup_agent``.
_CONTEXT_CONFIGURABLE_KEYS: frozenset[str] = frozenset(
    {
        "model_name",
        "tool_approval_mode",
        "mode",
        "mode_default_fields",
        "thinking_enabled",
        "reasoning_effort",
        "is_plan_mode",
        "subagent_enabled",
        "max_concurrent_subagents",
        "max_total_subagents",
        "agent_name",
        "is_bootstrap",
    }
)

# Keys honored only for internally-authenticated callers (the scheduler path).
# ``interaction_mode`` and ``non_interactive`` control clarification availability;
# arbitrary HTTP/IM clients must not be able to force autonomous execution.
_CONTEXT_INTERNAL_CALLER_KEYS: frozenset[str] = frozenset({"interaction_mode", "non_interactive"})

# Server-owned authorization and sandbox lifecycle identity fields. These must
# never be accepted from client-supplied ``body.config.context`` or
# ``body.config.configurable``. They
# are either produced by Gateway auth state, admitted from a separately
# authenticated internal request channel, or reserved for LangGraph Server.
#   ``is_internal``             — derived from ``request.state.auth_source``
#   ``authz_attributes``        — Phase 1A has no Gateway-side producer; cleared.
#   ``channel_user_id``         — accepted only from trusted internal context.
#   ``langgraph_auth_user*``    — populated only by LangGraph Server auth.
#   ``sandbox_*_id``           — created only inside the run/subagent lifecycle.
_SERVER_OWNED_RUNTIME_CONTEXT_KEYS: frozenset[str] = (
    frozenset(
        {
            "is_internal",
            "authz_attributes",
            "channel_user_id",
            "is_subagent",
            "agent_id",
            "__run_loop_detection_recorder",
            "__run_tool_promotion_recorder",
            "__run_tool_progress_recorder",
            "__run_input_control",
            "__tool_approval_runtime",
            "langgraph_auth_user",
            "langgraph_auth_user_id",
            THREAD_INCARNATION_METADATA_GUARD_KEY,
            # Server-owned pinned project snapshot (spec §7.1): resolved once
            # at admission from threads_meta; a client-supplied value must
            # never survive in either run-config section.
            PROJECT_CONTEXT_KEY,
            AGENT_AUTH_CONTEXT_KEY,
            # Obsolete run field. Discard it even on internal requests.
            "github_token",
            MCP_BROWSER_USER_CONTEXT_KEY,
            KNOWLEDGE_SCOPE_KEY,
            KNOWLEDGE_SCOPE_RUNTIME_KEY,
        }
    )
    | SANDBOX_SERVER_OWNED_CONTEXT_KEYS
)

# Keys forwarded from ``body.context`` into ``config['context']`` ONLY (the
# runtime context that becomes ``ToolRuntime.context`` / ``runtime.context``),
# never into ``config['configurable']``. These are read by tools and
# middlewares from ``runtime.context`` and have no reason to live in
# ``configurable``, which is persisted in checkpoints.
#
#   ``disable_clarification`` — set for non-interactive channels (GitHub
#                              webhooks) so ClarificationMiddleware proceeds
#                              instead of dead-ending the run.
#
#   ``channel_name``        — trusted channel identity used by interaction policy.
#
# These are produced server-side by the channel run policies
# (``ChannelManager._apply_channel_policy`` and ``app.gateway.github.run_policy``),
# which reach the Gateway over the internally-authenticated request channel, so
# they are internal-only as well — see :data:`_INTERNAL_ONLY_CONTEXT_KEYS`.
_CONTEXT_RUNTIME_ONLY_KEYS: frozenset[str] = frozenset({"disable_clarification", "channel_name"})

# Public run-only controls are accepted through body.context, not body.config.
_MODEL_SELECTION_CONTEXT_KEYS = frozenset({"subagent_model_name", "model_selection_requested"})

# Every run-context key an external client may never supply, in either section.
# The two sets differ only in *where* a legitimate internal caller's value lands
# (both sections vs. ``context`` alone); their trust requirement is identical.
#
# ``disable_clarification`` is not a milder cousin of ``non_interactive``:
# ``ClarificationMiddleware`` answers every clarification — ``risk_confirmation``
# included — with "proceed without asking" instead of interrupting, and
# ``SandboxMiddleware`` reads the two keys as the same non-interactive signal.
# Accepting it from a client therefore reproduces the effect the
# ``non_interactive`` gate exists to prevent.
_INTERNAL_ONLY_CONTEXT_KEYS: frozenset[str] = _CONTEXT_INTERNAL_CALLER_KEYS | _CONTEXT_RUNTIME_ONLY_KEYS | _SERVER_OWNED_RUNTIME_CONTEXT_KEYS


def strip_internal_context_keys(config: dict[str, Any]) -> None:
    """Drop internal-only keys a non-internal caller smuggled into the run config.

    Gating :func:`merge_run_context_overrides` is not enough on its own:
    ``build_run_config`` copies a client-supplied ``body.config['context']`` /
    ``body.config['configurable']`` verbatim, so the same keys must be scrubbed
    from both sections after the config is assembled.
    """
    for section in ("context", "configurable"):
        value = config.get(section)
        if isinstance(value, dict):
            for key in _INTERNAL_ONLY_CONTEXT_KEYS | _SERVER_OWNED_RUNTIME_CONTEXT_KEYS:
                value.pop(key, None)


def _sanitize_request_client_context(raw: Any) -> dict[str, Any] | None:
    """Sanitize a caller's ``context.client``, logging when fields are dropped.

    The log line carries no values: ``client.name`` and preference values are
    caller-controlled text.
    """
    client = sanitize_client_context(raw)
    if client != raw:
        logger.debug("Dropped or normalized context.client fields from the run request (kept_any=%s)", client is not None)
    return client


def merge_run_context_overrides(config: dict[str, Any], context: Mapping[str, Any] | None, *, internal: bool = False) -> None:
    """Merge whitelisted keys from ``body.context`` into both ``config['configurable']``
    and ``config['context']`` so they are visible to legacy configurable readers and
    to LangGraph ``ToolRuntime.context`` consumers (e.g. the ``setup_agent`` tool —
    see issue #2677).

    ``user_id`` is intentionally propagated into ``config['context']`` in addition to
    the whitelisted keys, so non-web callers (e.g. IM channels) that supply identity in
    ``body.context`` keep it on ``ToolRuntime.context``. It is merged with
    ``setdefault`` so a server-authenticated id stamped by
    :func:`inject_authenticated_user_context` always wins over the client-supplied one.

    :data:`_CONTEXT_INTERNAL_CALLER_KEYS` are also forwarded when ``internal``
    is True; for non-internal callers those keys are dropped from client requests
    by :func:`strip_internal_context_keys`.

    Runtime-only flags such as ``disable_clarification`` are forwarded only for
    internal requests and land exclusively in ``config['context']``.

    Client capability context is runtime-only: it is sanitized and copied into
    ``config['context']['client']`` but never into ``configurable``.
    """
    existing_configurable = config.get("configurable")
    if isinstance(existing_configurable, dict):
        # ``build_run_config`` copies ``body.config['configurable']`` verbatim,
        # and ``configurable`` is persisted in checkpoints.
        existing_configurable.pop("client", None)
        existing_configurable.pop("locale", None)
    existing_runtime_context = config.get("context")
    if isinstance(existing_runtime_context, dict) and "locale" in existing_runtime_context:
        locale = ui_locale(existing_runtime_context)
        existing_runtime_context.pop("locale")
        if locale is not None:
            existing_runtime_context["locale"] = locale
    for section in (existing_configurable, existing_runtime_context):
        if isinstance(section, dict):
            # A previous turn's mode preset only applies when this request sends it again.
            previous_defaults = section.pop("mode_default_fields", None)
            if isinstance(previous_defaults, list):
                for field in ("thinking_enabled", "reasoning_effort"):
                    if field in previous_defaults:
                        section.pop(field, None)
            for key in _MODEL_SELECTION_CONTEXT_KEYS:
                section.pop(key, None)
    if isinstance(existing_runtime_context, dict) and "client" in existing_runtime_context:
        existing_client_context = _sanitize_request_client_context(existing_runtime_context.get("client"))
        if existing_client_context is None:
            existing_runtime_context.pop("client", None)
        else:
            existing_runtime_context["client"] = existing_client_context

    if not context:
        return

    configurable = config.setdefault("configurable", {})
    runtime_context = config.setdefault("context", {})
    if isinstance(mode_fields := context.get("mode_default_fields"), list):
        context = dict(context)
        defaults = [key for key in ("thinking_enabled", "reasoning_effort") if key in mode_fields and key in context]
        for key in defaults:
            # A preset cannot replace an explicit value supplied in body.config.
            if any(isinstance(section, dict) and key in section for section in (configurable, runtime_context)):
                context.pop(key)
        context["mode_default_fields"] = [key for key in defaults if key in context]
    # UI language is public request data, never a checkpoint default. An
    # explicit invalid/null value clears a legacy config.context preference.
    if "locale" in context and isinstance(runtime_context, dict):
        runtime_context.pop("locale", None)
        locale = ui_locale(context)
        if locale is not None:
            runtime_context["locale"] = locale
    keys = _CONTEXT_CONFIGURABLE_KEYS | _CONTEXT_INTERNAL_CALLER_KEYS if internal else _CONTEXT_CONFIGURABLE_KEYS
    for key in keys:
        if key in context:
            if isinstance(configurable, dict):
                configurable.setdefault(key, context[key])
            if isinstance(runtime_context, dict):
                runtime_context.setdefault(key, context[key])
    # Explicit choices belong to this run, never to checkpoint defaults. Model
    # use is authorized against the authenticated identity during assembly and
    # again at child dispatch; these fields grant no additional permissions.
    for key in _MODEL_SELECTION_CONTEXT_KEYS:
        if key in context:
            value = context[key]
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise HTTPException(status_code=400, detail="A configured model name is required.")
            if isinstance(runtime_context, dict):
                runtime_context[key] = value
    if "model_selection_requested" in context and (context.get("model_name") != context["model_selection_requested"] or not isinstance(runtime_context, dict) or runtime_context.get("model_name") != context["model_selection_requested"]):
        raise HTTPException(status_code=400, detail="model_selection_requested must match model_name in context.")
    # Runtime-only flags land in ``config['context']``
    # only — never ``configurable`` (which is persisted in checkpoints) — and only
    # for internal callers, the sole legitimate producers.
    if internal:
        for key in _CONTEXT_RUNTIME_ONLY_KEYS:
            if key in context and isinstance(runtime_context, dict):
                runtime_context.setdefault(key, context[key])
    if "user_id" in context and isinstance(runtime_context, dict):
        runtime_context.setdefault("user_id", context["user_id"])

    if "client" in context:
        client_context = _sanitize_request_client_context(context["client"])
        if client_context is not None and isinstance(runtime_context, dict):
            runtime_context.setdefault("client", client_context)


DEFAULT_AGENT_SETUP_FORBIDDEN_DETAIL = "Only an admin can set up the default agent. Put agent_name in the run context to set up your own custom agent."


def is_default_agent_bootstrap(config: Mapping[str, Any]) -> bool:
    """Whether this run's ``setup_agent`` would write the default agent's SOUL.md.

    The lead agent binds ``setup_agent`` when ``is_bootstrap`` is set in either
    run-config section. The tool reads ``agent_name`` from the runtime context
    alone and writes the shared ``{base_dir}/SOUL.md`` when it is absent, so
    that is the value checked here. A name only in ``configurable`` still
    reaches agent assembly but not the tool, so it does not count.
    """
    configurable = config.get("configurable")
    runtime_context = config.get("context")
    sections = [section for section in (configurable, runtime_context) if isinstance(section, Mapping)]
    if not any(section.get("is_bootstrap") for section in sections):
        return False
    return not (isinstance(runtime_context, Mapping) and runtime_context.get("agent_name"))


async def may_set_up_default_agent(request: Request, internal_owner_user: Any | None) -> bool:
    """Whether the caller may replace the default agent's SOUL.md.

    That file is not owned by any user: every user's default agent reads it into
    its system prompt. Replacing it is therefore a deployment-wide write and
    needs an admin, like the other admin-only routes. An internal caller (an IM
    channel or the scheduler) acts for the owner it names, so the owner's role
    decides, and a request without a resolved owner is refused.
    """
    if getattr(getattr(request.state, "user", None), "system_role", None) == INTERNAL_SYSTEM_ROLE:
        return getattr(internal_owner_user, "system_role", None) == "admin"
    return await is_admin_user(request)


async def resolve_trusted_internal_owner_for_attribution(request: Request, owner_user_id: str | None) -> Any | None:
    """Resolve the DeerFlow user used only for trusted internal attribution."""

    if not owner_user_id:
        return None
    user = getattr(request.state, "user", None)
    if getattr(user, "system_role", None) != INTERNAL_SYSTEM_ROLE:
        return None
    try:
        return await get_local_provider().get_user(owner_user_id)
    except Exception:
        logger.exception("Failed to resolve trusted internal owner %s", sanitize_log_param(owner_user_id))
        return None


def inject_authenticated_user_context(
    config: dict[str, Any],
    request: Request,
    *,
    internal_owner_user: Any | None = None,
    request_context: Mapping[str, Any] | None = None,
) -> None:
    """Stamp the authenticated user into the run context for background tools.

    Tool execution may happen after the request handler has returned, so tools
    that persist user-scoped files should not rely only on ambient ContextVars.
    The value comes from server-side auth state, never from client context.

    ``request_context.channel_user_id`` is the sole exception: it is honored
    only after ``request.state.auth_source`` proves the caller is internal.
    Values copied through the free-form RunnableConfig are always cleared.
    """

    # --- Server-owned authorization and sandbox lifecycle identity fields ---
    # Clear any client-forged values from both config sections, then write the
    # authoritative is_internal. This runs before ALL early returns so that
    # even user_id-is-None paths get a defined is_internal value.
    runtime_context = config.setdefault("context", {})
    if not isinstance(runtime_context, dict):
        raise TypeError("run context must be a mapping")
    for key in _SERVER_OWNED_RUNTIME_CONTEXT_KEYS:
        runtime_context.pop(key, None)
    configurable = config.get("configurable")
    if isinstance(configurable, dict):
        for key in _SERVER_OWNED_RUNTIME_CONTEXT_KEYS:
            configurable.pop(key, None)
    auth_source = getattr(getattr(request, "state", None), "auth_source", None)
    # ``user_id`` is server-owned for EXTERNAL callers: it now selects which
    # user's credential user-scoped MCP auth injects, so a client-forged value
    # must never survive any early return below — scrub it here and restamp it
    # only from ``request.state.user``. Internal callers (IM channels, the
    # scheduler) are the deliberate exception: they authenticate their own end
    # users and supply that identity in run context (PR #3294), which the
    # internal-role branch below preserves.
    user = getattr(getattr(request, "state", None), "user", None)
    if auth_source != AUTH_SOURCE_INTERNAL and getattr(user, "system_role", None) != INTERNAL_SYSTEM_ROLE:
        runtime_context.pop("user_id", None)
        if isinstance(configurable, dict):
            configurable.pop("user_id", None)
    runtime_context["is_internal"] = auth_source == AUTH_SOURCE_INTERNAL
    if auth_source == AUTH_SOURCE_INTERNAL and request_context is not None:
        channel_user_id = request_context.get("channel_user_id")
        if channel_user_id is not None:
            runtime_context["channel_user_id"] = channel_user_id

    user = getattr(request.state, "user", None)
    user_id = getattr(user, "id", None)
    if user_id is None:
        return

    if getattr(user, "system_role", None) == INTERNAL_SYSTEM_ROLE:
        runtime_context = config.setdefault("context", {})
        if not isinstance(runtime_context, dict):
            return
        if internal_owner_user is None:
            runtime_context.pop("user_role", None)
            runtime_context.pop("oauth_provider", None)
            runtime_context.pop("oauth_id", None)
            return
        owner_user_id = getattr(internal_owner_user, "id", None)
        if owner_user_id is not None:
            runtime_context["user_id"] = str(owner_user_id)
        runtime_context["user_role"] = getattr(internal_owner_user, "system_role", None)
        runtime_context["oauth_provider"] = getattr(internal_owner_user, "oauth_provider", None)
        runtime_context["oauth_id"] = getattr(internal_owner_user, "oauth_id", None)
        return

    runtime_context = config.setdefault("context", {})
    if isinstance(runtime_context, dict):
        runtime_context["user_id"] = str(user_id)
        runtime_context["user_role"] = getattr(user, "system_role", None)
        runtime_context["oauth_provider"] = getattr(user, "oauth_provider", None)
        runtime_context["oauth_id"] = getattr(user, "oauth_id", None)


def resolve_agent_factory(assistant_id: str | None):
    """Resolve the agent factory callable from config.

    Custom agents are implemented as ``lead_agent`` + an ``agent_name``
    injected into ``configurable`` or ``context`` — see
    :func:`build_run_config`.  All ``assistant_id`` values therefore map to the
    same factory; the routing happens inside the assembly when it reads
    ``cfg["agent_name"]``.

    The result is ``assemble_lead_agent``, which returns a
    ``LeadAgentAssembly(graph, descriptor)`` rather than a bare graph, so every
    consumer must unwrap ``.graph``. A third-party factory that still returns a
    bare graph keeps working: the unwrap sites are type-checked, not assumed.
    """
    from deerflow.agents.lead_agent.agent import assemble_lead_agent

    return assemble_lead_agent


# Lead-agent recursion budget bounds. The Gateway must NOT trust a
# client-supplied ``recursion_limit`` verbatim: an arbitrarily large value lets
# a single run execute unbounded LangGraph super-steps (each at least one LLM
# call), enabling runaway API cost / DoS. ``_DEFAULT_RECURSION_LIMIT`` is the
# fallback when app config cannot be loaded; the normal server default and hard
# ceiling are configurable via ``AppConfig.recursion_limit`` and
# ``AppConfig.max_recursion_limit``.
_DEFAULT_RECURSION_LIMIT = 100
_DEFAULT_MAX_RECURSION_LIMIT = 1000


def _resolve_gateway_recursion_limits(app_config: AppConfig | None = None) -> tuple[int, int]:
    """Resolve the run default and ceiling from one hot-reloaded snapshot."""
    try:
        if app_config is None:
            app_config = get_app_config()
        raw = app_config.recursion_limit
        max_limit = app_config.max_recursion_limit
        if raw > max_limit:
            logger.warning(
                "recursion_limit %d exceeds max_recursion_limit %d; clamped to %d for Gateway runs",
                raw,
                max_limit,
                max_limit,
            )
        return min(raw, max_limit), max_limit
    except Exception:
        logger.warning(
            "failed to load app config; falling back to recursion_limit=%d and max_recursion_limit=%d for Gateway runs",
            _DEFAULT_RECURSION_LIMIT,
            _DEFAULT_MAX_RECURSION_LIMIT,
        )
        return _DEFAULT_RECURSION_LIMIT, _DEFAULT_MAX_RECURSION_LIMIT


def _resolve_max_recursion_limit() -> int:
    """Resolve the clamp ceiling from ``AppConfig.max_recursion_limit``.

    Falls back to ``_DEFAULT_MAX_RECURSION_LIMIT`` when the app config cannot be
    loaded (e.g. no ``config.yaml`` in a bare unit-test environment) so that the
    clamp still applies rather than crashing the run-config assembly.
    """
    try:
        return get_app_config().max_recursion_limit
    except Exception:
        return _DEFAULT_MAX_RECURSION_LIMIT


def _resolve_scheduler_recursion_limit() -> int:
    """Resolve the scheduled-run recursion_limit from ``AppConfig.scheduler``.

    Falls back to ``_DEFAULT_RECURSION_LIMIT`` when the app config cannot be
    loaded so a missing ``config.yaml`` in tests still launches with the server
    default rather than crashing dispatch. The value is clamped to
    ``max_recursion_limit`` here, at dispatch, so an operator value above the
    ceiling never reaches ``build_run_config`` as an unclamped value — which
    would otherwise be misattributed as a "client" overage and emit a
    ``clamped client recursion_limit`` warning on every scheduled run.
    ``build_run_config`` keeps its own clamp for genuine client-supplied
    bodies (defense in depth; its warning then only fires for real clients).

    Both silent paths now emit an operator-visible warning: the pre-clamp
    (operator value above ``max_recursion_limit``) and the config-load failure
    fallback (``_DEFAULT_RECURSION_LIMIT`` returned instead of the operator
    value).
    """
    try:
        raw = get_app_config().scheduler.recursion_limit
        max_limit = _resolve_max_recursion_limit()
        if raw > max_limit:
            logger.warning(
                "scheduler.recursion_limit %d exceeds max_recursion_limit %d; clamped to %d for scheduled runs",
                raw,
                max_limit,
                max_limit,
            )
        return min(raw, max_limit)
    except Exception:
        logger.warning(
            "failed to load app config; falling back to recursion_limit=%d for scheduled runs",
            _DEFAULT_RECURSION_LIMIT,
        )
        return _DEFAULT_RECURSION_LIMIT


def _clamp_recursion_limit(value: Any, max_limit: int, default_limit: int) -> int:
    """Clamp a client-supplied ``recursion_limit`` into a safe server range.

    Non-integer values (including ``bool``, an ``int`` subclass) and non-positive
    values fall back to the configured default; valid positive integers are
    capped at ``max_limit`` (from ``AppConfig.max_recursion_limit``).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return default_limit
    return min(value, max_limit)


# Error details echo caller-supplied agent names; bound them so an oversized
# value cannot bloat the response or any log line that records the detail.
_MAX_ECHOED_AGENT_NAME_CHARS = 200


def custom_agent_name(assistant_id: str | None, *, field: str = "assistant_id") -> str | None:
    """Return the custom agent *assistant_id* selects, or ``None`` for the lead agent.

    Custom names are normalized (trimmed, lowercased, ``_`` to ``-``) and must
    then contain only letters, digits and hyphens. *field* names the request
    field in the error message.

    Raises:
        ValueError: *assistant_id* cannot name an agent.
    """
    if not assistant_id or assistant_id == _DEFAULT_ASSISTANT_ID:
        return None
    normalized = assistant_id.strip().lower().replace("_", "-")
    if not normalized or not re.fullmatch(r"[a-z0-9-]+", normalized):
        raise ValueError(f"Invalid {field} {assistant_id!r:.{_MAX_ECHOED_AGENT_NAME_CHARS}}: must contain only letters, digits, and hyphens after normalization.")
    return normalized


def build_run_config(
    thread_id: str,
    request_config: dict[str, Any] | None,
    metadata: dict[str, Any] | None,
    *,
    assistant_id: str | None = None,
    app_config: AppConfig | None = None,
) -> dict[str, Any]:
    """Build a RunnableConfig dict for the agent.

    When *assistant_id* refers to a custom agent (anything other than
    ``"lead_agent"`` / ``None``), the name is forwarded as ``agent_name`` in
    both ``configurable`` and ``context`` so it is visible to legacy
    configurable readers and to LangGraph ``ToolRuntime.context`` consumers
    (e.g. the ``setup_agent`` tool, which since LangGraph >=1.1.9 no longer
    falls back from ``context`` to ``configurable``).  An explicit
    ``agent_name`` in either container takes precedence over the value
    derived from ``assistant_id``.  ``make_lead_agent`` reads this key to
    load the matching ``agents/<name>/SOUL.md`` and per-agent config —
    without it the agent silently runs as the default lead agent.

    This mirrors the channel manager's ``_resolve_run_params`` logic. IM
    channel runs send no ``recursion_limit`` unless their session config or
    channel policy sets one, so they get the same configured default here.

    *app_config* is the snapshot the recursion limits come from; without it
    they are read through ``get_app_config()``, which does file IO.
    """
    # Lead-agent recursion budget (LangGraph super-steps for the lead graph
    # only). Independent of subagent depth: a `task()` dispatch runs the whole
    # subagent inside ONE lead tools-node step, and subagents enforce their own
    # limit via `subagents.max_turns`. Do not conflate this budget with the
    # general-purpose subagent's max_turns.
    default_recursion_limit, max_recursion_limit = _resolve_gateway_recursion_limits(app_config)
    config: dict[str, Any] = {"recursion_limit": default_recursion_limit}
    if request_config:
        caller_configurable = request_config.get("configurable")
        if caller_configurable is not None and not isinstance(caller_configurable, Mapping):
            raise ValueError("request config 'configurable' must be a mapping or null.")
        # LangGraph >= 0.6.0 introduced ``context`` as the preferred way to
        # pass thread-level data and rejects requests that include both
        # ``configurable`` and ``context``.  If the caller already sends
        # ``context``, honour it and skip our own ``configurable`` dict.
        if "context" in request_config:
            if "configurable" in request_config:
                logger.warning(
                    "build_run_config: client sent both 'context' and 'configurable'; preferring 'context' (LangGraph >= 0.6.0). thread_id=%s, caller_configurable keys=%s",
                    thread_id,
                    list((caller_configurable or {}).keys()),
                )
            context_value = request_config["context"]
            if context_value is None:
                context = {}
            elif isinstance(context_value, Mapping):
                # Strip caller-supplied ``__``-prefixed keys: those are the
                # harness's private run-context channels (skill secret-binding
                # sources, the active-secret set, the run journal). A caller must
                # not be able to seed them and forge internal state — e.g. a
                # forged ``__slash_skill_secret_source`` would otherwise bypass the
                # skill enabled/allowlist/declaration gates (#3938). Legitimate
                # caller keys (``secrets``, ``user_id``, model overrides) never use
                # the ``__`` prefix.
                context = {key: value for key, value in context_value.items() if not (isinstance(key, str) and key.startswith("__"))}
            else:
                raise ValueError("request config 'context' must be a mapping or null.")
            context["thread_id"] = thread_id
            config["context"] = context
            # The checkpointer always scopes state by configurable["thread_id"],
            # regardless of whether the caller drives the run via context (e.g.
            # request-scoped secrets, #3861). thread_id comes from the URL path,
            # not caller config, so mirror it here while keeping secret-bearing
            # context keys out of configurable.
            config["configurable"] = {"thread_id": thread_id}
        else:
            configurable = {"thread_id": thread_id}
            configurable.update(caller_configurable or {})
            configurable["thread_id"] = thread_id
            config["configurable"] = configurable
        for k, v in request_config.items():
            if k not in ("configurable", "context"):
                config[k] = v
        # Never trust a client-supplied recursion_limit verbatim: clamp it to a
        # safe server range so a single run cannot execute unbounded LangGraph
        # super-steps (runaway LLM cost / DoS). Applied after the passthrough so
        # it overrides whatever the client sent.
        if "recursion_limit" in request_config:
            clamped = _clamp_recursion_limit(request_config["recursion_limit"], max_recursion_limit, default_recursion_limit)
            if clamped != request_config["recursion_limit"]:
                logger.warning(
                    "build_run_config: clamped client recursion_limit %r -> %d (max %d). thread_id=%s",
                    request_config["recursion_limit"],
                    clamped,
                    max_recursion_limit,
                    thread_id,
                )
            config["recursion_limit"] = clamped
    else:
        config["configurable"] = {"thread_id": thread_id}

    # Inject custom agent name when the caller specified a non-default assistant.
    # Honour an explicit agent_name in either runtime options container.
    normalized = custom_agent_name(assistant_id)
    if normalized is not None:
        configurable = config.setdefault("configurable", {})
        runtime_context = config.setdefault("context", {})
        explicit_agent_name: str | None = None
        if isinstance(configurable, dict) and isinstance(configurable.get("agent_name"), str):
            explicit_agent_name = configurable["agent_name"]
        elif isinstance(runtime_context, dict) and isinstance(runtime_context.get("agent_name"), str):
            explicit_agent_name = runtime_context["agent_name"]
        effective_agent_name = explicit_agent_name or normalized
        if isinstance(configurable, dict):
            configurable["agent_name"] = effective_agent_name
        if isinstance(runtime_context, dict):
            runtime_context["agent_name"] = effective_agent_name
        config.setdefault("run_name", resolve_root_run_name(config, normalized))
    for section in ("configurable", "context"):
        external_values = config.get(section)
        if isinstance(external_values, dict):
            external_values.pop(INTERNAL_CHECKPOINT_MODE_KEY, None)

    if metadata:
        # Merged onto a copy: config["metadata"] is the same dict object as the
        # caller's body.config["metadata"] (the passthrough above copies
        # references), and an in-place update would write server-stamped keys
        # -- the trace id -- through into the request body that is persisted
        # and echoed as the run's kwargs.
        existing_metadata = config.get("metadata")
        merged_metadata = dict(existing_metadata) if isinstance(existing_metadata, dict) else {}
        merged_metadata.update(metadata)
        config["metadata"] = merged_metadata
    return config


def build_checkpoint_state_mutation_accessor(
    request: Request,
    *,
    thread_id: str,
    as_node: str,
    checkpoint_id: str | None = None,
    checkpoint_ns: str = "",
    state_schema: Any | None = None,
) -> tuple[CheckpointStateAccessor, dict[str, Any]]:
    """Build a state-only graph whose writer node finishes immediately.

    ``state_schema`` should be the thread's effective schema (from
    :func:`graph_state_schema` on the assistant graph) whenever the write
    carries materialized state; with the base-schema fallback, channels
    contributed by custom middleware are silently discarded.
    """
    mode = getattr(request.app.state, "checkpoint_channel_mode", "full")
    config: dict[str, Any] = {
        "configurable": {
            "thread_id": thread_id,
            "checkpoint_ns": checkpoint_ns,
        }
    }
    if checkpoint_id is not None:
        config["configurable"]["checkpoint_id"] = checkpoint_id
    inject_checkpoint_mode(config, mode)

    graph = build_state_mutation_graph(as_node, mode, state_schema)
    accessor = CheckpointStateAccessor.bind(
        graph,
        get_checkpointer(request),
        store=getattr(request.app.state, "store", None),
        mode=mode,
        direct_namespace=True,
    )
    return accessor, config


# Cache of factory-built accessor graphs. Accessor operations (aget_state /
# aupdate_state) never execute graph nodes or middleware, so per-request
# variations (user, model, skills) cannot affect materialization semantics;
# the compiled graph is stable per (assistant_id, mode, snapshot_frequency,
# app_config). The
# factory and app_config identities are re-validated on every call so patched
# factories take effect immediately and a config.yaml hot-reload (which
# rebuilds the AppConfig object) never serves a stale compiled graph — the
# cached reference keeps the old config alive, so id-reuse cannot produce a
# false hit. Bounded: cleared when too many distinct assistants appear. The
# cap is configurable (database.checkpoint_graph_cache.accessor_graph_max)
# and re-read on every eviction check, so a hot-reload takes effect without
# a restart.
_STATE_ACCESSOR_GRAPH_CACHE_MAX = 64
_state_accessor_graph_cache: dict[tuple[str | None, str, int | None], tuple[Any, Any, Any]] = {}
_state_accessor_graph_cache_lock = threading.Lock()
_state_accessor_graph_build_locks = KeyedLockTable[tuple[str | None, str, int | None]]()


def _accessor_graph_cache_max(app_config: Any) -> int:
    return resolve_checkpoint_graph_cache_max(
        getattr(app_config, "database", None),
        "accessor_graph_max",
        _STATE_ACCESSOR_GRAPH_CACHE_MAX,
    )


def _cached_state_accessor_graph(key: tuple[str | None, str, int | None], agent_factory: Any, app_config: Any) -> Any | None:
    with _state_accessor_graph_cache_lock:
        cached = _state_accessor_graph_cache.get(key)
        if cached is not None and cached[0] is agent_factory and cached[1] is app_config:
            return cached[2]
    return None


def _cache_state_accessor_graph(key: tuple[str | None, str, int | None], agent_factory: Any, app_config: Any, graph: Any) -> None:
    with _state_accessor_graph_cache_lock:
        if len(_state_accessor_graph_cache) >= _accessor_graph_cache_max(app_config):
            _state_accessor_graph_cache.clear()
        _state_accessor_graph_cache[key] = (agent_factory, app_config, graph)


def _build_state_accessor_graph(agent_factory: Any, config: dict[str, Any]) -> Any:
    agent_result = agent_factory(config=config)
    try:
        from deerflow.agents.lead_agent.agent import unwrap_agent_graph

        return unwrap_agent_graph(agent_result)
    except Exception:
        # A custom factory must keep working even if importing the lead
        # assembly type fails.
        return agent_result


def _state_accessor_graph(agent_factory: Any, assistant_id: str | None, mode: str, snapshot_frequency: int | None, config: dict[str, Any]) -> Any:
    app_config = (config.get("context") or {}).get("app_config")
    key = (assistant_id, mode, snapshot_frequency)
    cached = _cached_state_accessor_graph(key, agent_factory, app_config)
    if cached is not None:
        return cached

    # Construction runs on assembly-pool threads, so same-key cold misses are
    # serialized with a thread lock. The re-check under the lock makes
    # overlapping first readers run the factory exactly once; a waiter whose
    # factory or app-config identity changed while it waited still rebuilds,
    # preserving identity-based cache invalidation.
    with _state_accessor_graph_build_locks.hold(key):
        cached = _cached_state_accessor_graph(key, agent_factory, app_config)
        if cached is not None:
            return cached
        graph = _build_state_accessor_graph(agent_factory, config)
        _cache_state_accessor_graph(key, agent_factory, app_config, graph)
        return graph


class _RawCheckpointSnapshot:
    """StateSnapshot-shaped view over a raw checkpoint tuple (full mode only).

    ``next``/``tasks`` are not derivable without the compiled graph and
    degrade to empty; everything the read endpoints serialize (values,
    metadata, config ancestry, created_at) comes straight from the tuple.
    """

    __slots__ = ("checkpoint_exists", "config", "values", "metadata", "parent_config", "created_at", "tasks", "tasks_known", "next", "channel_versions")

    def __init__(self, config: dict[str, Any], tup: Any | None) -> None:
        self.checkpoint_exists = tup is not None
        self.config = getattr(tup, "config", None) or config
        checkpoint = getattr(tup, "checkpoint", None) or {}
        self.values = dict(checkpoint.get("channel_values") or {})
        self.metadata = dict(getattr(tup, "metadata", None) or {})
        self.parent_config = getattr(tup, "parent_config", None)
        self.created_at = checkpoint.get("ts") or self.metadata.get("created_at", "")
        self.tasks: tuple = ()
        self.tasks_known = False
        self.next: tuple = ()
        versions = checkpoint.get("channel_versions")
        self.channel_versions = dict(versions) if isinstance(versions, dict) else None


class _RawCheckpointReadAccessor:
    """Degraded full-mode read accessor for when the agent factory is down.

    Full-mode checkpoints persist complete ``channel_values``, so reads do not
    need the compiled graph. The fail-closed delta gate still applies: delta
    checkpoints are rejected with :class:`CheckpointModeMismatchError` instead
    of being served as partial state. Writes are unsupported — mutation paths
    keep using the graph-backed accessor.
    """

    def __init__(self, checkpointer: Any, mode: str) -> None:
        self.checkpointer = checkpointer
        self.mode = mode

    @staticmethod
    def _gate(tup: Any) -> None:
        if checkpoint_tuple_uses_delta(tup):
            raise CheckpointModeMismatchError("Thread requires delta mode; materialize and convert its checkpoints before using full mode.")

    async def aget(self, config: dict[str, Any]) -> _RawCheckpointSnapshot:
        tup = await self.checkpointer.aget_tuple(config)
        self._gate(tup)
        return _RawCheckpointSnapshot(config, tup)

    async def ahistory(self, config: dict[str, Any], *, limit: int | None = None) -> list[_RawCheckpointSnapshot]:
        if limit is not None and limit <= 0:
            return []
        result: list[_RawCheckpointSnapshot] = []
        before = None
        walk_config = config
        if config.get("configurable", {}).get("checkpoint_id"):
            # Pregel's get_state_history treats config.checkpoint_id as the
            # inclusive start of the walk, while alist(before=...) is
            # exclusive — fetch the anchor explicitly so the degraded path
            # matches the graph path.
            before = config
            walk_config = {
                **config,
                "configurable": {k: v for k, v in config.get("configurable", {}).items() if k != "checkpoint_id"},
            }
            anchor = await self.checkpointer.aget_tuple(before)
            self._gate(anchor)
            if anchor is not None:
                result.append(_RawCheckpointSnapshot(config, anchor))
        if limit is None or len(result) < limit:
            remaining = None if limit is None else limit - len(result)
            async for tup in self.checkpointer.alist(walk_config, before=before, limit=remaining):
                self._gate(tup)
                result.append(_RawCheckpointSnapshot(config, tup))
                if limit is not None and len(result) >= limit:
                    break
        return result


def build_checkpoint_state_accessor(
    request: Request,
    *,
    thread_id: str,
    assistant_id: str | None = None,
    checkpoint_id: str | None = None,
    checkpoint_ns: str = "",
) -> tuple[CheckpointStateAccessor, dict[str, Any]]:
    """Build the mode-selected lead graph used for materialized checkpoint state."""
    ctx = get_run_context(request)
    try:
        custom_agent_name(assistant_id)
    except ValueError:
        # Thread creation did not always validate assistant_id, so a stored
        # one may name no agent. Run creation rejects such a name, so no run
        # ran as it: read with the lead agent's schema instead of failing.
        logger.warning("Thread %s records an invalid assistant_id; reading its state with the lead agent schema", sanitize_log_param(thread_id))
        assistant_id = None
    config = build_run_config(thread_id, None, None, assistant_id=assistant_id)
    configurable = config.setdefault("configurable", {})
    configurable["checkpoint_ns"] = checkpoint_ns
    if checkpoint_id is not None:
        configurable["checkpoint_id"] = checkpoint_id

    if ctx.app_config is not None:
        config.setdefault("context", {})["app_config"] = ctx.app_config
    inject_checkpoint_mode(config, ctx.checkpoint_channel_mode)

    agent_factory = resolve_agent_factory(assistant_id)
    try:
        graph = _state_accessor_graph(
            agent_factory,
            assistant_id,
            ctx.checkpoint_channel_mode,
            getattr(ctx, "checkpoint_snapshot_frequency", None),
            config,
        )
    except Exception:
        if ctx.checkpoint_channel_mode != "full":
            # Delta materialization needs the graph's channel table; there is
            # no degraded path. Surface the factory failure as-is.
            raise
        # Full-mode checkpoints carry complete channel_values: degrade to raw
        # checkpointer reads so state endpoints survive a broken agent factory
        # (bad model config, MCP server down, misconfigured skill).
        logger.warning(
            "Agent factory unavailable for thread %s; falling back to raw checkpointer reads",
            thread_id,
            exc_info=True,
        )
        return _RawCheckpointReadAccessor(ctx.checkpointer, ctx.checkpoint_channel_mode), config
    accessor = CheckpointStateAccessor.bind(
        graph,
        ctx.checkpointer,
        store=ctx.store,
        mode=ctx.checkpoint_channel_mode,
    )
    return accessor, config


async def abuild_checkpoint_state_accessor(
    request: Request,
    *,
    thread_id: str,
    assistant_id: str | None = None,
    checkpoint_id: str | None = None,
    checkpoint_ns: str = "",
) -> tuple[CheckpointStateAccessor, dict[str, Any]]:
    """Async variant of :func:`build_checkpoint_state_accessor`.

    Identical accessor construction, but the agent-factory assembly — which
    re-enters ``get_available_tools()`` and may block on MCP cache
    initialization — runs off-loop on the dedicated assembly pool so the
    Gateway event loop keeps making progress (issue #5172). Repeat calls hit
    ``_state_accessor_graph_cache`` and only pay the thread hop; overlapping
    cold readers with the same cache key are serialized per key so the
    factory runs exactly once, and a reader whose factory or app-config
    identity changed while it waited rebuilds instead of reusing the
    winner's graph.
    """
    kwargs: dict[str, Any] = {
        "thread_id": thread_id,
        "assistant_id": assistant_id,
        "checkpoint_id": checkpoint_id,
    }
    if checkpoint_ns:
        kwargs["checkpoint_ns"] = checkpoint_ns
    return await run_assembly(build_checkpoint_state_accessor, request, **kwargs)


async def resolve_thread_assistant_id(
    request: Request,
    thread_id: str,
    *,
    fail_closed: bool = False,
) -> str | None:
    """Return the assistant_id recorded in thread metadata, or ``None``.

    Missing records degrade to ``None`` (the default lead agent). Store
    failures do the same for read callers, while mutation callers set
    ``fail_closed`` so they cannot compile a write graph with the wrong schema.
    """
    from app.gateway.deps import get_thread_store

    try:
        thread_store = get_thread_store(request)
        record = await thread_store.get(thread_id)
    except Exception:
        logger.warning("Failed to resolve assistant_id for thread %s", thread_id, exc_info=True)
        if fail_closed:
            raise
        return None
    return record.get("assistant_id") if isinstance(record, dict) else None


async def build_thread_checkpoint_state_accessor(
    request: Request,
    *,
    thread_id: str,
    checkpoint_id: str | None = None,
    checkpoint_ns: str = "",
    fail_closed: bool = False,
) -> tuple[CheckpointStateAccessor, dict[str, Any]]:
    """Single resolution boundary for state endpoints.

    Thread metadata -> assistant_id -> effective assistant graph. Materializing
    with the default lead schema would drop channels contributed by a custom
    ``AgentMiddleware.state_schema`` from the response.
    """
    assistant_id = await resolve_thread_assistant_id(request, thread_id, fail_closed=fail_closed)
    kwargs: dict[str, Any] = {
        "thread_id": thread_id,
        "assistant_id": assistant_id,
        "checkpoint_id": checkpoint_id,
    }
    if checkpoint_ns:
        kwargs["checkpoint_ns"] = checkpoint_ns
    return await abuild_checkpoint_state_accessor(request, **kwargs)


async def build_thread_checkpoint_state_mutation_accessor(
    request: Request,
    *,
    thread_id: str,
    as_node: str,
    checkpoint_id: str | None = None,
    checkpoint_ns: str = "",
) -> tuple[CheckpointStateAccessor, dict[str, Any]]:
    """Mutation accessor compiled with the thread's effective state schema.

    Derives the schema through :func:`build_thread_checkpoint_state_accessor`
    so writes carrying materialized state do not silently discard
    extension-owned channels.
    """
    read_kwargs: dict[str, Any] = {
        "thread_id": thread_id,
        "checkpoint_id": checkpoint_id,
        "fail_closed": True,
    }
    if checkpoint_ns:
        read_kwargs["checkpoint_ns"] = checkpoint_ns
    read_accessor, _read_config = await build_thread_checkpoint_state_accessor(request, **read_kwargs)
    state_schema = graph_state_schema(getattr(read_accessor, "graph", None))
    mutation_kwargs: dict[str, Any] = {
        "thread_id": thread_id,
        "as_node": as_node,
        "checkpoint_id": checkpoint_id,
        "state_schema": state_schema,
    }
    if checkpoint_ns:
        mutation_kwargs["checkpoint_ns"] = checkpoint_ns
    return build_checkpoint_state_mutation_accessor(request, **mutation_kwargs)


async def apply_checkpoint_to_run_config(
    config: dict[str, Any],
    *,
    body: Any,
    thread_id: str,
    request: Request,
) -> None:
    """Validate an optional run checkpoint and attach it to RunnableConfig."""
    checkpoint = getattr(body, "checkpoint", None)
    checkpoint_id = getattr(body, "checkpoint_id", None)
    checkpoint_ns = ""
    checkpoint_map = None

    if checkpoint:
        if not isinstance(checkpoint, Mapping):
            raise HTTPException(status_code=400, detail="checkpoint must be an object")
        checkpoint_thread_id = checkpoint.get("thread_id")
        if checkpoint_thread_id is not None and str(checkpoint_thread_id) != thread_id:
            raise HTTPException(status_code=400, detail="checkpoint thread_id does not match request thread_id")
        raw_checkpoint_id = checkpoint.get("checkpoint_id")
        if raw_checkpoint_id:
            checkpoint_id = str(raw_checkpoint_id)
        raw_checkpoint_ns = checkpoint.get("checkpoint_ns")
        if raw_checkpoint_ns is not None:
            checkpoint_ns = str(raw_checkpoint_ns)
        checkpoint_map = checkpoint.get("checkpoint_map")

    if not checkpoint_id:
        return

    read_config: dict[str, Any] = {
        "configurable": {
            "thread_id": thread_id,
            "checkpoint_ns": checkpoint_ns,
            "checkpoint_id": str(checkpoint_id),
        }
    }
    if checkpoint_map is not None:
        read_config["configurable"]["checkpoint_map"] = checkpoint_map

    checkpointer = get_checkpointer(request)
    try:
        checkpoint_tuple = await checkpointer.aget_tuple(read_config)
    except Exception as exc:
        logger.exception("Failed to validate checkpoint %s for thread %s", checkpoint_id, sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to validate checkpoint") from exc
    if checkpoint_tuple is None:
        raise HTTPException(status_code=404, detail=f"Checkpoint {checkpoint_id} not found")

    configurable = config.setdefault("configurable", {})
    if not isinstance(configurable, dict):
        raise HTTPException(status_code=400, detail="request config configurable must be an object")
    configurable["thread_id"] = thread_id
    configurable["checkpoint_ns"] = checkpoint_ns
    configurable["checkpoint_id"] = str(checkpoint_id)
    if checkpoint_map is not None:
        configurable["checkpoint_map"] = checkpoint_map


def _normalize_clarification_checkpoint(configurable: dict[str, Any]) -> str | None:
    """Use the same root checkpoint for card lookup, graph execution, and delta state reads."""
    checkpoint_map = configurable.get("checkpoint_map", {})
    if not isinstance(checkpoint_map, Mapping):
        raise HTTPException(400, "checkpoint_map must be an object")
    checkpoint_id = configurable.get("checkpoint_id")
    if "" in checkpoint_map or configurable.get("checkpoint_ns"):
        # The outer graph takes the map's root entry; a child coordinate alone
        # leaves it unpinned. Delta state reads also consult checkpoint_id.
        checkpoint_id = checkpoint_map.get("")
        configurable.update(checkpoint_ns="", checkpoint_id=checkpoint_id or None)
    if checkpoint_id is not None and not isinstance(checkpoint_id, str):
        raise HTTPException(400, "The root checkpoint ID must be a string")
    return checkpoint_id or None


async def ensure_checkpoint_history_seeded(
    request: Request,
    *,
    thread_id: str,
    assistant_id: str | None,
) -> None:
    """Backfill an empty run-event feed from an existing checkpoint head.

    No-op unless the feed is empty AND a checkpoint head with messages
    exists — i.e. a legacy checkpoint-only thread facing its first journaled
    run. This is a migration shim: remove it once pre-journal threads are no
    longer a supported upgrade source. The info log on a successful seed is
    the observability hook for that decision — when it stops appearing, the
    shim is dead.
    """
    event_store = request.app.state.run_event_store
    # The emptiness check is deliberately thread-scoped, never user-scoped:
    # seed rows may be stamped with a different principal (NULL for ownerless
    # seeds, or another user on a shared NULL-owner thread), so a user-scoped
    # query would miss them and re-seed a duplicate history per principal.
    # Passing user_id=None also opts out of AUTO resolution explicitly, which
    # would raise when no user contextvar is set (e.g. the scheduler launch
    # path for ownerless internal tasks).
    if await event_store.list_messages(thread_id, limit=1, user_id=None):
        return

    checkpoint_config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    if await get_checkpointer(request).aget_tuple(checkpoint_config) is None:
        return

    async def checkpoint_messages() -> list:
        accessor, config = await abuild_checkpoint_state_accessor(request, thread_id=thread_id, assistant_id=assistant_id)
        snapshot = await accessor.aget(config)
        values = getattr(snapshot, "values", None)
        messages = values.get("messages") if isinstance(values, dict) else None
        return messages if isinstance(messages, list) else []

    # Eligibility is advisory; an empty head needs no migration reservation.
    # Discard this preview and reread under admission before any publication.
    if not await checkpoint_messages():
        return

    async with reserve_history_seed(request, thread_id) as reservation:
        if reservation is not None and await event_store.list_messages(thread_id, limit=1, user_id=None):
            return
        if await get_checkpointer(request).aget_tuple(checkpoint_config) is None:
            return

        messages = await checkpoint_messages()
        if not messages:
            return

        events = build_checkpoint_history_seed_events(
            messages,
            thread_id=thread_id,
            run_id_prefix=f"checkpoint-seed-{thread_id}",
        )
        if not events:
            return
        await write_history_seed(request, events, reservation=reservation, seed_kind="checkpoint", assistant_id=assistant_id)
        logger.info("Seeded %d checkpoint-history events for thread %s", len(events), thread_id)


def _message_identifier(message: Any) -> str | None:
    if isinstance(message, BaseMessage):
        return str(message.id) if message.id else None
    if isinstance(message, Mapping):
        value = message.get("id")
        return str(value) if value else None
    return None


def _message_additional_kwargs(message: Any) -> Mapping[str, Any]:
    if isinstance(message, BaseMessage):
        return message.additional_kwargs
    if isinstance(message, Mapping):
        value = message.get("additional_kwargs")
        return value if isinstance(value, Mapping) else {}
    return {}


def _is_checkpoint_user_message(message: Any) -> bool:
    """Return whether a checkpoint message is a user-authored turn."""
    if isinstance(message, HumanMessage):
        return is_genuine_user_message(message)
    if not isinstance(message, Mapping):
        return False
    if message.get("type") != "human" and message.get("role") not in {"human", "user"}:
        return False
    return not _skips_input_guardrail(dict(_message_additional_kwargs(message)), message.get("name"))


async def _matches_interrupted_answer(request: Request, thread_id: str, run_id: str, message_id: str, *, user_id: str) -> bool:
    """Bind an uncheckpointed answer to its journal or one unambiguous interrupted run."""
    page_size = 200
    run_mgr = get_run_manager(request)
    records = await run_mgr.list_by_thread(thread_id, user_id=user_id, limit=page_size, raise_on_store_error=True)
    record = await run_mgr.get(run_id, user_id=user_id, raise_on_store_error=True)
    if record is None:
        record = next((candidate for candidate in records if candidate.run_id == run_id), None)
    if record is None or record.thread_id != thread_id or record.user_id != user_id or record.status != RunStatus.interrupted:
        return False
    try:
        # Trusted internal callers can see historical stamps on an owned
        # thread. The source run itself still has to belong to the caller.
        journal_user_id = user_id
        if getattr(getattr(request.state, "user", None), "system_role", None) == INTERNAL_SYSTEM_ROLE and await thread_ownership_established(request, thread_id):
            journal_user_id = None
        origins = await get_run_event_store(request).find_latest_ai_message_run_ids(thread_id, {message_id}, user_id=journal_user_id)
    except IncompleteMessageRunLookupError:
        return False
    if message_id in origins:
        return origins[message_id] == run_id
    # Partial streams may have no AI event. Verify the unique interrupted
    # candidate across all pages, stopping as soon as a second one is found.
    found = False
    cursor = None
    while True:
        for other in records:
            if other.status == RunStatus.interrupted:
                if other.run_id != run_id:
                    return False
                found = True
        if len(records) < page_size:
            return found
        last = records[-1]
        next_cursor = (last.created_at, last.run_id)
        if cursor == next_cursor:
            return False
        cursor = next_cursor
        records = await run_mgr.list_by_thread(thread_id, user_id=user_id, limit=page_size, before_created_at=last.created_at, before_run_id=last.run_id, raise_on_store_error=True)


def _mode_options(section: object) -> dict[str, Any]:
    if not isinstance(section, Mapping):
        return {}
    options = {key: section[key] for key in _MODE_OPTIONS if key in section}
    if selected_mode(options) is None:
        options.pop("mode", None)
    return options


REGENERATE_RUN_FALLBACK_LIMIT = 50
EDIT_REPLAY_SOURCE_STATUSES = frozenset({RunStatus.success, RunStatus.error, RunStatus.timeout, RunStatus.interrupted})


async def replay_hidden_run_ids(run_mgr: RunManager, thread_id: str, *, user_id: str | None) -> set[str]:
    if callable(getattr(run_mgr, "list_successful_regenerate_sources", None)) and callable(getattr(run_mgr, "list_edit_replay_visibility", None)):
        return await default_history_hidden_run_ids(run_mgr, thread_id, user_id=user_id)

    # Minimal run-manager test doubles may expose only the recent run list.
    records = await run_mgr.list_by_thread(thread_id, user_id=user_id, limit=REGENERATE_RUN_FALLBACK_LIMIT, raise_on_store_error=True)
    latest_replays: dict[str, str | None] = {}
    latest_edits: dict[str, str | None] = {}
    failed_attempt_ids: set[str] = set()

    def _created_at_sort_key(item: Any) -> str:
        created_at = getattr(item, "created_at", None)
        if hasattr(created_at, "isoformat"):
            return created_at.isoformat()
        return str(created_at or "")

    for record in sorted(reversed(records), key=_created_at_sort_key):
        metadata = getattr(record, "metadata", None) or {}
        source = metadata.get("regenerate_from_run_id")
        status = getattr(record, "status", None)
        if isinstance(source, str) and source:
            latest_replays[source] = status
        if metadata.get("replay_kind") == "edit":
            if isinstance(source, str) and source:
                latest_edits[source] = status
            if status in {RunStatus.error.value, RunStatus.timeout.value, RunStatus.interrupted.value}:
                failed_attempt_ids.add(record.run_id)
    superseded_ids = {source for source, status in latest_replays.items() if status == RunStatus.success.value}
    hidden_source_ids = {source for source, status in latest_edits.items() if status in {RunStatus.pending.value, RunStatus.running.value, RunStatus.waiting_for_input.value, RunStatus.success.value}}
    return superseded_ids | hidden_source_ids | failed_attempt_ids


def replay_runs_matching_answer(records: list[RunRecord], message: Any, *, editing: bool = False) -> list[RunRecord]:
    """Match stored raw or visible answer summaries in the order supplied by the run store."""
    text = message_to_text(message)
    if not text:
        return []
    raw_texts = [text]
    # The journal observes the generation before the length middleware appends its notice.
    termination = _message_additional_kwargs(message).get(MODEL_LENGTH_TERMINATION_MARKER)
    if isinstance(termination, Mapping) and termination.get("suppressed_tool_call_count"):
        for notice in (MODEL_LENGTH_CAPPED_NOTICE, MODEL_STREAM_INTERRUPTED_NOTICE):
            if text.endswith(notice):
                raw_texts.append(text.removesuffix(notice).rstrip())
                break
    texts = {answer for raw in raw_texts for answer in (raw.strip(), strip_leading_think_blocks(raw)) if answer}
    summaries = {answer[:RUN_ANSWER_SUMMARY_LIMIT].strip() for answer in texts}
    statuses = EDIT_REPLAY_SOURCE_STATUSES if editing else {RunStatus.success}
    candidates = [(record, (record.last_ai_message or "").strip()) for record in records if record.status in statuses]
    exact = [record for record, summary in candidates if summary and summary in summaries]
    if exact or not editing:
        return exact
    # Editing also supports older progress rows which kept only an answer
    # prefix. A caller must still reject ambiguous matches.
    return [record for record, summary in candidates if summary and any(answer.startswith(summary) for answer in texts)]


@contextmanager
def replay_source_read_errors(thread_id: str) -> Iterator[None]:
    """Translate checkpoint policy and storage failures at both replay entry points."""
    try:
        yield
    except CheckpointLineageTimeoutError as exc:
        raise replay_lineage_timeout_http_error(thread_id, exc, detail="Timed out recovering the source turn's execution options") from exc
    except CHECKPOINT_MODE_ERRORS as exc:
        raise checkpoint_mode_http_error(exc, thread_id) from exc
    except (IncompleteRunPageError, OSError, sqlite3.OperationalError, DisconnectionError, InterfaceError, OperationalError, SQLAlchemyTimeoutError) as exc:
        logger.warning("Could not read source mode for replay", exc_info=True)
        raise HTTPException(503, "Source run mode is temporarily unavailable") from exc


def is_history_seed_run(thread_id: str, run_id: str) -> bool:
    """History seeds group messages under numbered IDs without creating a run."""
    group, _, turn = run_id.rpartition("-")
    return turn.isdecimal() and group in (f"checkpoint-seed-{thread_id}", f"branch-seed-{thread_id}")


def replay_owner_user_id(request: Request) -> str | None:
    """Use the same caller identity that admission stamped on the original run."""
    user = getattr(getattr(request, "state", None), "user", None) or get_current_user()
    return get_trusted_internal_owner_user_id(request) or (str(user.id) if user is not None else None)


async def find_legacy_replay_run(request: Request, thread_id: str, message_id: str, source: Mapping[str, Any], target_run_id: str | None, answer: Any, *, editing: bool = False) -> RunRecord | None:
    """Find a run attributable to this answer and caller, including before turn markers existed."""
    owner = replay_owner_user_id(request)
    if owner is None:
        return None
    manager = get_run_manager(request)
    source_id = source.get("run_id")
    journal_id = None
    if not source_id or (target_run_id and target_run_id != source_id):
        # A regenerated answer can belong to a different run from its copied prompt.
        # The prepare response is a hint; verify a different ID against the journal.
        try:
            origins = await get_run_event_store(request).find_latest_ai_message_run_ids(thread_id, {message_id}, user_id=owner)
        except IncompleteMessageRunLookupError:
            # The source stamp or the same answer match used by prepare can
            # still identify the run when a legacy journal cannot page back.
            origins = {}
        journal_id = origins.get(message_id)
    run_ids = [value for value in (journal_id, source_id) if isinstance(value, str) and value and not is_history_seed_run(thread_id, value)]
    # A journal seed can still be visible after a replay referenced its backing
    # run. The seed owns visibility; its backing run supplies execution options.
    seeded_answer = isinstance(journal_id, str) and is_history_seed_run(thread_id, journal_id)
    use_edit_visibility = editing and not seeded_answer
    hidden_run_ids = await replay_hidden_run_ids(manager, thread_id, user_id=owner) if use_edit_visibility else set()
    for run_id in dict.fromkeys(run_ids):
        if run_id in hidden_run_ids:
            continue
        record = await manager.get(run_id, user_id=owner, raise_on_store_error=True)
        # A cache hit alone does not prove the run belongs to this turn and caller.
        if record is not None and record.thread_id == thread_id and record.user_id == owner:
            return record
    if any(run_id not in hidden_run_ids for run_id in run_ids) or answer is None:
        # A pruned run must never borrow another run's identical answer.
        return None
    records = await manager.list_by_thread(thread_id, user_id=owner, limit=REGENERATE_RUN_FALLBACK_LIMIT, raise_on_store_error=True)
    candidates = [row for row in records if row.thread_id == thread_id and row.user_id == owner and row.run_id not in hidden_run_ids]
    matches = replay_runs_matching_answer(candidates, answer, editing=use_edit_visibility)
    return matches[0] if len(matches) == 1 else None


def _stored_mode_options(record: RunRecord | None) -> dict[str, Any] | None:
    if record is None:
        return None
    config = (record.kwargs or {}).get("config") or {}
    # Match build_run_config: when both raw sections were sent, only context was admitted.
    options = _mode_options(config.get("context", config.get("configurable")))
    if mode := selected_mode(record.metadata):
        options["mode"] = mode
    # Pre-marker runs did not persist top-level body.context. An empty raw
    # config supplies no evidence about whether the user chose an ordinary mode.
    return options or None


def _stored_turn_metadata(record: RunRecord) -> Mapping[str, Any]:
    stored_input = (record.kwargs or {}).get("input")
    messages = stored_input.get("messages") if isinstance(stored_input, Mapping) else None
    if not isinstance(messages, list):
        return {}
    return next((_message_additional_kwargs(msg) for msg in reversed(messages) if _is_checkpoint_user_message(msg)), {})


async def _resume_mode_options(request: Request, thread_id: str, source: Mapping[str, Any] | None, *, pinned: bool) -> dict[str, Any] | None:
    """Recover the options that assembled the paused tools, even if the checkpoint head moved."""
    checkpoint_options = _mode_options(source.get(_TURN_MODE_OPTIONS)) if source is not None else None
    if source is not None and source.get(CHAT_MODE_KEY) == "chat":
        checkpoint_options = {**(checkpoint_options or {}), "mode": "chat"}
    if pinned and source is not None and (_TURN_MODE_OPTIONS in source or source.get(CHAT_MODE_KEY) == "chat"):
        return checkpoint_options
    source_run_id = (source or {}).get("run_id")
    paused = None
    owner = replay_owner_user_id(request)
    if owner is not None:
        with replay_source_read_errors(thread_id):
            if not pinned:
                # Match the waiting run that mark_approval_answered will select.
                records = await get_run_manager(request).list_by_thread(thread_id, user_id=owner, limit=5, raise_on_store_error=True)
                paused = next((record for record in records if record.status == RunStatus.waiting_for_input), None)
            elif isinstance(source_run_id, str) and source_run_id:
                record = await get_run_manager(request).get(source_run_id, user_id=owner, raise_on_store_error=True)
                if record is not None and record.thread_id == thread_id and record.user_id == owner:
                    paused = record
    if paused is None:
        return checkpoint_options
    if _TURN_MODE_OPTIONS in (paused.kwargs or {}):
        # A continuation can pause again without recording a new human message.
        return _mode_options(paused.kwargs[_TURN_MODE_OPTIONS])
    turn = _stored_turn_metadata(paused)
    options = _stored_mode_options(paused) or {}
    checkpoint_trace = (source or {}).get(DEERFLOW_TRACE_METADATA_KEY)
    paused_trace = (paused.metadata or {}).get(DEERFLOW_TRACE_METADATA_KEY)
    if _TURN_MODE_OPTIONS in turn:
        options = _mode_options(turn[_TURN_MODE_OPTIONS])
    elif checkpoint_trace and checkpoint_trace == paused_trace:
        # An execution checkpoint contains the options the worker actually used.
        options.update(checkpoint_options or {})
    elif source_run_id == paused.run_id or (not source_run_id and not checkpoint_trace and not paused_trace and options.keys() <= {"mode"} and (not options or selected_mode(checkpoint_options) == selected_mode(options))):
        # Older rows may have neither a trace nor a source run ID.
        options = {**(checkpoint_options or {}), **options}
    if turn.get(CHAT_MODE_KEY) == "chat":
        options["mode"] = "chat"
    if mode := selected_mode(paused.metadata):
        options["mode"] = mode
    return options


async def _message_checkpoint_options(accessor: Any, snapshot: Any, message_id: str, *, max_depth: int | None = 32) -> dict[str, Any] | None:
    """Read execution options from the checkpoint that introduced this message on this branch."""
    try:
        origin = await find_checkpoint_introducing_message(accessor, snapshot, message_id, max_depth=max_depth)
    except CheckpointLineageError:
        return None
    metadata = getattr(origin, "metadata", None) or {}
    if metadata.get("source") in {"input", "loop"}:
        return _mode_options(metadata) or None
    return None


def _clarification_reply(message: Any) -> HumanInputResponse | None:
    reply = read_human_input_response(_message_additional_kwargs(message))
    return reply if reply and reply["source"] == "ask_clarification" else None


async def _checkpoint_rule_query(messages: list, reply: HumanInputResponse | None, sources: ProjectRuleSources, thread_id: str) -> list[str]:
    """Follow linked clarifications, consulting the visible transcript only if a checkpoint lost the prefix."""
    answers = []
    anchor = None
    issuing_run = None

    def consume(message: Any, run_id: str | None = None) -> list[str] | None:
        nonlocal reply, anchor, issuing_run
        if reply is not None:
            request = extract_unanswered_human_input_request([message])
            if request and request["source"] == reply["source"] and request["request_id"] == reply["request_id"]:
                answers.append(reply["value"])
                reply = None
                anchor = message
                issuing_run = run_id
        elif _is_checkpoint_user_message(message):
            # A replay from an older checkpoint can have unrelated runs in the transcript.
            if issuing_run is not None and run_id != issuing_run:
                return []
            reply = _clarification_reply(message)
            if reply is None:
                return [part for part in (message_to_text(message), *reversed(answers)) if part]
            anchor = message
        return None

    for message in reversed(messages):
        if (query := consume(message)) is not None:
            return query
    if anchor is not None:
        history = sources.clarification_history(thread_id, anchor)
        first = await anext(history, None)
        if first and reply is None:
            issuing_run = first[0]
        async for run_id, message in history:
            if (query := consume(message, run_id)) is not None:
                return query
    return []


async def _recover_source_message_metadata(
    request: Request,
    *,
    thread_id: str,
    target_message_id: str | None,
    target_run_id: str | None = None,
    clarification_id: str | None = None,
    checkpoint_id: str | None = None,
    checkpoint_ns: str = "",
    resuming: bool = False,
    pinned_clarification: bool = False,
    editing: bool = False,
) -> Mapping[str, Any] | None:
    """An ordinary source may have empty metadata. None means its message is missing."""
    checkpoint_kwargs: dict[str, Any] = {}
    if checkpoint_id is not None:
        checkpoint_kwargs["checkpoint_id"] = checkpoint_id
    if checkpoint_ns:
        checkpoint_kwargs["checkpoint_ns"] = checkpoint_ns
    accessor, config = await build_thread_checkpoint_state_accessor(
        request,
        thread_id=thread_id,
        **checkpoint_kwargs,
    )
    try:
        snapshot = await accessor.aget(config)
    except Exception as exc:
        logger.exception("Failed to recover source turn for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to recover source turn") from exc
    if pinned_clarification and not checkpoint_exists(snapshot):
        raise HTTPException(404, f"Checkpoint {checkpoint_id} not found")
    values = getattr(snapshot, "values", None)
    messages = values.get("messages") if isinstance(values, Mapping) else None
    if not isinstance(messages, list):
        messages = []

    source: Any | None = None
    answer: Any | None = None
    if target_message_id:
        target_index = next(
            (index for index, message in enumerate(messages) if _message_identifier(message) == target_message_id),
            None,
        )
        if target_index is not None:
            answer = messages[target_index]
            source = next(
                (message for message in reversed(messages[:target_index]) if _is_checkpoint_user_message(message)),
                None,
            )
        elif target_run_id:
            # A prepared, interrupted response can lack a checkpointed AI
            # message. Its server-stamped human turn must match the source run.
            source = next(
                (message for message in reversed(messages) if _is_checkpoint_user_message(message)),
                None,
            )
            owner = replay_owner_user_id(request)
            with replay_source_read_errors(thread_id):
                if owner is None or _message_additional_kwargs(source).get("run_id") != target_run_id or not await _matches_interrupted_answer(request, thread_id, target_run_id, target_message_id, user_id=owner):
                    source = None
        if source is None:
            raise HTTPException(
                status_code=409,
                detail="Could not recover the source user message",
            )
    else:
        if clarification_id:
            # A retry or an answer from another tab can name an earlier card.
            for index in range(len(messages) - 1, -1, -1):
                card = extract_unanswered_human_input_request((messages[index],))
                if card and card["request_id"] == clarification_id:
                    answer = messages[index]
                    messages = messages[:index]
                    break
            if pinned_clarification and answer is None:
                raise HTTPException(409, "Select a checkpoint from a history that contains this clarification card")
        source = next(
            (message for message in reversed(messages) if _is_checkpoint_user_message(message)),
            None,
        )
    metadata = _message_additional_kwargs(source) if source is not None else {}
    if resuming:
        checkpoint_metadata = getattr(snapshot, "metadata", None) or {}
        execution = checkpoint_metadata if checkpoint_metadata.get("source") in {"input", "loop"} else {}
        options = _mode_options(execution)
        if source is not None or options:
            metadata = {**metadata, DEERFLOW_TRACE_METADATA_KEY: execution.get(DEERFLOW_TRACE_METADATA_KEY)}
            if options:
                metadata.setdefault(_TURN_MODE_OPTIONS, options)
            return metadata
    if clarification_id and not target_message_id:
        if answer is None and source is not None:
            # Retain existing scope and Chat restrictions for a missing card.
            # An unrelated turn cannot supply its execution options.
            return {key: value for key, value in metadata.items() if key != _TURN_MODE_OPTIONS}
        if _TURN_MODE_OPTIONS not in metadata and not metadata.get(CHAT_MODE_KEY) and (card_message_id := _message_identifier(answer)):
            with replay_source_read_errors(thread_id):
                async with replay_lineage_lookup_deadline():
                    options = await _message_checkpoint_options(accessor, snapshot, card_message_id, max_depth=None)
            if options is not None:
                return {**metadata, _TURN_MODE_OPTIONS: options}
    if source is not None:
        if target_message_id and _TURN_MODE_OPTIONS not in metadata:
            with replay_source_read_errors(thread_id):
                record = await find_legacy_replay_run(request, thread_id, target_message_id, metadata, target_run_id, answer, editing=editing)
                options = _stored_mode_options(record)
                if selected_mode(options) is None and answer is not None and not metadata.get(CHAT_MODE_KEY):
                    # A later turn can have changed the head's mode. Only the
                    # checkpoint which introduced this exact answer can supply it.
                    if mode := selected_mode(await _message_checkpoint_options(accessor, snapshot, target_message_id)):
                        options = {**(options or {}), "mode": mode}
            if options is not None:
                return {**metadata, _TURN_MODE_OPTIONS: options}
        return metadata
    if selected_mode(getattr(snapshot, "metadata", None)) == "chat":
        return {CHAT_MODE_KEY: "chat"}
    return None


def _current_human_message(graph_input: object) -> HumanMessage | None:
    if not isinstance(graph_input, Mapping):
        return None
    messages = graph_input.get("messages")
    if not isinstance(messages, list):
        return None
    return next(
        (message for message in reversed(messages) if isinstance(message, HumanMessage)),
        None,
    )


async def _load_scope_agent_config(
    *,
    assistant_id: object,
    user_id: str | None,
) -> Any | None:
    if not assistant_id or assistant_id == _DEFAULT_ASSISTANT_ID:
        return None
    # The caller's config/context ``agent_name`` arrives here unvalidated, and
    # every run that names a custom agent passes through, with or without a
    # knowledge scope, so each rejection says what is wrong with the agent.
    if not isinstance(assistant_id, str):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid agent_name: expected a string, got {type(assistant_id).__name__}.",
        )
    try:
        normalized = custom_agent_name(assistant_id, field="agent_name")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        return await asyncio.to_thread(
            load_agent_config,
            normalized,
            user_id=user_id,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=422, detail=f"Agent '{normalized:.{_MAX_ECHOED_AGENT_NAME_CHARS}}' not found") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Agent '{normalized:.{_MAX_ECHOED_AGENT_NAME_CHARS}}' configuration could not be loaded",
        ) from exc


async def _validate_scope_thread_binding(
    run_ctx: RunContext,
    *,
    thread_id: str,
    assistant_id: str | None,
) -> None:
    existing = await run_ctx.thread_store.get(thread_id)
    if not isinstance(existing, Mapping):
        return
    bound = existing.get("assistant_id")
    if isinstance(bound, str) and bound and assistant_id and bound != assistant_id:
        raise HTTPException(
            status_code=409,
            detail="Thread assistant does not match knowledge_scope assistant",
        )


# ---------------------------------------------------------------------------
# Run lifecycle
# ---------------------------------------------------------------------------

_SCHEDULER_METADATA_KEYS = frozenset(
    {"scheduled_task_id", "scheduled_task_run_id", "scheduled_trigger", "scheduled_goal_objective", "scheduled_previous_thread_id", "scheduled_context_mode", "scheduled_tool_created", "__scheduler_capability"}
)


_MAX_CLIENT_TIMEZONE_CHARS = 64


async def _client_timezone_from_context(context: Mapping[str, Any] | None) -> str | None:
    """The browser timezone the web client sent in ``body.context``, if valid.

    Read only for the schedule capability (default zone for new tasks). It is
    not a ``_CONTEXT_CONFIGURABLE_KEYS`` entry, so it never reaches the run
    config, the checkpoint or the prompt.
    """
    raw = context.get("client_timezone") if isinstance(context, Mapping) else None
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw or len(raw) > _MAX_CLIENT_TIMEZONE_CHARS:
        logger.debug("Ignoring a malformed client_timezone in the run context")
        return None
    try:
        return await asyncio.to_thread(validate_timezone, raw)
    except (ValueError, OSError):
        logger.debug("Ignoring an unknown client_timezone %s", sanitize_log_param(raw))
        return None


def _admit_scheduler_metadata(value: object, *, trusted: bool) -> dict[str, Any]:
    """Keep scheduler snapshots only on the private scheduler launch path."""
    result = dict(value) if isinstance(value, Mapping) else {}
    if not trusted:
        for key in _SCHEDULER_METADATA_KEYS:
            result.pop(key, None)
    # A serialized value can never recover an execution capability.
    result.pop("__scheduler_capability", None)
    return result


@dataclass(frozen=True)
class RunStart:
    """What ``start_run_reporting_reuse`` did for one request.

    ``created`` is True only when this request admitted the run and attached
    its worker. ``reused`` is True when it matched an earlier admission under
    the same idempotency key. ``RunRecord.idempotency_reused`` cannot say
    either for a request: any later retry sets it on the shared cached record
    and it is never cleared.

    A managed coordination worker's run is admitted by the task driver, so a
    request on that thread is never the creator. Its ``reused`` still comes
    from the record, as the wait route's response shape did before.
    """

    record: RunRecord
    created: bool
    reused: bool


async def start_run(
    body: RunCreateRequest,
    thread_id: str,
    request: Request,
    *,
    idempotency_key: str | None = None,
    require_existing_thread: bool = False,
    evidence_origin: str | None = None,
    scheduled_task_runtime: Mapping[str, Any] | None = None,
    scheduled_launch_claim: ScheduledLaunchClaim | None = None,
    agent_factory_override: Callable | None = None,
    input_message_idempotency_key: str | None = None,
) -> RunRecord:
    """Create a RunRecord and launch the background agent task.

    See ``start_run_reporting_reuse``; this returns only the record.
    """
    started = await start_run_reporting_reuse(
        body,
        thread_id,
        request,
        idempotency_key=idempotency_key,
        require_existing_thread=require_existing_thread,
        evidence_origin=evidence_origin,
        scheduled_task_runtime=scheduled_task_runtime,
        scheduled_launch_claim=scheduled_launch_claim,
        agent_factory_override=agent_factory_override,
        input_message_idempotency_key=input_message_idempotency_key,
    )
    return started.record


async def start_run_reporting_reuse(
    body: RunCreateRequest,
    thread_id: str,
    request: Request,
    *,
    idempotency_key: str | None = None,
    require_existing_thread: bool = False,
    evidence_origin: str | None = None,
    scheduled_task_runtime: Mapping[str, Any] | None = None,
    scheduled_launch_claim: ScheduledLaunchClaim | None = None,
    agent_factory_override: Callable | None = None,
    input_message_idempotency_key: str | None = None,
) -> RunStart:
    """Create a RunRecord and launch the background agent task.

    Routes that apply a creator-only policy such as ``on_disconnect`` read
    ``RunStart.created`` instead of the shared record.

    Parameters
    ----------
    body : RunCreateRequest
        The validated request body shared by HTTP and internal launch paths.
    thread_id : str
        Target thread.
    request : Request
        FastAPI request — used to retrieve singletons from ``app.state``.
    require_existing_thread : bool
        Reject a missing thread instead of auto-creating metadata. Internal
        notification runs use this so a deleted chat cannot be resurrected.
    evidence_origin : str | None
        Trusted Python entry-point provenance, never copied from request data.
        Internal launches without an explicit origin remain unknown.
    input_message_idempotency_key : str | None
        Reuse input message IDs when a managed planner replays a previous
        execution. Admission still uses this run's own idempotency key.
    """
    # Cancel-capability gate. interrupt/rollback strategies terminate an already
    # active run — runs:cancel capability, not runs:create — so a create-only
    # PAT must not reach them. Enforced here, the single choke point every
    # run-creation path flows through (HTTP routes and internal launchers
    # alike), so no entry point can bypass it; regenerate launches pass
    # multitask_strategy="reject" and are unaffected. Requests without a
    # stamped auth context (internal/test compositions) skip the gate.
    require_cancel_permission_if(request, body.multitask_strategy != "reject")
    if (scheduled_task_runtime is not None or scheduled_launch_claim is not None) and getattr(request.state, "auth_source", None) != AUTH_SOURCE_INTERNAL:
        raise HTTPException(status_code=403, detail="Scheduled runtime authority requires an internal launcher")
    if (agent_factory_override is not None or input_message_idempotency_key is not None) and not getattr(request.state, "coordination_execution_id", None):
        raise HTTPException(status_code=403, detail="Coordinator factory requires a managed execution")

    try:
        validate_thread_id(thread_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    body_config = getattr(body, "config", None)
    config_metadata = body_config.get("metadata") if isinstance(body_config, dict) else None
    try:
        validate_run_metadata_secrets(getattr(body, "metadata", None))
        validate_run_metadata_secrets(config_metadata)
    except LegacyRunMetadataSecretError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    request_identity = _run_idempotency_request(body)
    idempotency_request = request_identity if idempotency_key and request_identity["kind"] == "resume" else None

    stream_modes = normalize_stream_modes(body.stream_mode)
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    # Building the context loads the live AppConfig, which stats and hashes
    # config.yaml and reparses it after an edit, so it runs in a worker. The
    # rest of the run start reuses that snapshot.
    run_ctx = await asyncio.to_thread(get_run_context, request)
    app_config = run_ctx.app_config
    admission_run_id: str | None = None
    producer_lease_started = False
    producer_lease_handed_off = False
    validated_approval_request_ids: dict[str, str] | None = None

    disconnect = DisconnectMode.cancel if body.on_disconnect == "cancel" else DisconnectMode.continue_

    body_context = getattr(body, "context", None) or {}
    model_name = body_context.get("model_name")
    # Coerce non-string model_name values to str before truncation.
    if model_name is not None and not isinstance(model_name, str):
        model_name = str(model_name)

    # Validate model against the allowlist when a model_name is provided.
    if model_name:
        resolved = app_config.get_model_config(model_name)
        if resolved is None:
            raise HTTPException(
                status_code=400,
                detail=f"Model {model_name!r} is not in the configured model allowlist",
            )

    owner_user_id = get_trusted_internal_owner_user_id(request)
    # Stateless run endpoints carry thread_id in the request *body*, so the
    # @require_permission(owner_check=True) decorator -- which resolves ownership
    # from the path param -- cannot protect them. Enforce thread ownership here,
    # before any run is created, so one user cannot start runs on (or read /wait
    # checkpoint state from) another user's thread. Missing rows (auto-created
    # temp threads) and NULL-owner rows (shared / pre-auth data) stay accessible
    # via check_access; only a thread already owned by another user is rejected
    # with 404, matching thread_runs.py's anti-enumeration behaviour. Internal
    # channel runs act on behalf of the connection owner carried in
    # X-DeerFlow-Owner-User-Id, so they are scoped to that owner instead of
    # bypassing the check -- a leaked internal token must not grant cross-user
    # thread access.
    user = getattr(request.state, "user", None)
    path_owner_checked = user is not None and getattr(request.state, "owner_checked_run_thread", None) == (thread_id, str(user.id))
    existing_at_admission = require_existing_thread or path_owner_checked

    async def thread_access_allowed() -> bool:
        if user is None:
            if not existing_at_admission:
                return True
            return await run_ctx.thread_store.get(thread_id) is not None
        allowed = await run_ctx.thread_store.check_access(
            thread_id,
            str(user.id),
            require_existing=existing_at_admission,
        )
        if not allowed and owner_user_id and getattr(user, "system_role", None) == INTERNAL_SYSTEM_ROLE:
            # Channel workers may also act for the connection owner named in
            # the trusted header (e.g. claiming a legacy default-owned channel
            # thread for its real owner).
            allowed = await run_ctx.thread_store.check_access(
                thread_id,
                owner_user_id,
                require_existing=existing_at_admission,
            )
        return allowed

    if not path_owner_checked and not await thread_access_allowed():
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")

    from app.gateway.coordination_workers import direct_worker_run, managed_task
    from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, THREAD_PREFIX, WORKER_CHECKPOINT_RUN

    if thread_id.startswith(THREAD_PREFIX) and not getattr(request.state, "coordination_execution_id", None):
        if task_id := await managed_task(request, thread_id):
            record = await direct_worker_run(request, task_id, body, idempotency_key)
            return RunStart(record, created=False, reused=bool(record.idempotency_reused))

    owner_context_token = set_current_user(SimpleNamespace(id=owner_user_id)) if owner_user_id else None
    try:
        is_internal_caller = getattr(getattr(request, "state", None), "auth_source", None) == AUTH_SOURCE_INTERNAL
        # Validate even when resume takes precedence, so ignored input cannot
        # appear to have been admitted or persist as unchecked run audit data.
        normalized_input = normalize_input(body.input, trusted_internal=is_internal_caller)
        # Cold resolution imports the lead-agent stack. Use the assembly pool
        # so import-lock waiters cannot starve unrelated default-executor work.
        # Keep this before admission so import failures cannot create a run.
        agent_factory = agent_factory_override
        if agent_factory is None:
            agent_factory = await run_assembly(resolve_agent_factory, body.assistant_id)
        admitted_origin = evidence_origin or ("unknown" if is_internal_caller else "interactive")
        if admitted_origin not in EVIDENCE_ORIGINS:
            raise ValueError("Unsupported host evidence origin")
        command = getattr(body, "command", None)
        from app.gateway.hitl_approval import reject_new_run_when_approval_pending, validate_resume_request

        current_user = get_current_user()
        run_user_id = str(current_user.id) if current_user is not None else None
        admitted_run = (
            await _find_admitted_run_for_idempotency_key(
                run_mgr,
                thread_id,
                idempotency_key,
                user_id=run_user_id,
            )
            if idempotency_key is not None
            else None
        )
        retry_failed_resume = False
        if command and command.get("resume") is not None:
            graph_input = Command(resume=command["resume"])
            stored_idempotency_request = (admitted_run.idempotency_request or _legacy_stored_idempotency_request(admitted_run.kwargs or {})) if admitted_run is not None else None
            retry_failed_resume = _is_retryable_resume_start_failure(admitted_run) and stored_idempotency_request == idempotency_request
            if admitted_run is None or retry_failed_resume:
                accessor, read_config = await build_thread_checkpoint_state_accessor(
                    request,
                    thread_id=thread_id,
                )
                validated_approval_request_ids = await validate_resume_request(
                    request=request,
                    thread_id=thread_id,
                    accessor=accessor,
                    read_config=read_config,
                    enabled=app_config.hitl_approval.enabled,
                    body=body,
                )
                resume_map = getattr(validated_approval_request_ids, "resume_map", None)
                if isinstance(resume_map, dict):
                    graph_input = Command(resume=resume_map)
        else:
            if admitted_run is None:
                await reject_new_run_when_approval_pending(request, thread_id)
            graph_input = normalized_input if body.input is not None else None
        # Keep the idempotency identity in the caller's pre-stamp shape. A
        # keyed retry can then reuse a run even though its stored run input has
        # Gateway-issued IDs, and old id-less run records remain comparable.
        request_input = _canonical_run_record_input(body.input, graph_input) if idempotency_key else None
        knowledge_default_request_hash = hashlib.sha256(json.dumps(request_input, sort_keys=True, ensure_ascii=False).encode()).hexdigest() if idempotency_key else None
        queued_attachments = getattr(request.state, "queued_input_attachments", None)
        if isinstance(graph_input, dict):
            graph_input = _assign_missing_run_input_message_ids(graph_input, thread_id=thread_id, idempotency_key=input_message_idempotency_key or idempotency_key)
        # deerflow_trace_id is server-issued, so the caller's value is replaced
        # here at the trust boundary. body.metadata forks two ways -- through
        # build_run_config into config["metadata"], which the run worker
        # restamps, and through create_or_reject into the run record, which the
        # runs API echoes verbatim. Only the first is covered downstream, so
        # without this the run record is the one surface that persists a forged
        # id, disagreeing with the response header, the logs, and the
        # checkpoint. The caller's own metadata keys are preserved.
        # deerflow_origin is server-owned as well: only a server-side launcher
        # (request.state.run_origin) or the internal channel caller may set it,
        # and both metadata forks drop any client copy. build_run_config merges
        # body.config["metadata"] into the live config, so the second pop below
        # is what keeps a forged value out of the live run config.
        origin = resolve_request_origin(request, body.metadata)
        run_metadata = _admit_scheduler_metadata(body.metadata, trusted=scheduled_task_runtime is not None)
        run_metadata.pop(RUN_GRANT_METADATA, None)
        run_metadata.pop(WORKER_CHECKPOINT_RUN, None)
        run_metadata.pop(DEERFLOW_ORIGIN_KEY, None)
        if origin is not None:
            run_metadata[DEERFLOW_ORIGIN_KEY] = origin
        run_metadata[DEERFLOW_TRACE_METADATA_KEY] = ensure_trace_id()

        try:
            config = build_run_config(thread_id, body.config, run_metadata, assistant_id=body.assistant_id, app_config=app_config)
        except ValueError as exc:
            # Raised only for the caller's own config sections or assistant_id.
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if isinstance(config.get("metadata"), dict):
            config["metadata"] = _admit_scheduler_metadata(config["metadata"], trusted=scheduled_task_runtime is not None)
            config["metadata"].pop(RUN_GRANT_METADATA, None)
            config["metadata"].pop(WORKER_CHECKPOINT_RUN, None)
            config["metadata"].pop(DEERFLOW_ORIGIN_KEY, None)
            if origin is not None:
                config["metadata"][DEERFLOW_ORIGIN_KEY] = origin
        await apply_checkpoint_to_run_config(config, body=body, thread_id=thread_id, request=request)

        # Merge DeerFlow-specific context overrides into both ``configurable`` and ``context``.
        # The ``context`` field is a custom extension for the langgraph-compat layer
        # that carries agent configuration (model_name, thinking_enabled, etc.).
        # Only agent-relevant keys are forwarded; unknown keys (e.g. thread_id) are ignored.
        merge_run_context_overrides(config, getattr(body, "context", None), internal=is_internal_caller)
        from deerflow.approvals.policy import resolve_mode

        try:
            resolve_mode(app_config.hitl_approval, config.get("context") or {})
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, detail={"code": "invalid_approval_mode", "message": "The selected tool approval mode is not allowed"}) from exc
        if not is_internal_caller:
            # ``body.config`` is free-form and copied verbatim by
            # ``build_run_config``; scrub internal-only keys smuggled there.
            strip_internal_context_keys(config)

        replay_kind = run_metadata.get("replay_kind")
        target_message_id = run_metadata.get("regenerate_from_message_id")
        has_replay_target = isinstance(target_message_id, str) and bool(target_message_id)
        scope_graph_input = graph_input if isinstance(graph_input, dict) else {"messages": []}
        current_human_message = _current_human_message(graph_input)
        current_message_has_scope = current_human_message is not None and KNOWLEDGE_SCOPE_KEY in current_human_message.additional_kwargs
        resuming = isinstance(graph_input, Command)
        replay_requires_scope_recovery = graph_input is None or resuming or (has_replay_target and (replay_kind != "edit" or not current_message_has_scope))
        is_human_input_response = current_human_message is not None and "human_input_response" in current_human_message.additional_kwargs
        clarification_response = read_human_input_response(_message_additional_kwargs(current_human_message)) if is_human_input_response else None
        # Clarification and edit-replay messages may intentionally replace the
        # source scope. If either client omits its current selector snapshot,
        # inherit the source turn's authoritative scope instead of widening the
        # run to every operator-approved dataset. Other replay paths always use
        # server recovery regardless of client input.
        is_scope_recovery = replay_requires_scope_recovery or (is_human_input_response and not current_message_has_scope)
        recovery_args: dict[str, Any] = {}
        configurable = config.get("configurable") or {}
        if graph_input is None or resuming:
            recovery_args.update({key: configurable[key] for key in ("checkpoint_id", "checkpoint_ns") if configurable.get(key)})
        elif is_human_input_response and not has_replay_target:
            # A prepared replay's checkpoint can predate its target. A normal
            # card reply instead resolves against the history the worker sees.
            if checkpoint_id := _normalize_clarification_checkpoint(configurable):
                recovery_args.update(checkpoint_id=checkpoint_id, pinned_clarification=True)
        if resuming:
            recovery_args["resuming"] = True
        is_replay = is_scope_recovery or is_human_input_response or has_replay_target
        source_metadata: Mapping[str, Any] | None = {}
        if is_replay and admitted_run is not None and target_message_id:
            # A keyed retry can outlive its source checkpoint. The original
            # admission already persisted the canonical turn and its scope.
            source_metadata = _stored_turn_metadata(admitted_run)
        elif is_replay:
            if clarification_response is not None:
                recovery_args["clarification_id"] = clarification_response["request_id"]
            target_run_id = run_metadata.get("regenerate_from_run_id")
            if isinstance(target_run_id, str) and target_run_id:
                recovery_args["target_run_id"] = target_run_id
            if run_metadata.get("replay_kind") == "edit":
                recovery_args["editing"] = True
            source_metadata = await _recover_source_message_metadata(
                request,
                thread_id=thread_id,
                target_message_id=(target_message_id if isinstance(target_message_id, str) else None),
                **recovery_args,
            )
        recovery_scope = (source_metadata or {}).get(KNOWLEDGE_SCOPE_KEY) if is_scope_recovery else None

        requested_mode = selected_mode(body_context) or selected_mode(config.get("context")) or selected_mode(config.get("configurable"))
        continuing_mode = is_replay or getattr(request.state, "run_input_dispatch", False) is True
        mode = requested_mode
        source_options = (source_metadata or {}).get(_TURN_MODE_OPTIONS)
        source_chat = (source_metadata or {}).get(CHAT_MODE_KEY) == "chat"
        if resuming:
            if admitted_run is None or retry_failed_resume:
                source_options = await _resume_mode_options(request, thread_id, source_metadata, pinned=bool(recovery_args.get("checkpoint_id")))
            else:
                source_options = _stored_mode_options(admitted_run)
            source_chat = selected_mode(source_options) == "chat"
            restore_options = source_options is not None
        elif has_replay_target:
            restore_options = source_options is not None or source_chat or requested_mode == "chat"
        else:
            restore_options = clarification_response is not None and (source_options is not None or source_chat)
        if restore_options:
            # The composer selection and its derived flags apply to the next new turn.
            options = _mode_options(source_options)
            for section in (config.setdefault("context", {}), config["configurable"]):
                for key in _MODE_OPTIONS:
                    section.pop(key, None)
                section.update(options)
            mode = selected_mode(options)
        if source_chat:
            mode = "chat"
        if admitted_run is not None and not (resuming and retry_failed_resume):
            mode = selected_mode(admitted_run.metadata)
        elif source_options is None and mode != "chat" and (source_metadata is None or clarification_response is not None):
            if await thread_mode(run_ctx.thread_store, thread_id, user_id=str(user.id) if user is not None else run_user_id, internal_owner_id=owner_user_id) == "chat":
                raise HTTPException(409, "Could not recover the source turn for this Chat continuation")
        # The run metadata is echoed and used for retries.
        # Only the admitted mode belongs here, never arbitrary body.metadata.
        run_metadata.pop("mode", None)
        config["metadata"].pop("mode", None)
        if mode is not None:
            run_metadata["mode"] = mode
            config["metadata"]["mode"] = mode
            config.setdefault("context", {})["mode"] = mode
            config["configurable"]["mode"] = mode
        if mode == "chat":
            raw_config = body_config or {}
            if (
                queued_attachments is not None
                or state_has_attachments(normalized_input)
                or any(has_attachment_fields(section) for section in (body_context, raw_config.get("context"), raw_config.get("configurable")))
                or getattr(request.state, "extension_artifact_imports", None)
            ):
                raise HTTPException(422, "Chat mode accepts text only. Send attachments in a new turn using a different mode.")
            if current_human_message is not None:
                current_human_message.additional_kwargs[CHAT_MODE_KEY] = "chat"
        elif current_human_message is not None:
            # The turn marker is issued here, including for trusted IM input.
            current_human_message.additional_kwargs.pop(CHAT_MODE_KEY, None)
        # Match lead-agent assembly: runtime context overrides configurable.
        # Older API/channel callers may name an agent through context while
        # retaining lead_agent as their routing assistant ID.
        scope_runtime_config = dict(config.get("configurable") or {})
        if isinstance(config.get("context"), dict):
            scope_runtime_config.update(config["context"])
        if mode == "chat" and scope_runtime_config.get("is_bootstrap"):
            raise HTTPException(422, "Creating an agent requires workspace access. Switch out of Chat mode to initialize the agent.")
        if current_human_message is not None and is_genuine_user_message(current_human_message):
            # An empty marker on a real user turn preserves the agent defaults
            # across branches and retries even after its run is gone.
            current_human_message.additional_kwargs[_TURN_MODE_OPTIONS] = _mode_options(scope_runtime_config)
        scope_assistant_id = scope_runtime_config.get("agent_name") or _DEFAULT_ASSISTANT_ID
        # Bootstrap assembly intentionally does not load an agent config: the
        # new agent may not exist yet and setup_agent creates its definition.
        agent_config = (
            await _load_scope_agent_config(
                assistant_id=scope_assistant_id,
                user_id=owner_user_id or (str(user.id) if user is not None else None),
            )
            if not scope_runtime_config.get("is_bootstrap")
            else None
        )
        # Keep the pre-default identity even when the agent is initially
        # unbound: adding a default must not reject an already-accepted retry.
        # The durable input still exposes the original accepted scope.
        accepts_knowledge_default = not is_scope_recovery and not current_message_has_scope and knowledge_default_request_hash is not None
        admitted_knowledge_scope = admit_message_knowledge_scope(
            scope_graph_input,
            assistant_id=scope_assistant_id,
            app_config=run_ctx.app_config or get_app_config(),
            agent_config=agent_config,
            recovery_scope=recovery_scope,
            recovery=is_scope_recovery,
            extensions=getattr(request.app.state, "extensions", None),
        )
        if admitted_knowledge_scope is not None:
            await _validate_scope_thread_binding(
                run_ctx,
                thread_id=thread_id,
                assistant_id=body.assistant_id,
            )
        run_record_input = _canonical_run_record_input(body.input, graph_input)

        internal_owner_user = await resolve_trusted_internal_owner_for_attribution(request, owner_user_id)
        if internal_owner_user is None and owner_user_id == AUTH_DISABLED_USER_ID and is_auth_disabled():
            internal_owner_user = get_auth_disabled_user()
        if getattr(internal_owner_user, "disabled", False):
            # The scheduler's in-process launches (and MCP task-event
            # delivery) fabricate requests that skip AuthMiddleware, where
            # the internal-auth suspension gate lives. Re-assert it at run
            # admission (#3462 gap 3): a disabled owner's occurrence fails
            # here instead of driving the agent. The scheduler records the
            # rejection as the occurrence's launch error.
            from app.gateway.auth.errors import AuthErrorCode, AuthErrorResponse

            raise HTTPException(
                status_code=401,
                detail=AuthErrorResponse(code=AuthErrorCode.ACCOUNT_DISABLED, message="Account disabled").model_dump(),
            )
        if is_default_agent_bootstrap(config) and not await may_set_up_default_agent(request, internal_owner_user):
            raise HTTPException(status_code=403, detail=DEFAULT_AGENT_SETUP_FORBIDDEN_DETAIL)
        inject_authenticated_user_context(
            config,
            request,
            internal_owner_user=internal_owner_user,
            request_context=getattr(body, "context", None),
        )

        if (
            user is not None
            and getattr(request.state, "auth_source", None) == AUTH_SOURCE_SESSION
            and bool(getattr(request, "cookies", {}).get(ACCESS_TOKEN_COOKIE_NAME))
            and origin is None
            and admitted_origin == "interactive"
            and body.multitask_strategy != "enqueue"
        ):
            run_ctx = replace(run_ctx, mcp_browser_user=str(user.id))

        if agent_config is not None and getattr(run_ctx.app_config, "mcp_agent_auth", None):
            from deerflow.mcp.agent_auth import McpAgentAuthorizationError, capture_agent_authority

            try:
                agent_authority = await run_assembly(
                    capture_agent_authority,
                    run_ctx.app_config,
                    user_id=owner_user_id or str(user.id),
                    agent_config=agent_config,
                )
            except McpAgentAuthorizationError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from None
            run_ctx = replace(run_ctx, agent_mcp_authority=agent_authority)

        if scheduled_task_runtime is not None:
            run_ctx = replace(run_ctx, scheduled_task_runtime=dict(scheduled_task_runtime))
        conversation_references = list(getattr(body, "conversation_references", None) or [])
        if conversation_references:
            from app.gateway.conversation_access import prepare_conversation_reader

            prepared = prepare_conversation_reader(
                conversation_references,
                request=request,
                user_id=owner_user_id or (str(user.id) if user is not None else None),
                run_context=run_ctx,
                run_manager=run_mgr,
                app_config=app_config,
            )
            reader, source_ids = prepared
            run_ctx = replace(run_ctx, conversation_reader=reader)
            if isinstance(graph_input, dict):
                # Keep this endpoint's list-only wire contract even though
                # message admission canonicalizes single-message shorthand.
                raw_messages = (body.input or {}).get("messages")
                if raw_messages is not None and not isinstance(raw_messages, list):
                    raise HTTPException(status_code=422, detail="input.messages must be a list")
                reference_messages = graph_input.get("messages")
                if reference_messages is None:
                    reference_messages = []
                # ``normalize_input`` guarantees a list here. The raw-input
                # check above is the authoritative list-only wire validation.
                # Reference IDs are user-selected data. Keep them out of the
                # system prompt and grant no authority from this persisted hint.
                graph_input = {
                    **graph_input,
                    "messages": [
                        *reference_messages,
                        HumanMessage(
                            content="Read-only conversation references for this run: " + json.dumps(source_ids),
                            additional_kwargs={"hide_from_ui": True},
                        ),
                    ],
                }
        elif scheduled_task_runtime is not None and isinstance(run_metadata.get("scheduled_previous_thread_id"), str):
            from app.gateway.conversation_access import prepare_scheduled_conversation_reader

            owner = internal_owner_user
            if owner is not None and "runs:read" in await resolve_route_permissions(owner, is_internal=False):
                prepared = prepare_scheduled_conversation_reader([run_metadata["scheduled_previous_thread_id"]], owner_user_id=str(owner.id), run_context=run_ctx, run_manager=run_mgr, app_config=run_ctx.app_config or get_app_config())
                if prepared is not None:
                    reader, source_ids = prepared

                    async def scheduled_reader(*args, **kwargs):
                        current_owner = get_auth_disabled_user() if str(owner.id) == AUTH_DISABLED_USER_ID and is_auth_disabled() else await get_local_provider().get_user(str(owner.id))
                        if current_owner is None or "runs:read" not in await resolve_route_permissions(current_owner, is_internal=False):
                            return json.dumps({"status": "unavailable", "messages": [], "next_cursor": None, "has_more": False})
                        return await reader(*args, **kwargs)

                    run_ctx = replace(run_ctx, conversation_reader=scheduled_reader)
                    if isinstance(graph_input, dict):
                        graph_input = {
                            **graph_input,
                            "messages": [*(graph_input.get("messages") or []), HumanMessage(content="Read-only conversation references for this run: " + json.dumps(source_ids), additional_kwargs={"hide_from_ui": True})],
                        }
        # Resolve and pin the thread's project context once per run (spec
        # §7.1): middlewares and tools read only this server-owned snapshot —
        # nothing re-resolves membership mid-run, and admission never writes
        # membership (§10.7). Resolution failure degrades to unassigned with a
        # warning inside the resolver; it never fails the run.
        project_context = await resolve_project_context(
            run_ctx.thread_store,
            getattr(request.app.state, "project_repo", None),
            thread_id,
            getattr(request.app.state, "project_document_repo", None),
        )
        if project_context is not None:
            from app.gateway.project_rules import pin_project_rules

            present_messages = graph_input.get("messages", []) if isinstance(graph_input, dict) else []
            clarification = _clarification_reply(latest_genuine_user_message(present_messages))

            async def read_checkpoint_query(sources: ProjectRuleSources) -> list[str]:
                configurable = config.get("configurable") or {}
                source_accessor, source_config = await build_thread_checkpoint_state_accessor(
                    request,
                    thread_id=thread_id,
                    checkpoint_id=configurable.get("checkpoint_id"),
                    checkpoint_ns=configurable.get("checkpoint_ns") or "",
                )
                source = await source_accessor.aget(source_config)
                values = getattr(source, "values", None)
                messages = values.get("messages") if isinstance(values, Mapping) else None
                return await _checkpoint_rule_query(messages, clarification, sources, thread_id) if isinstance(messages, list) else []

            await pin_project_rules(
                project_context,
                present_messages,
                request,
                owner_user_id or (str(user.id) if user is not None else None),
                checkpoint_query=read_checkpoint_query if graph_input is None or isinstance(graph_input, Command) or clarification else None,
                scheduled_owner=internal_owner_user if is_internal_caller and admitted_origin == "scheduled" else None,
                owner_input=admitted_origin == "interactive" and not is_internal_caller and origin is None and not replay_kind,
            )
            config["context"][PROJECT_CONTEXT_KEY] = project_context

        async def run_after_metadata(record: RunRecord) -> None:
            metadata_task = asyncio.create_task(
                _ensure_thread_metadata(
                    run_ctx,
                    record,
                    owner_user_id=owner_user_id,
                    require_existing_thread=require_existing_thread,
                )
            )
            abort_task = asyncio.create_task(record.abort_event.wait())
            metadata_failure_logged = False
            metadata_failure: Exception | None = None
            metadata_record: dict[str, Any] | None = None
            try:
                done, _ = await asyncio.wait(
                    (metadata_task, abort_task),
                    timeout=_THREAD_METADATA_SETUP_TIMEOUT_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if metadata_task in done:
                    try:
                        metadata_record = metadata_task.result()
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        metadata_failure_logged = True
                        metadata_failure = exc
                        logger.warning(
                            "Failed to ensure thread_meta for %s%s",
                            sanitize_log_param(thread_id),
                            "" if require_existing_thread else " (non-fatal)",
                            exc_info=True,
                        )
                elif abort_task not in done:
                    logger.warning(
                        "Timed out ensuring thread_meta for %s after %.1fs",
                        sanitize_log_param(thread_id),
                        _THREAD_METADATA_SETUP_TIMEOUT_SECONDS,
                    )
                    if require_existing_thread:
                        metadata_failure = TimeoutError("Timed out verifying existing thread metadata")
            finally:
                if metadata_task.done():
                    if metadata_record is None and not metadata_failure_logged:
                        try:
                            metadata_record = metadata_task.result()
                        except asyncio.CancelledError:
                            pass
                        except Exception as exc:
                            metadata_failure_logged = True
                            metadata_failure = exc
                            logger.warning(
                                "Failed to ensure thread_meta for %s%s",
                                sanitize_log_param(thread_id),
                                "" if require_existing_thread else " (non-fatal)",
                                exc_info=True,
                            )
                else:
                    metadata_task.cancel()
                    metadata_task.add_done_callback(
                        lambda task: _log_thread_metadata_task_result(
                            task,
                            thread_id=thread_id,
                        )
                    )
                if not abort_task.done():
                    abort_task.cancel()
                    abort_task.add_done_callback(_consume_task_result)
            if metadata_failure is not None and require_existing_thread:
                await run_mgr.fail_start_if_pending(
                    record.run_id,
                    error=str(metadata_failure),
                )
            # Continue through run_agent even after metadata abort, timeout,
            # or strict verification failure:
            # its startup barrier is the single path that turns pending
            # cancellation into no-agent-construction plus publish_end.
            incarnation_kwargs: dict[str, str | None] = {}
            if metadata_record is None:
                if not record.abort_event.is_set():
                    logger.warning(
                        "Thread metadata for %s is unavailable; MCP access will fail closed",
                        sanitize_log_param(thread_id),
                    )
            else:
                if "incarnation" not in metadata_record:
                    logger.warning(
                        "Thread metadata for %s has no incarnation; MCP access will fail closed",
                        sanitize_log_param(thread_id),
                    )
                else:
                    incarnation = metadata_record["incarnation"]
                    if is_valid_thread_incarnation(incarnation):
                        incarnation_kwargs["thread_incarnation"] = incarnation
                    else:
                        logger.warning(
                            "Thread metadata for %s has an invalid incarnation; MCP access will fail closed",
                            sanitize_log_param(thread_id),
                        )
            from app.gateway.scheduled_task_access import prepare_scheduler_capability

            human_text = ""
            if current_human_message is not None:
                original = current_human_message.additional_kwargs.get("original_user_content", current_human_message.content)
                if isinstance(original, str):
                    human_text = original
                elif isinstance(original, list):
                    human_text = "\n".join(block["text"] for block in original if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str))
            scheduler_capability = None
            if scheduler_tools_enabled(getattr(run_ctx, "app_config", None)):
                client_timezone = await _client_timezone_from_context(body.context)
                try:
                    scheduler_capability = await prepare_scheduler_capability(
                        request,
                        user=internal_owner_user or user,
                        thread_id=thread_id,
                        run_id=record.run_id,
                        assistant_id=scope_assistant_id,
                        original_user_text=human_text,
                        interaction_policy=resolve_run_interaction_policy(config),
                        scheduled_task_runtime=scheduled_task_runtime,
                        client_timezone=client_timezone,
                    )
                except Exception:
                    logger.warning("Scheduler tool capability is unavailable for this run", exc_info=True)
            execution_context = replace(run_ctx, scheduler_capability=scheduler_capability) if scheduler_capability is not None else run_ctx
            artifact_imports = getattr(request.state, "extension_artifact_imports", None)
            artifact_lifetime = None
            if artifact_imports:
                from contextlib import AsyncExitStack

                from deerflow_extension_api import AgentRunError

                from app.gateway.extension_artifacts import verify_imports

                artifact_lifetime = AsyncExitStack()

                async def verify_artifacts():
                    # RunContext invokes this after durable admission and before
                    # Agent construction. A reused key never launches a worker.
                    try:
                        await await_drained(verify_imports(request, record.user_id, thread_id, artifact_imports, lifetime=artifact_lifetime))
                    except AgentRunError:
                        record.stop_reason = "artifact_conflict"
                        raise

                execution_context = replace(execution_context, verify_artifacts=verify_artifacts)
            if queued_attachments is not None:
                from app.gateway.run_input_files import publish_input_files

                async def record_attachment_publication():
                    try:
                        await queued_attachments.source.publication_succeeded(queued_attachments.input_id, record.run_id, attempt=queued_attachments.attempt)
                    except Exception:
                        # Files are already published. A receipt write failure must
                        # not requeue the message or prevent ordinary stage cleanup.
                        logger.warning("Could not record queued attachment publication for run %s", record.run_id, exc_info=True)

                async def publish_queued_attachments():
                    # Only the admitted worker may expose this input's files to the thread.
                    message = _current_human_message(graph_input)
                    assert message is not None
                    stage = queued_attachments.stage
                    # Persist the fence before any copy. Recovery and a late
                    # publisher must agree on which attempt owns this stage.
                    await queued_attachments.source.begin_attachment_publication(queued_attachments.input_id, record.run_id, attempt=queued_attachments.attempt)
                    try:
                        files = await publish_input_files(thread_id, record.user_id, stage["id"], stage["files"], request=request, config=app_config, on_published=record_attachment_publication)
                    except Exception as exc:
                        # This run cannot reach the graph. Restore the input before
                        # the worker reports it as finished and the queue stops polling.
                        if not record.ownership_lost:
                            try:
                                await await_drained(queued_attachments.source.publication_failed(queued_attachments.input_id, record.run_id, attempt=queued_attachments.attempt))
                            except Exception:
                                logger.warning("Could not restore queued input after attachment publication failed for run %s", record.run_id, exc_info=True)
                        raise RuntimeError("Could not publish queued attachments") from exc
                    message.additional_kwargs["files"] = files
                    # Keep the resolved attachment paths on the run record as
                    # well as the graph input for clients reconnecting mid-run.
                    record.kwargs["input"] = _canonical_run_record_input(body.input, graph_input)
                    await run_mgr.persist_metadata(record.run_id)

                execution_context = replace(execution_context, verify_artifacts=publish_queued_attachments)
            try:
                await run_agent(
                    bridge,
                    run_mgr,
                    record,
                    ctx=execution_context,
                    agent_factory=agent_factory,
                    graph_input=graph_input,
                    config=config,
                    stream_modes=stream_modes,
                    stream_subgraphs=body.stream_subgraphs,
                    interrupt_before=body.interrupt_before,
                    interrupt_after=body.interrupt_after,
                    knowledge_scope=admitted_knowledge_scope,
                    **incarnation_kwargs,
                )
            finally:
                if artifact_lifetime is not None:
                    await await_drained(artifact_lifetime.aclose())
            if execution_context.agent_runs is not None and run_mgr.input_store is not None:
                from app.gateway.run_inputs import dispatch_queued_inputs, thread_awaiting_reply
                from deerflow.runtime.runs.inputs import RunInputs

                await dispatch_queued_inputs(RunInputs(run_mgr.input_store, record.run_id, record.user_id), agent_runs=execution_context.agent_runs, thread_id=thread_id, awaiting_reply=lambda: thread_awaiting_reply(request, thread_id))

        try:
            async with goal_thread_lock(thread_id):
                await ensure_checkpoint_history_seeded(
                    request,
                    thread_id=thread_id,
                    assistant_id=body.assistant_id,
                )
                from app.gateway.share_fork import ensure_share_import_history_marked

                await ensure_share_import_history_marked(request, thread_id, threads=run_ctx.thread_store, metadata_timeout=_THREAD_METADATA_SETUP_TIMEOUT_SECONDS)
                # A strict caller may have observed the thread before a
                # concurrent delete removed it while checkpoint preparation
                # yielded. Recheck immediately before durable admission. The
                # delete route holds a durable thread-operation reservation,
                # so after this point either the run or the delete wins; they
                # cannot both succeed across Gateway workers.
                read_saved_mode = not continuing_mode and requested_mode is None and admitted_run is None
                # For a fresh default run, one row supplies both ownership and
                # the previous file policy. Unauthenticated internal calls keep
                # their existing context-scoped access check.
                if existing_at_admission and (not read_saved_mode or user is None) and not await thread_access_allowed():
                    raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
                sync_file_mode = not continuing_mode and requested_mode is not None
                if read_saved_mode:
                    # A fresh request without a mode uses the agent's original
                    # defaults. Reopen file operations if the last turn used Chat.
                    saved_mode = await thread_mode(run_ctx.thread_store, thread_id, user_id=str(user.id) if user is not None else run_user_id, internal_owner_id=owner_user_id, require_existing=existing_at_admission)
                    sync_file_mode = saved_mode == "chat"
                admission_run_id = str(uuid.uuid4())
                start_producer_lease = _declared_bridge_method(
                    bridge,
                    "start_producer_lease",
                )
                if start_producer_lease is not None:
                    producer_lease_started = await start_producer_lease(admission_run_id)
                if not producer_lease_started and getattr(bridge, "supports_cross_process", False) is True:
                    # Best-effort: a cross-process bridge returns False only
                    # after a transient backend error whose partial lease
                    # registration was safely rolled back (nothing is left
                    # tracked). An untracked producer falls back to the
                    # historical conservative recovery path -- wait for the
                    # real END or the retained-stream TTL rather than
                    # synthesizing one -- so this run is no less safe than it
                    # was before producer leases existed. Rejecting admission
                    # here would instead turn a transient blip into a 500.
                    logger.warning(
                        "Stream producer tracking unavailable for run %s; admitting it with untracked (conservative) stream recovery",
                        sanitize_log_param(admission_run_id),
                    )

                async def admit_run() -> RunRecord:
                    try:
                        if admitted_run is None and not (command and command.get("resume") is not None):
                            # Validation above is intentionally early, but a pause can
                            # appear while this request prepares its admission. Recheck
                            # under the thread lock so a fresh input cannot replace it.
                            await reject_new_run_when_approval_pending(request, thread_id)
                        if (grant_id := getattr(request.state, "coordination_grant_id", None)) is not None:
                            run_metadata[RUN_GRANT_METADATA] = grant_id
                        return await run_mgr.create_or_reject(
                            thread_id,
                            body.assistant_id,
                            on_disconnect=disconnect,
                            metadata=run_metadata,
                            # Persist a redacted copy of the config: the run record is
                            # written to runs.kwargs_json and echoed by the run API, so a
                            # request-scoped secret (#3861) or client hint must not ride along.
                            # The live config built above keeps them for the actual run.
                            kwargs={
                                "input": run_record_input,
                                **({_TURN_MODE_OPTIONS: _mode_options(scope_runtime_config)} if resuming else {}),
                                # A replay can narrow a requested normal mode to Chat.
                                # Remember that choice for an identical keyed retry.
                                **({"requested_mode": requested_mode} if idempotency_key and requested_mode and requested_mode != mode else {}),
                                **({"knowledge_default_request_hash": knowledge_default_request_hash} if accepts_knowledge_default else {}),
                                **({"queued_input_request_hash": knowledge_default_request_hash, "queued_input_checks_publication": True} if queued_attachments is not None else {}),
                                "config": redact_config_secrets(body.config),
                                **({"conversation_references": conversation_references} if conversation_references else {}),
                            },
                            idempotency_request=idempotency_request,
                            multitask_strategy=body.multitask_strategy,
                            model_name=model_name,
                            user_id=owner_user_id,
                            idempotency_key=idempotency_key,
                            evidence_origin=admitted_origin,
                            # Canonical agent keys, not routing aliases or display names.
                            # Bootstrap and unresolved legacy identities stay read-only.
                            evidence_agent_id=(None if scope_runtime_config.get("is_bootstrap") else (_DEFAULT_ASSISTANT_ID if scope_assistant_id == _DEFAULT_ASSISTANT_ID else getattr(agent_config, "name", None))),
                            run_id=admission_run_id,
                            **({"scheduled_launch_claim": scheduled_launch_claim} if scheduled_launch_claim is not None else {}),
                            **({"execution_fence": request.state.extension_execution_fence} if getattr(request.state, "extension_execution_fence", None) is not None else {}),
                        )
                    except RunIdempotencyUnsupported as exc:
                        raise HTTPException(status_code=503, detail=str(exc)) from exc
                    except RunIdempotencyKeyMismatch as exc:
                        # A trusted internal key is scoped by owner, not thread: the
                        # same message requested on another thread (IM ``/new``) is
                        # a different request for the run already admitted.
                        raise HTTPException(status_code=409, detail="Idempotency-Key already used with a different request") from exc

                record = await admit_run()

                # Reading the shared flag here is safe only because
                # goal_thread_lock keeps a same-worker retry on this thread out
                # of admission until this check is done; a peer retry gets its
                # own store-only handle. Callers use RunStart, not the flag.
                if record.idempotency_reused:
                    stored = record.kwargs or {}
                    stored_input = stored.get("input")
                    stored_idempotency_request = record.idempotency_request or _legacy_stored_idempotency_request(stored)
                    if request_identity["kind"] == "resume":
                        matches_idempotency_request = stored_idempotency_request == idempotency_request
                        matches_input = True
                    else:
                        matches_idempotency_request = stored_idempotency_request is None
                        # New runs persist the admitted, canonical message snapshot
                        # so a scope display cannot be rewritten through the run
                        # record. Accept the raw request as well for records written
                        # by older Gateway versions, while comparing canonical
                        # retries to the same representation as the stored record.
                        matches_default_request = knowledge_default_request_hash is not None and stored.get("knowledge_default_request_hash") == knowledge_default_request_hash
                        # Pre-feature unscoped records may already contain normalized
                        # messages, but have no digest. Compare them before injecting
                        # today's default; explicit scopes and recovery do not use
                        # this compatibility path.
                        matches_legacy_default_request = accepts_knowledge_default and "knowledge_default_request_hash" not in stored and stored_input == request_input
                        # The worker fills the actual file names after acquiring the
                        # thread. Reconcile retries against the original request.
                        matches_queued_input = queued_attachments is not None and knowledge_default_request_hash is not None and stored.get("queued_input_request_hash") == knowledge_default_request_hash
                        matches_input = matches_queued_input or matches_default_request or matches_legacy_default_request or stored_input == body.input or stored_input == request_input or stored_input == run_record_input
                    previous_mode = selected_mode(record.metadata)
                    changes_chat_mode = requested_mode is not None and requested_mode not in (previous_mode, stored.get("requested_mode")) and "chat" in (requested_mode, previous_mode)
                    if changes_chat_mode or not matches_idempotency_request or not matches_input or record.assistant_id != body.assistant_id or stored.get("conversation_references", []) != conversation_references:
                        raise HTTPException(
                            status_code=409,
                            detail="Idempotency-Key already used with a different request",
                        )
                    if request_identity["kind"] == "resume" and _is_retryable_resume_start_failure(record):
                        # The original request never attached a worker. Preserve
                        # idempotency for real execution outcomes, but let this
                        # identical retry replace only that failed admission.
                        await _discard_failed_resume_admission(request, run_mgr, record)
                        record = await admit_run()
                        if record.idempotency_reused:
                            # A concurrent identical retry won the replacement.
                            return RunStart(record, created=False, reused=True)
                    else:
                        return RunStart(record, created=False, reused=True)
                if check_queue := getattr(request.state, "check_queued_run", None):
                    # The durable slot now excludes competing turns, including on other Gateway workers.
                    try:
                        await check_queue(record.run_id)
                    except BaseException:
                        await await_drained(run_mgr.cancel(record.run_id))
                        raise
                worker = run_after_metadata(record)
                answered_approval = None
                try:
                    if command and command.get("resume") is not None:
                        from app.gateway.hitl_approval import _all_reject, _responses_of, current_approval_request_ids, mark_approval_answered

                        responses = _responses_of(command)
                        answered_approval = await mark_approval_answered(
                            request,
                            thread_id,
                            expected_request_ids=(validated_approval_request_ids if responses is not None else None),
                        )
                        if answered_approval is None and responses is not None:
                            if not _all_reject(responses):
                                # Competing or stale approvals fail closed.
                                raise HTTPException(status_code=409, detail={"code": "no_pending_approval", "message": "No resumable pause exists for this thread"})
                            # A crashed attempt may have consumed the run row while
                            # leaving the same checkpoint pause live. Only that exact
                            # pause may use checkpoint-only recovery; a stale reject
                            # must never dismiss a newer approval.
                            current_request_ids = await current_approval_request_ids(
                                request,
                                thread_id,
                                accessor=accessor,
                                read_config=read_config,
                            )
                            if current_request_ids != validated_approval_request_ids:
                                raise HTTPException(status_code=409, detail={"code": "no_pending_approval", "message": "No resumable pause exists for this thread"})
                    if sync_file_mode:
                        # Publish Chat policy transitions before file routes
                        # can observe the response, including on a new thread.
                        await await_drained(_ensure_thread_metadata_locked(run_ctx, record, owner_user_id=owner_user_id, require_existing_thread=require_existing_thread, sync_file_mode=True))
                    # The stream lease was established before durable admission.
                    # Once resume persistence succeeds, keep task attachment
                    # await-free so cancellation cannot strand a pending row.
                    record.task = asyncio.create_task(worker)
                    if producer_lease_started:
                        transfer_producer_lease = _declared_bridge_method(
                            bridge,
                            "transfer_producer_lease",
                        )
                        if transfer_producer_lease is not None:
                            transfer_producer_lease(
                                record.run_id,
                                record.task,
                            )
                        producer_lease_handed_off = True
                except BaseException as exc:
                    attachment_error = f"Failed to attach run worker: {exc}"
                    task = record.task
                    if task is None:
                        worker.close()

                    async def cleanup_failed_attachment() -> None:
                        if task is not None:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                            if record.task is task:
                                record.task = None
                        await run_mgr.fail_start_if_pending(
                            record.run_id,
                            error=attachment_error,
                        )
                        if answered_approval is not None:
                            restored = await run_mgr.restore_approval_answer(answered_approval)
                            if not restored:
                                raise RuntimeError(f"Failed to restore approval run {answered_approval.run_id} after worker attachment failed")

                    await asyncio.shield(cleanup_failed_attachment())
                    raise
        except ConflictError as exc:
            raise BusyThreadConflict(str(exc)) from exc
        except UnsupportedStrategyError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc

        # Title sync is handled by worker.py's finally block which reads the
        # title from the checkpoint and calls thread_store.update_display_name
        # after the run completes.

        return RunStart(record, created=True, reused=False)
    finally:
        try:
            if producer_lease_started and not producer_lease_handed_off and admission_run_id is not None:
                try:
                    await await_drained(bridge.abort_producer_lease(admission_run_id))
                except Exception:
                    logger.warning(
                        "Failed to release unused stream producer lease for run %s",
                        sanitize_log_param(admission_run_id),
                        exc_info=True,
                    )
        finally:
            if owner_context_token is not None:
                reset_current_user(owner_context_token)


async def launch_scheduled_thread_run(
    *,
    thread_id: str,
    assistant_id: str | None,
    prompt: str,
    request: Request | None = None,
    app: Any | None = None,
    owner_user_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    origin: dict[str, Any] | None = None,
    title: str | None = None,
    subagent_enabled: bool = False,
    scheduled_launch_claim: ScheduledLaunchClaim | None = None,
) -> dict[str, Any]:
    """Start one scheduled occurrence as an internal run.

    The prompt message gets a stable id per occurrence (retried launches and
    reconnect hydration see one message) and, with ``origin``, the
    ``SCHEDULED_ORIGIN_KEY`` metadata the run thread renders. ``title``
    pre-sets a fresh run thread's title, so no title is generated.
    """
    if request is None:
        if app is None:
            raise ValueError("launch_scheduled_thread_run requires request or app")
        request = SimpleNamespace(
            app=app,
            headers=({INTERNAL_OWNER_USER_ID_HEADER_NAME: owner_user_id} if owner_user_id else {}),
            state=SimpleNamespace(
                user=get_internal_user(),
                auth_source=AUTH_SOURCE_INTERNAL,
                # Every trigger (schedule or "Run now") is server-started.
                run_origin=make_origin("schedule"),
            ),
            cookies={},
        )
    scheduled_task_run_id = (metadata or {}).get("scheduled_task_run_id")
    message: dict[str, Any] = {
        "role": "user",
        "content": prompt,
        "id": f"scheduled-{scheduled_task_run_id}" if isinstance(scheduled_task_run_id, str) else f"scheduled-{uuid.uuid4().hex}",
    }
    if origin:
        message["additional_kwargs"] = {SCHEDULED_ORIGIN_KEY: origin}
    graph_input: dict[str, Any] = {"messages": [message]}
    if title:
        graph_input["title"] = title
    context: dict[str, Any] = {"non_interactive": True}
    if owner_user_id:
        context["user_id"] = owner_user_id
    if subagent_enabled:
        context["subagent_enabled"] = True
    body = RunCreateRequest(
        assistant_id=assistant_id,
        input=graph_input,
        command=None,
        metadata=metadata or {},
        config={"recursion_limit": await asyncio.to_thread(_resolve_scheduler_recursion_limit)},
        # ``user_id`` mirrors what IM channels put in ``body.context`` so
        # runtime-context consumers without a ContextVar fallback (e.g.
        # user-scoped GuardrailMiddleware providers) see the owning user;
        # ``inject_authenticated_user_context`` skips the internal user.
        context=context,
        webhook=None,
        checkpoint_id=None,
        checkpoint=None,
        interrupt_before=None,
        interrupt_after=None,
        stream_mode=None,
        stream_subgraphs=False,
        stream_resumable=None,
        on_disconnect="continue",
        on_completion=None,
        multitask_strategy="reject",
        after_seconds=None,
        if_not_exists="create",
        feedback_keys=None,
    )
    scheduled_task_runtime = None
    task_id = (metadata or {}).get("scheduled_task_id")
    if owner_user_id and isinstance(task_id, str) and isinstance(scheduled_task_run_id, str):
        scheduled_task_runtime = {"task_id": task_id, "occurrence_id": scheduled_task_run_id, "user_id": owner_user_id}
        if (metadata or {}).get("scheduled_context_mode") == "fresh_thread_per_run" and isinstance((metadata or {}).get("scheduled_goal_objective"), str):
            scheduled_task_runtime["goal_objective"] = metadata["scheduled_goal_objective"]
    idempotency_key = f"scheduled-task:{scheduled_task_run_id}" if isinstance(scheduled_task_run_id, str) else None
    # Non-HTTP entry point: the lifespan scheduler calls this with a synthetic
    # request, so TraceMiddleware never runs. The scope is opened per launch,
    # never around the poller loop, or every scheduled run would collapse onto
    # one id. Reached from inside an HTTP request -- a manual trigger, or the
    # scheduler service's own per-occurrence scope -- ensure_trace_context
    # keeps that trace instead of minting a competing one.
    with ensure_trace_context():
        try:
            record = await start_run(
                body,
                thread_id,
                request,
                idempotency_key=idempotency_key,
                evidence_origin="scheduled",
                scheduled_task_runtime=scheduled_task_runtime,
                **({"scheduled_launch_claim": scheduled_launch_claim} if scheduled_launch_claim is not None else {}),
            )
        except HTTPException as exc:
            if isinstance(exc.detail, dict) and exc.detail.get("code") == "approval_pending":
                # Skip-and-retry: an approval pause on the thread is temporary,
                # not a permanent launch failure. The scheduler treats this as
                # an overlap conflict and retries on its normal cadence.
                logger.info("Scheduled launch skipped: thread %s has a pending approval", thread_id)
                raise ConflictError(str(exc.detail)) from exc
            raise
    return {"run_id": record.run_id, "thread_id": record.thread_id}


def _mcp_task_notification_prompt(event: dict[str, Any]) -> str:
    """Build the internal user turn for one immutable MCP task event snapshot."""
    payload = frame_untrusted_text(json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))
    instruction = (
        "A durable background MCP task has an update that requires the user's attention. "
        "Explain the update clearly and concisely. Do not expose or ask for a remote task ID. "
        "When status is input_required, show the question but explain that this MCP integration "
        "cannot resume the remote task with user input yet. When tracking_degraded is true, explain "
        "that DeerFlow will continue retrying at a lower frequency."
    )
    return f"{instruction}\n\n{payload}"


async def launch_mcp_task_notification_run(
    *,
    app: Any,
    thread_id: str,
    assistant_id: str | None,
    owner_user_id: str,
    task_id: str,
    dispatch_version: int,
    dispatch_attempt: int,
    event: dict[str, Any],
) -> dict[str, Any]:
    """Idempotently launch the Agent run that delivers one task event."""
    request = SimpleNamespace(
        app=app,
        headers={INTERNAL_OWNER_USER_ID_HEADER_NAME: owner_user_id},
        state=SimpleNamespace(user=get_internal_user(), auth_source=AUTH_SOURCE_INTERNAL, run_origin=make_origin("mcp_notification")),
        cookies={},
    )
    body = RunCreateRequest(
        assistant_id=assistant_id,
        input={
            "messages": [
                {
                    "role": "user",
                    "content": _mcp_task_notification_prompt(event),
                    "additional_kwargs": {"hide_from_ui": True},
                }
            ]
        },
        command=None,
        metadata={
            "mcp_task_notification": {
                "task_id": task_id,
                "dispatch_version": dispatch_version,
                "dispatch_attempt": dispatch_attempt,
            }
        },
        config=None,
        context={"non_interactive": True, "user_id": owner_user_id},
        webhook=None,
        checkpoint_id=None,
        checkpoint=None,
        interrupt_before=None,
        interrupt_after=None,
        stream_mode=None,
        stream_subgraphs=False,
        stream_resumable=None,
        on_disconnect="continue",
        on_completion=None,
        multitask_strategy="reject",
        after_seconds=None,
        if_not_exists="create",
        feedback_keys=None,
    )
    idempotency_key = f"mcp-task:{task_id}:{dispatch_version}:{dispatch_attempt}"
    # Non-HTTP entry point, same as launch_scheduled_thread_run above: the MCP
    # task service drives this from its own background loop, so one scope per
    # notification keeps every delivery attempt separately correlatable.
    try:
        with ensure_trace_context():
            record = await start_run(
                body,
                thread_id,
                request,
                idempotency_key=idempotency_key,
                require_existing_thread=True,
            )
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("code") == "approval_pending":
            # Temporary condition, not a permanent notification failure.
            raise ConflictError(str(exc.detail)) from exc
        if isinstance(exc, BusyThreadConflict):
            raise ConflictError(str(exc.detail)) from exc
        if exc.status_code in {400, 401, 403, 404, 409, 422, 501}:
            raise PermanentNotificationError(str(exc.detail)) from exc
        raise
    return {"run_id": record.run_id, "thread_id": record.thread_id}


async def sse_consumer(
    bridge: StreamBridge,
    record: RunRecord,
    request: Request,
    run_mgr: RunManager,
    *,
    apply_on_disconnect: bool = True,
    emit_gap_on_missing_stream: bool = False,
):
    """Async generator that yields SSE frames from the bridge.

    The ``finally`` block implements ``on_disconnect`` semantics, but only for
    the stream returned to the *creating* request (``apply_on_disconnect=True``):

    - ``cancel``: abort the background task on client disconnect.
    - ``continue``: let the task run; events are discarded.

    Join/observer streams pass ``apply_on_disconnect=False``: the creator's
    cancel-on-disconnect policy expresses the creator's intent for their own
    connection, and a read-only observer closing a join must not cancel the
    run (a runs:read-only credential would otherwise cancel without
    runs:cancel just by disconnecting). The ``/runs/stream`` routes pass
    ``RunStart.created``, so a same-key retry, which streams the creator's own
    cached record, only observes the run too.

    ``emit_gap_on_missing_stream`` is a separate creating-retry signal, default
    ``False``. ``create_or_reject`` sets ``record.idempotency_reused`` on the
    shared cached record and never clears it, so this function must not read
    that flag. Thread-scoped ``/runs/stream`` passes True only for this
    request's reuse. A valid reconnect cursor also requests replay
    explicitly, so it receives a gap if the terminal stream is gone.
    """
    last_event_id = request.headers.get("Last-Event-ID")

    def missing_stream_frame() -> str:
        if emit_gap_on_missing_stream or bridge.is_replay_cursor(last_event_id):
            # A bare `end` can hide events the client has not seen.
            # Point the client at durable state instead.
            return format_sse(
                "gap",
                {
                    "code": "stream_replay_gap",
                    "run_id": record.run_id,
                    "requested_event_id": last_event_id,
                    "earliest_available_event_id": None,
                    "latest_available_event_id": None,
                    "recovery": "reload_durable_state",
                },
            )
        return format_sse("end", None)

    if await _terminal_record_stream_missing(bridge, record):
        yield missing_stream_frame()
        return

    gap_emitted = False
    terminal_emitted = False
    disconnect_observed = False
    expired_heartbeat_seen = False
    stream_entry_seen = False
    try:
        async for entry in bridge.subscribe(record.run_id, last_event_id=last_event_id):
            if await request.is_disconnected():
                disconnect_observed = True
                break

            # Cleanup can delete the stream after the check above but before
            # the first read. The bridge then idles as if the producer had not
            # published yet, so recheck once the subscription goes quiet.
            # Keep this first-entry guard in sync with _consume_until_terminal.
            if entry is HEARTBEAT_SENTINEL and not stream_entry_seen and await _terminal_record_stream_missing(bridge, record):
                terminal_emitted = True
                yield missing_stream_frame()
                return
            stream_entry_seen = stream_entry_seen or entry is not HEARTBEAT_SENTINEL

            if isinstance(entry, StreamGap):
                gap_emitted = True
                yield format_sse(
                    "gap",
                    {
                        "code": "stream_replay_gap",
                        "run_id": record.run_id,
                        "requested_event_id": entry.requested_event_id,
                        "earliest_available_event_id": entry.earliest_available_event_id,
                        "latest_available_event_id": entry.latest_available_event_id,
                        "recovery": "reload_durable_state",
                    },
                )
                return

            if entry is HEARTBEAT_SENTINEL:
                completion_reason = await _orphan_recovery_observed_after_heartbeat(
                    record,
                    run_mgr,
                    bridge,
                )
                if completion_reason == _TERMINAL_STREAM_RECOVERED or (completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED and expired_heartbeat_seen):
                    if completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED and not await _cleanup_expired_stream_producer(
                        bridge,
                        record.run_id,
                    ):
                        expired_heartbeat_seen = False
                        yield ": heartbeat\n\n"
                        continue
                    terminal_emitted = True
                    yield format_sse("end", None)
                    return
                expired_heartbeat_seen = completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED
                yield ": heartbeat\n\n"
                continue

            expired_heartbeat_seen = False
            if entry is END_SENTINEL:
                terminal_emitted = True
                yield format_sse("end", None, event_id=entry.id or None)
                return

            yield format_sse(entry.event, entry.data, event_id=entry.id or None)

        if not disconnect_observed:
            raise RuntimeError("stream bridge subscription ended before a terminal event")
    except (GeneratorExit, asyncio.CancelledError):
        # Starlette closes the response generator or cancels its request task
        # when the creator connection disappears. Ordinary bridge exceptions
        # must not be mistaken for that client-owned lifecycle signal.
        disconnect_observed = True
        raise
    finally:
        # store_only records are cross-worker observation handles. An explicit
        # cancel-then-stream action has already persisted its request before
        # subscribing; a plain join disconnect must not invent a new
        # cancellation request. Only apply on_disconnect to locally-owned runs,
        # and only on the creator's own stream — never on an observer join.
        if disconnect_observed and apply_on_disconnect and not gap_emitted and not terminal_emitted and not record.store_only and record.status in (RunStatus.pending, RunStatus.running):
            if record.on_disconnect == DisconnectMode.cancel:
                await await_drained(run_mgr.cancel(record.run_id))


async def read_wait_run_result(request: Request, record: RunRecord) -> dict[str, Any]:
    if record.status != RunStatus.error and record.final_checkpoint_id and not record.ownership_lost:
        try:
            accessor, config = await abuild_checkpoint_state_accessor(request, thread_id=record.thread_id, assistant_id=record.assistant_id, checkpoint_id=record.final_checkpoint_id)
            snapshot = await accessor.aget(config)
            if checkpoint_exists(snapshot):
                return serialize_channel_values_for_api(snapshot.values)
        except Exception:
            logger.exception("Failed to fetch final checkpoint for run %s", record.run_id)
    return serialize_wait_run_status(record)


def serialize_wait_run_status(record: RunRecord) -> dict[str, Any]:
    """Return durable status and the error envelope recognized by the SDK."""
    result: dict[str, Any] = {"status": record.status.value, "error": record.error}
    if record.status == RunStatus.error:
        # A run stopped at its step limit keeps the error name of its stream
        # error frame, so callers such as IM channels can show its message
        # instead of a generic failure.
        name = "GraphRecursionError" if getattr(record, "stop_reason", None) == "recursion_capped" else "RunError"
        result["__error__"] = {"error": name, "message": record.error or "Run failed."}
    return result


async def _wait_for_client_disconnect(request: Request, stop: asyncio.Event) -> None:
    """Return once the ASGI server delivers ``http.disconnect`` for *request*.

    ``Request.is_disconnected()`` only peeks at the receive channel. Behind
    ``BaseHTTPMiddleware`` (``AuthMiddleware``, ``CSRFMiddleware``) that peek
    never sees the disconnect, so a non-streaming handler has to block on
    ``receive()``. Any request body still unread is discarded here: no caller
    reads the body after it starts waiting, and nothing else consumes this
    channel while it waits.

    *stop* ends the loop after the current message. Cancellation alone is not
    enough: the middleware's ``receive`` runs in an anyio task group that
    cancels its own scope when a message arrives, and a task cancellation
    landing at that moment is absorbed as the scope's own.
    """
    while not stop.is_set():
        if (await request.receive())["type"] == "http.disconnect":
            return


async def _stop_helper_tasks(*tasks: asyncio.Future) -> None:
    """Cancel *tasks* and return only after each has finished.

    The cancel is repeated until each task ends, because a layer under
    ``receive()`` can absorb one cancellation and block again in the same
    call. Caller cancellation that arrives meanwhile (anyio level
    cancellation repeats it at every await) is held until the helpers are
    done and then re-raised, so no watcher or bridge subscription outlives
    the request. Outcomes are retrieved to avoid "exception never retrieved".
    """
    caller_cancelled: asyncio.CancelledError | None = None
    while pending := [task for task in tasks if not task.done()]:
        for task in pending:
            task.cancel()
        try:
            await asyncio.wait(pending, timeout=0.05)
        except asyncio.CancelledError as exc:
            caller_cancelled = exc
    for task in tasks:
        if not task.cancelled():
            task.exception()
    if caller_cancelled is not None:
        raise caller_cancelled


async def _consume_until_terminal(bridge: StreamBridge, record: RunRecord, run_mgr: RunManager) -> bool:
    """Consume the run's bridge until it reaches a terminal state; return True.

    Raises:
        RuntimeError: The bridge subscription ended without a terminal event.
        Other bridge failures propagate unchanged.
    """
    # Probe in the consumer task so memory cleanup cannot run between the
    # check and subscribe, which would recreate an empty stream.
    if await _terminal_record_stream_missing(bridge, record):
        return True

    resume_from_event_id: str | None = None
    expired_heartbeat_seen = False
    while True:
        gap_seen = False
        stream_entry_seen = False
        entries = bridge.subscribe(record.run_id, last_event_id=resume_from_event_id)
        try:
            async for entry in entries:
                if entry is END_SENTINEL:
                    return True
                if isinstance(entry, StreamGap):
                    # The wait API only needs terminal completion, not a complete
                    # event replay. Resume at the retained tail rather than
                    # treating a bridge gap as a client disconnect.
                    if entry.latest_available_event_id is None:
                        current = await run_mgr.get(record.run_id, user_id=record.user_id) if record.store_only else record
                        if current is not None and await _terminal_record_stream_missing(bridge, current):
                            return True
                    resume_from_event_id = entry.latest_available_event_id
                    gap_seen = True
                    break
                if entry is HEARTBEAT_SENTINEL:
                    # As in sse_consumer, Redis can lose the stream between EXISTS
                    # and the first read. Each resubscription has its own window.
                    completion_reason = await _orphan_recovery_observed_after_heartbeat(
                        record,
                        run_mgr,
                        bridge,
                        check_missing_stream=not stream_entry_seen,
                    )
                    if completion_reason == _TERMINAL_STREAM_RECOVERED or (completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED and expired_heartbeat_seen):
                        if completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED and not await _cleanup_expired_stream_producer(
                            bridge,
                            record.run_id,
                        ):
                            expired_heartbeat_seen = False
                            continue
                        return True
                    expired_heartbeat_seen = completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED
                else:
                    stream_entry_seen = True
                    expired_heartbeat_seen = False
                # Heartbeats and regular events: keep waiting for END_SENTINEL.
        finally:
            # Close the subscription now rather than leaving it to the event
            # loop's async-generator finalizer after this task is gone.
            aclose = getattr(entries, "aclose", None)
            if aclose is not None:
                await aclose()
        if not gap_seen:
            raise RuntimeError("stream bridge subscription ended before a terminal event")


async def wait_for_run_completion(
    bridge: StreamBridge,
    record: RunRecord,
    request: Request,
    run_mgr: RunManager,
    *,
    apply_on_disconnect: bool,
) -> bool:
    """Wait for run completion, honouring on_disconnect.

    *apply_on_disconnect* is the caller's statement that this request created
    the run (``RunStart.created``). Only then does a disconnect apply the
    record's ``on_disconnect`` policy. A same-key retry, a request on a
    managed worker thread, and the cancel-then-wait paths, which have already
    requested cancellation, pass False. The value must come from the request,
    not from ``record.idempotency_reused``: a same-worker retry receives the
    creator's own cached record, and its flag stays set once any retry has
    matched.

    The non-streaming ``/wait`` endpoints used to ``await record.task``
    directly with no disconnect handling.  When the client (or an
    intermediate HTTP proxy) timed out during a long tool call such as
    ``pip install``, the handler would swallow ``CancelledError`` and
    serialize whatever checkpoint happened to exist — masking a half-finished
    run as a normal completion (issue #3265).

    The bridge is consumed in one task while a second task blocks on the
    request's ASGI ``receive`` channel. Whichever finishes first decides:

    - The run reaches a terminal state first (or both at once): return
      ``True`` and apply no disconnect policy.
    - ``http.disconnect`` arrives first, or the request task is cancelled:
      return ``False`` (or re-raise the cancellation). The run is cancelled
      once when *apply_on_disconnect* is set, ``record.on_disconnect`` is
      ``cancel``, the run is still pending or running, and this worker owns
      it. ``continue`` leaves it running. A ``store_only`` handle is never
      cancelled here, matching ``sse_consumer``.

    Both helper tasks are stopped before this function returns.

    Returns:
        ``True`` when the run completed, even if its stream was already
        cleaned up, ``False`` when the client disconnected first.  Callers must
        skip checkpoint serialization on ``False`` so a partial checkpoint
        is not returned as a normal response.

    Raises:
        RuntimeError: The bridge subscription ended without a terminal event.
        Other bridge failures propagate unchanged.
    """
    completed = False
    disconnect_observed = False
    stop_watching = asyncio.Event()
    consumer = asyncio.ensure_future(_consume_until_terminal(bridge, record, run_mgr))
    watcher = asyncio.ensure_future(_wait_for_client_disconnect(request, stop_watching))
    waiting: set[asyncio.Future] = {consumer, watcher}
    try:
        while True:
            done, _pending = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if consumer in done:
                completed = consumer.result()
                return completed
            if not watcher.cancelled() and watcher.exception() is None:
                disconnect_observed = True
                return False
            # A request that cannot be watched is not a disconnect; keep
            # waiting for the run instead of failing the response.
            logger.warning("Run %s: cannot watch the wait request for disconnects: %r", record.run_id, "cancelled" if watcher.cancelled() else watcher.exception())
            waiting = {consumer}
    except asyncio.CancelledError:
        # Request-task cancellation is the non-streaming equivalent of
        # Starlette closing an SSE response generator.
        disconnect_observed = True
        raise
    finally:
        stop_watching.set()
        try:
            await _stop_helper_tasks(consumer, watcher)
        finally:
            if disconnect_observed and apply_on_disconnect and not completed and not record.store_only and record.status in (RunStatus.pending, RunStatus.running):
                if record.on_disconnect == DisconnectMode.cancel:
                    await await_drained(run_mgr.cancel(record.run_id))
