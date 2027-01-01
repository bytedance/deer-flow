"""Runs endpoints — create, stream, wait, cancel.

Implements the LangGraph Platform runs API on top of
:class:`deerflow.agents.runs.RunManager` and
:class:`deerflow.agents.stream_bridge.StreamBridge`.

SSE format is aligned with the LangGraph Platform protocol so that
the ``useStream`` React hook from ``@langchain/langgraph-sdk/react``
works without modification.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.gateway.artifact_archive import ArtifactArchiveError, ArtifactArchiveResult, build_artifact_archive
from app.gateway.authz import require_cancel_permission_if, require_permission
from app.gateway.checkpoint_lineage import (
    CheckpointLineageError,
    CheckpointLineageTimeoutError,
    CheckpointParentMissingError,
    checkpoint_configurable,
    checkpoint_messages,
    find_checkpoint_before_message_chronologically,
    find_replay_checkpoint_before_message,
    history_parent_index,
    is_duration_only_checkpoint,
    parent_from_history_index,
    replay_lineage_timeout_http_error,
    resolve_history_versions,
    resolve_stamp_candidate_versions,
)
from app.gateway.checkpoint_mode_errors import (
    CHECKPOINT_MODE_ERRORS as _CHECKPOINT_MODE_ERRORS,
)
from app.gateway.checkpoint_mode_errors import (
    checkpoint_mode_http_error as _checkpoint_mode_http_error,
)
from app.gateway.context_usage import build_context_usage
from app.gateway.conversation_reader import (
    _is_thread_history_hidden_message_row,
    read_visible_message_page,
)
from app.gateway.conversation_reader import (
    default_history_hidden_run_ids as _default_history_hidden_run_ids,
)
from app.gateway.conversation_reader import (
    scan_visible_thread_messages as _scan_visible_thread_messages,
)
from app.gateway.deps import get_current_user, get_feedback_repo, get_run_event_store, get_run_manager, get_run_store, get_stream_bridge
from app.gateway.internal_auth import INTERNAL_SYSTEM_ROLE, get_trusted_internal_owner_user_id
from app.gateway.mention_edits import ends_mention_label, iter_mention_starts
from app.gateway.pagination import trim_run_message_page
from app.gateway.run_inputs import RunInputRequest, change_run_input, list_thread_inputs, submit_http_run_input
from app.gateway.run_models import RunCreateRequest
from app.gateway.services import (
    RUN_FAILED_FALLBACK_MESSAGE,
    STEP_LIMIT_FALLBACK_MESSAGE,
    _refresh_store_backed_run,
    build_thread_checkpoint_state_accessor,
    format_step_limit_fallback_message,
    read_wait_run_result,
    serialize_wait_run_status,
    sse_consumer,
    start_run,
    start_run_reporting_reuse,
    wait_for_run_completion,
)
from app.gateway.sse_headers import sse_response_headers
from app.gateway.tool_approvals import ApprovalResponseBody, answer_approval, list_approvals, revoke_approval_grants
from app.gateway.utils import sanitize_log_param
from app.gateway.worker_reference_edits import AmbiguousWorkerMentions, EditWorkerReference, resolve_edit_worker_references, worker_mention_spans
from deerflow.agents.human_input import extract_unanswered_human_input_request, read_human_input_response
from deerflow.agents.middlewares.dynamic_context_middleware import strip_injected_user_message_id_suffix
from deerflow.authz.sandbox_authz import safe_app_config_async
from deerflow.config.paths import get_paths, make_safe_user_id
from deerflow.constants import DELIVERY_PRESENTATION_TOOL_NAMES, MAX_EVENT_SEQ
from deerflow.coordination_references import MAX_WORKER_REFERENCES
from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_KEY
from deerflow.runtime import CancelOutcome, ConflictError, RunManager, RunRecord, RunStatus, ThreadOperationKind
from deerflow.runtime.goal import is_active_goal
from deerflow.runtime.runs import RollbackRejection
from deerflow.runtime.runs.store.base import format_run_cursor_created_at, normalize_run_created_at_iso
from deerflow.runtime.secret_context import redact_config_secrets, redact_metadata_secrets
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.sandbox.exceptions import SandboxAuthorizationError
from deerflow.utils.llm_text import strip_leading_think_blocks
from deerflow.utils.messages import ORIGINAL_USER_CONTENT_KEY, UNTRUSTED_INPUT_KEY, get_original_user_content_text, message_to_text, prompt_block_text, replace_content_blocks_text, resolve_original_user_content
from deerflow.utils.thread_id import ThreadId
from deerflow.workspace_changes import get_workspace_changes_response

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/threads", tags=["runs"])


@router.get("/{thread_id}/tool-approvals")
@require_permission("threads", "read", owner_check=True, require_existing=True)
async def get_tool_approvals(thread_id: ThreadId, request: Request):
    return await list_approvals(thread_id, request)


@router.post("/{thread_id}/runs/{run_id}/tool-approvals/{request_id}")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def submit_tool_approval(thread_id: ThreadId, run_id: str, request_id: str, body: ApprovalResponseBody, request: Request):
    return await answer_approval(thread_id, run_id, request_id, body, request)


@router.delete("/{thread_id}/tool-approvals/grants")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def revoke_tool_approval_grants(thread_id: ThreadId, request: Request):
    return await revoke_approval_grants(thread_id, request)


@router.post(
    "/{thread_id}/runs/{run_id}/inputs",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": RunInputRequest.model_json_schema()},
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["input", "files"],
                        "properties": {
                            "input": {"type": "string", "description": "JSON input with mode set to queue"},
                            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
                        },
                    },
                },
            },
        },
    },
)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def create_run_input(thread_id: ThreadId, run_id: str, request: Request):
    return await submit_http_run_input(thread_id, run_id, request)


@router.get("/{thread_id}/inputs")
@require_permission("threads", "read", owner_check=True, require_existing=True)
async def get_thread_inputs(thread_id: ThreadId, request: Request):
    return await list_thread_inputs(thread_id, request)


@router.delete("/{thread_id}/runs/{run_id}/inputs/{input_id}")
@require_permission("runs", "cancel", owner_check=True, require_existing=True)
async def remove_run_input(thread_id: ThreadId, run_id: str, input_id: str, request: Request):
    return await change_run_input(thread_id, run_id, input_id, request)


@router.post("/{thread_id}/runs/{run_id}/inputs/{input_id}/retry")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def retry_run_input(thread_id: ThreadId, run_id: str, input_id: str, request: Request):
    return await change_run_input(thread_id, run_id, input_id, request, retry=True)


REGENERATE_HISTORY_SCAN_LIMIT = 200
STOPPED_EDIT_JOURNAL_PAGE_LIMIT = 20
REGENERATE_RUN_FALLBACK_LIMIT = 50
# Doubled to keep ~200 effective checkpoints when duration-only checkpoints
# (one per successful run in steady state) consume roughly half of history.
REGENERATE_HISTORY_RAW_SCAN_LIMIT = REGENERATE_HISTORY_SCAN_LIMIT * 2
THREAD_MESSAGE_PAGE_SCAN_BATCH = 201
_artifact_archive_slots = asyncio.Semaphore(4)
_MISSING_REGENERATE_BASE_DETAIL = "Could not find an addressable checkpoint before the target user message"
_UNSAFE_REGENERATE_LINEAGE_DETAIL = "Could not safely resolve the checkpoint before the target user message"
_CROSS_RUN_REPLAY_DETAIL = "Cannot replay a turn that spans multiple runs. Send a new message instead."
THREAD_MESSAGE_LEGACY_SCAN_BATCH = 201
MAX_EVENT_TYPE_FILTERS = 100
_LEGACY_IDEMPOTENCY_REQUEST_KEY = "idempotency_request"


IdempotencyKeyHeader = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        max_length=255,
        description="Retry key for idempotent run admission within this thread",
    ),
]


def _scope_http_run_idempotency_key(request: Request, thread_id: str, key: str | None) -> str | None:
    """Namespace a caller key for the process-wide run idempotency index.

    Browser and API keys are scoped by owner and thread. A trusted internal
    caller's key is scoped by owner only: the IM channel manager derives it
    from the provider message, and a redelivery may be requested on another
    thread once ``/new`` rebound the conversation; it must then meet the run
    admitted for the first delivery (a 409) instead of starting a second one.
    """
    if not isinstance(key, str):
        return None
    key = key.strip()
    if not key:
        raise HTTPException(status_code=422, detail="Idempotency-Key must not be blank")
    owner_id = get_trusted_internal_owner_user_id(request)
    user = getattr(request.state, "user", None)
    if owner_id is None:
        user_id = getattr(user, "id", None)
        owner_id = str(user_id) if user_id is not None else get_effective_user_id()
    if getattr(user, "system_role", None) == INTERNAL_SYSTEM_ROLE:
        return "internal-run:" + hashlib.sha256(f"{owner_id}\0{key}".encode()).hexdigest()
    digest = hashlib.sha256(f"{owner_id}\0{thread_id}\0{key}".encode()).hexdigest()
    return f"http-run:{digest}"


def _is_duration_only_checkpoint(checkpoint_tuple: Any, history_index: dict[tuple[str, str], Any], versions=None, parent_versions=None) -> bool:
    return is_duration_only_checkpoint(checkpoint_tuple, parent=parent_from_history_index(checkpoint_tuple, history_index), versions=versions, parent_versions=parent_versions)


def compute_run_durations(runs) -> dict[str, int]:
    """Map run_id -> duration in seconds from run timestamps."""
    from datetime import datetime

    durations: dict[str, int] = {}
    for r in runs:
        if r.created_at and r.updated_at:
            try:
                created = datetime.fromisoformat(r.created_at.replace("Z", "+00:00"))
                updated = datetime.fromisoformat(r.updated_at.replace("Z", "+00:00"))
                # Duration includes admission time. The store preserves the last
                # lifecycle timestamp across evidence and queued input updates.
                durations[r.run_id] = int((updated - created).total_seconds())
            except Exception:
                logger.warning("Failed to parse timestamps for run %s", r.run_id, exc_info=True)
    return durations


def stamp_turn_duration_on_last_ai(messages, run_durations: dict[str, int], *, thread_id: str | None = None) -> None:
    """Attach each run's elapsed seconds to that run's final visible AI message only.

    ``turn_duration`` is the run's wall-clock lifetime (``compute_run_durations``),
    not model thinking time — it belongs to the run, not to individual messages.
    Stamping every AI message made the UI repeat the same number once per
    message and let tool-wait time read as thinking latency (#4152).
    Middleware-caller messages (e.g. title generation) are skipped so the badge
    lands on the assistant's actual final answer.

    Accepts both message shapes that carry ``run_id``: event-store rows, which
    wrap the message payload in a ``content`` dict, and flat serialized
    checkpoint messages (``/history``), where the payload is the row itself.

    The middleware skip is only effective on the event-store shape: checkpoint
    messages replayed on ``/history`` never carry ``metadata.caller`` (they are
    plain serialized LangChain messages), so this skip is inert there. That is
    not a gap in practice — middleware writes (e.g. title generation) go to
    thread metadata, not the ``messages`` channel, so no middleware message
    reaches a checkpoint's ``messages`` list to begin with.
    """
    stamped: set[str] = set()
    for msg in reversed(messages):
        rid = msg.get("run_id")
        if not rid or rid in stamped or rid not in run_durations:
            continue
        content = msg.get("content")
        payload = content if isinstance(content, dict) else msg
        metadata = msg.get("metadata")
        if metadata is None:
            metadata = {}
        elif not isinstance(metadata, Mapping):
            logger.warning(
                "Ignoring malformed event metadata for thread %s at row seq %s: expected a mapping, got %s",
                sanitize_log_param(thread_id or "<unknown>"),
                msg.get("seq", "<unknown>"),
                type(metadata).__name__,
            )
            metadata = {}
        is_middleware = str(metadata.get("caller", "")).startswith("middleware:")
        if payload.get("type") == "ai" and not is_middleware:
            raw_additional_kwargs = payload.get("additional_kwargs")
            if raw_additional_kwargs is None:
                additional_kwargs: dict[str, Any] = {}
            elif isinstance(raw_additional_kwargs, Mapping):
                # A Mapping is not necessarily mutable (for example, a
                # MappingProxyType from a serializer), so copy it before
                # attaching the duration.
                additional_kwargs = dict(raw_additional_kwargs)
            else:
                logger.warning(
                    "Ignoring malformed message additional_kwargs for thread %s at row seq %s: expected a mapping, got %s",
                    sanitize_log_param(thread_id or "<unknown>"),
                    msg.get("seq", "<unknown>"),
                    type(raw_additional_kwargs).__name__,
                )
                additional_kwargs = {}
            payload["additional_kwargs"] = additional_kwargs
            additional_kwargs["turn_duration"] = run_durations[rid]
            stamped.add(rid)


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class RegeneratePrepareRequest(BaseModel):
    message_id: str = Field(..., min_length=1, description="Assistant message id to regenerate")


class RegeneratePrepareResponse(BaseModel):
    input: dict[str, Any]
    checkpoint: dict[str, Any]
    metadata: dict[str, Any]
    target_run_id: str


class EditRegeneratePrepareRequest(BaseModel):
    human_message_id: str = Field(..., min_length=1, description="Source human message id to edit and rerun")
    replacement_text: str = Field(..., min_length=1, description="Replacement user-visible text")
    worker_references: list[EditWorkerReference] | None = Field(default=None, max_length=MAX_WORKER_REFERENCES)


class EditRegeneratePrepareResponse(RegeneratePrepareResponse):
    replacement_human_message_id: str
    source_message_ids: list[str]


class ThreadMessagesPageResponse(BaseModel):
    data: list[dict[str, Any]]
    has_more: bool
    next_before_seq: int | None = None


class RunResponse(BaseModel):
    run_id: str
    thread_id: str
    assistant_id: str | None = None
    status: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    multitask_strategy: str = "reject"
    created_at: str = ""
    updated_at: str = ""
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    llm_call_count: int = 0
    lead_agent_tokens: int = 0
    subagent_tokens: int = 0
    middleware_tokens: int = 0
    message_count: int = 0
    stop_reason: str | None = None
    error: str | None = Field(default=None, exclude_if=lambda value: value is None, description="Public failure summary for runs in error status.")


class ThreadRunsPageResponse(BaseModel):
    data: list[RunResponse]
    has_more: bool
    next_before_created_at: str | None = None
    next_before_run_id: str | None = None


class ArtifactArchiveManifestResponse(BaseModel):
    file_count: int


class ThreadTokenUsageModelBreakdown(BaseModel):
    tokens: int = 0
    runs: int = Field(
        default=0,
        description="Number of runs in which this model appeared; counts are non-exclusive for runs that used multiple models.",
    )


class ThreadTokenUsageCallerBreakdown(BaseModel):
    lead_agent: int = 0
    subagent: int = 0
    middleware: int = 0


class ThreadContextUsageBreakdown(BaseModel):
    """Approximate composition of the last model request, by source.

    Counts only: percentages are relative to ``context_window`` when the model
    declares one, and the frontend derives the per-category share when it does
    not. ``percentage``/``remaining_tokens`` are null in that case.
    """

    total_tokens: int = 0
    percentage: float | None = None
    remaining_tokens: int | None = None
    system_prompt_tokens: int = 0
    builtin_tools_tokens: int = 0
    mcp_tools_tokens: int = 0
    skill_body_tokens: int = 0
    memory_tokens: int = 0
    task_state_tokens: int = 0
    other_injection_tokens: int = 0
    conversation_tokens: int = 0
    tool_result_tokens: int = 0
    model_name: str | None = None
    context_window: int | None = None
    captured_at: str | None = None


class ThreadContextUsage(BaseModel):
    token_count: int = 0
    max_context_tokens: int | None = None
    percentage: float | None = None
    breakdown: ThreadContextUsageBreakdown | None = None


class ThreadTokenUsageResponse(BaseModel):
    thread_id: str
    active_usage_tracked: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="For include_active requests, whether the run journal records token usage.",
    )
    total_tokens: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_runs: int = 0
    total_batch_items: int = Field(
        default=0,
        description="Subagent batch items whose stored token usage is included in the totals, by_model and by_caller.subagent (they are not runs).",
    )
    by_model: dict[str, ThreadTokenUsageModelBreakdown] = Field(default_factory=dict)
    by_caller: ThreadTokenUsageCallerBreakdown = Field(default_factory=ThreadTokenUsageCallerBreakdown)
    context_usage: ThreadContextUsage | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def require_cancel_permission_when_action(request: Request, action: str | None) -> None:
    """Conditionally require ``runs:cancel`` for cancel-then-stream requests.

    ``stream_existing_run`` is gated at ``runs:read`` so action-less stream
    joins keep working with read-only credentials, but its ``action`` branch
    cancels the run — a separate permission. A read-only PAT (or any read-only
    credential) must not reach the cancel path, and decorators cannot express
    query-parameter-conditional permissions, so the check lives here. See
    ``authz.require_cancel_permission_if`` — the shared primitive for every
    request dimension that carries cancel capability.
    """
    require_cancel_permission_if(request, action is not None)


def _cancel_conflict_detail(run_id: str, record: RunRecord, action: str, outcome: CancelOutcome | RollbackRejection) -> str:
    if outcome == RollbackRejection.executor_unavailable:
        return f"Run {run_id} has an accepted rollback whose executor is no longer alive; rollback is no longer available"
    if outcome == RollbackRejection.not_accepted:
        return f"Run {run_id} was already cancelled without an accepted rollback; rollback is no longer possible"
    if action == "rollback" and outcome == CancelOutcome.unknown:
        return f"Could not confirm whether rollback was accepted for run {run_id}. Retry the request."
    if record.status in (RunStatus.pending, RunStatus.running):
        return f"Run {run_id} is not active on this worker and cannot be cancelled"
    return f"Run {run_id} is not cancellable (status: {record.status.value})"


def _compute_retry_after(lease_expires_at: str | None, grace_seconds: int) -> int | None:
    """Return seconds until the lease expires + grace, for ``Retry-After``.

    Returns ``None`` when the lease is NULL or unparseable so the caller
    can decide whether to send a generic 409 without the header.

    The ``max(1, ...)`` floor means a lease just about to expire yields
    ``Retry-After: 1``.  This is a lower bound, not a recommended poll
    interval — clients that honour this header should apply minimum
    backoff / jitter rather than retrying every second.
    """
    if lease_expires_at is None:
        return None
    try:
        dt = datetime.fromisoformat(lease_expires_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None
    remaining = (dt - datetime.now(UTC)).total_seconds() + grace_seconds
    return max(1, int(remaining))


async def _raise_lease_valid_elsewhere(
    run_id: str,
    run_mgr,  # RunManager (avoid import for testability)
    record: RunRecord,
) -> None:
    """Re-fetch the lease and raise HTTP 409 + Retry-After.

    ``record.lease_expires_at`` may be stale (fetched at request start while
    the owner renewed between our read and the conditional UPDATE). Re-read
    from the store to get the fresh value so ``Retry-After`` is accurate.
    """
    fresh = await _get_scoped_run(run_mgr, run_id, user_id=getattr(record, "user_id", None))
    if fresh is not None:
        record = fresh
    retry_after = _compute_retry_after(record.lease_expires_at, run_mgr.grace_seconds)
    headers: dict[str, str] = {}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    raise HTTPException(
        status_code=409,
        detail=f"Run {run_id} is active on another worker; retry after lease expiry.",
        headers=headers,
    )


def _public_run_error(record: RunRecord) -> str | None:
    """Give polling clients a recovery hint without publishing raw exception text."""
    if record.status != RunStatus.error:
        return None
    if record.stop_reason != "recursion_capped":
        return RUN_FAILED_FALLBACK_MESSAGE

    # The requested limit in kwargs may have been clamped. Only carry over
    # the effective number from the worker's summary, never paths or details.
    message = record.error if isinstance(record.error, str) else ""
    match = re.match(r"The run stopped at its step limit \(recursion_limit=([0-9]{1,10})\) before finishing\.", message)
    return format_step_limit_fallback_message(int(match[1])) if match else STEP_LIMIT_FALLBACK_MESSAGE


def _record_to_response(record: RunRecord) -> RunResponse:
    kwargs = dict(record.kwargs or {})
    legacy_idempotency_request = kwargs.pop(_LEGACY_IDEMPOTENCY_REQUEST_KEY, None)
    if isinstance(legacy_idempotency_request, dict) and legacy_idempotency_request.get("kind") == "resume":
        # Readers may outlive rows written by the pre-0034 rolling-upgrade
        # fence. Keep its private digest and synthetic input out of every
        # public run response; new writers use the dedicated ORM column.
        kwargs["input"] = None
    if "config" in kwargs:
        kwargs["config"] = redact_config_secrets(kwargs["config"])

    return RunResponse(
        run_id=record.run_id,
        thread_id=record.thread_id,
        assistant_id=record.assistant_id,
        status=record.status.value,
        metadata=redact_metadata_secrets(record.metadata),
        kwargs=kwargs,
        multitask_strategy=record.multitask_strategy,
        created_at=record.created_at,
        updated_at=record.updated_at,
        total_input_tokens=record.total_input_tokens,
        total_output_tokens=record.total_output_tokens,
        total_tokens=record.total_tokens,
        llm_call_count=record.llm_call_count,
        lead_agent_tokens=record.lead_agent_tokens,
        subagent_tokens=record.subagent_tokens,
        middleware_tokens=record.middleware_tokens,
        message_count=record.message_count,
        stop_reason=record.stop_reason,
        error=_public_run_error(record),
    )


def _message_id(message: Any) -> str | None:
    value = getattr(message, "id", None)
    if value is None and isinstance(message, dict):
        value = message.get("id")
    return str(value) if value else None


def _message_type(message: Any) -> str | None:
    value = getattr(message, "type", None)
    if value is None and isinstance(message, dict):
        value = message.get("type") or message.get("role")
    if value == "assistant":
        return "ai"
    return str(value) if value else None


def _message_name(message: Any) -> str | None:
    value = getattr(message, "name", None)
    if value is None and isinstance(message, dict):
        value = message.get("name")
    return str(value) if value else None


def _message_content(message: Any) -> Any:
    if isinstance(message, dict):
        return message.get("content")
    return getattr(message, "content", None)


def _message_text(message: Any) -> str:
    return message_to_text(message)


def _message_additional_kwargs(message: Any) -> dict[str, Any]:
    value = getattr(message, "additional_kwargs", None)
    if value is None and isinstance(message, dict):
        value = message.get("additional_kwargs")
    return dict(value or {}) if isinstance(value, dict) else {}


def _message_tool_calls(message: Any) -> list[Any]:
    value = getattr(message, "tool_calls", None)
    if value is None and isinstance(message, dict):
        value = message.get("tool_calls")
    if value is None:
        value = _message_additional_kwargs(message).get("tool_calls")
    return list(value) if isinstance(value, list) else []


def _is_hidden_or_control_message(message: Any) -> bool:
    message_type = _message_type(message)
    additional_kwargs = _message_additional_kwargs(message)
    return message_type == "remove" or _message_name(message) == "summary" or additional_kwargs.get("hide_from_ui") is True


def _is_visible_human_message(message: Any) -> bool:
    return _message_type(message) == "human" and not _is_hidden_or_control_message(message)


def _is_regenerate_human_message(message: Any) -> bool:
    """Return whether a human message is valid input for regenerate replay.

    Human-input card replies are intentionally hidden from the transcript, but
    they are still confirmed user input. Only the structured response protocol
    distinguishes them from summaries, goal continuations, and other hidden
    control messages.
    """
    if _message_type(message) != "human" or _message_name(message) == "summary":
        return False
    additional_kwargs = _message_additional_kwargs(message)
    if additional_kwargs.get("hide_from_ui") is True:
        return read_human_input_response(additional_kwargs) is not None
    return True


def _is_visible_ai_message(message: Any) -> bool:
    return _message_type(message) == "ai" and not _is_hidden_or_control_message(message)


def _check_replay_turn(messages: list[Any], source_human: Any, *, seeded_until: int | None = None) -> None:
    """A replay rewinds to the prompt but hides only one run in history."""
    source_index = next((i for i, message in enumerate(messages) if message is source_human), None)
    if source_index is None:
        return
    active_run_id = _message_additional_kwargs(source_human).get("run_id")
    for index in range(source_index + 1, len(messages)):
        message = messages[index]
        if _message_type(message) != "human" or _message_name(message) == "summary":
            continue
        if _is_regenerate_human_message(message):
            active_run_id = _message_additional_kwargs(message).get("run_id")
            continue
        if seeded_until is not None and index <= seeded_until:
            continue
        # Check the whole tail, even if a stopped reply only reached the journal.
        # Without ThreadDataMiddleware stamps, worker and batch wakeups still
        # carry the external-input marker, unlike in-run goal continuations.
        extra = _message_additional_kwargs(message)
        control_run_id = extra.get("run_id")
        if active_run_id and control_run_id:
            if active_run_id == control_run_id:
                continue
        elif extra.get(UNTRUSTED_INPUT_KEY) is not True:
            continue
        raise HTTPException(409, _CROSS_RUN_REPLAY_DETAIL)


def _seed_prefix_matches(seed_messages: list[Any], current_messages: list[Any]) -> bool:
    if len(seed_messages) > len(current_messages):
        return False
    for inherited, current in zip(seed_messages, current_messages, strict=False):
        inherited_id = _message_id(inherited)
        if inherited_id != _message_id(current) or _message_type(inherited) != _message_type(current):
            return False
        if _message_type(inherited) == "human" and _message_additional_kwargs(inherited).get("run_id") != _message_additional_kwargs(current).get("run_id"):
            return False
        if inherited_id is None and _message_content(inherited) != _message_content(current):
            return False
    return True


async def _checked_replay_base(thread_id: str, request: Request, head: Any, messages: list[Any], source: Any, target_index: int | None, seed_metadata: Mapping[str, Any] | None) -> Any:
    """Identify the inherited prefix on the same pinned walk as the replay base."""
    source_id = _message_id(source)
    if not source_id:
        raise HTTPException(status_code=409, detail="The source user message is missing an id")
    if seed_metadata is None or target_index is None:
        _check_replay_turn(messages, source)
        return await _find_base_checkpoint_before_human(thread_id, source_id, request, head_checkpoint=head)

    seeded_until = target_index
    seed_id = seed_metadata.get("history_seed_checkpoint_id")
    branch = seed_metadata.get("branch_seed") is True

    def match_seed(snapshot: Any) -> bool:
        nonlocal seeded_until
        if branch:
            metadata = getattr(snapshot, "metadata", None)
            if not isinstance(metadata, Mapping) or metadata.get("deerflow_branch") is not True:
                return False
        elif _checkpoint_configurable(snapshot).get("checkpoint_id") != seed_id:
            return False
        inherited = _checkpoint_messages(snapshot)
        if len(inherited) > target_index and _seed_prefix_matches(inherited, messages):
            seeded_until = len(inherited) - 1
        return True

    needs_seed = target_index < len(messages) - 1 and (branch or (isinstance(seed_id, str) and bool(seed_id))) and not match_seed(head)
    base = await _find_base_checkpoint_before_human(thread_id, source_id, request, head_checkpoint=head, match_ancestor=match_seed if needs_seed else None)
    _check_replay_turn(messages, source, seeded_until=seeded_until)
    return base


def _checkpoint_messages(snapshot: Any) -> list[Any]:
    return checkpoint_messages(snapshot)


def _checkpoint_values(snapshot: Any) -> dict[str, Any]:
    values = getattr(snapshot, "values", None)
    return dict(values) if isinstance(values, dict) else {}


def _checkpoint_configurable(checkpoint_tuple: Any) -> dict[str, Any]:
    return checkpoint_configurable(checkpoint_tuple)


def _checkpoint_response(checkpoint_tuple: Any) -> dict[str, Any]:
    configurable = _checkpoint_configurable(checkpoint_tuple)
    checkpoint_id = configurable.get("checkpoint_id")
    if not checkpoint_id:
        raise HTTPException(status_code=409, detail="Checkpoint is missing checkpoint_id")
    return {
        "checkpoint_ns": str(configurable.get("checkpoint_ns") or ""),
        "checkpoint_id": str(checkpoint_id),
        "checkpoint_map": configurable.get("checkpoint_map"),
    }


def _replay_source(message: Any) -> tuple[Any, str]:
    """Resolve the checkpoint content and original editable text together."""
    return resolve_original_user_content(_message_content(message), _message_additional_kwargs(message).get(ORIGINAL_USER_CONTENT_KEY))


def _replay_content(content: Any, text: str) -> list:
    if not isinstance(content, list):
        return [{"type": "text", "text": text}]
    if get_original_user_content_text(content) != text:
        content = replace_content_blocks_text(content, text)
    blocks = deepcopy(content)
    # Send provider text aliases back through the graph as canonical text.
    for block in blocks:
        if isinstance(block, dict) and prompt_block_text(block) is not None:
            block["type"] = "text"
    return blocks


def _clean_human_message_for_regenerate(message: Any) -> dict[str, Any]:
    additional_kwargs = _message_additional_kwargs(message)
    content, text = _replay_source(message)
    additional_kwargs.pop(ORIGINAL_USER_CONTENT_KEY, None)
    # Conversation attachments and their display chips belong to each send.
    additional_kwargs.pop("conversation_references", None)
    # A validated card answer must remain hidden and keep its request
    # correlation when it re-enters the graph. Other replayed user inputs are
    # made visible just as before.
    is_hidden_human_input_response = additional_kwargs.get("hide_from_ui") is True and read_human_input_response(additional_kwargs) is not None
    if not is_hidden_human_input_response:
        additional_kwargs.pop("hide_from_ui", None)

    clean_message: dict[str, Any] = {
        "type": "human",
        "content": _replay_content(content, text),
        "additional_kwargs": additional_kwargs,
    }
    # Replay the id the client originally sent. The dynamic-context reminder
    # re-keys the first user message of a thread to `{id}__user`, and replaying
    # that persisted id into a state that has no reminder yet makes the
    # middleware treat the turn as already injected, silently dropping the date
    # and memory block the original turn had.
    message_id = strip_injected_user_message_id_suffix(_message_id(message))
    if message_id:
        clean_message["id"] = message_id
    name = _message_name(message)
    if name:
        clean_message["name"] = name
    return clean_message


def _mention_selections(source_kwargs: dict[str, Any]) -> list[tuple[str, str, Any]]:
    skills = source_kwargs.get("skill_references")
    mentions = source_kwargs.get("extension_mentions")
    selections = [("skill_references", name, name) for name in (skills if isinstance(skills, list) else []) if isinstance(name, str) and name]
    selections += [("extension_mentions", item["label"], item) for item in (mentions if isinstance(mentions, list) else []) if isinstance(item, Mapping) and isinstance(item.get("label"), str) and item["label"]]
    return selections


def _mentioned_labels(text: str, labels: list[str], *, excluded_spans: Sequence[tuple[int, int]] = ()) -> Counter[str]:
    """Count the "@label" spans in text, matching the longest label first.

    Like restoreReferenceLabels in the composer, each span counts once, so
    "@Alice Chen" is not also a mention of "Alice". Spans already claimed by
    background worker references are excluded so a surviving worker mention
    cannot keep a removed skill or extension with the same or shorter label.
    """
    found: Counter[str] = Counter()
    position = 0
    for at, opening in iter_mention_starts(text):
        if at - len(opening) < position:
            continue
        for label in labels:
            end = at + 1 + len(label)
            if text.startswith(label, at + 1) and ends_mention_label(text, end, opening):
                if any(at < span_end and end > span_start for span_start, span_end in excluded_spans):
                    break
                found[label] += 1
                position = end
                break
    return found


def _edited_mention_metadata(
    selections: list[tuple[str, str, Any]],
    source_text: str,
    replacement_text: str,
    *,
    source_worker_references: Any,
    kept_worker_references: list[dict],
) -> dict[str, Any]:
    """Keep the @ selections whose "@label" text survived the edit.

    The composer sends each @ selection as metadata and replaces its token
    with readable "@label" text, which is what the edit box shows. Deleting
    that text is how a user drops the selection.

    Selections that share a label, such as two members both shown as
    "Release / Alice", cannot be told apart in plain text. They are kept only
    while the edited text still has every "@label" the source text had;
    otherwise all of them are dropped rather than guessing which one stays.
    """
    if not selections:
        return {}
    shared = Counter(label for _, label, _ in selections)
    labels = sorted(shared, key=len, reverse=True)
    source_worker_spans, source_counts = worker_mention_spans(source_text, source_worker_references, shared)
    kept_worker_spans, _ = worker_mention_spans(replacement_text, kept_worker_references, shared, source_counts=source_counts)
    before = _mentioned_labels(source_text, labels, excluded_spans=source_worker_spans)
    after = _mentioned_labels(replacement_text, labels, excluded_spans=kept_worker_spans)
    kept: dict[str, Any] = {}
    for key, label, value in selections:
        if after[label] and (shared[label] == 1 or after[label] >= max(before[label], shared[label])):
            kept.setdefault(key, []).append(deepcopy(value))
    return kept


def _clean_human_message_for_edit(
    message: Any,
    *,
    replacement_id: str,
    content: list,
    replacement_text: str,
    edited_text: str,
    preserve_unchanged_context: bool = False,
    worker_references: list[EditWorkerReference] | None = None,
) -> dict[str, Any]:
    source_kwargs = _message_additional_kwargs(message)
    context_keys = ("files", "referenced_message_contexts")
    if preserve_unchanged_context:
        context_keys += ("skill_references", "extension_mentions", KNOWLEDGE_SCOPE_KEY)
    additional_kwargs = {key: deepcopy(source_kwargs[key]) for key in context_keys if key in source_kwargs}

    _, original_text = _replay_source(message)
    selections = _mention_selections(source_kwargs)
    original_workers = source_kwargs.get("worker_references")
    try:
        kept = resolve_edit_worker_references(original_workers, original_text, replacement_text, worker_references, replay_text=edited_text, other_labels={label for _, label, _ in selections})
    except AmbiguousWorkerMentions as exc:
        raise HTTPException(status_code=409, detail="Edited worker mentions are ambiguous; reselect the referenced workers before rerunning.") from exc
    if not preserve_unchanged_context:
        additional_kwargs.update(_edited_mention_metadata(selections, original_text, edited_text, source_worker_references=original_workers, kept_worker_references=kept))
    if kept:
        additional_kwargs["worker_references"] = kept

    clean_message: dict[str, Any] = {
        "type": "human",
        "id": replacement_id,
        "content": content,
        "additional_kwargs": additional_kwargs,
    }
    name = _message_name(message)
    if name:
        clean_message["name"] = name
    return clean_message


def _is_terminal_assistant_text_message(message: Any) -> bool:
    return _is_visible_ai_message(message) and bool(_message_text(message).strip()) and not _message_tool_calls(message)


def _has_title(values: dict[str, Any]) -> bool:
    title = values.get("title")
    return isinstance(title, str) and bool(title)


def _has_active_goal(snapshot: Any) -> bool:
    return is_active_goal(_checkpoint_values(snapshot).get("goal"))


def _latest_editable_human_index(messages: list[Any], human_message_id: str) -> int:
    latest_human_index = next((index for index in range(len(messages) - 1, -1, -1) if _is_visible_human_message(messages[index])), None)
    if latest_human_index is None or _message_id(messages[latest_human_index]) != human_message_id:
        raise HTTPException(status_code=409, detail="Only the latest completed user turn can be edited")

    return latest_human_index


def _event_message_id(row: dict[str, Any]) -> str | None:
    content = row.get("content")
    if isinstance(content, BaseMessage):
        return _message_id(content)
    if isinstance(content, dict):
        return _message_id(content)
    return None


def _run_last_ai_matches_message(record: RunRecord, message: Any) -> bool:
    last_ai_message = (record.last_ai_message or "").strip()
    if not last_ai_message:
        return False
    target_text = _message_text(message)
    if not target_text:
        return False
    # Match both historical raw summaries and newer visible-answer summaries.
    return any(last_ai_message == text[: len(last_ai_message)] for text in (target_text.strip(), strip_leading_think_blocks(target_text)))


_TERMINAL_REPLAY_SOURCE_RUN_STATUSES = frozenset(
    {
        RunStatus.success.value,
        RunStatus.error.value,
        RunStatus.timeout.value,
        RunStatus.interrupted.value,
    }
)


async def _replay_hidden_run_ids(run_mgr: RunManager, thread_id: str, *, user_id: str | None) -> set[str]:
    if callable(getattr(run_mgr, "list_successful_regenerate_sources", None)) and callable(getattr(run_mgr, "list_edit_replay_visibility", None)):
        return await _default_history_hidden_run_ids(run_mgr, thread_id, user_id=user_id)

    # Minimal run-manager test doubles may expose only the recent run list.
    records = await run_mgr.list_by_thread(thread_id, user_id=user_id, limit=REGENERATE_RUN_FALLBACK_LIMIT)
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
        status = _run_status_value(record)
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


async def _resolve_target_run(
    thread_id: str,
    message_id: str,
    target_message: Any,
    source_human: Any,
    request: Request,
) -> tuple[str, Mapping[str, Any] | None]:
    user_id = await _run_scope_user_id(request, thread_id)
    run_mgr = get_run_manager(request)
    hidden_run_ids = await _replay_hidden_run_ids(run_mgr, thread_id, user_id=user_id)
    event_store = get_run_event_store(request)

    async def latest_matching(predicate, *, before_seq=None):
        rows, _ = await _scan_visible_thread_messages(
            thread_id,
            limit=1,
            before_seq=before_seq,
            after_seq=None,
            event_store=event_store,
            user_id=user_id,
            hidden_run_ids=hidden_run_ids,
            include_middleware=False,
            include_extra=False,
            batch_size=REGENERATE_HISTORY_SCAN_LIMIT,
            message_filter=predicate,
        )
        return rows[-1] if rows else None

    # Both lookups page through the journal. A rolled-back retry can leave
    # arbitrarily many tool calls and a duplicate prompt after this answer.
    row = await latest_matching(lambda item: item.get("event_type") in {"ai_message", "llm.ai.response"} and _event_message_id(item) == message_id)
    if row is not None:
        run_id = row.get("run_id")
        if isinstance(run_id, str) and run_id:
            human_id = strip_injected_user_message_id_suffix(_message_id(source_human))
            prompt = await latest_matching(lambda item: _is_regenerate_human_message(item.get("content")), before_seq=row["seq"]) if human_id else None
            if prompt and strip_injected_user_message_id_suffix(_event_message_id(prompt)) == human_id:
                if prompt.get("run_id") != run_id:
                    raise HTTPException(409, _CROSS_RUN_REPLAY_DETAIL)
                metadata = row.get("metadata")
                if isinstance(metadata, Mapping) and (metadata.get("branch_seed") is True or metadata.get("checkpoint_history_seed") is True):
                    return run_id, metadata
            return run_id, None

    source_run_id = _message_additional_kwargs(source_human).get("run_id")
    if isinstance(source_run_id, str) and source_run_id and source_run_id not in hidden_run_ids:
        return source_run_id, None

    records = await run_mgr.list_by_thread(thread_id, user_id=user_id, allow_legacy_default=_allows_legacy_default_owner(request), limit=REGENERATE_RUN_FALLBACK_LIMIT)
    fallback_record = next(
        (record for record in records if record.run_id not in hidden_run_ids and _run_status_value(record) in _TERMINAL_REPLAY_SOURCE_RUN_STATUSES and _run_last_ai_matches_message(record, target_message)),
        None,
    )
    if fallback_record is not None:
        return fallback_record.run_id, None
    logger.warning("Could not find source run for regenerate message %s in recent run events or earlier pages for thread %s", sanitize_log_param(message_id), sanitize_log_param(thread_id))
    raise HTTPException(status_code=409, detail="Could not find source run for assistant message")


async def _find_target_run_id(
    thread_id: str,
    message_id: str,
    target_message: Any,
    source_human: Any,
    request: Request,
) -> str:
    run_id, _ = await _resolve_target_run(thread_id, message_id, target_message, source_human, request)
    return run_id


async def _find_base_checkpoint_before_human(
    thread_id: str,
    human_message_id: str,
    request: Request,
    *,
    head_checkpoint: Any | None = None,
    match_ancestor: Callable[[Any], bool] | None = None,
) -> Any:
    try:
        accessor, base_config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    if head_checkpoint is not None:
        try:
            return await find_replay_checkpoint_before_message(accessor, head_checkpoint, human_message_id, match_ancestor=match_ancestor)
        except CheckpointLineageTimeoutError as exc:
            raise replay_lineage_timeout_http_error(thread_id, exc) from exc
        except CheckpointParentMissingError:
            # Some legacy or imported heads have no recorded parent link.
            # Only those heads can use the chronological compatibility scan.
            logger.debug(
                "Could not resolve parent lineage for regenerate thread %s; falling back to history scan",
                sanitize_log_param(thread_id),
                exc_info=True,
            )
        except CheckpointLineageError as exc:
            logger.warning(
                "Rejected unsafe checkpoint lineage for regenerate thread %s",
                sanitize_log_param(thread_id),
                exc_info=True,
            )
            raise HTTPException(status_code=409, detail=_UNSAFE_REGENERATE_LINEAGE_DETAIL) from exc
    try:
        raw_checkpoints = await accessor.ahistory(base_config, limit=REGENERATE_HISTORY_RAW_SCAN_LIMIT)
        history_index = history_parent_index(raw_checkpoints)
        version_cache: dict[tuple[str, str, str], Any] = {}
        checkpoints = []
        for item in raw_checkpoints:
            parent = parent_from_history_index(item, history_index)
            versions, parent_versions = await resolve_stamp_candidate_versions(accessor, item, parent, version_cache)
            if not _is_duration_only_checkpoint(item, history_index, versions=versions, parent_versions=parent_versions):
                checkpoints.append(item)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except Exception as exc:
        logger.exception("Failed to list checkpoints for regenerate thread %s", thread_id)
        raise HTTPException(status_code=500, detail="Failed to inspect checkpoint history") from exc

    previous_checkpoint, target_found = find_checkpoint_before_message_chronologically(raw_checkpoints, human_message_id, history_versions=await resolve_history_versions(accessor, raw_checkpoints, cache=version_cache))
    if target_found:
        if previous_checkpoint is None:
            raise HTTPException(
                status_code=409,
                detail=_MISSING_REGENERATE_BASE_DETAIL,
            )
        return previous_checkpoint

    if len(checkpoints) >= REGENERATE_HISTORY_SCAN_LIMIT:
        logger.warning(
            "Could not locate target user message %s in recent checkpoint history for thread %s (limit=%s)",
            sanitize_log_param(human_message_id),
            sanitize_log_param(thread_id),
            REGENERATE_HISTORY_SCAN_LIMIT,
        )
    raise HTTPException(
        status_code=409,
        detail=(f"Could not locate target user message in recent checkpoint history (limit={REGENERATE_HISTORY_SCAN_LIMIT})"),
    )


def _run_status_value(record: Any) -> str | None:
    status = getattr(record, "status", None)
    if isinstance(status, RunStatus):
        return status.value
    return str(status) if status is not None else None


async def _get_replay_source_run(run_mgr: RunManager, thread_id: str, run_id: str, *, user_id: str | None, allow_legacy_default: bool) -> RunRecord | None:
    record = await _get_scoped_run(run_mgr, run_id, user_id=user_id, allow_legacy_default=allow_legacy_default)
    if record is not None:
        return record
    # Cover recent in-memory/store hydration gaps without widening the caller's scope.
    records = await run_mgr.list_by_thread(thread_id, user_id=user_id, allow_legacy_default=allow_legacy_default, limit=20)
    return next((candidate for candidate in records if getattr(candidate, "run_id", None) == run_id), None)


async def _require_terminal_source_run(thread_id: str, run_id: str, request: Request) -> RunRecord:
    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    record = await _get_replay_source_run(run_mgr, thread_id, run_id, user_id=user_id, allow_legacy_default=_allows_legacy_default_owner(request))
    if record is None:
        raise HTTPException(status_code=409, detail="Could not find source run for assistant message")
    record_thread_id = getattr(record, "thread_id", None)
    if isinstance(record_thread_id, str) and record_thread_id and record_thread_id != thread_id:
        raise HTTPException(status_code=409, detail="Could not find source run for assistant message")
    if _run_status_value(record) not in _TERMINAL_REPLAY_SOURCE_RUN_STATUSES:
        raise HTTPException(status_code=409, detail="Only finished assistant runs can be edited and rerun")
    await _reject_multi_input_replay(run_id, request, user_id=user_id)
    return record


async def _reject_multi_input_replay(run_id: str, request: Request, *, user_id=None) -> None:
    store = getattr(get_run_manager(request), "input_store", None)
    if getattr(store, "supports_run_inputs", False) is not True:
        return
    row = await store.get(run_id, user_id=user_id, allow_legacy_default=_allows_legacy_default_owner(request))
    if row is not None and any(entry.get("mode") == "steer" and entry.get("status") != "cancelled" for entry in (row.get("run_inputs") or {}).get("items", [])):
        raise HTTPException(409, "This Run was adjusted while working; send a new message instead of replaying part of it")


async def _find_interrupted_target_run_id(
    thread_id: str,
    source_human: Any,
    request: Request,
) -> str | None:
    source_run_id = _message_additional_kwargs(source_human).get("run_id")
    if not isinstance(source_run_id, str) or not source_run_id:
        return None

    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    record = await _get_replay_source_run(run_mgr, thread_id, source_run_id, user_id=user_id, allow_legacy_default=_allows_legacy_default_owner(request))
    if record is None:
        return None
    if getattr(record, "thread_id", None) != thread_id:
        return None
    if _run_status_value(record) != RunStatus.interrupted.value:
        return None
    if source_run_id in await _replay_hidden_run_ids(run_mgr, thread_id, user_id=user_id):
        return None
    return source_run_id


async def _find_interrupted_edit_response(thread_id: str, source_human: Any, request: Request) -> tuple[str, str] | None:
    run_id = await _find_interrupted_target_run_id(thread_id, source_human, request)
    if run_id is None:
        return None

    user_id = await _run_scope_user_id(request, thread_id)
    event_store = get_run_event_store(request)
    before_seq = None
    messages_newest_first = []
    latest_visible_ai = None
    for _ in range(STOPPED_EDIT_JOURNAL_PAGE_LIMIT):
        rows = await event_store.list_messages_by_run(thread_id, run_id, limit=REGENERATE_HISTORY_SCAN_LIMIT, before_seq=before_seq, user_id=user_id)
        for row in reversed(rows):
            if _is_thread_history_hidden_message_row(row, thread_id=thread_id):
                continue
            message = row.get("content")
            if _message_type(message) is None or (_is_hidden_or_control_message(message) and not _is_regenerate_human_message(message)):
                continue
            messages_newest_first.append(message)
            if latest_visible_ai is None and row.get("event_type") in {"ai_message", "llm.ai.response"} and _is_visible_ai_message(message):
                latest_visible_ai = message
        if len(rows) < REGENERATE_HISTORY_SCAN_LIMIT:
            break
        next_before_seq = rows[0].get("seq")
        if not isinstance(next_before_seq, int) or (before_seq is not None and next_before_seq >= before_seq):
            return None
        before_seq = next_before_seq
    else:
        # An incomplete journal scan cannot establish that the turn is editable.
        return None

    if extract_unanswered_human_input_request(messages_newest_first[::-1]) is not None:
        return None
    if latest_visible_ai is not None and _is_terminal_assistant_text_message(latest_visible_ai) and (message_id := _message_id(latest_visible_ai)):
        return run_id, message_id
    return None


async def _replay_head(thread_id: str, request: Request) -> Any:
    try:
        accessor, latest_config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
        latest_checkpoint = await accessor.aget(latest_config)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except HTTPException:
        # Config-loading and other route-level errors keep their status/detail.
        raise
    except Exception as exc:
        logger.exception("Failed to read latest checkpoint for regenerate thread %s", thread_id)
        raise HTTPException(status_code=500, detail="Failed to read latest checkpoint") from exc
    latest_checkpoint_id = _checkpoint_configurable(latest_checkpoint).get("checkpoint_id")
    if not latest_checkpoint_id:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} has no checkpoint")

    return latest_checkpoint


async def _prepare_regenerate_payload(thread_id: str, message_id: str, request: Request, *, head: Any = None) -> RegeneratePrepareResponse:
    latest_checkpoint = head if head is not None else await _replay_head(thread_id, request)
    messages = _checkpoint_messages(latest_checkpoint)
    target_index = next((i for i, message in enumerate(messages) if _message_id(message) == message_id), None)
    seed_metadata = None
    if target_index is None:
        # A response interrupted during an LLM call can be visible in the live
        # stream without ever reaching a checkpoint. The server-stamped run ID
        # on the latest user message is the durable link to that partial turn.
        previous_human = next(
            (message for message in reversed(messages) if _is_regenerate_human_message(message)),
            None,
        )
        target_run_id = await _find_interrupted_target_run_id(thread_id, previous_human, request) if previous_human is not None else None
        if target_run_id is None:
            raise HTTPException(status_code=404, detail=f"Message {message_id} not found")
    else:
        target_message = messages[target_index]
        if not _is_visible_ai_message(target_message):
            raise HTTPException(status_code=409, detail="Only visible assistant messages can be regenerated")

        latest_visible_ai = next((message for message in reversed(messages) if _is_visible_ai_message(message)), None)
        if _message_id(latest_visible_ai) != message_id:
            raise HTTPException(status_code=409, detail="Only the latest assistant message can be regenerated")

        previous_human = next((message for message in reversed(messages[:target_index]) if _is_regenerate_human_message(message)), None)
        if previous_human is not None:
            target_run_id, seed_metadata = await _resolve_target_run(
                thread_id,
                message_id,
                target_message,
                previous_human,
                request,
            )
        else:
            target_run_id = None
    if previous_human is None:
        raise HTTPException(status_code=409, detail="Could not find the user message for this assistant response")
    if target_run_id is None:
        raise HTTPException(status_code=409, detail="Could not find source run for assistant message")
    base_checkpoint_tuple = await _checked_replay_base(thread_id, request, latest_checkpoint, messages, previous_human, target_index, seed_metadata)
    await _reject_multi_input_replay(target_run_id, request, user_id=await _run_scope_user_id(request, thread_id))
    checkpoint = _checkpoint_response(base_checkpoint_tuple)
    metadata = {
        "regenerate_from_message_id": message_id,
        "regenerate_from_run_id": target_run_id,
        "regenerate_checkpoint_id": checkpoint["checkpoint_id"],
    }
    regenerate_input: dict[str, Any] = {"messages": [_clean_human_message_for_regenerate(previous_human)]}
    latest_values = latest_checkpoint.values if isinstance(latest_checkpoint.values, dict) else {}
    latest_title = latest_values.get("title")
    if isinstance(latest_title, str) and latest_title:
        # Regenerate resumes from the checkpoint before the target human turn.
        # That checkpoint can predate a manual rename, so replay the current
        # title as graph input instead of letting checkpoint rollback restore
        # the older automatically generated title (#4457).
        regenerate_input["title"] = latest_title
    return RegeneratePrepareResponse(
        input=regenerate_input,
        checkpoint=checkpoint,
        metadata=metadata,
        target_run_id=target_run_id,
    )


class _EditSource(NamedTuple):
    human: Any
    answer_id: str
    message_ids: list[str]
    run_id: str
    record: RunRecord
    base: Any


async def _edit_source(thread_id: str, human_message_id: str, request: Request, latest_checkpoint: Any) -> _EditSource:
    messages = _checkpoint_messages(latest_checkpoint)
    if _has_active_goal(latest_checkpoint):
        raise HTTPException(status_code=409, detail="Cannot edit while a goal is active")

    latest_human_index = _latest_editable_human_index(messages, human_message_id)
    source_human = messages[latest_human_index]
    if extract_unanswered_human_input_request(messages[latest_human_index:]) is not None:
        raise HTTPException(status_code=409, detail="Only completed assistant text turns can be edited")

    last_ai_index = next((index for index in range(len(messages) - 1, latest_human_index, -1) if _is_visible_ai_message(messages[index])), None)
    source_ai = messages[last_ai_index] if last_ai_index is not None else None
    target_run_id = None
    if last_ai_index is not None and _is_terminal_assistant_text_message(source_ai):
        source_ai_id = _message_id(source_ai)
        if not source_ai_id:
            raise HTTPException(status_code=409, detail="The source assistant message is missing an id")
        source_message_ids = [message_id for message in messages[latest_human_index : last_ai_index + 1] if (message_id := _message_id(message))]
    else:
        stopped_response = await _find_interrupted_edit_response(thread_id, source_human, request)
        if stopped_response is None:
            raise HTTPException(status_code=409, detail="Only completed assistant text turns can be edited")
        target_run_id, source_ai_id = stopped_response
        checkpoint_message_ids = [message_id for message in messages[latest_human_index:] if (message_id := _message_id(message))]
        source_message_ids = list(dict.fromkeys([*checkpoint_message_ids, source_ai_id]))

    seed_metadata = None
    if target_run_id is None:
        # A clarification reply owns the subsequent answer, but the visible
        # question is still the edit/rewind base.
        prompt = next((item for item in reversed(messages[latest_human_index:last_ai_index]) if _is_regenerate_human_message(item)), source_human)
        target_run_id, seed_metadata = await _resolve_target_run(thread_id, source_ai_id, source_ai, prompt, request)
    base_checkpoint_tuple = await _checked_replay_base(thread_id, request, latest_checkpoint, messages, source_human, last_ai_index, seed_metadata)
    source_record = await _require_terminal_source_run(thread_id, target_run_id, request)
    return _EditSource(source_human, source_ai_id, source_message_ids, target_run_id, source_record, base_checkpoint_tuple)


async def _prepare_edit_regenerate_payload(
    thread_id: str,
    human_message_id: str,
    replacement_text: str,
    request: Request,
    *,
    worker_references: list[EditWorkerReference] | None = None,
) -> EditRegeneratePrepareResponse:
    normalized_text = replacement_text.strip()
    if not normalized_text:
        raise HTTPException(status_code=409, detail="Edited message cannot be empty")

    latest_checkpoint = await _replay_head(thread_id, request)
    source_human, source_ai_id, source_message_ids, target_run_id, source_record, base_checkpoint_tuple = await _edit_source(thread_id, human_message_id, request, latest_checkpoint)
    replacement_human_message_id = str(uuid.uuid4())
    source_content, original_text = _replay_source(source_human)
    is_unchanged_text = original_text.strip() == normalized_text
    replay_text = original_text if is_unchanged_text and isinstance(source_content, list) else normalized_text
    replacement = _clean_human_message_for_edit(
        source_human,
        replacement_id=replacement_human_message_id,
        content=_replay_content(source_content, replay_text),
        replacement_text=replacement_text,
        edited_text=replay_text,
        preserve_unchanged_context=is_unchanged_text,
        worker_references=worker_references,
    )

    checkpoint = _checkpoint_response(base_checkpoint_tuple)
    source_metadata = getattr(source_record, "metadata", None) or {}
    existing_group_id = source_metadata.get("edit_version_group_id") if isinstance(source_metadata, dict) else None
    # Reserved for future edit-chain grouping across repeated edits of the same
    # original prompt; current visibility still keys off regenerate_from_run_id.
    edit_version_group_id = existing_group_id if isinstance(existing_group_id, str) and existing_group_id else human_message_id
    metadata = {
        "replay_kind": "edit",
        "regenerate_from_message_id": source_ai_id,
        "regenerate_from_run_id": target_run_id,
        "regenerate_checkpoint_id": checkpoint["checkpoint_id"],
        "edit_from_message_id": human_message_id,
        "edit_message_id": replacement_human_message_id,
        "edit_version_group_id": edit_version_group_id,
    }
    edit_input: dict[str, Any] = {"messages": [replacement]}
    base_values = base_checkpoint_tuple.values if isinstance(getattr(base_checkpoint_tuple, "values", None), dict) else {}
    latest_values = latest_checkpoint.values if isinstance(latest_checkpoint.values, dict) else {}
    latest_title = latest_values.get("title")
    if (_has_title(base_values) or is_unchanged_text) and isinstance(latest_title, str) and latest_title:
        # Keep the current title across checkpoint rollback. For a changed
        # first prompt, an untitled replay base lets the title middleware
        # generate a title for that new prompt.
        edit_input["title"] = latest_title
    return EditRegeneratePrepareResponse(
        input=edit_input,
        checkpoint=checkpoint,
        metadata=metadata,
        target_run_id=target_run_id,
        replacement_human_message_id=replacement_human_message_id,
        source_message_ids=source_message_ids,
    )


async def validate_prepared_replay(thread_id: str, request: Request, metadata: Mapping[str, Any], configurable: Mapping[str, Any]) -> str:
    """Re-resolve the target under the admission lock before the edit can hide its source."""
    stale = "Replay target changed. Prepare the replay again."
    answer_id = metadata.get("regenerate_from_message_id")
    if not isinstance(answer_id, str) or not answer_id:
        raise HTTPException(409, stale)
    try:
        head = await _replay_head(thread_id, request)
        if metadata.get("replay_kind") == "edit":
            human_id = metadata.get("edit_from_message_id")
            if not isinstance(human_id, str) or not human_id:
                raise HTTPException(409, stale)
            source = await _edit_source(thread_id, human_id, request, head)
            if source.answer_id != answer_id:
                raise HTTPException(409, stale)
            run_id = source.run_id
            base = _checkpoint_response(source.base)
        else:
            prepared = await _prepare_regenerate_payload(thread_id, answer_id, request, head=head)
            run_id, base = prepared.target_run_id, prepared.checkpoint
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(409, stale) from exc
        raise
    if run_id != metadata.get("regenerate_from_run_id") or base["checkpoint_id"] != metadata.get("regenerate_checkpoint_id"):
        raise HTTPException(409, stale)
    if base["checkpoint_id"] != configurable.get("checkpoint_id") or base["checkpoint_ns"] != configurable.get("checkpoint_ns", ""):
        raise HTTPException(409, stale)
    return _checkpoint_configurable(head)["checkpoint_id"]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/{thread_id}/runs/regenerate/prepare", response_model=RegeneratePrepareResponse)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def prepare_regenerate_run(
    thread_id: ThreadId,
    body: RegeneratePrepareRequest,
    request: Request,
) -> RegeneratePrepareResponse:
    """Prepare input and checkpoint for regenerating the latest assistant turn."""
    return await _prepare_regenerate_payload(thread_id, body.message_id, request)


@router.post("/{thread_id}/runs/edit-regenerate/prepare", response_model=EditRegeneratePrepareResponse)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def prepare_edit_regenerate_run(
    thread_id: ThreadId,
    body: EditRegeneratePrepareRequest,
    request: Request,
) -> EditRegeneratePrepareResponse:
    """Prepare input and checkpoint for editing then rerunning the latest user turn."""
    return await _prepare_edit_regenerate_payload(thread_id, body.human_message_id, body.replacement_text, request, worker_references=body.worker_references)


@router.post("/{thread_id}/runs", response_model=RunResponse)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def create_run(
    thread_id: ThreadId,
    body: RunCreateRequest,
    request: Request,
    idempotency_key: IdempotencyKeyHeader = None,
) -> RunResponse:
    """Create a background run (returns immediately)."""
    record = await start_run(
        body,
        thread_id,
        request,
        idempotency_key=_scope_http_run_idempotency_key(request, thread_id, idempotency_key),
    )
    return _record_to_response(record)


@router.post("/{thread_id}/runs/stream")
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def stream_run(
    thread_id: ThreadId,
    body: RunCreateRequest,
    request: Request,
    idempotency_key: IdempotencyKeyHeader = None,
) -> StreamingResponse:
    """Create a run and stream events via SSE.

    The response includes a ``Content-Location`` header with the run's
    resource URL, matching the LangGraph Platform protocol.  The
    ``useStream`` React hook uses this to extract run metadata.
    """
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    # created and reused describe this request, not the shared cached record,
    # whose idempotency_reused flag any overlapping retry sets.
    started = await start_run_reporting_reuse(
        body,
        thread_id,
        request,
        idempotency_key=_scope_http_run_idempotency_key(request, thread_id, idempotency_key),
    )
    record = started.record

    # Same shape join already rejects: a reused store-only handle on a
    # process-local bridge has no owner stream. Subscribing would create an
    # empty log and wait forever. Terminal reuse still goes through
    # sse_consumer with emit_gap_on_missing_stream so a missing stream emits
    # gap rather than a bare end. First-time creates keep the default `end`.
    if record.store_only and not bridge.supports_cross_process and record.status in (RunStatus.pending, RunStatus.running):
        raise HTTPException(
            status_code=409,
            detail=f"Run {record.run_id} is not active on this worker and cannot be streamed",
        )

    return StreamingResponse(
        sse_consumer(
            bridge,
            record,
            request,
            run_mgr,
            # Only the creating request may cancel on disconnect; a retry that
            # closes its stream must not interrupt the run it joined.
            apply_on_disconnect=started.created,
            emit_gap_on_missing_stream=started.reused,
        ),
        media_type="text/event-stream",
        # LangGraph Platform includes run metadata in Content-Location.
        # The SDK uses a greedy regex to extract the run id from this path,
        # so it must point at the canonical run resource without extra suffixes.
        headers=sse_response_headers(content_location=f"/api/threads/{thread_id}/runs/{record.run_id}"),
    )


@router.post("/{thread_id}/runs/wait", response_model=dict)
@require_permission("runs", "create", owner_check=True, require_existing=True)
async def wait_run(
    thread_id: ThreadId,
    body: RunCreateRequest,
    request: Request,
    idempotency_key: IdempotencyKeyHeader = None,
) -> dict:
    """Create a run and block until it completes, returning the final state.

    A reused in-flight run that this worker cannot observe returns the durable
    status without blocking. A reused completed run also returns durable
    status: the latest thread checkpoint may belong to a later run.
    """
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    # created and reused describe this request, not the shared cached record,
    # whose idempotency_reused flag any overlapping retry sets.
    started = await start_run_reporting_reuse(
        body,
        thread_id,
        request,
        idempotency_key=_scope_http_run_idempotency_key(request, thread_id, idempotency_key),
    )
    record, reused = started.record, started.reused

    # Reused/hydrated records have no local task. Wait on the bridge when this
    # worker can observe it; otherwise return durable status rather than
    # serializing whatever checkpoint happens to exist.
    if getattr(record, "store_only", False) and not getattr(bridge, "supports_cross_process", False):
        record = await _refresh_store_backed_run(run_mgr, record)
        return serialize_wait_run_status(record)

    if record.task is not None or getattr(record, "store_only", False):
        # Only the creating request may cancel on disconnect; a retry that
        # dropped its connection must not interrupt the run it joined.
        completed = await wait_for_run_completion(bridge, record, request, run_mgr, apply_on_disconnect=started.created)
    else:
        completed = True

    if completed:
        record = await _refresh_store_backed_run(run_mgr, record)
        if not reused:
            return await read_wait_run_result(request, record)

    return serialize_wait_run_status(record)


def _parse_run_page_created_at(value: str) -> str:
    try:
        normalized = normalize_run_created_at_iso(value)
        datetime.fromisoformat(normalized)
    except ValueError:
        raise HTTPException(status_code=422, detail="before_created_at must be an ISO-8601 timestamp") from None
    return normalized


async def _thread_ownership_established(request: Request, thread_id: str) -> bool:
    """Whether an existing meta row with a concrete owner covers ``thread_id``.

    Missing rows (legacy compatibility) and NULL-owner rows (shared/pre-auth
    data) do **not** establish ownership, even though ``owner_check=True``
    still authorizes access to them.
    """
    thread_store = getattr(request.app.state, "thread_store", None)
    if thread_store is None:
        return False
    meta = await thread_store.get(thread_id, user_id=None)
    meta_owner = meta.get("user_id") if isinstance(meta, dict) else getattr(meta, "user_id", None)
    return meta is not None and bool(meta_owner)


async def _optional_request_user_id(request: Request) -> str | None:
    """Resolve the request's user id, tolerating minimal unit-test request stand-ins."""
    state = getattr(request, "state", None)
    if getattr(state, "auth_source", None) is None and getattr(request, "cookies", None) is None:
        return None
    return await get_current_user(request)


def _allows_legacy_default_owner(request: Request) -> bool:
    """Whether an ownerless trusted internal caller may match legacy NULL-owner runs."""
    state = getattr(request, "state", None)
    user = getattr(state, "user", None)
    return getattr(user, "system_role", None) == INTERNAL_SYSTEM_ROLE and get_trusted_internal_owner_user_id(request) is None


async def _get_scoped_run(
    run_mgr,
    run_id: str,
    *,
    user_id: str | None,
    allow_legacy_default: bool = False,
) -> RunRecord | None:
    """Fetch a run by id, passing ``user_id`` only when a caller scope is active.

    When ``allow_legacy_default`` is true (ownerless trusted internal caller
    scoped to ``"default"``), legacy records with an empty/``None`` owner stamp
    match the same default-owner contract that ``_require_run_visible_to_scope``
    enforces.
    """
    if user_id is None:
        return await run_mgr.get(run_id)
    if allow_legacy_default and user_id == "default":
        return await run_mgr.get(run_id, user_id=user_id, allow_legacy_default=True)
    return await run_mgr.get(run_id, user_id=user_id)


async def _run_scope_user_id(request: Request, thread_id: str) -> str | None:
    """Resolve the data-filter id for run and message reads, not for authorization.

    Thread visibility on these endpoints is already authorized by
    ``@require_permission(..., owner_check=True)``. Trusted internal callers
    are authorized as a synthetic internal user instead — ``id="default"``
    without an owner header, or the ``make_safe_user_id``-normalized owner
    otherwise — while ``start_run`` stamps run rows and run-event rows with
    the raw trusted-owner value. Filtering by the authorization identity
    therefore never matches the persisted rows (#5437).

    Owner isolation (#5448 review P1): ``owner_check=True`` also authorizes
    threads whose meta row is missing (legacy compatibility) or NULL-owner
    (shared/pre-auth data). On those, an unfiltered read would expose other
    users' persisted runs to the acting owner's internal caller, so the
    per-user filter is only dropped when the thread's meta row exists with an
    established owner; otherwise the raw trusted owner — the exact value
    ``start_run`` stamps — is retained as the filter. Browser/API sessions
    always keep the per-user filter. The thread token-usage aggregate is
    scoped the same way.

    Feedback note: an explicit ``None`` also skips the ``user_id`` WHERE in
    ``FeedbackRepository``, so on shared/NULL-owner threads several users'
    feedback rows collapse per run — ``FeedbackRepository.list_by_thread_grouped``
    / ``list_by_run_ids`` order deterministically (latest wins, ``feedback_id``
    breaks ties) to keep that well-defined.
    """
    # Tolerate state-less request stand-ins used by focused unit tests.
    state = getattr(request, "state", None)
    user = getattr(state, "user", None)
    if getattr(user, "system_role", None) != INTERNAL_SYSTEM_ROLE:
        return await _optional_request_user_id(request)
    if await _thread_ownership_established(request, thread_id):
        return None
    # Missing or NULL-owner meta row: ownership was never established, so the
    # isolation boundary is the acting owner's raw stamp (the exact value
    # start_run writes) — or, without an owner header, the synthetic
    # "default" identity, which only matches legacy default-stamped rows.
    owner = get_trusted_internal_owner_user_id(request)
    if owner is not None:
        return owner
    return await _optional_request_user_id(request)


async def _require_run_visible_to_scope(run_id: str, thread_id: str, request: Request) -> None:
    """Gate run-scoped sub-resource reads and writes (events, messages, join,
    stream, cancel, artifact archive).

    These routes query or mutate by ``(thread_id, run_id)``; events and
    messages add only the ``_run_scope_user_id`` data filter, which matches
    row stamps rather than gating the run itself (and the in-memory event
    store ignores ``user_id`` altogether). On threads without established
    ownership (missing or NULL-owner meta rows), a missing gate lets a caller
    read or cancel another owner's run by id (#5448 review P1 follow-up).
    The run's own stamp must therefore match the acting owner's raw value (or
    the legacy ``"default"`` stamp for ownerless internal callers) for
    internal callers, or the authenticated ``user_id`` for non-internal
    callers; established-ownership threads keep their existing semantics.
    """
    state = getattr(request, "state", None)
    user = getattr(state, "user", None)
    is_internal = getattr(user, "system_role", None) == INTERNAL_SYSTEM_ROLE
    if is_internal:
        if await _thread_ownership_established(request, thread_id):
            return
        scope = get_trusted_internal_owner_user_id(request) or "default"
    else:
        scope = await _optional_request_user_id(request)
        if scope is None:
            return
        if await _thread_ownership_established(request, thread_id):
            return
    record = await get_run_manager(request).get(run_id)
    if record is None:
        return
    record_owner = (getattr(record, "user_id", None) or "default") if is_internal else getattr(record, "user_id", None)
    if record.thread_id != thread_id or record_owner != scope:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")


@router.get("/{thread_id}/runs", response_model=list[RunResponse])
@require_permission("runs", "read", owner_check=True)
async def list_runs(thread_id: ThreadId, request: Request) -> list[RunResponse]:
    """List the newest runs for a thread (default 100, as a bare array)."""
    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    if user_id == "default" and _allows_legacy_default_owner(request):
        records = await run_mgr.list_by_thread(thread_id, user_id=user_id, allow_legacy_default=True)
    else:
        records = await run_mgr.list_by_thread(thread_id, user_id=user_id)
    return [_record_to_response(r) for r in records]


@router.get("/{thread_id}/runs/page", response_model=ThreadRunsPageResponse)
@require_permission("runs", "read", owner_check=True)
async def list_runs_page(
    thread_id: ThreadId,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    before_created_at: str | None = Query(default=None),
    before_run_id: str | None = Query(default=None, min_length=1),
) -> ThreadRunsPageResponse:
    """Return a newest-first keyset page of runs for a thread.

    Response: { data: [...], has_more: bool, next_before_created_at, next_before_run_id }
    Pass both cursor fields from the previous page's last row to continue.
    """
    if (before_created_at is None) != (before_run_id is None):
        raise HTTPException(
            status_code=422,
            detail="before_created_at and before_run_id must be provided together",
        )
    if before_created_at is not None:
        before_created_at = _parse_run_page_created_at(before_created_at)

    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    if user_id == "default" and _allows_legacy_default_owner(request):
        records = await run_mgr.list_by_thread(
            thread_id,
            user_id=user_id,
            allow_legacy_default=True,
            limit=limit + 1,
            before_created_at=before_created_at,
            before_run_id=before_run_id,
        )
    else:
        records = await run_mgr.list_by_thread(
            thread_id,
            user_id=user_id,
            limit=limit + 1,
            before_created_at=before_created_at,
            before_run_id=before_run_id,
        )
    has_more = len(records) > limit
    page = records[:limit]
    last = page[-1] if page and has_more else None
    return ThreadRunsPageResponse(
        data=[_record_to_response(record) for record in page],
        has_more=has_more,
        next_before_created_at=format_run_cursor_created_at(last.created_at) if last else None,
        next_before_run_id=last.run_id if last else None,
    )


@router.get("/{thread_id}/runs/{run_id}", response_model=RunResponse)
@require_permission("runs", "read", owner_check=True)
async def get_run(thread_id: ThreadId, run_id: str, request: Request) -> RunResponse:
    """Get details of a specific run."""
    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    record = await _get_scoped_run(
        run_mgr,
        run_id,
        user_id=user_id,
        allow_legacy_default=_allows_legacy_default_owner(request),
    )
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return _record_to_response(record)


@router.post("/{thread_id}/runs/{run_id}/cancel")
@require_permission("runs", "cancel", owner_check=True, require_existing=True)
async def cancel_run(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
    wait: bool = Query(default=False, description="Block until run completes after cancel"),
    action: Literal["interrupt", "rollback"] = Query(default="interrupt", description="Cancel action"),
) -> Response:
    """Cancel a running or pending run.

    - action=interrupt: Stop execution, keep current checkpoint (can be resumed)
    - action=rollback: Stop execution, revert to pre-run checkpoint state
    - wait=true: Block until the run fully stops, return 204
    - wait=false: Return immediately with 202

    In multi-worker deployments, a cancel landing on a non-owning worker
    durably notifies the owner when its lease is live, or takes over and
    terminalizes the run when that lease has expired.
    """
    await _require_run_visible_to_scope(run_id, thread_id, request)
    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    record = await _get_scoped_run(
        run_mgr,
        run_id,
        user_id=user_id,
        allow_legacy_default=_allows_legacy_default_owner(request),
    )
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    outcome = await run_mgr.cancel_with_reason(run_id, action=action)

    # Success paths — the run was cancelled locally, durably requested from
    # a live owner, or taken over from a dead worker.
    if outcome in (
        CancelOutcome.cancelled,
        CancelOutcome.requested,
        CancelOutcome.taken_over,
    ):
        if wait and record.task is not None:
            try:
                # The manager has already requested cancellation. A cancelled
                # HTTP waiter must not cancel the worker again during finalization.
                await asyncio.shield(record.task)
            except asyncio.CancelledError:
                caller = asyncio.current_task()
                if caller is not None and caller.cancelling():
                    raise
            return Response(status_code=204)
        if wait and outcome == CancelOutcome.requested:
            bridge = get_stream_bridge(request)
            if record.store_only and bridge.supports_cross_process:
                # Cancellation is already requested; a disconnect adds nothing.
                completed = await wait_for_run_completion(
                    bridge,
                    record,
                    request,
                    run_mgr,
                    apply_on_disconnect=False,
                )
                if completed:
                    return Response(status_code=204)
        return Response(status_code=202)

    if outcome == CancelOutcome.lease_valid_elsewhere:
        await _raise_lease_valid_elsewhere(run_id, run_mgr, record)

    # not_cancellable, not_active_locally, unknown
    raise HTTPException(status_code=409, detail=_cancel_conflict_detail(run_id, record, action, outcome))


@router.get("/{thread_id}/runs/{run_id}/join")
@require_permission("runs", "read", owner_check=True)
async def join_run(thread_id: ThreadId, run_id: str, request: Request) -> StreamingResponse:
    """Join an existing run's SSE stream."""
    await _require_run_visible_to_scope(run_id, thread_id, request)
    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    record = await _get_scoped_run(
        run_mgr,
        run_id,
        user_id=user_id,
        allow_legacy_default=_allows_legacy_default_owner(request),
    )
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    bridge = get_stream_bridge(request)
    if record.store_only and not bridge.supports_cross_process:
        raise HTTPException(status_code=409, detail=f"Run {run_id} is not active on this worker and cannot be streamed")

    return StreamingResponse(
        # Joins are read-only observation: the creator's cancel-on-disconnect
        # policy must not fire because an observer closed their connection.
        sse_consumer(bridge, record, request, run_mgr, apply_on_disconnect=False),
        media_type="text/event-stream",
        headers=sse_response_headers(),
    )


def _reject_get_stream_action(
    action: Literal["interrupt", "rollback"] | None = Query(default=None, include_in_schema=False),
) -> None:
    """Keep the GET join read-only before thread ownership or run lookup."""
    if action is not None:
        # SameSite=Lax still sends the session cookie on a cross-site top-level
        # safe navigation. Reject the state-changing action before the endpoint
        # wrapper performs its thread ownership lookup.
        raise HTTPException(
            status_code=405,
            detail="`action` is only supported on POST requests",
            headers={"Allow": "POST"},
        )


async def _stream_existing_run(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
    *,
    action: Literal["interrupt", "rollback"] | None,
    wait: int,
) -> Response:
    """Join an existing run's SSE stream, optionally cancelling it first.

    When ``action=interrupt`` or ``action=rollback`` is present the run is
    cancelled first; the response then streams any remaining buffered events
    so the client observes a clean shutdown.
    """
    require_cancel_permission_when_action(request, action)

    await _require_run_visible_to_scope(run_id, thread_id, request)
    run_mgr = get_run_manager(request)
    user_id = await _run_scope_user_id(request, thread_id)
    record = await _get_scoped_run(
        run_mgr,
        run_id,
        user_id=user_id,
        allow_legacy_default=_allows_legacy_default_owner(request),
    )
    if record is None or record.thread_id != thread_id:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    bridge = get_stream_bridge(request)
    if record.store_only and action is None and not bridge.supports_cross_process:
        raise HTTPException(status_code=409, detail=f"Run {run_id} is not active on this worker and cannot be streamed")

    # Cancel if an action was requested (stop-button / interrupt flow)
    if action is not None:
        outcome = await run_mgr.cancel_with_reason(run_id, action=action)
        if outcome == CancelOutcome.taken_over:
            # The run was on another worker and is now marked ``error`` in the
            # store.  There is no local stream to drain — return immediately so
            # the client doesn't hang on an SSE subscription this worker can
            # never serve.
            return Response(status_code=202)
        if outcome not in (CancelOutcome.cancelled, CancelOutcome.requested):
            if outcome == CancelOutcome.lease_valid_elsewhere:
                await _raise_lease_valid_elsewhere(run_id, run_mgr, record)
            raise HTTPException(status_code=409, detail=_cancel_conflict_detail(run_id, record, action, outcome))
        if outcome == CancelOutcome.requested and record.store_only and not bridge.supports_cross_process:
            # The request is durable, but this bridge cannot observe the
            # owner's stream. Returning 202 is safer than hanging forever on
            # a process-local subscription.
            return Response(status_code=202)
        if wait and record.task is not None:
            try:
                await asyncio.shield(record.task)
            except asyncio.CancelledError:
                caller = asyncio.current_task()
                if caller is not None and caller.cancelling():
                    raise
            except Exception:
                pass
            return Response(status_code=204)
        if wait and outcome == CancelOutcome.requested:
            # Cancellation is already requested; a disconnect adds nothing.
            completed = await wait_for_run_completion(
                bridge,
                record,
                request,
                run_mgr,
                apply_on_disconnect=False,
            )
            return Response(status_code=204 if completed else 202)

    return StreamingResponse(
        # Both methods of this handler are join surfaces: a POST carrying an
        # action cancels explicitly above (already gated by
        # require_cancel_permission_when_action), and an action-less join is
        # read-only observation — the creator's cancel-on-disconnect policy
        # must not fire because a joiner closed their connection.
        sse_consumer(bridge, record, request, run_mgr, apply_on_disconnect=False),
        media_type="text/event-stream",
        headers=sse_response_headers(),
    )


# Register POST before GET to preserve the historical route precedence and
# Allow header, while separate signatures keep cancel-only parameters off the
# GET schema. The shared route name keeps generated operationIds stable.
@router.post("/{thread_id}/runs/{run_id}/stream", response_model=None, name="stream_existing_run")
@require_permission("runs", "read", owner_check=True)
async def stream_existing_run(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
    action: Literal["interrupt", "rollback"] | None = Query(default=None, description="Cancel action"),
    wait: int = Query(default=0, description="Block until cancelled (1) or return immediately (0)"),
) -> Response:
    """Join an existing run's SSE stream, optionally cancelling it first."""
    return await _stream_existing_run(thread_id, run_id, request, action=action, wait=wait)


@router.get(
    "/{thread_id}/runs/{run_id}/stream",
    response_model=None,
    dependencies=[Depends(_reject_get_stream_action)],
    name="stream_existing_run",
)
@require_permission("runs", "read", owner_check=True)
async def join_existing_run_stream(thread_id: ThreadId, run_id: str, request: Request) -> Response:
    """Join an existing run's observation-only SSE stream."""
    return await _stream_existing_run(thread_id, run_id, request, action=None, wait=0)


# ---------------------------------------------------------------------------
# Messages / Events / Token usage endpoints
# ---------------------------------------------------------------------------

# `run_events.seq` maps to a 32-bit INTEGER on PostgreSQL, so cursor values
# above MAX_EVENT_SEQ fail at the driver instead of returning an empty page.


@router.get("/{thread_id}/messages")
@require_permission("runs", "read", owner_check=True)
async def list_thread_messages(
    thread_id: ThreadId,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    before_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
    after_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
) -> list[dict]:
    """Return displayable messages for a thread (across all runs), with feedback attached."""
    # Resolve the data-filter id once (None for internal callers on threads
    # with established ownership — see `_run_scope_user_id`); it scopes the
    # feedback query, the hidden-run lookup, the event-store scan and
    # turn-duration injection.
    user_id = await _run_scope_user_id(request, thread_id)
    run_mgr = get_run_manager(request)
    hidden_run_ids = await _default_history_hidden_run_ids(run_mgr, thread_id, user_id=user_id)
    messages, _ = await _scan_visible_thread_messages(
        thread_id,
        limit=limit,
        before_seq=before_seq,
        after_seq=after_seq,
        event_store=get_run_event_store(request),
        user_id=user_id,
        hidden_run_ids=hidden_run_ids,
        include_middleware=True,
        include_extra=False,
        batch_size=THREAD_MESSAGE_LEGACY_SCAN_BATCH,
    )

    # Find the last AI message per run_id. AI messages are persisted by
    # RunJournal with event_type "llm.ai.response" (see runtime/journal.py);
    # the event store returns that value verbatim, so match on it here.
    last_ai_per_run: dict[str, int] = {}  # run_id -> index in messages list
    for i, msg in enumerate(messages):
        if msg.get("event_type") == "llm.ai.response":
            last_ai_per_run[msg["run_id"]] = i

    # Attach feedback to the last AI message of each run. Only query when there
    # is an AI message to attach it to — threads with no completed AI turn yet
    # would otherwise pay for a grouped feedback lookup whose result is unused.
    feedback_map: dict[str, dict] = {}
    if last_ai_per_run:
        feedback_repo = get_feedback_repo(request)
        feedback_map = await feedback_repo.list_by_thread_grouped(thread_id, user_id=user_id)

    last_ai_indices = set(last_ai_per_run.values())
    for i, msg in enumerate(messages):
        if i in last_ai_indices:
            run_id = msg["run_id"]
            fb = feedback_map.get(run_id)
            msg["feedback"] = (
                {
                    "feedback_id": fb["feedback_id"],
                    "rating": fb["rating"],
                    "comment": fb.get("comment"),
                }
                if fb
                else None
            )
        else:
            msg["feedback"] = None

    runs = await run_mgr.list_by_thread(thread_id, user_id=user_id)
    run_durations = compute_run_durations(runs)

    if run_durations:
        stamp_turn_duration_on_last_ai(messages, run_durations, thread_id=thread_id)

    return messages


async def _scan_thread_message_page(
    thread_id: str,
    *,
    limit: int,
    before_seq: int | None,
    request: Request,
    user_id: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Select the newest ``limit + 1`` page-eligible rows before a cursor."""
    return await read_visible_message_page(
        event_store=get_run_event_store(request),
        run_manager=get_run_manager(request),
        thread_id=thread_id,
        limit=limit,
        before_seq=before_seq,
        user_id=user_id,
        batch_size=THREAD_MESSAGE_PAGE_SCAN_BATCH,
    )


async def _enrich_thread_message_page(
    thread_id: str,
    rows: list[dict[str, Any]],
    *,
    request: Request,
    user_id: str | None,
) -> list[dict[str, Any]]:
    """Attach run-scoped duration and feedback without mutating store rows."""
    data = deepcopy(rows)
    if not data:
        return data

    run_ids = {row["run_id"] for row in data if isinstance(row.get("run_id"), str)}
    run_mgr = get_run_manager(request)
    records = await run_mgr.get_many_by_thread(thread_id, run_ids, user_id=user_id)
    run_durations = compute_run_durations(records.values())

    event_store = get_run_event_store(request)
    last_ai_seq_by_run = await event_store.get_last_visible_ai_seq_by_run(thread_id, run_ids, user_id=user_id)
    feedback_map: dict[str, dict] = {}
    feedback_run_ids = {run_id for row in data if isinstance((run_id := row.get("run_id")), str) and row.get("seq") == last_ai_seq_by_run.get(run_id)}
    if feedback_run_ids:
        feedback_repo = get_feedback_repo(request)
        feedback_map = await feedback_repo.list_by_run_ids(thread_id, feedback_run_ids, user_id=user_id)

    for row in data:
        run_id = row.get("run_id")
        row["feedback"] = None
        if row.get("seq") == last_ai_seq_by_run.get(run_id):
            feedback = feedback_map.get(run_id)
            if feedback:
                row["feedback"] = {
                    "feedback_id": feedback["feedback_id"],
                    "rating": feedback["rating"],
                    "comment": feedback.get("comment"),
                }

    # ``turn_duration`` is the run's wall-clock lifetime, not model thinking
    # time — stamp it on the run's LAST visible AI message only so the UI does
    # not repeat the same number on every intermediate AI message of a
    # multi-step turn (#4152). The legacy ``GET /messages`` and ``/history``
    # endpoints already use ``stamp_turn_duration_on_last_ai``; the page
    # endpoint was inlining the equivalent loop but stamping every AI row,
    # which #4163 fixed for the other paths and missed here.
    stamp_turn_duration_on_last_ai(data, run_durations, thread_id=thread_id)
    return data


@router.get("/{thread_id}/messages/page", response_model=ThreadMessagesPageResponse)
@require_permission("runs", "read", owner_check=True)
async def list_thread_messages_page(
    thread_id: ThreadId,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    before_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
) -> ThreadMessagesPageResponse:
    """Return a backward page ordered by the thread-global event sequence."""
    if "after_seq" in request.query_params:
        raise HTTPException(status_code=422, detail="after_seq is not supported by this backward-only endpoint")

    user_id = await _run_scope_user_id(request, thread_id)
    rows, has_more = await _scan_thread_message_page(
        thread_id,
        limit=limit,
        before_seq=before_seq,
        request=request,
        user_id=user_id,
    )
    data = await _enrich_thread_message_page(thread_id, rows, request=request, user_id=user_id)
    return ThreadMessagesPageResponse(
        data=data,
        has_more=has_more,
        next_before_seq=data[0]["seq"] if has_more else None,
    )


@router.get("/{thread_id}/runs/{run_id}/messages")
@require_permission("runs", "read", owner_check=True)
async def list_run_messages(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
    limit: int = Query(default=50, le=200, ge=1),
    before_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
    after_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
) -> dict:
    """Return paginated messages for a specific run.

    Response: { data: [...], has_more: bool }
    """
    await _require_run_visible_to_scope(run_id, thread_id, request)
    user_id = await _run_scope_user_id(request, thread_id)
    event_store = get_run_event_store(request)
    rows = await event_store.list_messages_by_run(
        thread_id,
        run_id,
        limit=limit + 1,
        before_seq=before_seq,
        after_seq=after_seq,
        user_id=user_id,
    )
    data, has_more = trim_run_message_page(rows, limit=limit, after_seq=after_seq)

    if data:
        run_mgr = get_run_manager(request)
        record = await _get_scoped_run(
            run_mgr,
            run_id,
            user_id=user_id,
            allow_legacy_default=_allows_legacy_default_owner(request),
        )
        if record:
            durations = compute_run_durations([record])
            if durations:
                stamp_turn_duration_on_last_ai(data, durations, thread_id=thread_id)

    return {"data": data, "has_more": has_more}


def _archive_response_chunks(result: ArtifactArchiveResult):
    try:
        while chunk := result.file.read(1024 * 1024):
            yield chunk
    finally:
        result.file.close()


async def _build_archive_without_abandoning_worker(
    outputs_dir,
    user_data_dir,
    presented_paths: list[str],
    *,
    extra_reserved_dir_names: set[str],
) -> ArtifactArchiveResult:
    if _artifact_archive_slots.locked():
        raise ArtifactArchiveError("Too many artifact archives are being created; try again shortly", 429)
    await _artifact_archive_slots.acquire()
    build_task = asyncio.create_task(
        asyncio.to_thread(
            build_artifact_archive,
            outputs_dir,
            presented_paths,
            user_data_dir=user_data_dir,
            extra_reserved_dir_names=extra_reserved_dir_names,
        )
    )
    try:
        return await asyncio.shield(build_task)
    except asyncio.CancelledError:
        while not build_task.done():
            try:
                await asyncio.shield(build_task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not build_task.cancelled():
            try:
                build_task.result().file.close()
            except Exception:
                pass
        raise
    finally:
        _artifact_archive_slots.release()


def _presented_files_from_delivery(events: list[dict]) -> list[str]:
    if len(events) != 1:
        raise HTTPException(status_code=409, detail="This response has no verified artifact delivery")
    content = events[0].get("content")
    by_tool = content.get("by_tool") if isinstance(content, dict) else None
    if not isinstance(by_tool, dict):
        raise HTTPException(status_code=409, detail="This response has no verified artifact delivery")
    presented: list[str] = []
    for tool_name in DELIVERY_PRESENTATION_TOOL_NAMES:
        paths = by_tool.get(tool_name, [])
        if not isinstance(paths, list):
            raise HTTPException(status_code=409, detail="This response has no verified artifact delivery")
        presented.extend(paths)
    if not presented or any(not isinstance(path, str) for path in presented):
        raise HTTPException(status_code=409, detail="This response has no verified artifact delivery")
    return presented


async def _archive_presented_paths(thread_id: ThreadId, run_id: str, request: Request) -> list[str]:
    user_id = await _run_scope_user_id(request, thread_id)
    run = await get_run_store(request).get(run_id, user_id=user_id)
    if run is None or run.get("thread_id") != thread_id or run.get("operation_kind", "run") != "run":
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if run.get("status") in {RunStatus.pending.value, RunStatus.running.value}:
        raise HTTPException(status_code=409, detail="This run has not finished")

    events = await get_run_event_store(request).list_events(
        thread_id,
        run_id,
        event_types=["run.delivery"],
        limit=2,
        user_id=user_id,
    )
    return _presented_files_from_delivery(events)


@router.get(
    "/{thread_id}/runs/{run_id}/artifacts/archive",
    response_model=ArtifactArchiveManifestResponse,
)
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def get_run_artifact_archive_manifest(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
) -> ArtifactArchiveManifestResponse:
    """Return the verified terminal delivery count used by the archive."""
    await _require_run_visible_to_scope(run_id, thread_id, request)
    presented_paths = await _archive_presented_paths(thread_id, run_id, request)
    return ArtifactArchiveManifestResponse(file_count=len(dict.fromkeys(presented_paths)))


@router.post("/{thread_id}/runs/{run_id}/artifacts/archive")
@require_permission("runs", "read", owner_check=True, require_existing=True)
async def create_run_artifact_archive(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
) -> StreamingResponse:
    """Download the current contents of the files presented by one terminal run."""
    await _require_run_visible_to_scope(run_id, thread_id, request)
    presented_paths = await _archive_presented_paths(thread_id, run_id, request)

    raw_owner_user_id = get_trusted_internal_owner_user_id(request)
    effective_user_id = make_safe_user_id(raw_owner_user_id) if raw_owner_user_id else get_effective_user_id()
    try:
        app_config = await safe_app_config_async()
    except SandboxAuthorizationError as exc:
        raise HTTPException(status_code=503, detail="Artifact archive is temporarily unavailable") from exc
    custom_tool_output_dir = getattr(getattr(app_config, "tool_output", None), "storage_subdir", None)
    extra_reserved_dir_names = {custom_tool_output_dir} if isinstance(custom_tool_output_dir, str) else set()
    paths = get_paths()
    user_data_dir = paths.sandbox_user_data_dir(thread_id, user_id=effective_user_id)
    outputs_dir = paths.sandbox_outputs_dir(thread_id, user_id=effective_user_id)

    try:
        async with get_run_manager(request).reserve_thread_operation(
            thread_id,
            kind=ThreadOperationKind.artifact_archive,
            user_id=effective_user_id,
        ):
            result = await _build_archive_without_abandoning_worker(
                outputs_dir,
                user_data_dir,
                presented_paths,
                extra_reserved_dir_names=extra_reserved_dir_names,
            )
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail="Artifacts are currently being modified; try again shortly") from exc
    except ArtifactArchiveError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    safe_run_id = re.sub(r"[^A-Za-z0-9_-]", "", run_id)[:32] or "run"
    logger.info(
        "Created artifact archive thread_id=%s run_id=%s members=%d input_bytes=%d output_bytes=%d",
        sanitize_log_param(thread_id),
        sanitize_log_param(run_id),
        result.member_count,
        result.input_bytes,
        result.size,
    )
    return StreamingResponse(
        _archive_response_chunks(result),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="artifacts-{safe_run_id}.zip"',
            "Content-Length": str(result.size),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
        background=BackgroundTask(result.file.close),
    )


@router.get("/{thread_id}/runs/{run_id}/events")
@require_permission("runs", "read", owner_check=True)
async def list_run_events(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
    event_types: str | None = Query(default=None),
    task_id: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
    after_seq: int | None = Query(default=None, ge=1, le=MAX_EVENT_SEQ),
    dispatch_message_id: Annotated[str | None, Query(min_length=1, description="Assistant message that issued the subagent call.")] = None,
) -> list[dict]:
    """Return the full event stream for a run (debug/audit).

    ``task_id`` and ``dispatch_message_id`` identify one subagent call's
    persisted steps. Use ``after_seq`` to page through the matches.
    """
    await _require_run_visible_to_scope(run_id, thread_id, request)
    user_id = await _run_scope_user_id(request, thread_id)
    event_store = get_run_event_store(request)
    if event_types:
        # Split on commas and normalise each entry: the value goes straight into
        # a SQL ``IN``, so a padded entry ("message, tool") would silently match
        # nothing and return a 200 with a truncated audit trail. Blank entries
        # carry no intent and are dropped; a filter that reduces to nothing is
        # the same as no filter, matching the empty-string case above.
        types = [name for entry in event_types.split(",") if (name := entry.strip())]
        if len(types) > MAX_EVENT_TYPE_FILTERS:
            raise HTTPException(
                status_code=422,
                detail=f"event_types accepts at most {MAX_EVENT_TYPE_FILTERS} values",
            )
        types = types or None
    else:
        types = None
    dispatch_filter = {}
    if dispatch_message_id is not None:
        # An explicit keyword declares that the store filters before paging.
        try:
            parameters = inspect.signature(event_store.list_events).parameters
        except (TypeError, ValueError):
            parameters = {}
        parameter = parameters.get("dispatch_message_id")
        if parameter is None or parameter.kind not in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            raise HTTPException(status_code=501, detail="Dispatch filtering requires a compatible run event store.")
        dispatch_filter["dispatch_message_id"] = dispatch_message_id
    events = await event_store.list_events(
        thread_id,
        run_id,
        event_types=types,
        task_id=task_id,
        limit=limit,
        after_seq=after_seq,
        user_id=user_id,
        **dispatch_filter,
    )
    return [
        {
            **event,
            "metadata": redact_metadata_secrets(event.get("metadata")),
        }
        if isinstance(event, dict) and "metadata" in event
        else event
        for event in events
    ]


@router.get("/{thread_id}/runs/{run_id}/workspace-changes")
@require_permission("runs", "read", owner_check=True)
async def get_run_workspace_changes(
    thread_id: ThreadId,
    run_id: str,
    request: Request,
    include_files: bool = Query(default=True),
    include_diff: bool = Query(default=True),
) -> dict:
    """Return workspace/output file changes recorded for one run."""
    await _require_run_visible_to_scope(run_id, thread_id, request)
    user_id = await _run_scope_user_id(request, thread_id)
    event_store = get_run_event_store(request)
    return await get_workspace_changes_response(
        event_store,
        thread_id,
        run_id,
        include_files=include_files,
        include_diff=include_diff,
        user_id=user_id,
    )


async def _add_batch_item_usage(request: Request, agg: dict[str, Any], thread_id: str, user_id: str | None) -> dict[str, Any]:
    """Add the thread's subagent batch items to a run-based token aggregate.

    Batch items run outside any run, so the run store never sees their tokens.
    They count as subagent work; ``runs`` per model stays a count of runs.
    """
    repo = getattr(request.app.state, "subagent_batch_repo", None)
    if repo is None:
        return agg
    items = await repo.list_item_token_usage(user_id=user_id, thread_id=thread_id)
    if not items:
        return agg
    agg = {**agg, "by_model": {model: dict(entry) for model, entry in agg.get("by_model", {}).items()}, "by_caller": dict(agg.get("by_caller", {}))}
    for item in items:
        agg["total_tokens"] = agg.get("total_tokens", 0) + item["total_tokens"]
        agg["total_input_tokens"] = agg.get("total_input_tokens", 0) + item["input_tokens"]
        agg["total_output_tokens"] = agg.get("total_output_tokens", 0) + item["output_tokens"]
        agg["by_caller"]["subagent"] = agg["by_caller"].get("subagent", 0) + item["total_tokens"]
        entry = agg["by_model"].setdefault(item["model_name"] or "unknown", {"tokens": 0, "runs": 0})
        entry["tokens"] = entry.get("tokens", 0) + item["total_tokens"]
    agg["total_batch_items"] = len({item["item_id"] for item in items})
    return agg


@router.get("/{thread_id}/token-usage", response_model=ThreadTokenUsageResponse)
@require_permission("threads", "read", owner_check=True)
async def thread_token_usage(
    thread_id: ThreadId,
    request: Request,
    include_active: bool = Query(default=False, description="Include running run progress snapshots"),
) -> ThreadTokenUsageResponse:
    """Thread-level token usage aggregation."""
    run_store = get_run_store(request)
    scope_user_id = await _run_scope_user_id(request, thread_id)
    active_usage_tracked = None
    if include_active:
        run_events = getattr(request.app.state, "run_events_config", None)
        active_usage_tracked = getattr(run_events, "track_token_usage", True)
        agg = await run_store.aggregate_tokens_by_thread(thread_id, include_active=True, user_id=scope_user_id)
    else:
        agg = await run_store.aggregate_tokens_by_thread(thread_id, user_id=scope_user_id)
    agg = await _add_batch_item_usage(request, agg, thread_id, scope_user_id)
    context_usage = await build_context_usage(request, thread_id, run_store, user_id=scope_user_id)
    return ThreadTokenUsageResponse(thread_id=thread_id, context_usage=context_usage, active_usage_tracked=active_usage_tracked, **agg)
