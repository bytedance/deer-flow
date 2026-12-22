"""Thread CRUD, state, and history endpoints.

Combines the existing thread-local filesystem cleanup with LangGraph
Platform-compatible thread management backed by the checkpointer.

Channel values returned in state responses are serialized through
:func:`deerflow.runtime.serialization.serialize_channel_values` to
ensure LangChain message objects are converted to JSON-safe dicts
matching the LangGraph Platform wire format expected by the
``useStream`` React hook.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import shutil
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from itertools import batched
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from langgraph.types import Overwrite
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError

from app.gateway.authz import _is_internal_caller, authorize_model_use, require_cancel_permission_if, require_permission
from app.gateway.checkpoint_lineage import (
    CheckpointLineageError,
    CheckpointLineageTimeoutError,
    CheckpointParentMissingError,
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
from app.gateway.conversation_reader import default_history_hidden_run_ids
from app.gateway.deps import get_checkpointer, get_config, get_current_user_from_request, get_run_event_store, get_run_manager, get_run_store
from app.gateway.history_seed import reserve_history_seed, write_history_seed
from app.gateway.hitl_approval import find_pending_interrupts
from app.gateway.internal_auth import get_trusted_internal_owner_user_id
from app.gateway.routers.thread_runs import _run_scope_user_id
from app.gateway.services import (
    _THREAD_METADATA_SETUP_TIMEOUT_SECONDS,
    abuild_checkpoint_state_accessor,
    build_checkpoint_state_mutation_accessor,
    build_thread_checkpoint_state_accessor,
    build_thread_checkpoint_state_mutation_accessor,
    custom_agent_name,
    reserve_checkpoint_write,
    strip_server_owned_state_metadata,
)
from app.gateway.share_fork import SHARE_IMPORT_COMPLETE_KEY, SHARE_IMPORT_HISTORY_MARKED_KEY, branch_share_provenance, mark_imported, prepare_share_copy_compaction
from app.gateway.utils import sanitize_log_param
from deerflow.agents.human_input import extract_unanswered_human_input_request
from deerflow.agents.thread_state import THREAD_STATE_REDUCER_FIELDS
from deerflow.config.app_config import AppConfig
from deerflow.config.paths import Paths, get_paths
from deerflow.config.summarization_config import ContextSize
from deerflow.persistence.coordination.model import TaskStatus
from deerflow.persistence.thread_meta import PROJECT_FILTER_UNSET, THREAD_ARCHIVED_METADATA_KEY, THREAD_PINNED_METADATA_KEY, THREAD_PROJECT_METADATA_KEY, ThreadMetaStore, ThreadOwnershipConflictError
from deerflow.runtime import ThreadOperationKind, serialize_channel_values_for_api
from deerflow.runtime.checkpoint_state import graph_reducer_channels, graph_state_schema, graph_writable_channels, validate_state_mutation_node
from deerflow.runtime.checkpointer.seed import delete_thread_checkpoints
from deerflow.runtime.context_compaction import (
    ContextCompactionDisabled,
    ContextCompactionFailed,
    ContextCompactionPendingWork,
    ThreadCompactionResult,
    compact_thread_context,
)
from deerflow.runtime.context_keys import CHECKPOINT_AGENT_NAME_METADATA_KEY, checkpoint_agent_binding_metadata
from deerflow.runtime.events.message_seq import stamp_messages_with_seq
from deerflow.runtime.goal import (
    DEFAULT_MAX_GOAL_CONTINUATIONS,
    GOAL_OUTCOME_CHANNEL,
    GoalWriteConflict,
    build_goal_state,
    ensure_thread_checkpoint,
    goal_thread_lock,
    is_active_goal,
    read_thread_goal,
    write_initial_thread_checkpoint,
    write_thread_goal,
)
from deerflow.runtime.goal_synthesis import (
    GoalSynthesisError,
    GoalSynthesisUnclear,
    build_synthesis_context,
    synthesize_goal_objective,
)
from deerflow.runtime.journal import build_branch_history_seed_events
from deerflow.runtime.run_origin import DEERFLOW_ORIGIN_KEY, admit_origin
from deerflow.runtime.runs.manager import ConflictError, RunRecord
from deerflow.runtime.runs.schemas import LatestRunStatus, ThreadExecutionStatus
from deerflow.runtime.runs.worker import RUN_MESSAGE_IDS_METADATA_KEY, valid_duration_entry, valid_run_message_id_entry
from deerflow.runtime.secret_context import redact_metadata_secrets
from deerflow.runtime.serialization import serialize_lc_object, strip_data_url_image_blocks
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.uploads.companions import register_companion, resolve_companion
from deerflow.utils.file_io import await_drained, run_file_io
from deerflow.utils.messages import IMPORTED_HISTORY_CHANNEL
from deerflow.utils.thread_id import ThreadId, resolve_thread_id, validate_thread_id
from deerflow.utils.time import coerce_iso, now_iso

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/threads", tags=["threads"])


def _optional_run_event_store(request: Request) -> Any:
    """Return the run event store, or ``None`` when the app has none wired.

    Reads must not start depending on the feed: seq is placement metadata, and a
    response without it degrades to the client's own ordering rule rather than
    failing. ``get_run_event_store`` raises instead, which is right for the
    endpoints that cannot work without a feed.
    """
    return getattr(request.app.state, "run_event_store", None)


# Metadata keys that the server controls; clients are not allowed to set
# them. Pydantic ``@field_validator("metadata")`` strips them on every
# inbound model below so a malicious client cannot reflect a forged
# owner identity through the API surface. Defense-in-depth — the
# row-level invariant is still ``threads_meta.user_id`` populated from
# the auth contextvar; this list closes the metadata-blob echo gap.
# ``deerflow_origin`` marks a thread the server created for a schedule or an
# extension; only the server sets it (``create_thread`` below, run admission).
# The share-import keys decide whether run admission rewrites a copy's history.
_SERVER_RESERVED_METADATA_KEYS: frozenset[str] = frozenset({"owner_id", "user_id", THREAD_PROJECT_METADATA_KEY, DEERFLOW_ORIGIN_KEY, SHARE_IMPORT_COMPLETE_KEY, SHARE_IMPORT_HISTORY_MARKED_KEY})
# Checkpoint metadata the server writes and later reads back as trusted:
# LangGraph's lineage keys and delta counters (``step`` drives the next turn,
# ``parents`` the history walk, and ``counters_since_delta_snapshot`` is read
# by every run and state update) and the agent binding that gates memory
# writes. ``create_thread`` copies client metadata into the root checkpoint
# without them; the thread row keeps the client's metadata as sent.
_CHECKPOINT_OWNED_METADATA_KEYS: frozenset[str] = frozenset({"step", "source", "writes", "parents", "created_at", "counters_since_delta_snapshot", CHECKPOINT_AGENT_NAME_METADATA_KEY})
_SIDECAR_METADATA_KEY = "deerflow_sidecar"
_BRANCH_METADATA_KEY = "deerflow_branch"
_BRANCH_TITLE_SEQUENCE_METADATA_KEY = "branch_title_sequence"
# Thread-scoped runtime channels a branch must NOT inherit from its parent:
# ``sandbox.sandbox_id`` binds path mappings and the release lifecycle to the
# *parent* thread, so copying it would make the branch read/write the parent's
# workspace (bypassing the per-branch user-data clone) and release the
# parent's sandbox after its first run; the branch lazily acquires its own
# sandbox keyed by its own thread_id instead. ``thread_data`` is recomputed
# from the branch's thread_id by ThreadDataMiddleware on every run.
# task_history binds source batches to the parent's archive scope. Notes may
# carry over, but the branch must not advertise that archive as available.
_BRANCH_EXCLUDED_CHANNELS = frozenset({"sandbox", "thread_data", "task_history"})
_BRANCH_GOAL_CHANNELS = frozenset({"goal", GOAL_OUTCOME_CHANNEL})
_BRANCH_HISTORY_SCAN_LIMIT = 200
_BRANCH_HISTORY_RAW_SCAN_LIMIT = _BRANCH_HISTORY_SCAN_LIMIT * 2
_BRANCH_TITLE_MAX_LENGTH = 256
_BRANCH_TITLE_SEQUENCE_MAX = 9_007_199_254_740_991
_BRANCH_SIBLING_PAGE_SIZE = 100


def _strip_reserved_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return ``metadata`` with server-controlled keys removed."""
    if not metadata:
        return metadata or {}
    return {k: v for k, v in metadata.items() if k not in _SERVER_RESERVED_METADATA_KEYS}


def _is_organization_metadata_patch(metadata: dict[str, Any]) -> bool:
    """Recognize list-organization writes that must preserve activity time."""
    return bool(metadata) and set(metadata) <= {THREAD_PINNED_METADATA_KEY, THREAD_ARCHIVED_METADATA_KEY} and all(isinstance(value, bool) for value in metadata.values())


def _message_id(message: Any) -> str | None:
    if isinstance(message, dict):
        raw = message.get("id")
    else:
        raw = getattr(message, "id", None)
    return raw if isinstance(raw, str) and raw else None


def _message_type(message: Any) -> str | None:
    if isinstance(message, dict):
        raw = message.get("type")
    else:
        raw = getattr(message, "type", None)
    return raw if isinstance(raw, str) and raw else None


def _message_additional_kwargs(message: Any) -> dict[str, Any]:
    if isinstance(message, dict):
        raw = message.get("additional_kwargs")
    else:
        raw = getattr(message, "additional_kwargs", None)
    return raw if isinstance(raw, dict) else {}


def _is_branch_visible_message(message: Any) -> bool:
    if _message_additional_kwargs(message).get("hide_from_ui") is True:
        return False
    return _message_type(message) in {"human", "ai"}


def _is_branch_assistant_message(message: Any) -> bool:
    return _message_type(message) == "ai"


def _checkpoint_messages(snapshot: Any) -> list[Any]:
    values = getattr(snapshot, "values", None) or {}
    messages = values.get("messages") if isinstance(values, dict) else None
    return list(messages) if isinstance(messages, list) else []


def _checkpoint_id(snapshot: Any) -> str | None:
    config = getattr(snapshot, "config", {}) or {}
    raw = config.get("configurable", {}).get("checkpoint_id")
    return raw if isinstance(raw, str) and raw else None


def _matches_branch_target(messages: list[Any], target_message_ids: set[str]) -> bool:
    if not target_message_ids:
        return False

    index_by_id = {_message_id(message): index for index, message in enumerate(messages) if _message_id(message)}
    if not target_message_ids.issubset(index_by_id.keys()):
        return False
    if any(not _is_branch_assistant_message(messages[index_by_id[message_id]]) for message_id in target_message_ids):
        return False

    target_end_index = max(index_by_id[message_id] for message_id in target_message_ids)
    return not any(_is_branch_visible_message(message) for message in messages[target_end_index + 1 :])


def _branch_target_human_message(messages: list[Any], target_message_ids: set[str]) -> Any | None:
    index_by_id = {_message_id(message): index for index, message in enumerate(messages) if _message_id(message)}
    if not target_message_ids.issubset(index_by_id.keys()):
        return None
    target_start_index = min(index_by_id[message_id] for message_id in target_message_ids)
    return next(
        (message for message in reversed(messages[:target_start_index]) if _message_type(message) == "human" and _is_branch_visible_message(message)),
        None,
    )


async def _find_branch_checkpoint(
    accessor: Any,
    config: dict[str, Any],
    target_message_ids: set[str],
) -> Any:
    try:
        history = await accessor.ahistory(config, limit=_BRANCH_HISTORY_RAW_SCAN_LIMIT)
        history_index = history_parent_index(history)
        version_cache: dict[tuple[str, str, str], Any] = {}
        for snapshot in history:
            parent = parent_from_history_index(snapshot, history_index)
            versions, parent_versions = await resolve_stamp_candidate_versions(accessor, snapshot, parent, version_cache)
            if is_duration_only_checkpoint(snapshot, parent=parent, versions=versions, parent_versions=parent_versions):
                continue
            if _matches_branch_target(_checkpoint_messages(snapshot), target_message_ids):
                return snapshot
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, config.get("configurable", {}).get("thread_id", "")) from exc
    except Exception:
        thread_id = config.get("configurable", {}).get("thread_id", "")
        logger.exception("Failed to scan branch checkpoint history for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to find branch checkpoint")
    raise HTTPException(status_code=409, detail="This turn can no longer be branched from.")


async def _branch_targets_latest_turn(
    accessor: Any,
    config: dict[str, Any],
    target_message_ids: set[str],
) -> bool:
    """Return whether the target turn is the final visible turn."""
    try:
        history = await accessor.ahistory(config, limit=_BRANCH_HISTORY_RAW_SCAN_LIMIT)
        history_index = history_parent_index(history)
        version_cache: dict[tuple[str, str, str], Any] = {}
        for snapshot in history:
            parent = parent_from_history_index(snapshot, history_index)
            versions, parent_versions = await resolve_stamp_candidate_versions(accessor, snapshot, parent, version_cache)
            if is_duration_only_checkpoint(snapshot, parent=parent, versions=versions, parent_versions=parent_versions):
                continue
            messages = _checkpoint_messages(snapshot)
            if not messages:
                continue
            return _matches_branch_target(messages, target_message_ids)
    except Exception:
        thread_id = config.get("configurable", {}).get("thread_id", "")
        logger.warning(
            "Failed to resolve latest turn for thread %s; treating branch as historical",
            sanitize_log_param(thread_id),
            exc_info=True,
        )
    return False


async def _find_branch_replay_base(
    accessor: Any,
    config: dict[str, Any],
    snapshot: Any,
    target_human_id: str,
) -> Any | None:
    """Resolve a replay base while preserving unlinked legacy histories."""

    thread_id = config.get("configurable", {}).get("thread_id", "")
    try:
        return await find_replay_checkpoint_before_message(accessor, snapshot, target_human_id)
    except CheckpointLineageTimeoutError as exc:
        raise replay_lineage_timeout_http_error(thread_id, exc) from exc
    except CheckpointParentMissingError:
        logger.debug(
            "Could not resolve parent lineage for branch thread %s; falling back to history scan",
            sanitize_log_param(thread_id),
            exc_info=True,
        )
    except CheckpointLineageError as exc:
        logger.warning(
            "Rejected unsafe checkpoint lineage for branch thread %s",
            sanitize_log_param(thread_id),
            exc_info=True,
        )
        raise HTTPException(status_code=409, detail="This turn can no longer be branched from.") from exc

    try:
        history = await accessor.ahistory(config, limit=_BRANCH_HISTORY_RAW_SCAN_LIMIT)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except Exception as exc:
        logger.exception("Failed to scan replay checkpoint history for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to inspect checkpoint history") from exc

    replay_base, target_found = find_checkpoint_before_message_chronologically(history, target_human_id, history_versions=await resolve_history_versions(accessor, history))
    if not target_found:
        logger.warning(
            "Could not locate branch user message %s in chronological history for thread %s",
            sanitize_log_param(target_human_id),
            sanitize_log_param(thread_id),
        )
    return replay_base


def _ignore_branch_user_data(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    base = Path(directory)
    for name in names:
        path = base / name
        if name.startswith(".upload-") and name.endswith(".part"):
            ignored.add(name)
        elif path.is_symlink():
            ignored.add(name)
    return ignored


def _copy_branch_user_data_sync(paths: Paths, source_thread_id: str, target_thread_id: str, *, user_id: str) -> str:
    source = paths.sandbox_user_data_dir(source_thread_id, user_id=user_id)
    target = paths.sandbox_user_data_dir(target_thread_id, user_id=user_id)
    if not source.exists():
        return "not_found"

    shutil.copytree(source, target, ignore=_ignore_branch_user_data, dirs_exist_ok=True)
    source_uploads = paths.sandbox_uploads_dir(source_thread_id, user_id=user_id)
    target_uploads = paths.sandbox_uploads_dir(target_thread_id, user_id=user_id)
    if source_uploads.is_dir() and target_uploads.is_dir():
        for original in source_uploads.iterdir():
            markdown = resolve_companion(original)
            if markdown is None:
                continue
            copied_original = target_uploads / original.name
            copied_markdown = target_uploads / markdown.name
            if copied_original.is_file() and not copied_original.is_symlink() and copied_markdown.is_file() and not copied_markdown.is_symlink():
                register_companion(copied_original, copied_markdown)
    return "current_thread_best_effort"


async def _copy_branch_user_data(source_thread_id: str, target_thread_id: str) -> str:
    paths = get_paths()
    user_id = get_effective_user_id()
    try:
        return await run_file_io(_copy_branch_user_data_sync, paths, source_thread_id, target_thread_id, user_id=user_id)
    except Exception:
        logger.warning(
            "Failed to copy user-data for branch %s -> %s",
            sanitize_log_param(source_thread_id),
            sanitize_log_param(target_thread_id),
            exc_info=True,
        )
        return "failed"


def _next_branch_title_sequence(source_sequence: Any, *, source_is_branch: bool) -> int:
    if source_is_branch and isinstance(source_sequence, int) and not isinstance(source_sequence, bool) and 2 <= source_sequence < _BRANCH_TITLE_SEQUENCE_MAX:
        return source_sequence + 1
    return 2


def _format_branch_display_name(base: str, sequence: int) -> str | None:
    suffix = f" ({sequence})"
    truncated_base = base[: _BRANCH_TITLE_MAX_LENGTH - len(suffix)].rstrip()
    return f"{truncated_base}{suffix}" if truncated_base else None


def _default_branch_title(
    source_title: Any,
    *,
    source_is_branch: bool = False,
    source_sequence: Any = None,
    sibling_records: list[dict[str, Any]] | None = None,
) -> tuple[str | None, int | None]:
    if not isinstance(source_title, str):
        return None, None

    display_name = source_title.strip()
    if source_is_branch:
        while display_name.lower().startswith("branch:"):
            display_name = display_name[len("branch:") :].strip()

    if not display_name:
        return None, None

    sequence = _next_branch_title_sequence(source_sequence, source_is_branch=source_is_branch)
    base = display_name
    if sequence > 2:
        source_suffix = f" ({sequence - 1})"
        if display_name.endswith(source_suffix):
            base = display_name[: -len(source_suffix)].rstrip()

    occupied_titles = {sibling.get("display_name") for sibling in sibling_records or [] if isinstance(sibling.get("display_name"), str)}
    display_name = _format_branch_display_name(base, sequence)
    while display_name in occupied_titles:
        if sequence >= _BRANCH_TITLE_SEQUENCE_MAX:
            return None, None
        sequence += 1
        display_name = _format_branch_display_name(base, sequence)
    return display_name, sequence if display_name is not None else None


async def _branch_sibling_records(thread_store: Any, parent_thread_id: str) -> list[dict[str, Any]]:
    siblings: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = await thread_store.search(
            metadata={"branch_parent_thread_id": parent_thread_id},
            limit=_BRANCH_SIBLING_PAGE_SIZE,
            offset=offset,
        )
        siblings.extend(page)
        if len(page) < _BRANCH_SIBLING_PAGE_SIZE:
            return siblings
        offset += len(page)


# ---------------------------------------------------------------------------
# Response / request models
# ---------------------------------------------------------------------------


class ThreadDeleteResponse(BaseModel):
    """Response model for thread cleanup."""

    success: bool
    message: str


class _MetadataRedactingResponse(BaseModel):
    @field_validator("metadata", mode="before", check_fields=False)
    @classmethod
    def _redact_legacy_metadata_secret(cls, value: Any) -> Any:
        return redact_metadata_secrets(value)


class ThreadResponse(_MetadataRedactingResponse):
    """Response model for a single thread."""

    # ThreadMetaStore records include internal lifecycle fields such as
    # ``incarnation``. Keep the HTTP response as an explicit public projection.
    model_config = ConfigDict(extra="ignore")

    thread_id: str = Field(description="Unique thread identifier")
    status: str = Field(default="idle", description="Thread status: idle, busy, interrupted, error")
    created_at: str = Field(default="", description="ISO timestamp")
    updated_at: str = Field(default="", description="ISO timestamp")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Thread metadata")
    values: dict[str, Any] = Field(default_factory=dict, description="Current state channel values")
    interrupts: dict[str, Any] = Field(default_factory=dict, description="Pending interrupts")
    execution_status: ThreadExecutionStatus | None = Field(default=None, description="Latest owned agent run; null when unknown or never run")
    execution_created_at: str | None = Field(default=None, description="UTC admission time of the same run as execution_status")
    execution_run_id: str | None = Field(default=None, description="Thread detail only: owned run whose result may be acknowledged")
    unread: bool | None = Field(default=None, description="Thread search only: a server-originated run of the caller changed since the caller last opened the thread; null when unknown")


class ThreadReadResponse(BaseModel):
    """Response of ``POST /api/threads/{thread_id}/read``."""

    unread: bool = Field(default=False)
    read_version: int = Field(description="The caller's per-user read clock after this call")


class ThreadCreateRequest(BaseModel):
    """Request body for creating a thread."""

    thread_id: ThreadId | None = Field(default=None, description="Optional thread ID (auto-generated if omitted)")
    assistant_id: str | None = Field(default=None, description="Associate thread with an assistant")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Initial metadata")
    project_id: str | None = Field(default=None, description="Assign the new thread to this project (validated server-side)")

    _strip_reserved = field_validator("metadata")(classmethod(lambda cls, v: _strip_reserved_metadata(v)))

    @field_validator("assistant_id")
    @classmethod
    def _assistant_id_names_an_agent(cls, value: str | None) -> str | None:
        # State reads build a run config from the stored value, so reject it
        # here as run creation does. The caller's spelling is kept.
        custom_agent_name(value)
        return value


class ThreadSearchRequest(BaseModel):
    """Request body for searching threads."""

    query: str | None = Field(default=None, max_length=256, description="Literal case-insensitive title substring")

    archived: bool | None = Field(default=None, strict=True, description="Archive filter; omitted includes all, false includes legacy unarchived threads")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Metadata filter (exact match)")
    project_id: str | None = Field(default=None, description="Filter by project; explicit null = unassigned threads; omit key for all")
    limit: int = Field(default=100, ge=1, le=1000, description="Maximum results")
    offset: int = Field(default=0, ge=0, le=2**63 - 1, description="Pagination offset")
    status: str | None = Field(default=None, description="Filter by thread status")

    @field_validator("metadata")
    @classmethod
    def _validate_metadata_filters(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Reject filter entries the SQL backend cannot compile.

        Enforces consistent behaviour across SQL and memory backends.
        See ``deerflow.persistence.json_compat`` for the shared validators.
        """
        if not v:
            return v
        from deerflow.persistence.json_compat import validate_metadata_filter_key, validate_metadata_filter_value

        bad_entries: list[str] = []
        for key, value in v.items():
            if not validate_metadata_filter_key(key):
                bad_entries.append(f"{key!r} (unsafe key)")
            elif not validate_metadata_filter_value(value):
                bad_entries.append(f"{key!r} (unsupported value type {type(value).__name__})")
        if bad_entries:
            raise ValueError(f"Invalid metadata filter entries: {', '.join(bad_entries)}")
        return v


class ThreadStateResponse(_MetadataRedactingResponse):
    """Response model for thread state."""

    values: dict[str, Any] = Field(default_factory=dict, description="Current channel values")
    next: list[str] = Field(default_factory=list, description="Next tasks to execute")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Checkpoint metadata")
    checkpoint: dict[str, Any] = Field(default_factory=dict, description="Checkpoint info")
    checkpoint_id: str | None = Field(default=None, description="Current checkpoint ID")
    parent_checkpoint_id: str | None = Field(default=None, description="Parent checkpoint ID")
    created_at: str | None = Field(default=None, description="Checkpoint timestamp")
    tasks: list[dict[str, Any]] = Field(default_factory=list, description="Interrupted task details")


class ThreadPatchRequest(BaseModel):
    """Request body for patching thread metadata."""

    metadata: dict[str, Any] = Field(default_factory=dict, description="Metadata to merge")

    _strip_reserved = field_validator("metadata")(classmethod(lambda cls, v: _strip_reserved_metadata(v)))

    @field_validator("metadata")
    @classmethod
    def validate_archive_flag(cls, value: dict[str, Any]) -> dict[str, Any]:
        if THREAD_ARCHIVED_METADATA_KEY in value and not isinstance(value[THREAD_ARCHIVED_METADATA_KEY], bool):
            raise ValueError("deerflow_archived must be a boolean")
        return value


class ThreadStateUpdateRequest(BaseModel):
    """Request body for updating thread state (checkpoint mutation, not a resume API)."""

    values: dict[str, Any] | None = Field(default=None, description="Channel values to merge")
    checkpoint_id: str | None = Field(default=None, description="Checkpoint to branch from")
    checkpoint: dict[str, Any] | None = Field(default=None, description="Full checkpoint object")
    as_node: str | None = Field(default=None, description="Node identity for the update")

    @field_validator("as_node")
    @classmethod
    def _as_node_is_a_graph_node_name(cls, value: str | None) -> str | None:
        # The name becomes the mutation graph's node; reject what LangGraph
        # cannot compile as a 422 instead of an unhandled 500. An empty value
        # keeps falling back to the default node in the route.
        if value:
            validate_state_mutation_node(value)
        return value


class ThreadGoalRequest(BaseModel):
    """Request body for setting a thread-scoped goal."""

    objective: str = Field(..., min_length=1, max_length=4000, description="Completion condition for the agent to keep pursuing")
    max_continuations: int = Field(
        default=DEFAULT_MAX_GOAL_CONTINUATIONS,
        ge=0,
        le=DEFAULT_MAX_GOAL_CONTINUATIONS,
        description="Maximum automatic hidden continuation turns before stopping",
    )


class ThreadGoalResponse(BaseModel):
    """Response model for a thread goal."""

    goal: dict[str, Any] | None = Field(default=None, description="Current goal state, or null when no goal is active")


class ThreadGoalFromChatRequest(BaseModel):
    """Request body for synthesizing a goal from the recent conversation."""

    guidance: str | None = Field(default=None, max_length=500, description="Optional user hint steering the synthesized objective")


class ThreadCompactRequest(BaseModel):
    """Request body for manually compacting a thread's active context."""

    force: bool = Field(default=True, description="Run compaction even if automatic summarization thresholds are not met")
    keep: ContextSize | None = Field(default=None, description="Optional retention policy for this compaction only")
    agent_name: str | None = Field(default=None, max_length=128, description="Optional legacy agent hint for model selection; memory policy is bound to checkpoint metadata")
    model_name: str | None = Field(default=None, max_length=128, description="Optional model to summarize with; resolved request override -> custom-agent model -> default, mirroring run model selection")


class ThreadCompactResponse(BaseModel):
    """Response model for manual thread-context compaction."""

    thread_id: str
    compacted: bool
    reason: str | None = None
    removed_message_count: int = 0
    preserved_message_count: int = 0
    summary_updated: bool = False
    checkpoint_id: str | None = None
    total_tokens: int = 0


class HistoryEntry(_MetadataRedactingResponse):
    """Single checkpoint history entry."""

    checkpoint_id: str
    parent_checkpoint_id: str | None = None
    created_at: str | None = Field(default=None, description="Checkpoint timestamp")
    metadata: dict[str, Any] = Field(default_factory=dict)
    values: dict[str, Any] = Field(default_factory=dict)
    next: list[str] = Field(default_factory=list)
    # Only the head entry carries pending interrupts; older entries are history,
    # never a pending-approval signal. Shape: {id, name, interrupts} only.
    tasks: list[dict[str, Any]] = Field(default_factory=list)


class ThreadHistoryRequest(BaseModel):
    """Request body for checkpoint history."""

    limit: int = Field(default=10, ge=1, le=100, description="Maximum entries")
    before: str | None = Field(
        default=None,
        description=(
            "Inclusive checkpoint ID cursor. The page starts with the cursor checkpoint if it still exists, "
            "followed by older checkpoints up to `limit` entries. If retention removed the cursor, the page starts "
            "with the first surviving older checkpoint, if any. When continuing, skip the first entry only if "
            "its `checkpoint_id` equals `before`."
        ),
    )


class ThreadBranchRequest(BaseModel):
    """Request body for creating a branch from a completed assistant turn."""

    message_id: str = Field(..., min_length=1, description="Target assistant message ID to branch from")
    message_ids: list[str] = Field(default_factory=list, description="All assistant message IDs in the target turn")
    title: str | None = Field(default=None, max_length=256, description="Optional title for the branched thread")


class ThreadBranchResponse(BaseModel):
    """Response model for a thread branch."""

    thread_id: str
    parent_thread_id: str
    parent_checkpoint_id: str
    branched_from_message_id: str
    workspace_clone_mode: str
    # "seeded" | "skipped_empty" | "failed" — whether the parent history was
    # copied into the branch's run-event feed (see branch_thread).
    history_seed_mode: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _prepare_sandbox_thread_storage_deletion(stack: ExitStack, thread_id: str, *, user_id: str | None, workspace_config: AppConfig | None) -> Callable[[], None] | None:
    from deerflow.config.app_config import pop_current_app_config, push_current_app_config
    from deerflow.sandbox.sandbox_provider import get_initialized_sandbox_provider, get_sandbox_provider

    provider = get_initialized_sandbox_provider()
    if provider is None:
        if workspace_config is None:
            return None
        push_current_app_config(workspace_config)
        try:
            provider = get_sandbox_provider()
        finally:
            pop_current_app_config()
    if inspect.getattr_static(provider, "prepare_thread_storage_deletion", None) is None:
        # Legacy providers expose only the destructive operation.
        return partial(provider.delete_thread_storage, thread_id, user_id=user_id)
    return stack.enter_context(provider.prepare_thread_storage_deletion(thread_id, user_id=user_id))


async def _run_on_executor[**P, T](executor: ThreadPoolExecutor, func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(executor, ctx.run, partial(func, *args, **kwargs))


async def _sandbox_deletion_step[**P, T](executor: ThreadPoolExecutor, thread_id: str, step: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    from deerflow.sandbox.exceptions import SandboxCapacityExceededError

    try:
        return await await_drained(_run_on_executor(executor, step, *args, **kwargs))
    except SandboxCapacityExceededError as exc:
        raise HTTPException(status_code=503, detail="Sandboxes are busy; delete the thread again shortly.") from exc
    except Exception as exc:
        logger.exception("Failed to delete sandbox files for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to delete the thread's sandbox files.") from exc


def _delete_thread_data(thread_id: str, paths: Paths | None = None, *, user_id: str | None = None) -> ThreadDeleteResponse:
    """Delete local persisted filesystem data for a thread."""
    path_manager = paths or get_paths()
    try:
        path_manager.delete_thread_dir(thread_id, user_id=user_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError:
        # Not critical — thread data may not exist on disk
        logger.debug("No local thread data to delete for %s", sanitize_log_param(thread_id))
        return ThreadDeleteResponse(success=True, message=f"No local data for {thread_id}")
    except Exception as exc:
        logger.exception("Failed to delete thread data for %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to delete local thread data.") from exc

    logger.info("Deleted local thread data for %s", sanitize_log_param(thread_id))
    return ThreadDeleteResponse(success=True, message=f"Deleted local thread data for {thread_id}")


async def _fetch_raw_pending_writes(checkpointer: Any, config: dict[str, Any]) -> list[Any]:
    """Fetch pending writes attached to a specific checkpoint.

    Snapshot ``tasks`` only reflect writes that were pending while a task was
    still scheduled; writes attached to the latest checkpoint afterwards
    (rollback reattachment, worker error fallback) never surface there, so the
    status derivation needs one raw tuple fetch on the resolved checkpoint.
    """
    raw_tuple = await checkpointer.aget_tuple(config)
    if raw_tuple is None:
        return []
    return list(getattr(raw_tuple, "pending_writes", ()) or ())


def _derive_thread_status(snapshot: Any, pending_writes: list[Any], *, fallback_status: str = "idle") -> str:
    """Derive thread status from the materialized snapshot plus the raw
    pending writes attached to the resolved checkpoint."""
    if snapshot is None:
        return "idle"

    for write in pending_writes:
        if isinstance(write, (list, tuple)) and len(write) >= 2 and write[1] == "__error__":
            return "error"

    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        if getattr(task, "error", None) is not None:
            return "error"

    if not getattr(snapshot, "tasks_known", True):
        return fallback_status

    if tasks:
        return "interrupted"

    return "idle"


async def _ensure_thread_for_goal(thread_id: str, request: Request) -> None:
    """Ensure a thread_meta row and root checkpoint exist for goal commands."""
    from app.gateway.deps import get_thread_store

    thread_store = get_thread_store(request)
    checkpointer = get_checkpointer(request)
    thread_owner_user_id = get_trusted_internal_owner_user_id(request)
    thread_owner_kwargs = {"user_id": thread_owner_user_id} if thread_owner_user_id else {}

    record = await thread_store.get(thread_id, **thread_owner_kwargs)
    if record is None and thread_owner_user_id:
        unscoped_record = await thread_store.get(thread_id, user_id=None)
        if unscoped_record is not None:
            if unscoped_record.get("user_id") != thread_owner_user_id:
                await thread_store.update_owner(thread_id, thread_owner_user_id, user_id=None)
            record = await thread_store.get(thread_id, **thread_owner_kwargs)
    if record is None:
        try:
            await thread_store.create(thread_id, metadata={}, **thread_owner_kwargs)
        except Exception:
            logger.exception("Failed to create thread_meta for goal thread %s", sanitize_log_param(thread_id))
            raise HTTPException(status_code=500, detail="Failed to create thread") from None

    try:
        await ensure_thread_checkpoint(checkpointer, thread_id)
    except Exception:
        logger.exception("Failed to create goal checkpoint for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to create thread checkpoint") from None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.delete("/{thread_id}", response_model=ThreadDeleteResponse)
@require_permission("threads", "delete", owner_check=True, require_existing=True)
async def delete_thread_data(thread_id: str, request: Request) -> ThreadDeleteResponse:
    """Delete local persisted filesystem data for a thread.

    Cleans DeerFlow-managed thread directories, removes checkpoint data,
    and removes the thread_meta row from the configured ThreadMetaStore
    (sqlite or memory).
    """
    from app.gateway.coordination_workers import managed_task

    if await managed_task(request, thread_id) is not None:
        raise HTTPException(409, "Managed worker threads cannot be deleted directly")
    run_manager = get_run_manager(request)
    try:
        async with goal_thread_lock(thread_id):
            async with run_manager.reserve_thread_operation(
                thread_id,
                kind=ThreadOperationKind.delete,
                user_id=get_effective_user_id(),
            ):
                return await _delete_thread_data_with_reservation(thread_id, request)
    except ConflictError:
        raise HTTPException(
            status_code=409,
            detail="Thread has work in flight. Delete it after the work finishes.",
        ) from None


def _event_delete_owner_kwargs(delete_by_thread: Any, user_id: str) -> dict[str, str]:
    """Pass owner scope only when an event store accepts that keyword.

    Third-party ``RunEventStore`` implementations may still expose the legacy
    ``delete_by_thread(thread_id)`` contract; they must keep deleting, just
    without the owner filter (their storage is not user-scoped). An
    uninspectable callable keeps the old call contract, and a ``TypeError``
    raised inside the backend must never trigger a retry.
    """
    try:
        parameters = inspect.signature(delete_by_thread).parameters.values()
    except (TypeError, ValueError):
        return {}
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD or (parameter.name == "user_id" and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)) for parameter in parameters):
        return {"user_id": user_id}
    return {}


async def _delete_thread_data_with_reservation(thread_id: str, request: Request) -> ThreadDeleteResponse:
    """Delete a thread while its durable exclusive reservation is held."""
    from app.gateway.deps import get_thread_store

    # One owner identity for every cleanup step below: the filesystem bucket, the
    # persisted runs/events/feedback and the thread_meta row all belong to the
    # same owner, so they must not resolve their scope independently.
    user_id = get_effective_user_id()
    run_manager = get_run_manager(request)
    workers = getattr(request.app.state, "coordination_workers", None)
    allow_cancel = True
    if workers is not None:
        auth = getattr(request.state, "auth", None)
        allow_cancel = auth is None or auth.has_permission("runs", "cancel")
        if not allow_cancel and await workers.repo.has_active_parent_workers(user_id, thread_id):
            require_cancel_permission_if(request, True)
    batch_repo = getattr(request.app.state, "subagent_batch_repo", None)
    approval_store = getattr(request.app.state, "approval_store", None)
    # Hold cleanup capacity across worker shutdown on a private single-thread
    # executor so purge and release never wait behind shared file-I/O workers.
    stack = ExitStack()
    deletion_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sandbox-delete")
    try:
        purge = await _sandbox_deletion_step(
            deletion_executor,
            thread_id,
            _prepare_sandbox_thread_storage_deletion,
            stack,
            thread_id,
            user_id=user_id,
            workspace_config=getattr(request.app.state, "thread_workspace_config", None),
        )
        if workers is not None:
            from deerflow.persistence.coordination.sql import TaskCancelPermissionRequired

            try:
                await await_drained(workers.stop_parent_workers(user_id, thread_id, allow_cancel=allow_cancel))
            except TaskCancelPermissionRequired:
                require_cancel_permission_if(request, True)
        if purge is not None:
            await _sandbox_deletion_step(deletion_executor, thread_id, purge)
    finally:
        try:
            await await_drained(_run_on_executor(deletion_executor, stack.close))
        except Exception:
            logger.exception("Failed to release sandbox deletion resources for thread %s", sanitize_log_param(thread_id))
        finally:
            deletion_executor.shutdown(wait=False)
    if approval_store is not None:
        await await_drained(approval_store.delete_thread(thread_id, user_id=user_id))
    if batch_repo is not None:
        await batch_repo.suppress_thread_continuations(thread_id)

    # Legacy IDs may predate the canonical filesystem-safe contract. They can
    # still be removed from metadata/checkpoint stores, but must never be
    # interpolated into a host path during cleanup.
    try:
        validate_thread_id(thread_id)
    except ValueError:
        response = ThreadDeleteResponse(
            success=True,
            message="Skipped local data cleanup for legacy thread ID",
        )
    else:
        # rmtree over a large workspace must not stall the loop. Drained, not
        # bare-awaited: cancelling the await abandons the worker, not the
        # removal, so the reservation would release while files are still
        # being deleted under a run that has just been admitted.
        response = await await_drained(run_file_io(_delete_thread_data, thread_id, user_id=user_id))

    # Retain ownership if a configured checkpointer cannot delete the thread.
    # Read routes treat rowless checkpoints as untracked legacy threads.
    checkpointer = getattr(request.app.state, "checkpointer", None)
    if checkpointer is not None:
        try:
            await await_drained(delete_thread_checkpoints(checkpointer, thread_id))
        except Exception as exc:
            logger.exception("Failed to delete checkpoints for thread %s", sanitize_log_param(thread_id))
            raise HTTPException(status_code=500, detail="Failed to delete thread checkpoints.") from exc

    # Remove historical runs (best-effort). Only ``operation_kind == "run"`` rows
    # are deleted, so the durable thread-operation reservation protecting this
    # very request survives until ``reserve_thread_operation`` exits. Third-party
    # RunStore implementations that predate the capability are skipped.
    try:
        delete_runs = getattr(get_run_store(request), "delete_by_thread", None)
        if delete_runs is not None:
            await delete_runs(thread_id, user_id=user_id)
    except Exception:
        logger.debug("Could not delete run records for thread %s (not critical)", sanitize_log_param(thread_id))

    # Drop this worker's in-memory copies too. ``RunManager.get()`` and
    # ``list_by_thread()`` answer from the process-local registry before the
    # store, so without this the deleted thread's runs — including ``kwargs``
    # with the user's prompt — stay readable through ``GET /threads/{id}/runs``
    # until the Gateway restarts, while the thread itself already 404s.
    try:
        await run_manager.discard_thread_runs(thread_id)
    except Exception:
        logger.debug("Could not evict in-memory runs for thread %s (not critical)", sanitize_log_param(thread_id))

    # Remove persisted run events (best-effort). These are the user-visible
    # conversation history, not a cache: leaving them behind makes a deleted
    # thread's feed readable again through GET /threads/{id}/messages. A legacy
    # store that predates the owner-scoped signature is still called, with the
    # old contract.
    try:
        delete_events = get_run_event_store(request).delete_by_thread
        await delete_events(thread_id, **_event_delete_owner_kwargs(delete_events, user_id))
    except Exception:
        logger.debug("Could not delete run events for thread %s (not critical)", sanitize_log_param(thread_id))

    # Remove persisted feedback best-effort. This cleans existing rows; fencing
    # already-admitted writes across thread deletion is a separate lifecycle
    # concern. The memory backend legitimately sets ``feedback_repo = None``, so
    # the optional accessor is used here.
    try:
        feedback_repo = getattr(request.app.state, "feedback_repo", None)
        if feedback_repo is not None:
            await feedback_repo.delete_by_thread(thread_id, user_id=user_id)
    except Exception:
        logger.debug("Could not delete feedback for thread %s (not critical)", sanitize_log_param(thread_id))

    # Keep the parent link fencing reopens through storage cleanup. Detach while
    # the parent still exists so a failed detach can be retried.
    if workers is not None:
        await await_drained(workers.repo.detach_parent_thread(user_id, thread_id))

    # Remove thread_meta row (best-effort) — required for sqlite backend
    # so the deleted thread no longer appears in /threads/search.
    try:
        thread_store = get_thread_store(request)
        await thread_store.delete(thread_id, user_id=user_id)
    except Exception:
        logger.debug("Could not delete thread_meta for %s (not critical)", sanitize_log_param(thread_id))

    # Remove the chat's scheduled-task lifecycle lines (best-effort). They are
    # display-only history of this chat; the tasks themselves are untouched.
    # This runs after the thread_meta delete: the finalization observer writes
    # a line only while that row exists, and holds a share lock on it (FOR
    # SHARE) until its transaction commits. A thread_meta delete racing a
    # finalization therefore commits after the line, and this step removes it,
    # so a task finishing during the delete cannot leave a line behind.
    try:
        task_event_repo = getattr(request.app.state, "scheduled_task_event_repo", None)
        if task_event_repo is not None:
            await task_event_repo.delete_by_thread(thread_id, user_id=user_id)
    except Exception:
        logger.debug("Could not delete scheduled task events for thread %s (not critical)", sanitize_log_param(thread_id))

    # Remove every user's read marker for the thread (best-effort): the thread
    # is gone, so its unread state is meaningless for all of them.
    try:
        thread_read_repo = getattr(request.app.state, "thread_read_repo", None)
        if thread_read_repo is not None:
            await thread_read_repo.delete_by_thread(thread_id)
    except Exception:
        logger.debug("Could not delete read markers for thread %s (not critical)", sanitize_log_param(thread_id))

    # Tear down any live browser session (best-effort). Sessions are keyed only
    # by thread_id, so leaving one alive after the owner deletes the thread lets
    # a later caller who guesses the id reuse the retained page/cookies.
    try:
        from deerflow.community.browser_automation import get_browser_session_manager

        await get_browser_session_manager().close_session(thread_id)
    except ImportError:
        pass  # Playwright is an optional dependency.
    except Exception:
        logger.debug("Could not close browser session for %s (not critical)", sanitize_log_param(thread_id))

    # Tear down any process-local Computer Use session across all incarnations (best-effort).
    try:
        from deerflow.computer import get_computer_session_manager

        await get_computer_session_manager().close_thread(user_id=user_id, thread_id=thread_id)
    except Exception:
        logger.debug("Could not close computer session for %s (not critical)", sanitize_log_param(thread_id))

    # Tear down persistent MCP sessions scoped to this user/thread (best-effort).
    # The same invariant as the browser session above applies, and harder: a
    # persistent stdio MCP server such as Playwright keeps retained pages and
    # cookies, and its leaked owner task plus subprocess keep holding memory and
    # file descriptors. Scope keys encode user/thread/incarnation, so the whole
    # thread identity is closed across every incarnation -- a legacy
    # (incarnation-less) scope and a newer versioned scope are both stale once
    # the thread is gone, and reading the current incarnation here would race a
    # concurrently minted one. See #5188.
    try:
        from deerflow.mcp.session_pool import get_session_pool

        await get_session_pool().close_thread_scope(user_id=user_id, thread_id=thread_id)
    except Exception:
        logger.debug("Could not close MCP sessions for %s (not critical)", sanitize_log_param(thread_id))

    return response


async def _resolve_existing_thread(
    thread_store: Any,
    thread_id: str,
    thread_owner_user_id: str | None,
    thread_owner_kwargs: dict[str, Any],
) -> dict | None:
    """Return the existing thread_meta record for an idempotent create.

    When the caller carries a trusted internal owner but only a legacy unscoped
    (``user_id=None``) row exists, claim it for that owner before returning.
    Both the fast path and the insert-race recovery path resolve through here so
    a thread's ownership does not diverge based on which path found the record.
    """
    existing_record = await thread_store.get(thread_id, **thread_owner_kwargs)
    if existing_record is None and thread_owner_user_id:
        await thread_store.claim_unowned(thread_id, thread_owner_user_id)
        existing_record = await thread_store.get(thread_id, **thread_owner_kwargs)
    return existing_record


def _existing_thread_response(thread_id: str, record: dict) -> ThreadResponse:
    return ThreadResponse(
        thread_id=thread_id,
        status=record.get("status", "idle"),
        created_at=coerce_iso(record.get("created_at", "")),
        updated_at=coerce_iso(record.get("updated_at", "")),
        metadata=record.get("metadata", {}),
    )


@router.post("", response_model=ThreadResponse)
@require_permission("threads", "write")
async def create_thread(body: ThreadCreateRequest, request: Request) -> ThreadResponse:
    """Create a new thread.

    Writes a thread_meta record (so the thread appears in /threads/search)
    and an empty checkpoint (so state endpoints work immediately).
    Idempotent: returns the existing record when ``thread_id`` already exists.
    """
    thread_id = resolve_thread_id(body.thread_id)
    async with goal_thread_lock(thread_id):
        return await _create_thread_locked(body, request, thread_id)


async def _create_thread_locked(body: ThreadCreateRequest, request: Request, thread_id: str) -> ThreadResponse:
    """Keep the idempotency read and initial writes in one lifecycle lock."""
    from app.gateway.deps import get_thread_store

    checkpointer = get_checkpointer(request)
    thread_store = get_thread_store(request)
    thread_owner_user_id = get_trusted_internal_owner_user_id(request)
    thread_owner_kwargs = {"user_id": thread_owner_user_id} if thread_owner_user_id else {}
    record = await _get_or_create_thread_record(body, request, thread_store, thread_id, thread_owner_kwargs)
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    try:
        # A retry of a complete thread is read-only, even during a run.
        if await checkpointer.aget_tuple(config) is not None:
            return _existing_thread_response(thread_id, record)

        # The caller holds the process-local lifecycle lock. Reserve the writer
        # across workers too, then recheck both stores under the reservation.
        run_manager = get_run_manager(request)
        async with run_manager.reserve_thread_operation(
            thread_id,
            kind=ThreadOperationKind.checkpoint_write,
            user_id=thread_owner_user_id or get_effective_user_id(),
        ) as reservation:
            current = await thread_store.get(thread_id, **thread_owner_kwargs)
            if current is None or current.get("incarnation") != record.get("incarnation"):
                raise HTTPException(status_code=409, detail="Thread changed during creation. Retry the request.")
            if await checkpointer.aget_tuple(config) is not None:
                return _existing_thread_response(thread_id, current)
            # The SQL store projects the project ID into row metadata. Only
            # the admitted origin and ordinary client keys belong in a seed.
            excluded = _CHECKPOINT_OWNED_METADATA_KEYS | (_SERVER_RESERVED_METADATA_KEYS - {DEERFLOW_ORIGIN_KEY})
            initial_metadata = {key: value for key, value in (current.get("metadata") or {}).items() if key not in excluded}

            async def validate_seed() -> None:
                latest = await thread_store.get(thread_id, **thread_owner_kwargs)
                if latest is None or latest.get("incarnation") != current.get("incarnation"):
                    raise ConflictError(f"Thread {thread_id} changed during creation")
                owns_admission = await run_manager.owns_active_admission(reservation)
                if not owns_admission or reservation.ownership_lost or reservation.abort_event.is_set():
                    raise ConflictError(f"Thread {thread_id} reservation lease was lost")

            await await_drained(write_initial_thread_checkpoint(checkpointer, config, initial_metadata=initial_metadata, created_at=coerce_iso(current.get("created_at")), validate=validate_seed))
            logger.info("Thread checkpoint ready: %s", sanitize_log_param(thread_id))
            return _existing_thread_response(thread_id, current)
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail="Thread has work in flight. Retry creation after it finishes.") from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to initialize checkpoint for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to create thread") from None


async def _get_or_create_thread_record(
    body: ThreadCreateRequest,
    request: Request,
    thread_store: ThreadMetaStore,
    thread_id: str,
    thread_owner_kwargs: dict[str, str],
) -> dict:
    thread_owner_user_id = thread_owner_kwargs.get("user_id")
    # ``body.metadata`` is already stripped of server-reserved keys by
    # ``ThreadCreateRequest._strip_reserved`` — see the model definition.
    # A server-side caller (an extension handle) marks the thread it creates;
    # request.state is never HTTP input.
    metadata = dict(body.metadata)
    if (origin := admit_origin(getattr(request.state, "run_origin", None))) is not None:
        metadata[DEERFLOW_ORIGIN_KEY] = origin

    existing_record = await _resolve_existing_thread(thread_store, thread_id, thread_owner_user_id, thread_owner_kwargs)
    if existing_record is not None:
        return existing_record

    # Write thread_meta so the thread appears in /threads/search immediately
    from deerflow.persistence.projects import ProjectNotAssignableError

    try:
        return await thread_store.create(
            thread_id,
            assistant_id=getattr(body, "assistant_id", None),
            **thread_owner_kwargs,
            metadata=metadata,
            project_id=body.project_id,
        )
    except ProjectNotAssignableError:
        # Fail closed: missing, foreign, or archived projects are
        # indistinguishable at the API surface.
        raise HTTPException(status_code=404, detail="Project not found") from None
    except ThreadOwnershipConflictError:
        # Do not reveal that a caller-chosen id belongs to another user.
        raise HTTPException(status_code=404, detail="Thread not found") from None
    except IntegrityError:
        # The idempotency read above and this insert are not atomic: a
        # another worker's request for the same thread_id can commit in between, so
        # the SQL-backed store rejects ours on the duplicate primary key.
        # Honour the documented idempotency contract by resolving the
        # now-existing record — running the same owner reconciliation the fast
        # path does — instead of surfacing the conflict as a 500. Same-process
        # HTTP creates share the lifecycle lock; the memory store retains its
        # historical overwrite behavior for direct callers.
        existing_record = await _resolve_existing_thread(thread_store, thread_id, thread_owner_user_id, thread_owner_kwargs)
        if existing_record is not None:
            return existing_record
        # The same-owner reconciliation above found nothing, yet the insert hit
        # a duplicate primary key — so the surviving row belongs to *another*
        # user. That is the ownership-conflict case, which the route already
        # maps ``ThreadOwnershipConflictError`` to: a non-disclosing 404. Read
        # the row back bypassing the owner scope to confirm a foreign row
        # exists before collapsing to a 500.
        if await thread_store.get(thread_id, user_id=None) is not None:
            raise HTTPException(status_code=404, detail="Thread not found") from None
        # A duplicate-key error with no surviving row is a real failure.
        logger.exception("Failed to write thread_meta for %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to create thread")
    except Exception:
        # Any non-race failure must surface, not be silently swallowed as a 200.
        logger.exception("Failed to write thread_meta for %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to create thread")


@router.post("/{thread_id}/branches", response_model=ThreadBranchResponse)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def branch_thread(thread_id: ThreadId, body: ThreadBranchRequest, request: Request) -> ThreadBranchResponse:
    """Create a new main-thread branch from a completed assistant turn."""
    try:
        async with goal_thread_lock(thread_id):
            async with get_run_manager(request).reserve_thread_operation(
                thread_id,
                kind=ThreadOperationKind.branch,
                user_id=get_effective_user_id(),
            ):
                return await _branch_thread_with_reservation(thread_id, body, request)
    except ConflictError:
        raise HTTPException(
            status_code=409,
            detail="Thread has work in flight. Branch it after the work finishes.",
        ) from None


async def _branch_thread_with_reservation(
    thread_id: ThreadId,
    body: ThreadBranchRequest,
    request: Request,
) -> ThreadBranchResponse:
    """Create a branch while holding the source thread's exclusive reservation."""
    from app.gateway.deps import get_thread_store

    thread_store = get_thread_store(request)

    source_record = await thread_store.get(thread_id)
    if source_record is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")

    source_metadata = source_record.get("metadata") or {}
    if source_metadata.get(_SIDECAR_METADATA_KEY) is True:
        raise HTTPException(status_code=409, detail="Branching is only available in the main conversation.")
    source_accessor, source_config = await abuild_checkpoint_state_accessor(
        request,
        thread_id=thread_id,
        assistant_id=source_record.get("assistant_id"),
    )

    target_message_ids = {body.message_id, *body.message_ids}
    snapshot = await _find_branch_checkpoint(source_accessor, source_config, target_message_ids)
    parent_checkpoint_id = _checkpoint_id(snapshot)
    if not parent_checkpoint_id:
        raise HTTPException(status_code=409, detail="This turn can no longer be branched from.")
    target_human = _branch_target_human_message(_checkpoint_messages(snapshot), target_message_ids)
    target_human_id = _message_id(target_human)
    if not target_human_id:
        raise HTTPException(status_code=409, detail="This turn can no longer be branched from.")
    replay_base_tuple = await _find_branch_replay_base(
        source_accessor,
        source_config,
        snapshot,
        target_human_id,
    )
    # A copy imported before share provenance moved into state has nothing for
    # the branch to inherit, so the branch gets it from the source's import.
    branch_provenance = await branch_share_provenance(request, source_metadata, snapshot.values, source_accessor, source_config)

    # Workspace files are not checkpointed, so they only reflect the *current* thread
    # state. Cloning them onto a branch from an older turn would leak files created
    # after that turn (message history rolls back, workspace would not). Restrict the
    # best-effort clone to branches taken from the latest turn so history and workspace
    # stay consistent.
    branch_from_latest_turn = await _branch_targets_latest_turn(source_accessor, source_config, target_message_ids)

    new_thread_id = str(uuid.uuid4())
    now = now_iso()
    branch_metadata = {
        _BRANCH_METADATA_KEY: True,
        "branch_parent_thread_id": thread_id,
        "branch_parent_checkpoint_id": parent_checkpoint_id,
        "branch_parent_message_id": body.message_id,
        "branch_created_at": now,
    }
    # A branch extends its source conversation, so the new row inherits the
    # source thread's project membership — an unassigned branch would surface
    # under Recent chats instead of the source thread's project group. The
    # store re-validates the project inside the insert (same fail-closed path
    # as create/move), and the inherited id may be stale only when the project
    # was archived or deleted after the source read.
    from deerflow.persistence.projects import ProjectNotAssignableError

    source_project_id = (source_metadata or {}).get(THREAD_PROJECT_METADATA_KEY)

    if body.title:
        display_name = body.title
    else:
        sibling_records = await _branch_sibling_records(thread_store, thread_id)
        display_name, title_sequence = _default_branch_title(
            source_record.get("display_name"),
            source_is_branch=source_metadata.get(_BRANCH_METADATA_KEY) is True,
            source_sequence=source_metadata.get(_BRANCH_TITLE_SEQUENCE_METADATA_KEY),
            sibling_records=sibling_records,
        )
        if title_sequence is not None:
            branch_metadata[_BRANCH_TITLE_SEQUENCE_METADATA_KEY] = title_sequence
    thread_owner_user_id = get_trusted_internal_owner_user_id(request)
    thread_owner_kwargs = {"user_id": thread_owner_user_id} if thread_owner_user_id else {}

    # Copy materialized values with replace semantics: reducer channels must
    # not re-merge an already-aggregated value, so every copied reducer value
    # is wrapped in Overwrite (not just messages).
    branch_accessor, new_config = build_checkpoint_state_mutation_accessor(
        request,
        thread_id=new_thread_id,
        as_node="branch",
        # The branch write carries the full materialized snapshot; use the
        # source assistant's effective schema so extension middleware channels
        # survive instead of being silently discarded as unknown channels.
        state_schema=graph_state_schema(getattr(source_accessor, "graph", None)),
    )
    branch_reducer_fields = graph_reducer_channels(getattr(branch_accessor, "graph", None))
    if branch_reducer_fields is None:
        branch_reducer_fields = THREAD_STATE_REDUCER_FIELDS

    def branch_values(source_snapshot: Any, *, replaces: Any = None) -> dict[str, Any]:
        source_values = dict(source_snapshot.values)
        values: dict[str, Any] = {}
        for key, value in source_values.items():
            if key in _BRANCH_EXCLUDED_CHANNELS:
                continue
            if key == "messages" and isinstance(value, list) and branch_provenance is not None:
                value = mark_imported(value, branch_provenance[1])
            if key in branch_reducer_fields:
                values[key] = Overwrite(list(value) if key == "messages" and isinstance(value, list) else value)
            else:
                values[key] = value
        if branch_provenance is not None:
            values[IMPORTED_HISTORY_CHANNEL] = branch_provenance[0]
        if replaces is not None:
            # The head write lands on the replay base, so goal state the head
            # lacks (write_thread_goal pops goal and goal_outcome) would keep
            # the base's value. Clear it so the branch matches its source turn.
            for key in (_BRANCH_GOAL_CHANNELS & dict(replaces.values).keys()) - source_values.keys():
                values[key] = Overwrite(None) if key in branch_reducer_fields else None
        if display_name is not None:
            values["title"] = display_name
        return values

    # Stamp both synthetic checkpoints with the branch-creation time because
    # serializers fall back to metadata when snapshot.created_at is absent.
    checkpoint_metadata_updates = {
        **checkpoint_agent_binding_metadata(getattr(snapshot, "metadata", None)),
        **branch_metadata,
        "source": "branch",
        "updated_at": now,
        "created_at": now,
    }
    new_config.setdefault("metadata", {}).update(checkpoint_metadata_updates)
    branch_assistant_id = source_record.get("assistant_id")
    try:
        custom_agent_name(branch_assistant_id)
    except ValueError:
        # Read compatibility for legacy records must not copy an invalid id
        # into a new thread. Preserve every valid spelling as create does.
        branch_assistant_id = None

    branch_record = None

    async def _write_branch_row(project_id: str | None) -> None:
        # Remember a committed insert even if the request is cancelled while
        # draining it. Cleanup may only remove a row from this branch attempt.
        nonlocal branch_record
        try:
            branch_record = await thread_store.create(
                new_thread_id,
                assistant_id=branch_assistant_id,
                display_name=display_name,
                metadata=branch_metadata,
                project_id=project_id,
                **thread_owner_kwargs,
            )
        except ProjectNotAssignableError:
            raise
        except Exception:
            # An insert can commit before the caller receives its acknowledgement.
            # Only resume if this owner's row describes this exact branch attempt.
            record = await thread_store.get(new_thread_id, **thread_owner_kwargs)
            if record is None or not all((record.get("metadata") or {}).get(key) == value for key, value in branch_metadata.items()):
                raise
            branch_record = record

    async def _persist_branch(reservation: RunRecord) -> None:
        run_manager = get_run_manager(request)

        async def write_if_owned[**P, T](operation: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
            owned = await run_manager.owns_active_admission(reservation)

            async def write() -> T:
                # The heartbeat can fence the request between the durable check
                # and the first event-loop turn of this individual write.
                if not owned or reservation.ownership_lost:
                    raise ConflictError(f"Thread {new_thread_id} reservation lease was lost")
                return await operation(*args, **kwargs)

            return await await_drained(write())

        try:
            try:
                await write_if_owned(_write_branch_row, source_project_id)
            except ProjectNotAssignableError:
                # The source project was archived or deleted after the source read.
                await write_if_owned(_write_branch_row, None)

            head_config = new_config
            if replay_base_tuple is not None:
                head_config = await write_if_owned(
                    branch_accessor.aupdate,
                    new_config,
                    branch_values(replay_base_tuple),
                    as_node="branch",
                )
                head_config.setdefault("metadata", {}).update(checkpoint_metadata_updates)
            await write_if_owned(
                branch_accessor.aupdate,
                head_config,
                branch_values(snapshot, replaces=replay_base_tuple),
                as_node="branch",
            )
        except ConflictError:
            raise
        except (Exception, asyncio.CancelledError):
            if branch_record is None:
                raise
            try:
                # A failed head write may already have persisted the replay base.
                # Keep the owner row if checkpoint removal itself fails.
                await write_if_owned(delete_thread_checkpoints, get_checkpointer(request), new_thread_id)
                await write_if_owned(thread_store.delete, new_thread_id, **thread_owner_kwargs)
            except ConflictError:
                raise
            except Exception:
                logger.exception("Failed to clean up incomplete branch %s", sanitize_log_param(new_thread_id))
            raise

    async with reserve_checkpoint_write(request, new_thread_id, user_id=thread_owner_user_id or get_effective_user_id()) as child_reservation:
        try:
            await _persist_branch(child_reservation)
        except ConflictError:
            raise
        except _CHECKPOINT_MODE_ERRORS as exc:
            raise _checkpoint_mode_http_error(exc, new_thread_id) from exc
        except Exception:
            logger.exception("Failed to persist branch %s", sanitize_log_param(new_thread_id))
            raise HTTPException(status_code=500, detail="Failed to create branch") from None

    # The thread feed (GET /messages, /messages/page) reads the run-event
    # store, not checkpoints, and a fresh branch has no run_events — so the
    # inherited history would vanish from the UI as soon as the branch's
    # first run refreshes the feed (#4380 problem 2). Seed the branch's
    # run_events from the same checkpoint snapshot the branch was created
    # from. Best-effort: on failure the branch stays usable, with history
    # visible only through the checkpoint overlay until it is re-branched.
    try:
        async with reserve_history_seed(request, new_thread_id) as reservation:
            seed_events = build_branch_history_seed_events(
                _checkpoint_messages(snapshot),
                thread_id=new_thread_id,
                run_id_prefix=f"branch-seed-{new_thread_id}",
                parent_thread_id=thread_id,
            )
            if seed_events:
                event_store = get_run_event_store(request)
                if reservation is None or not await event_store.list_messages(new_thread_id, limit=1, user_id=None):
                    await write_history_seed(request, seed_events, reservation=reservation, seed_kind="branch", thread=branch_record)
                history_seed_mode = "seeded"
            else:
                history_seed_mode = "skipped_empty"
    except Exception:
        logger.exception("Failed to seed branch history run-events for thread %s", sanitize_log_param(new_thread_id))
        history_seed_mode = "failed"

    if branch_from_latest_turn:
        workspace_clone_mode = await _copy_branch_user_data(thread_id, new_thread_id)
    else:
        workspace_clone_mode = "skipped_historical_turn"
    return ThreadBranchResponse(
        thread_id=new_thread_id,
        parent_thread_id=thread_id,
        parent_checkpoint_id=parent_checkpoint_id,
        branched_from_message_id=body.message_id,
        workspace_clone_mode=workspace_clone_mode,
        history_seed_mode=history_seed_mode,
    )


@router.post("/search", response_model=list[ThreadResponse])
@require_permission("threads", "read")
async def search_threads(body: ThreadSearchRequest, request: Request) -> list[ThreadResponse]:
    """Search and list threads.

    Delegates to the configured ThreadMetaStore implementation
    (SQL-backed for sqlite/postgres, Store-backed for memory mode).
    """
    from app.gateway.deps import get_thread_store
    from deerflow.persistence.thread_meta import InvalidMetadataFilterError

    repo = get_thread_store(request)
    # Three-state project filter: key absent → no filter; explicit null →
    # unassigned threads only; string → members of that project.
    project_filter = body.project_id if "project_id" in body.model_fields_set else PROJECT_FILTER_UNSET
    try:
        rows = await repo.search(
            metadata=body.metadata or None,
            **({"query": body.query} if body.query is not None else {}),
            status=body.status,
            **({"archived": body.archived} if body.archived is not None else {}),
            project_id=project_filter,
            exclude_managed_workers=True,
            limit=body.limit,
            offset=body.offset,
        )
    except InvalidMetadataFilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    thread_ids = [r["thread_id"] for r in rows]
    unread_ids = await _unread_thread_ids(request, thread_ids)
    latest = await _latest_run_statuses(request, thread_ids)
    return [
        ThreadResponse(
            thread_id=r["thread_id"],
            status=r.get("status", "idle"),
            # ``coerce_iso`` heals legacy unix-second values that
            # ``MemoryThreadMetaStore`` historically wrote with ``time.time()``;
            # SQL-backed rows already arrive as ISO strings and pass through.
            created_at=coerce_iso(r.get("created_at", "")),
            updated_at=coerce_iso(r.get("updated_at", "")),
            metadata=r.get("metadata", {}),
            values={"title": r["display_name"]} if r.get("display_name") else {},
            interrupts={},
            execution_status=run.execution_status() if (run := latest.get(r["thread_id"])) else None,
            execution_created_at=run.execution_created_at if run else None,
            unread=(r["thread_id"] in unread_ids) if unread_ids is not None else None,
        )
        for r in rows
    ]


async def _latest_run_statuses(request: Request, thread_ids: list[str]) -> dict[str, LatestRunStatus]:
    """Load latest owned runs in one batch when the optional sidebar markers are on."""
    store = getattr(request.app.state, "run_store", None)
    if not thread_ids or store is None:
        return {}
    try:
        if not (await asyncio.to_thread(get_config)).sidebar_run_status:
            return {}
        return await store.latest_statuses(thread_ids, user_id=str(get_effective_user_id()))
    except Exception:
        logger.warning("Could not load thread execution statuses", exc_info=True)
        return {}


async def _unread_thread_ids(request: Request, thread_ids: list[str]) -> set[str] | None:
    """One query for the page's unread threads; ``None`` (unknown) without SQL read state.

    The list must keep loading when the lookup fails, so a failure degrades to
    ``None`` instead of failing the search.
    """
    repo = getattr(request.app.state, "thread_read_repo", None)
    if repo is None:
        return None
    if not thread_ids:
        return set()
    try:
        return await repo.unread_thread_ids(user_id=str(get_effective_user_id()), thread_ids=thread_ids)
    except Exception:
        logger.warning("Could not resolve unread threads for a thread search", exc_info=True)
        return None


@router.post("/{thread_id}/read", response_model=ThreadReadResponse)
@require_permission("threads", "read", owner_check=True, require_existing=True)
async def mark_thread_read(thread_id: ThreadId, request: Request) -> ThreadReadResponse:
    """Mark the thread read for the caller (per user, monotonic across devices).

    A thread already read up to its latest run writes nothing and leaves
    ``read_version`` unchanged, so other tabs and devices do not refetch.
    """
    repo = getattr(request.app.state, "thread_read_repo", None)
    if repo is None:
        raise HTTPException(status_code=503, detail="Thread read state is not available")
    user_id = str(get_effective_user_id())
    await repo.mark_read(user_id=user_id, thread_id=thread_id)
    return ThreadReadResponse(unread=False, read_version=await repo.read_version(user_id=user_id))


@router.patch("/{thread_id}", response_model=ThreadResponse)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def patch_thread(thread_id: ThreadId, body: ThreadPatchRequest, request: Request) -> ThreadResponse:
    """Merge metadata into a thread record."""
    from app.gateway.deps import get_thread_store

    thread_store = get_thread_store(request)
    record = await thread_store.get(thread_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")

    # ``body.metadata`` already stripped by ``ThreadPatchRequest._strip_reserved``.
    # Pin/unpin and archive/restore are not conversation activity, so it must not bump ``updated_at``.
    # Other metadata PATCH callers keep the public endpoint's existing recency
    # contract unless they get their own explicit no-touch API surface.
    touch = not _is_organization_metadata_patch(body.metadata)
    try:
        await thread_store.update_metadata(thread_id, body.metadata, touch=touch)
    except Exception:
        logger.exception("Failed to patch thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to update thread")

    # Re-read to get the merged metadata and the store's timestamp decision.
    record = await thread_store.get(thread_id) or record
    return ThreadResponse(
        thread_id=thread_id,
        status=record.get("status", "idle"),
        created_at=coerce_iso(record.get("created_at", "")),
        updated_at=coerce_iso(record.get("updated_at", "")),
        metadata=record.get("metadata", {}),
    )


class ThreadMoveRequest(BaseModel):
    """Request body for moving a thread into/out of a project."""

    project_id: str | None = Field(..., description="Target project id, or null to unassign")


@router.post("/{thread_id}/move", response_model=ThreadResponse)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def move_thread(thread_id: ThreadId, body: ThreadMoveRequest, request: Request) -> ThreadResponse:
    """Move a thread between projects (or out). Organizational only: history,
    run state, and per-thread files are untouched (RFC v2 §6)."""
    from app.gateway.coordination_workers import managed_task
    from app.gateway.deps import get_thread_store

    if await managed_task(request, thread_id) is not None:
        raise HTTPException(409, "Managed worker threads cannot be moved directly")
    thread_store = get_thread_store(request)
    moved = await thread_store.set_project(thread_id, body.project_id)
    if not moved:
        raise HTTPException(status_code=404, detail="Thread or project not found")
    record = await thread_store.get(thread_id)
    if record is None:
        # The move takes no thread lock, so a DELETE can remove the row
        # between ``set_project`` and this read. The thread is gone either way.
        raise HTTPException(status_code=404, detail="Thread or project not found")
    return ThreadResponse(
        thread_id=thread_id,
        status=record.get("status", "idle"),
        created_at=coerce_iso(record.get("created_at", "")),
        updated_at=coerce_iso(record.get("updated_at", "")),
        metadata=record.get("metadata", {}),
    )


@router.get("/{thread_id}", response_model=ThreadResponse)
@require_permission("threads", "read", owner_check=True)
async def get_thread(thread_id: ThreadId, request: Request) -> ThreadResponse:
    """Get thread info from metadata plus the graph's materialized state."""
    from app.gateway.deps import get_thread_store

    thread_store = get_thread_store(request)
    checkpointer = get_checkpointer(request)
    record: dict | None = await thread_store.get(thread_id)
    try:
        accessor, config = await abuild_checkpoint_state_accessor(
            request,
            thread_id=thread_id,
            assistant_id=record.get("assistant_id") if record is not None else None,
        )
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc

    # Read the execution marker before the snapshot so a newly finished run
    # cannot be acknowledged against a snapshot taken before it finished.
    run = (await _latest_run_statuses(request, [thread_id])).get(thread_id)
    try:
        snapshot = await accessor.aget(config)
        checkpoint_id = (snapshot.config or {}).get("configurable", {}).get("checkpoint_id")
        pending_writes = await _fetch_raw_pending_writes(checkpointer, snapshot.config) if checkpoint_id else []
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except Exception:
        logger.exception("Failed to get checkpoint for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to get thread")

    if record is None and not checkpoint_id:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")

    metadata = snapshot.metadata or {}
    if record is None:
        record = {
            "thread_id": thread_id,
            "status": "idle",
            "created_at": coerce_iso(snapshot.created_at or metadata.get("created_at", "")),
            "updated_at": coerce_iso(metadata.get("updated_at", snapshot.created_at or metadata.get("created_at", ""))),
            "metadata": {key: value for key, value in metadata.items() if key not in ("created_at", "updated_at", "step", "source", "writes", "parents")},
        }
    stored_status = record.get("status", "idle")
    status = _derive_thread_status(snapshot, pending_writes, fallback_status=stored_status) if checkpoint_id else stored_status

    return ThreadResponse(
        thread_id=thread_id,
        status=status,
        created_at=coerce_iso(record.get("created_at", "")),
        updated_at=coerce_iso(record.get("updated_at", "")),
        metadata=record.get("metadata", {}),
        values=serialize_channel_values_for_api(snapshot.values),
        interrupts={task_id: [serialize_lc_object(interrupt) for interrupt in interrupts] for task_id, interrupts in (await find_pending_interrupts(request, thread_id, accessor=accessor, read_config=config, snapshot=snapshot)).items()},
        execution_status=run.execution_status() if run else None,
        execution_created_at=run.execution_created_at if run else None,
        execution_run_id=run.run_id if run else None,
    )


@router.get("/{thread_id}/coordination-tasks")
@require_permission("runs", "read", owner_check=True)
async def list_worker_tasks(
    thread_id: ThreadId,
    request: Request,
    status: TaskStatus | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=2**63 - 1),
):
    """List the owner's coordination tasks started by this conversation."""
    from app.gateway.coordination_workers import worker_context

    service, owner, _runs = worker_context(request)
    tasks, total = await service.list_tasks(owner, parent_thread_id=thread_id, status=status, limit=limit, offset=offset)
    return {"tasks": tasks, "total": total, "limit": limit, "offset": offset}


@router.get("/{thread_id}/goal", response_model=ThreadGoalResponse)
@require_permission("threads", "read", owner_check=True)
async def get_thread_goal(thread_id: ThreadId, request: Request) -> ThreadGoalResponse:
    """Return the active Claude-style goal for a thread, if any."""
    checkpointer = get_checkpointer(request)
    try:
        goal = await read_thread_goal(checkpointer, thread_id)
    except Exception:
        logger.exception("Failed to read goal for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to read thread goal") from None
    return ThreadGoalResponse(goal=goal)


@router.put("/{thread_id}/goal", response_model=ThreadGoalResponse)
@require_permission("threads", "write", owner_check=True)
async def set_thread_goal(thread_id: ThreadId, body: ThreadGoalRequest, request: Request) -> ThreadGoalResponse:
    """Set or replace the active goal for a thread.

    ``/chats/new`` pages already hold a generated UUID before the first run, so
    this endpoint creates the missing thread checkpoint on demand.
    """
    checkpointer = get_checkpointer(request)
    try:
        accessor, read_config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
        from app.gateway.hitl_approval import reject_new_run_when_approval_pending

        await reject_new_run_when_approval_pending(request, thread_id, accessor=accessor, read_config=read_config)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    try:
        goal = build_goal_state(body.objective, max_continuations=body.max_continuations)
        async with reserve_checkpoint_write(request, thread_id, user_id=get_effective_user_id()):
            await _ensure_thread_for_goal(thread_id, request)
            await write_thread_goal(checkpointer, thread_id, goal, as_node="goal", create_if_missing=True)
            batch_repo = getattr(request.app.state, "subagent_batch_repo", None)
            if batch_repo is not None:
                await batch_repo.suppress_thread_continuations(thread_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConflictError:
        raise HTTPException(status_code=409, detail="Thread has a run in flight. Set the goal after the run finishes.") from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to set goal for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to set thread goal") from None
    return ThreadGoalResponse(goal=goal)


@router.post("/{thread_id}/goal/from-chat", response_model=ThreadGoalResponse)
@require_permission("threads", "write", owner_check=True)
async def synthesize_thread_goal_from_chat(thread_id: ThreadId, body: ThreadGoalFromChatRequest, request: Request, app_config: AppConfig = Depends(get_config)) -> ThreadGoalResponse:
    """Synthesize a goal objective from the thread's recent conversation and save it.

    The flow the #7050 first slice agreed on: a busy pre-check runs **before**
    the synthesis LLM call (a busy thread must not spend a model call it could
    not save under anyway), the LLM composes an objective preserving the agreed
    constraints and stopping condition, and the save reuses ``PUT /goal``'s
    reservation path — its ``ConflictError`` stays the authoritative busy
    guard, because another run can start between the pre-check and the save.

    Unlike ``PUT /goal`` (which mints a missing checkpoint for ``/chats/new``
    pages), from-chat synthesizes *from* an existing conversation: no
    checkpoint or no visible context is a 422 ``no_context``, never a new
    thread. A conversation whose last turn is an unanswered human-input
    request (a clarification, a sandbox-network approval, an extension prompt)
    is a 422 ``pending_clarification``: the goal is not agreed yet, and
    synthesizing anyway lets the model invent the missing decision. A pending
    tool approval is a 409 like the other goal mutations, and the save
    suppresses subagent-batch continuations queued under the previous goal.
    The save is a compare-and-swap against the checkpoint the synthesis read:
    a goal or checkpoint write that landed during the model call rejects the
    stale objective with a 409 ``goal_changed`` instead of clobbering it.
    The synthesis is read-only until the save; the caller starts the run through
    its own existing run path.
    """
    # Best-effort pre-check: has_inflight reads this worker's registry, so a
    # multi-worker deployment can miss a peer's run. Missing it costs one
    # wasted synthesis; the save-time reservation below still rejects. A
    # failing pre-check degrades the same way rather than blocking the user.
    try:
        if await get_run_manager(request).has_inflight(thread_id):
            raise HTTPException(status_code=409, detail="Thread has a run in flight. Set the goal after the run finishes.")
    except HTTPException:
        raise
    except Exception:
        logger.warning("Goal from-chat busy pre-check failed; falling through to synthesis", exc_info=True)

    try:
        accessor, config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
        # Same gate as PUT/DELETE /goal: a pending tool approval must not be
        # silently discarded by changing the goal underneath it.
        from app.gateway.hitl_approval import reject_new_run_when_approval_pending

        await reject_new_run_when_approval_pending(request, thread_id, accessor=accessor, read_config=config)
        snapshot = await accessor.aget(config)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to read thread %s state for goal synthesis", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to read thread state") from None
    source_checkpoint_id = (snapshot.config or {}).get("configurable", {}).get("checkpoint_id")
    if not source_checkpoint_id:
        raise HTTPException(status_code=422, detail={"code": "no_context"})

    values = snapshot.values or {}
    messages = values.get("messages")
    messages_list = messages if isinstance(messages, list) else []
    if extract_unanswered_human_input_request(messages_list) is not None:
        # The agreement is incomplete: the user still owes the assistant an
        # answer. Running now would force the model to guess that decision.
        raise HTTPException(status_code=422, detail={"code": "pending_clarification"})
    summary_text = values.get("summary_text")
    # Redaction is part of the builder so it runs before the budget can split
    # an identifier; synthesize_goal_objective redacts the composed prompt once
    # more as defense in depth.
    context = build_synthesis_context(
        messages_list,
        summary_text if isinstance(summary_text, str) else None,
        pii_redaction=getattr(app_config, "pii_redaction", None),
    )
    if not context.strip():
        raise HTTPException(status_code=422, detail={"code": "no_context"})

    # Model admission before the synthesis call: the route sends thread
    # context to the deployment's default model (the same factory default
    # run_oneshot_llm resolves when model_name is None), so a role denied
    # that model must get the same 403 the suggestions route returns.
    # Checked ahead of the model call, not at save time: a denied profile
    # must never receive the conversation even transiently.
    user = await get_current_user_from_request(request)
    await asyncio.to_thread(authorize_model_use, user, None, is_internal=_is_internal_caller(request, user), app_config=app_config)

    # The synthesis call runs outside every lock/reservation: a model call can
    # take tens of seconds and must not hold the thread's write admission.
    try:
        objective = await synthesize_goal_objective(
            context=context,
            guidance=body.guidance or "",
            app_config=app_config,
            thread_id=thread_id,
        )
    except GoalSynthesisUnclear:
        # The model's reason is derived from conversation content: it is never
        # echoed to the user, and it is not logged verbatim either.
        logger.info("Goal from-chat found no clear goal in thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=422, detail={"code": "unclear"}) from None
    except GoalSynthesisError:
        logger.warning("Goal from-chat synthesis failed for thread %s", sanitize_log_param(thread_id), exc_info=True)
        raise HTTPException(status_code=502, detail={"code": "synthesis_failed"}) from None

    checkpointer = get_checkpointer(request)
    goal = build_goal_state(objective)
    try:
        async with reserve_checkpoint_write(request, thread_id, user_id=get_effective_user_id()):
            # Compare-and-swap against the head the synthesis read: a goal (or
            # any checkpoint write) that landed during the model call means the
            # objective was composed from a conversation that is no longer
            # current, and saving it would silently clobber the newer state.
            await write_thread_goal(checkpointer, thread_id, goal, as_node="goal", expected_checkpoint_id=source_checkpoint_id)
            # Match PUT/DELETE /goal: a new goal supersedes queued subagent-batch
            # continuations that were scheduled under the previous one.
            batch_repo = getattr(request.app.state, "subagent_batch_repo", None)
            if batch_repo is not None:
                await batch_repo.suppress_thread_continuations(thread_id)
    except GoalWriteConflict:
        raise HTTPException(status_code=409, detail={"code": "goal_changed"}) from None
    except ConflictError:
        raise HTTPException(status_code=409, detail="Thread has a run in flight. Set the goal after the run finishes.") from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to save from-chat goal for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to set thread goal") from None
    return ThreadGoalResponse(goal=goal)


@router.delete("/{thread_id}/goal", response_model=ThreadGoalResponse)
@require_permission("threads", "write", owner_check=True)
async def clear_thread_goal(thread_id: ThreadId, request: Request) -> ThreadGoalResponse:
    """Clear the active goal for a thread."""
    checkpointer = get_checkpointer(request)
    try:
        accessor, read_config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
        from app.gateway.hitl_approval import reject_new_run_when_approval_pending

        await reject_new_run_when_approval_pending(request, thread_id, accessor=accessor, read_config=read_config)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    try:
        async with reserve_checkpoint_write(request, thread_id, user_id=get_effective_user_id()):
            await write_thread_goal(checkpointer, thread_id, None, as_node="goal")
            batch_repo = getattr(request.app.state, "subagent_batch_repo", None)
            if batch_repo is not None:
                await batch_repo.suppress_thread_continuations(thread_id)
    except ConflictError:
        raise HTTPException(status_code=409, detail="Thread has a run in flight. Clear the goal after the run finishes.") from None
    except LookupError:
        return ThreadGoalResponse(goal=None)
    except Exception:
        logger.exception("Failed to clear goal for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to clear thread goal") from None
    return ThreadGoalResponse(goal=None)


def _thread_compact_response(result: ThreadCompactionResult) -> ThreadCompactResponse:
    return ThreadCompactResponse(
        thread_id=result.thread_id,
        compacted=result.compacted,
        reason=result.reason,
        removed_message_count=result.removed_message_count,
        preserved_message_count=result.preserved_message_count,
        summary_updated=result.summary_updated,
        checkpoint_id=result.checkpoint_id,
        total_tokens=result.total_tokens,
    )


@router.post("/{thread_id}/compact", response_model=ThreadCompactResponse)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def compact_thread(thread_id: ThreadId, body: ThreadCompactRequest, request: Request) -> ThreadCompactResponse:
    """Manually summarize old thread context while preserving the visible history."""
    # Compaction writes only base-schema channels (messages + summary_text);
    # every other channel — including middleware-contributed ones — is carried
    # forward by checkpoint fork inheritance, so the base-schema mutation
    # graph is sufficient (and avoids building the full lead graph per call).
    try:
        accessor, read_config = build_checkpoint_state_mutation_accessor(
            request,
            thread_id=thread_id,
            as_node="manual_compaction",
        )
        from app.gateway.hitl_approval import reject_new_run_when_approval_pending

        await reject_new_run_when_approval_pending(request, thread_id)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    keep = body.keep.to_tuple() if body.keep is not None else None
    try:
        async with reserve_checkpoint_write(request, thread_id, user_id=get_effective_user_id()):
            # Migrate an older share copy under this reservation before its
            # copied turns can reach the memory flush.
            memory_flush = await prepare_share_copy_compaction(request, thread_id, accessor, read_config, as_node="manual_compaction", metadata_timeout=_THREAD_METADATA_SETUP_TIMEOUT_SECONDS)
            result = await compact_thread_context(
                accessor,
                thread_id,
                keep=keep,
                force=body.force,
                user_id=get_effective_user_id(),
                agent_name=body.agent_name,
                model_name=body.model_name,
                memory_flush=memory_flush,
            )
    except ConflictError:
        raise HTTPException(status_code=409, detail="Thread has a run in flight. Compact after the run finishes.") from None
    except ContextCompactionPendingWork as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except ContextCompactionDisabled:
        raise HTTPException(status_code=409, detail="Context compaction is disabled.") from None
    except ContextCompactionFailed:
        raise HTTPException(status_code=500, detail="Failed to compact thread context.") from None
    except LookupError:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found") from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to compact thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to compact thread context.") from None
    return _thread_compact_response(result)


def _pending_interrupt_tasks(tasks_raw: Any, pending_interrupts: dict[str, list[Any]]) -> list[dict[str, Any]]:
    """Project pending interrupts without dropping run-store-only identities."""
    tasks: list[dict[str, Any]] = []
    matched_task_ids: set[str] = set()
    for task in tasks_raw:
        task_id = getattr(task, "id", "")
        matched_task_ids.add(task_id)
        tasks.append(
            {
                "id": task_id,
                "name": getattr(task, "name", ""),
                "interrupts": [serialize_lc_object(interrupt) for interrupt in pending_interrupts.get(task_id, [])],
            }
        )
    for task_id, interrupts in pending_interrupts.items():
        if task_id not in matched_task_ids:
            tasks.append(
                {
                    "id": task_id,
                    "name": "",
                    "interrupts": [serialize_lc_object(interrupt) for interrupt in interrupts],
                }
            )
    return tasks


# ---------------------------------------------------------------------------
@router.get("/{thread_id}/state", response_model=ThreadStateResponse)
@require_permission("threads", "read", owner_check=True)
async def get_thread_state(thread_id: ThreadId, request: Request) -> ThreadStateResponse:
    """Get the latest materialized graph state for a thread."""
    # Resolve through the thread's assistant so custom middleware channels
    # appear in the response instead of being dropped by the default schema.
    try:
        accessor, config = await build_thread_checkpoint_state_accessor(request, thread_id=thread_id)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    try:
        snapshot = await accessor.aget(config)
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except Exception:
        logger.exception("Failed to get state for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to get thread state")

    snapshot_config = snapshot.config or {}
    checkpoint_id = snapshot_config.get("configurable", {}).get("checkpoint_id")
    if not checkpoint_id:
        raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
    parent_config = snapshot.parent_config or {}
    pending_interrupts = await find_pending_interrupts(request, thread_id, accessor=accessor, read_config=config, snapshot=snapshot)
    parent_checkpoint_id = parent_config.get("configurable", {}).get("checkpoint_id")
    metadata = snapshot.metadata or {}
    created_at = snapshot.created_at or metadata.get("created_at", "")
    tasks = _pending_interrupt_tasks(snapshot.tasks or (), pending_interrupts)

    values = serialize_channel_values_for_api(snapshot.values)
    messages = values.get("messages")
    if isinstance(messages, list) and messages:
        # Same reason as the history endpoint: a client reading the checkpoint
        # over REST needs the feed position the stream would have stamped.
        values["messages"] = await stamp_messages_with_seq(_optional_run_event_store(request), thread_id, messages)

    return ThreadStateResponse(
        values=values,
        next=list(snapshot.next or ()),
        metadata=metadata,
        checkpoint={"id": checkpoint_id, "ts": coerce_iso(created_at)},
        checkpoint_id=checkpoint_id,
        parent_checkpoint_id=parent_checkpoint_id,
        created_at=coerce_iso(created_at),
        tasks=tasks,
    )


@router.post("/{thread_id}/state", response_model=ThreadStateResponse)
@require_permission("threads", "write", owner_check=True, require_existing=True)
async def update_thread_state(thread_id: ThreadId, body: ThreadStateUpdateRequest, request: Request) -> ThreadStateResponse:
    """Replace selected thread-state fields through the materialized graph."""
    from app.gateway.deps import get_thread_store
    from app.gateway.hitl_approval import reject_new_run_when_approval_pending

    await reject_new_run_when_approval_pending(request, thread_id)
    thread_store = get_thread_store(request)
    # Validate external roles before materializing a graph or reserving a write.
    values = strip_server_owned_state_metadata(dict(body.values or {}))
    checkpoint_id = body.checkpoint_id
    checkpoint_ns = ""
    if body.checkpoint is not None:
        checkpoint_thread_id = body.checkpoint.get("thread_id")
        if checkpoint_thread_id is not None and str(checkpoint_thread_id) != thread_id:
            raise HTTPException(status_code=400, detail="checkpoint thread_id does not match request thread_id")
        raw_checkpoint_id = body.checkpoint.get("checkpoint_id")
        checkpoint_id = str(raw_checkpoint_id) if raw_checkpoint_id else raw_checkpoint_id
        raw_checkpoint_ns = body.checkpoint.get("checkpoint_ns")
        if raw_checkpoint_ns is not None:
            checkpoint_ns = str(raw_checkpoint_ns)

    if checkpoint_id is not None or checkpoint_ns:
        if checkpoint_id is not None and not checkpoint_id:
            raise HTTPException(status_code=404, detail="Checkpoint not found")
        selected_config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
            }
        }
        if checkpoint_id is not None:
            selected_config["configurable"]["checkpoint_id"] = checkpoint_id
        try:
            checkpoint_tuple = await get_checkpointer(request).aget_tuple(selected_config)
        except Exception:
            logger.exception("Failed to get state for thread %s", sanitize_log_param(thread_id))
            raise HTTPException(status_code=500, detail="Failed to get thread state")
        if checkpoint_tuple is None:
            detail = f"Checkpoint {checkpoint_id} not found" if checkpoint_id is not None else "Checkpoint not found"
            raise HTTPException(status_code=404, detail=detail)

    mutation_node = body.as_node or "manual_state_update"
    # Resolve through the shared boundary (thread metadata -> assistant_id ->
    # effective schema) so extension middleware channels stay writable.
    accessor_kwargs: dict[str, Any] = {
        "thread_id": thread_id,
        "as_node": mutation_node,
        "checkpoint_id": checkpoint_id,
    }
    if checkpoint_ns:
        accessor_kwargs["checkpoint_ns"] = checkpoint_ns
    accessor, read_config = await build_thread_checkpoint_state_mutation_accessor(request, **accessor_kwargs)
    writable_channels = graph_writable_channels(getattr(accessor, "graph", None))
    if writable_channels is not None:
        unknown_fields = sorted(set(values) - writable_channels)
        if unknown_fields:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown thread-state field(s): {', '.join(unknown_fields)}",
            )
    reducer_fields = graph_reducer_channels(getattr(accessor, "graph", None))
    if reducer_fields is None:
        reducer_fields = THREAD_STATE_REDUCER_FIELDS
    updates = {key: Overwrite(value) if key in reducer_fields else value for key, value in values.items()}
    if "goal" in values and (writable_channels is None or GOAL_OUTCOME_CHANNEL in writable_channels):
        # This goal writer bypasses write_thread_goal; drop the met record the same way.
        updates[GOAL_OUTCOME_CHANNEL] = None
    try:
        async with reserve_checkpoint_write(request, thread_id, user_id=get_effective_user_id()):
            await reject_new_run_when_approval_pending(request, thread_id)
            source_metadata = await accessor.aget_metadata(read_config)
            update_config = {
                **read_config,
                "configurable": dict(read_config.get("configurable", {})),
                "metadata": checkpoint_agent_binding_metadata(source_metadata),
            }
            updated_config = await accessor.aupdate(
                update_config,
                updates,
                as_node=mutation_node,
            )
            snapshot = await accessor.aget(updated_config)
    except ConflictError:
        raise HTTPException(status_code=409, detail="Thread has a run in flight. Update state after the run finishes.") from None
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to update state for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to update thread state")

    if not checkpoint_ns and thread_store and body.values and "title" in body.values:
        new_title = body.values["title"]
        if new_title:
            try:
                await thread_store.update_display_name(
                    thread_id,
                    new_title,
                    remove_metadata_keys=(_BRANCH_TITLE_SEQUENCE_METADATA_KEY,),
                )
            except Exception:
                logger.debug("Failed to sync title to thread_meta for %s (non-fatal)", sanitize_log_param(thread_id))

    snapshot_config = snapshot.config or {}
    checkpoint_id = snapshot_config.get("configurable", {}).get("checkpoint_id")
    parent_config = snapshot.parent_config or {}
    parent_checkpoint_id = parent_config.get("configurable", {}).get("checkpoint_id")
    metadata = snapshot.metadata or {}
    created_at = snapshot.created_at or metadata.get("created_at", "")
    tasks_raw = snapshot.tasks or ()
    tasks = [{"id": getattr(task, "id", ""), "name": getattr(task, "name", "")} for task in tasks_raw]

    return ThreadStateResponse(
        values=serialize_channel_values_for_api(snapshot.values),
        next=list(snapshot.next or ()),
        metadata=metadata,
        checkpoint={"id": checkpoint_id, "ts": coerce_iso(created_at)},
        checkpoint_id=checkpoint_id,
        parent_checkpoint_id=parent_checkpoint_id,
        created_at=coerce_iso(created_at),
        tasks=tasks,
    )


def _checkpoint_run_durations(metadata: Any) -> dict[str, int]:
    raw_durations = metadata.get("run_durations") if isinstance(metadata, dict) else None
    if not isinstance(raw_durations, dict):
        return {}
    return {run_id: duration_seconds for run_id, duration_seconds in raw_durations.items() if valid_duration_entry(run_id, duration_seconds)}


def _checkpoint_run_message_ids(metadata: Any) -> dict[str, str]:
    raw_message_run_ids = metadata.get(RUN_MESSAGE_IDS_METADATA_KEY) if isinstance(metadata, dict) else None
    if not isinstance(raw_message_run_ids, dict):
        return {}
    return {message_id: run_id for message_id, run_id in raw_message_run_ids.items() if valid_run_message_id_entry(message_id, run_id)}


async def _load_run_durations(
    *,
    run_manager: Any,
    thread_id: str,
    user_id: str | None,
    run_ids: set[str],
) -> dict[str, int]:
    """Batch-hydrate the requested runs and compute their latest durations."""
    if not run_ids:
        return {}

    from app.gateway.routers.thread_runs import compute_run_durations

    runs = await run_manager.list_by_thread(
        thread_id,
        user_id=user_id,
        limit=max(100, len(run_ids)),
    )
    known_run_ids = {run.run_id for run in runs}
    # Bound IN parameters for long histories, including on older SQLite builds.
    for chunk in batched(sorted(run_ids - known_run_ids), 500):
        older_runs = await run_manager.get_many_by_thread(thread_id, set(chunk), user_id=user_id)
        runs.extend(older_runs.values())

    computed_durations = compute_run_durations(runs)
    return {run_id: duration for run_id, duration in computed_durations.items() if run_id in run_ids}


async def _persist_run_history_metadata_background(
    *,
    request: Request,
    checkpointer: Any,
    thread_id: str,
    user_id: str | None,
    duration_run_ids: set[str],
    message_run_ids: dict[str, str],
    audited_message_ids: set[str],
) -> None:
    """Best-effort history migration behind durable checkpoint admission."""
    from deerflow.runtime.runs.worker import persist_run_history_metadata

    try:
        async with reserve_checkpoint_write(request, thread_id, user_id=user_id):
            from app.gateway.deps import get_run_event_store, get_run_manager

            authoritative_message_run_ids = dict(message_run_ids)
            authoritative_duration_run_ids = set(duration_run_ids)
            if audited_message_ids:
                exact_after_admission = await get_run_event_store(request).find_latest_ai_message_run_ids(
                    thread_id,
                    audited_message_ids,
                    user_id=user_id,
                )
                for message_id in audited_message_ids:
                    exact_run_id = exact_after_admission.get(message_id)
                    if valid_run_message_id_entry(message_id, exact_run_id):
                        if authoritative_message_run_ids.get(message_id) != exact_run_id:
                            authoritative_duration_run_ids.add(exact_run_id)
                        authoritative_message_run_ids[message_id] = exact_run_id

            authoritative_durations = await _load_run_durations(
                run_manager=get_run_manager(request),
                thread_id=thread_id,
                user_id=user_id,
                run_ids=authoritative_duration_run_ids,
            )

            await persist_run_history_metadata(
                checkpointer=checkpointer,
                thread_id=thread_id,
                durations=authoritative_durations,
                message_run_ids=authoritative_message_run_ids,
            )
    except ConflictError:
        # A live run or another checkpoint writer owns the thread. The mapping
        # is a read-through optimization, so the next history request can retry
        # instead of racing a user-visible state mutation.
        logger.debug("Skipped run-history metadata migration for busy thread %s", sanitize_log_param(thread_id))
    except Exception:
        logger.warning("Failed to persist run-history metadata for thread %s", sanitize_log_param(thread_id), exc_info=True)


@router.post("/{thread_id}/history", response_model=list[HistoryEntry])
@require_permission("threads", "read", owner_check=True)
async def get_thread_history(
    thread_id: ThreadId,
    body: ThreadHistoryRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> list[HistoryEntry]:
    """Get materialized graph state history for a thread.

    Only the latest (first) checkpoint carries the ``messages`` key to
    avoid duplicating the complete conversation across every entry. It also
    carries the persisted ``todos`` list, an active ``goal`` and an achieved
    ``goal_outcome``, because ``useStream`` rebuilds thread values from this
    head after every run.
    """
    checkpointer = get_checkpointer(request)
    try:
        accessor, config = await build_thread_checkpoint_state_accessor(
            request,
            thread_id=thread_id,
            checkpoint_id=body.before,
        )
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc

    entries: list[HistoryEntry] = []
    is_latest_checkpoint = True
    try:
        snapshots = await accessor.ahistory(config, limit=body.limit)
        for snapshot in snapshots:
            snapshot_config = snapshot.config or {}
            parent_config = snapshot.parent_config or {}
            metadata = snapshot.metadata or {}
            materialized_values = snapshot.values if isinstance(snapshot.values, dict) else {}

            checkpoint_id = snapshot_config.get("configurable", {}).get("checkpoint_id", "")
            parent_id = parent_config.get("configurable", {}).get("checkpoint_id")

            values: dict[str, Any] = {}
            if title := materialized_values.get("title"):
                values["title"] = title
            if thread_data := materialized_values.get("thread_data"):
                values["thread_data"] = thread_data

            if is_latest_checkpoint:
                if isinstance(todos := materialized_values.get("todos"), list):
                    values["todos"] = [todo for todo in todos if isinstance(todo, dict) and isinstance(todo.get("content"), str)]
                if is_active_goal(goal := materialized_values.get("goal")):
                    values["goal"] = goal
                outcome = materialized_values.get(GOAL_OUTCOME_CHANNEL)
                if isinstance(outcome, dict) and outcome.get("status") == "achieved":
                    values[GOAL_OUTCOME_CHANNEL] = outcome
                messages = materialized_values.get("messages")
                if messages:
                    serialized_msgs = serialize_channel_values_for_api({"messages": messages}).get("messages", [])
                    try:
                        from app.gateway.routers.thread_runs import stamp_turn_duration_on_last_ai

                        # Human messages define turn boundaries. New checkpoints
                        # carry the completed turns' durations in metadata, so the
                        # messages channel stays unchanged.
                        checkpoint_run_durations = _checkpoint_run_durations(metadata)
                        checkpoint_run_message_ids = _checkpoint_run_message_ids(metadata)
                        current_turn_run_id = None
                        turn_run_ids: set[str] = set()
                        legacy_ai_message_ids: set[str] = set()
                        for msg in serialized_msgs:
                            if msg.get("type") == "human":
                                additional_kwargs = msg.get("additional_kwargs")
                                if isinstance(additional_kwargs, dict):
                                    run_id = additional_kwargs.get("run_id")
                                    if isinstance(run_id, str) and run_id:
                                        current_turn_run_id = run_id
                                continue

                            message_type = msg.get("type")
                            if message_type not in {"ai", "tool"}:
                                continue

                            if message_type == "ai":
                                message_id = msg.get("id")
                                persisted_run_id = checkpoint_run_message_ids.get(message_id) if isinstance(message_id, str) else None
                                if persisted_run_id:
                                    msg["run_id"] = persisted_run_id
                                elif not isinstance(msg.get("run_id"), str) or not msg.get("run_id"):
                                    if current_turn_run_id:
                                        msg["run_id"] = current_turn_run_id
                                    if isinstance(message_id, str) and message_id:
                                        legacy_ai_message_ids.add(message_id)

                                run_id = msg.get("run_id")
                                if isinstance(run_id, str) and run_id:
                                    turn_run_ids.add(run_id)
                            elif current_turn_run_id:
                                msg.setdefault("run_id", current_turn_run_id)

                        # Runs referenced by this checkpoint's AI messages but
                        # absent from duration metadata are either legacy
                        # (never migrated) or just completed. Exact attribution
                        # has its own completeness condition: duration-only
                        # checkpoints written before #4949 still need their AI
                        # IDs correlated and persisted. Correlate once via the
                        # event store, then hydrate only the run rows whose
                        # durations are actually required.
                        resolved_run_durations = dict(checkpoint_run_durations)
                        missing_run_ids = turn_run_ids - set(checkpoint_run_durations)
                        if missing_run_ids or legacy_ai_message_ids:
                            from app.gateway.deps import get_run_event_store, get_run_manager

                            run_mgr = get_run_manager(request)
                            event_store = get_run_event_store(request)
                            user_id = get_effective_user_id()
                            ai_message_ids = set(legacy_ai_message_ids)
                            try:
                                msg_to_run = (
                                    await event_store.find_latest_ai_message_run_ids(
                                        thread_id,
                                        ai_message_ids,
                                        user_id=user_id,
                                    )
                                    if ai_message_ids
                                    else {}
                                )
                            except Exception:
                                # A failed exact lookup must not masquerade as a
                                # successful boundary attribution. Removing the
                                # synthesized ids leaves the response incomplete
                                # rather than deterministically wrong. Durations
                                # backed by persisted mappings remain provable
                                # and should still survive this degraded path.
                                for msg in serialized_msgs:
                                    if msg.get("type") == "ai" and msg.get("id") in ai_message_ids:
                                        msg.pop("run_id", None)
                                stamp_turn_duration_on_last_ai(
                                    serialized_msgs,
                                    checkpoint_run_durations,
                                    thread_id=thread_id,
                                )
                                raise

                            for msg in serialized_msgs:
                                if msg.get("type") != "ai":
                                    continue
                                exact_run_id = msg_to_run.get(msg.get("id"))
                                if exact_run_id:
                                    msg["run_id"] = exact_run_id

                            # Cache the complete audited attribution, including
                            # boundary fallbacks for IDs with no event. Without
                            # those negative-result entries, every history read
                            # would rescan the same pre-event-store prefix.
                            message_run_ids_to_persist = {
                                message_id: run_id
                                for msg in serialized_msgs
                                if msg.get("type") == "ai" and isinstance((message_id := msg.get("id")), str) and message_id in ai_message_ids and isinstance((run_id := msg.get("run_id")), str) and run_id
                            }
                            required_run_ids = {run_id for msg in serialized_msgs if msg.get("type") == "ai" and isinstance((run_id := msg.get("run_id")), str) and run_id and run_id not in checkpoint_run_durations}
                            run_durations = await _load_run_durations(
                                run_manager=run_mgr,
                                thread_id=thread_id,
                                user_id=user_id,
                                run_ids=required_run_ids,
                            )
                            resolved_run_durations.update(run_durations)

                            # Intentional, best-effort write-on-read migration:
                            # persist both exact attribution and duration after
                            # the response so subsequent reads stay exact without
                            # waiting on an active stream's checkpoint lock.
                            if required_run_ids or message_run_ids_to_persist:
                                background_tasks.add_task(
                                    _persist_run_history_metadata_background,
                                    request=request,
                                    checkpointer=checkpointer,
                                    thread_id=thread_id,
                                    user_id=user_id,
                                    duration_run_ids=required_run_ids,
                                    message_run_ids=message_run_ids_to_persist,
                                    audited_message_ids=ai_message_ids,
                                )

                        # Stamp only after exact attribution is final. Stamping
                        # the synthesized boundary first can leave its duration
                        # attached to a message whose run ID is later corrected.
                        stamp_turn_duration_on_last_ai(
                            serialized_msgs,
                            resolved_run_durations,
                            thread_id=thread_id,
                        )

                    except Exception:
                        logger.warning("Failed to inject turn_duration for thread %s", sanitize_log_param(thread_id), exc_info=True)

                    # The stream stamps `values` frames as they are published, but a
                    # client that only opens a conversation never sees one — this is
                    # the read it does instead, and without a seq a rescued early turn
                    # has no absolute position to be placed at (#4666).
                    values["messages"] = await stamp_messages_with_seq(
                        _optional_run_event_store(request),
                        thread_id,
                        serialized_msgs,
                    )

            next_tasks = list(snapshot.next or ())
            if is_latest_checkpoint:
                pending_interrupts = await find_pending_interrupts(request, thread_id, accessor=accessor, read_config=config, snapshot=snapshot)
                head_tasks = _pending_interrupt_tasks(getattr(snapshot, "tasks", None) or (), pending_interrupts)
            else:
                head_tasks = [{"id": getattr(task, "id", ""), "name": getattr(task, "name", "")} for task in (getattr(snapshot, "tasks", None) or ())]

            is_latest_checkpoint = False
            # Strip LangGraph internal keys from metadata
            user_meta = {k: v for k, v in metadata.items() if k not in ("created_at", "updated_at", "step", "source", "writes", "parents", "run_durations", RUN_MESSAGE_IDS_METADATA_KEY)}
            # Keep step for ordering context
            if "step" in metadata:
                user_meta["step"] = metadata["step"]

            entries.append(
                HistoryEntry(
                    checkpoint_id=checkpoint_id,
                    parent_checkpoint_id=parent_id,
                    metadata=user_meta,
                    values=values,
                    created_at=coerce_iso(snapshot.created_at or metadata.get("created_at", "")),
                    next=next_tasks,
                    tasks=head_tasks,
                )
            )
    except _CHECKPOINT_MODE_ERRORS as exc:
        raise _checkpoint_mode_http_error(exc, thread_id) from exc
    except Exception:
        logger.exception("Failed to get history for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to get thread history")

    return entries


def _read_message_archive_sync(thread_id: str, *, user_id: str) -> list[dict[str, Any]]:
    try:
        archive_path = get_paths().thread_dir(thread_id, user_id=user_id) / "message_archive.jsonl"
    except ValueError:
        return []
    if not archive_path.exists():
        return []
    messages: list[dict[str, Any]] = []
    try:
        with archive_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("Skipping corrupt line in message archive for thread %s", sanitize_log_param(thread_id))
                    continue
                if isinstance(item, dict):
                    messages.append(item)
    except OSError:
        logger.exception("Failed to read message archive for thread %s", sanitize_log_param(thread_id))
        return []
    return strip_data_url_image_blocks(messages)


_HIDDEN_RUN_ARCHIVE_SCAN_BATCH = 200


async def _collect_hidden_run_message_ids(
    event_store: Any,
    thread_id: str,
    hidden_run_ids: set[str],
    *,
    user_id: str | None,
) -> set[str]:
    """Collect all message IDs recorded under hidden runs via backward pagination."""
    hidden_message_ids: set[str] = set()
    for hidden_run_id in sorted(hidden_run_ids):
        before_seq: int | None = None
        while True:
            batch = await event_store.list_messages_by_run(
                thread_id,
                hidden_run_id,
                limit=_HIDDEN_RUN_ARCHIVE_SCAN_BATCH,
                before_seq=before_seq,
                user_id=user_id,
            )
            if not batch:
                break
            min_seq: int | None = None
            for row in batch:
                seq = row.get("seq")
                if isinstance(seq, int) and (min_seq is None or seq < min_seq):
                    min_seq = seq
                content = row.get("content")
                if isinstance(content, dict):
                    msg_id = content.get("id")
                    if isinstance(msg_id, str) and msg_id:
                        hidden_message_ids.add(msg_id)
            if len(batch) < _HIDDEN_RUN_ARCHIVE_SCAN_BATCH or min_seq is None or (before_seq is not None and min_seq >= before_seq):
                break
            before_seq = min_seq
    return hidden_message_ids


def _filter_visible_message_archive(
    messages: list[dict[str, Any]],
    *,
    hidden_run_ids: set[str],
    hidden_message_ids: set[str],
) -> list[dict[str, Any]]:
    """Exclude archived messages from hidden runs and dedupe surviving entries by ID."""
    visible: list[dict[str, Any]] = []
    index_by_id: dict[str, int] = {}
    for item in messages:
        raw_run_id = item.get("run_id")
        verified_run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
        raw_msg_id = item.get("id")
        msg_id = raw_msg_id if isinstance(raw_msg_id, str) and raw_msg_id else None
        if verified_run_id is not None:
            if verified_run_id in hidden_run_ids:
                continue
        elif msg_id is not None and msg_id in hidden_message_ids:
            continue
        if msg_id is not None and msg_id in index_by_id:
            visible[index_by_id[msg_id]] = item
        else:
            if msg_id is not None:
                index_by_id[msg_id] = len(visible)
            visible.append(item)
    return visible


@router.get("/{thread_id}/message-archive")
@require_permission("threads", "read", owner_check=True)
async def get_message_archive(thread_id: ThreadId, request: Request) -> dict[str, Any]:
    """Return visible messages archived by summarization. Empty list if thread has never been summarized."""
    user_id = get_effective_user_id()
    messages = await run_file_io(_read_message_archive_sync, thread_id, user_id=user_id)
    if not messages:
        return {"data": [], "has_more": False}

    app_state = getattr(getattr(request, "app", None), "state", None)
    run_manager = getattr(app_state, "run_manager", None)
    if run_manager is None:
        return {
            "data": _filter_visible_message_archive(messages, hidden_run_ids=set(), hidden_message_ids=set()),
            "has_more": False,
        }

    try:
        if hasattr(request, "cookies") or getattr(getattr(request, "state", None), "user", None) is not None:
            scope_user_id = await _run_scope_user_id(request, thread_id)
        else:
            scope_user_id = user_id
        hidden_run_ids = await default_history_hidden_run_ids(run_manager, thread_id, user_id=scope_user_id)
        hidden_message_ids: set[str] = set()
        if hidden_run_ids:
            has_unattributed = any(not (isinstance(item.get("run_id"), str) and item.get("run_id")) for item in messages)
            event_store = _optional_run_event_store(request)
            if has_unattributed and event_store is not None:
                hidden_message_ids = await _collect_hidden_run_message_ids(
                    event_store,
                    thread_id,
                    hidden_run_ids,
                    user_id=scope_user_id,
                )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to filter message archive visibility for thread %s", sanitize_log_param(thread_id))
        raise HTTPException(status_code=500, detail="Failed to get thread message archive") from None

    filtered = _filter_visible_message_archive(
        messages,
        hidden_run_ids=hidden_run_ids,
        hidden_message_ids=hidden_message_ids,
    )
    return {"data": filtered, "has_more": False}
