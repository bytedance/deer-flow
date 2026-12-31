"""Agent2Agent (A2A) JSON-RPC handlers for the Gateway.

The A2A surface is a projection over the existing run lifecycle: a message
starts a normal Gateway run on a thread (``contextId``) and the resulting
``taskId`` is the run id.  Auth, per-user ownership, run admission, streaming
events, cancellation, and persistence all stay in the Gateway services.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from importlib import metadata
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.gateway.a2a.protocol import (
    A2A_SERVER_ERROR,
    A2A_TASK_NOT_CANCELABLE,
    A2A_TASK_NOT_FOUND,
    A2A_UNSUPPORTED_OPERATION,
    JSONRPC_INTERNAL_ERROR,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    METHOD_ALIASES,
    METHOD_PERMISSIONS,
    A2AError,
    ParsedMessage,
    SendMessageParams,
    agent_card,
    artifact_update_event,
    is_terminal_run_status,
    is_terminal_task_state,
    jsonrpc_error,
    jsonrpc_result,
    parse_history_length,
    parse_send_message_params,
    parse_task_id_params,
    status_update_event,
    task_payload,
    to_task_state,
    user_message_history,
)
from app.gateway.authz import AuthContext
from app.gateway.deps import get_run_event_store, get_run_manager, get_stream_bridge, get_thread_store
from app.gateway.internal_auth import INTERNAL_SYSTEM_ROLE, get_trusted_internal_owner_user_id
from app.gateway.run_models import RunCreateRequest
from app.gateway.services import (
    _TERMINAL_STREAM_MISSING,
    _TERMINAL_STREAM_PRODUCER_EXPIRED,
    _TERMINAL_STREAM_RECOVERED,
    _cleanup_expired_stream_producer,
    _orphan_recovery_observed_after_heartbeat,
    read_wait_run_result,
    start_run_reporting_reuse,
    wait_for_run_completion,
)
from app.gateway.sse_headers import sse_response_headers
from deerflow.agents.human_input import extract_unanswered_human_input_request
from deerflow.runtime.runs.manager import RunRecord
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.runtime.stream_bridge.base import END_SENTINEL, HEARTBEAT_SENTINEL, StreamGap
from deerflow.utils.llm_text import leading_answer_prefix, strip_leading_think_blocks
from deerflow.utils.thread_id import validate_thread_id

logger = logging.getLogger(__name__)

_A2A_ARTIFACT_NAME = "response"


# ---------------------------------------------------------------------------
# Agent Card
# ---------------------------------------------------------------------------


def package_version() -> str:
    for distribution in ("deerflow-harness", "deer-flow"):
        try:
            return metadata.version(distribution)
        except metadata.PackageNotFoundError:
            continue
    return "unknown"


async def get_agent_card(request: Request) -> dict[str, Any]:
    version = await asyncio.to_thread(package_version)
    return agent_card(request, version=version)


# ---------------------------------------------------------------------------
# Request dispatch
# ---------------------------------------------------------------------------


def _auth_context(request: Request) -> AuthContext | None:
    auth = getattr(getattr(request, "state", None), "auth", None)
    return auth if isinstance(auth, AuthContext) else None


def _check_method_permission(request: Request, method: str, request_id: Any) -> JSONResponse | None:
    permission = METHOD_PERMISSIONS[method]
    auth = _auth_context(request)
    if auth is None or not auth.is_authenticated:
        return JSONResponse(status_code=401, content=jsonrpc_error(request_id, JSONRPC_INTERNAL_ERROR, "Authentication required"))
    if not auth.has_permission(*permission):
        resource, action = permission
        return JSONResponse(
            status_code=403,
            content=jsonrpc_error(request_id, A2A_SERVER_ERROR, f"Permission denied: {resource}:{action}"),
        )
    return None


def _http_exception_response(request_id: Any, exc: HTTPException) -> JSONResponse:
    status_code = exc.status_code
    if status_code >= 500:
        logger.warning("A2A JSON-RPC handler failed with HTTP %s: %s", status_code, exc.detail)
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_INTERNAL_ERROR, "Internal error"))
    detail = exc.detail
    message = detail if isinstance(detail, str) else "Invalid request"
    if status_code == 403:
        return JSONResponse(status_code=403, content=jsonrpc_error(request_id, A2A_SERVER_ERROR, message))
    if status_code in {400, 404, 422}:
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, message))
    return JSONResponse(content=jsonrpc_error(request_id, A2A_SERVER_ERROR, message))


async def handle_jsonrpc(request: Request) -> Response:
    """Process one A2A JSON-RPC 2.0 request."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(content=jsonrpc_error(None, JSONRPC_PARSE_ERROR, "Parse error"))

    if not isinstance(payload, dict):
        return JSONResponse(content=jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Request must be a JSON object"))

    request_id = payload.get("id")
    if isinstance(request_id, (dict, list, bool)):
        return JSONResponse(content=jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid request id"))

    if payload.get("jsonrpc") != "2.0":
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_INVALID_REQUEST, "jsonrpc must be '2.0'"))

    auth = _auth_context(request)
    if auth is None or not auth.is_authenticated:
        return JSONResponse(status_code=401, content=jsonrpc_error(request_id, JSONRPC_INTERNAL_ERROR, "Authentication required"))

    raw_method = payload.get("method")
    if not isinstance(raw_method, str) or not raw_method:
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_INVALID_REQUEST, "method must be a non-empty string"))

    method = METHOD_ALIASES.get(raw_method)
    if method is None:
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {raw_method}"))

    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_INVALID_PARAMS, "params must be an object"))

    denied = _check_method_permission(request, method, request_id)
    if denied is not None:
        return denied

    try:
        if method == "SendMessage":
            return await _handle_send_message(request, params, request_id)
        if method == "SendStreamingMessage":
            return await _handle_send_streaming_message(request, params, request_id)
        if method == "GetTask":
            return await _handle_get_task(request, params, request_id)
        if method == "CancelTask":
            return await _handle_cancel_task(request, params, request_id)
        if method == "SubscribeToTask":
            return await _handle_subscribe_to_task(request, params, request_id)
    except A2AError as exc:
        return JSONResponse(status_code=exc.http_status, content=jsonrpc_error(request_id, exc.code, exc.message, exc.data))
    except HTTPException as exc:
        return _http_exception_response(request_id, exc)
    except Exception:
        logger.exception("Unhandled error in A2A method %s", method)
        return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_INTERNAL_ERROR, "Internal error"))

    return JSONResponse(content=jsonrpc_error(request_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {raw_method}"))


# ---------------------------------------------------------------------------
# Message -> run admission
# ---------------------------------------------------------------------------


def _run_owner_scope(request: Request) -> str | None:
    owner = get_trusted_internal_owner_user_id(request)
    if owner:
        return owner
    user = getattr(getattr(request, "state", None), "user", None)
    return str(user.id) if user is not None and getattr(user, "id", None) is not None else None


def _idempotency_key(request: Request, thread_id: str, message_id: str) -> str:
    owner_id = _run_owner_scope(request) or "anonymous"
    digest = hashlib.sha256(f"{owner_id}\0{thread_id}\0a2a:{message_id}".encode()).hexdigest()
    return f"a2a-run:{digest}"


def _resolve_thread_id(request: Request, message: ParsedMessage) -> str:
    if message.context_id is None:
        # Derive the initial thread from the owner and message id so a retry of
        # a first message that never learned its generated contextId lands on
        # the same thread and run idempotency key instead of starting a new run.
        owner_id = _run_owner_scope(request) or "anonymous"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"deerflow:a2a:context:{owner_id}\0{message.message_id}"))
    try:
        return validate_thread_id(message.context_id)
    except ValueError as exc:
        raise A2AError(JSONRPC_INVALID_PARAMS, str(exc)) from None


def _build_run_request(
    params: SendMessageParams,
    thread_id: str,
    *,
    stream_modes: list[str] | None,
) -> RunCreateRequest:
    if params.message.task_id is not None:
        # A2A continues an existing task by id.  DeerFlow maps one task to one
        # run, so accepting a taskId would silently fork the conversation into
        # a different task.  Callers reply with the same contextId instead.
        raise A2AError(
            A2A_UNSUPPORTED_OPERATION,
            "Continuing an existing task with message.taskId is not supported; send a new message with the same contextId",
        )
    return RunCreateRequest(
        assistant_id=params.assistant_id,
        input={"messages": [{"role": "user", "content": params.message.text}]},
        metadata={"a2a_message_id": params.message.message_id},
        stream_mode=stream_modes,
        on_disconnect="continue",
    )


async def _refresh_record(request: Request, record: RunRecord) -> RunRecord:
    run_mgr = get_run_manager(request)
    try:
        current = await run_mgr.get(record.run_id, user_id=_run_owner_scope(request))
    except Exception:
        logger.warning("Failed to refresh A2A task %s from the run manager", record.run_id, exc_info=True)
        return record
    return current if isinstance(current, RunRecord) else record


async def _wait_for_task(request: Request, record: RunRecord) -> RunRecord:
    if is_terminal_run_status(record.status):
        return record
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    can_observe = record.task is not None or (getattr(record, "store_only", False) and getattr(bridge, "supports_cross_process", False))
    if not can_observe:
        # The run is owned by another worker and its bridge is not shared.
        # Return the durable snapshot; the caller can poll tasks/get.
        return await _refresh_record(request, record)
    try:
        completed = await wait_for_run_completion(bridge, record, request, run_mgr, apply_on_disconnect=False)
    except Exception:
        logger.warning("Waiting for A2A task %s failed", record.run_id, exc_info=True)
        return await _refresh_record(request, record)
    if completed:
        return await _refresh_record(request, record)
    return await _refresh_record(request, record)


async def _admit_run(
    request: Request,
    params: SendMessageParams,
    *,
    stream_modes: list[str] | None,
) -> tuple[RunRecord, str]:
    thread_id = _resolve_thread_id(request, params.message)
    body = _build_run_request(params, thread_id, stream_modes=stream_modes)
    started = await start_run_reporting_reuse(
        body,
        thread_id,
        request,
        idempotency_key=_idempotency_key(request, thread_id, params.message.message_id),
    )
    return started.record, thread_id


# ---------------------------------------------------------------------------
# Task serialization helpers
# ---------------------------------------------------------------------------


def _message_type(message: Any) -> str:
    if isinstance(message, dict):
        raw = message.get("type") or message.get("role")
    else:
        raw = getattr(message, "type", None) or getattr(message, "role", None)
    return str(raw) if raw is not None else ""


# Content block types that carry user-visible text. Structured reasoning blocks
# (``{"type": "reasoning", "text": ...}``) also have a ``text`` field and must
# not reach clients; untyped legacy blocks stay visible.
_VISIBLE_TEXT_BLOCK_TYPES = (None, "text", "output_text")


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in _VISIBLE_TEXT_BLOCK_TYPES:
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(block.get("content"), str):
                    parts.append(block["content"])
        return "".join(parts)
    if isinstance(content, dict) and content.get("type") in _VISIBLE_TEXT_BLOCK_TYPES:
        for key in ("text", "content"):
            value = content.get(key)
            if isinstance(value, str):
                return value
    return ""


def _extract_final_ai_text(result: Any) -> str:
    if isinstance(result, list):
        messages = result
    elif isinstance(result, dict):
        messages = result.get("messages")
    else:
        return ""
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        message_type = _message_type(message)
        if message_type in {"human", "user"}:
            additional_kwargs = message.get("additional_kwargs")
            hidden = isinstance(additional_kwargs, dict) and additional_kwargs.get("hide_from_ui") is True
            if hidden:
                continue
            break
        if message_type == "tool" and message.get("name") == "ask_clarification":
            text = strip_leading_think_blocks(_content_text(message.get("content")))
            if text:
                return text
        if message_type in {"ai", "assistant"}:
            text = strip_leading_think_blocks(_content_text(message.get("content")))
            if text:
                return text
    return ""


_DURABLE_MESSAGE_PAGE_SIZE = 200
_AI_RESPONSE_EVENT_TYPES = frozenset({"llm.ai.response", "ai_message"})


def _row_caller(row: dict[str, Any]) -> str:
    metadata = row.get("metadata")
    return str(metadata.get("caller", "")) if isinstance(metadata, dict) else ""


def _extract_durable_final_text(rows: list[dict[str, Any]]) -> str:
    """Extract the last visible assistant answer from durable run message rows."""
    for row in reversed(rows):
        if not isinstance(row, dict):
            continue
        if _row_caller(row).startswith(("middleware:", "subagent:")):
            continue
        content = row.get("content")
        if not isinstance(content, dict):
            continue
        event_type = row.get("event_type")
        message_type = _message_type(content)
        if event_type == "llm.human.input" or message_type in {"human", "user", "system"}:
            additional_kwargs = content.get("additional_kwargs")
            hidden = isinstance(additional_kwargs, dict) and additional_kwargs.get("hide_from_ui") is True
            if hidden:
                continue
            break
        if (event_type == "llm.tool.result" or message_type == "tool") and content.get("name") == "ask_clarification":
            text = strip_leading_think_blocks(_content_text(content.get("content")))
            if text:
                return text
        if event_type in _AI_RESPONSE_EVENT_TYPES or message_type in {"ai", "assistant"}:
            additional_kwargs = content.get("additional_kwargs")
            if isinstance(additional_kwargs, dict) and additional_kwargs.get("hide_from_ui") is True:
                continue
            if content.get("name") == "summary":
                continue
            text = strip_leading_think_blocks(_content_text(content.get("content")))
            if text:
                return text
    return ""


async def _read_durable_final_text(request: Request, record: RunRecord) -> str:
    """Read the full final answer from run-scoped durable messages.

    A run record reloaded from the run store carries only the 2,000-character
    ``last_ai_message`` summary and no ``final_checkpoint_id``; the run event
    journal keeps the complete assistant response.
    """
    try:
        event_store = get_run_event_store(request)
    except HTTPException:
        return ""
    owner_id = _run_owner_scope(request) or record.user_id
    scope: dict[str, Any] = {} if owner_id is None else {"user_id": owner_id}
    before_seq: int | None = None
    while True:
        try:
            rows = await event_store.list_messages_by_run(
                record.thread_id,
                record.run_id,
                limit=_DURABLE_MESSAGE_PAGE_SIZE,
                before_seq=before_seq,
                **scope,
            )
        except Exception:
            logger.warning("Failed to read durable messages for A2A task %s", record.run_id, exc_info=True)
            return ""
        if not rows:
            return ""
        text = _extract_durable_final_text(rows)
        if text:
            return text
        first_row = rows[0] if isinstance(rows[0], dict) else {}
        first_seq = first_row.get("seq")
        if not isinstance(first_seq, int) or len(rows) < _DURABLE_MESSAGE_PAGE_SIZE:
            return ""
        if before_seq is not None and first_seq >= before_seq:
            return ""
        before_seq = first_seq


async def _resolve_task_content(request: Request, record: RunRecord) -> tuple[str, str | None]:
    """Return ``(final_ai_text, status_message)`` for a terminal run record.

    An active run returns no content. Reading the journal or the
    ``last_ai_message`` fallback for it races with completion: the shared
    record can flip to a terminal status while the read is in flight, and the
    caller would report a completed task built from the truncated summary.
    """
    if not is_terminal_run_status(record.status):
        return "", None
    result: Any = None
    if record.status in (RunStatus.success, RunStatus.waiting_for_input) and record.final_checkpoint_id and not record.ownership_lost:
        try:
            result = await read_wait_run_result(request, record)
        except Exception:
            logger.warning("Failed to read final checkpoint for A2A task %s", record.run_id, exc_info=True)

    final_text = _extract_final_ai_text(result)
    if not final_text:
        final_text = await _read_durable_final_text(request, record)
    if not final_text:
        final_text = strip_leading_think_blocks(record.last_ai_message or "")
    status_message: str | None = None
    if record.status == RunStatus.waiting_for_input:
        pending = None
        if isinstance(result, dict):
            pending = extract_unanswered_human_input_request(result.get("messages"))
        if pending is None and isinstance(record.human_input_request, dict):
            pending = record.human_input_request
        question = pending.get("question") if isinstance(pending, dict) else None
        status_message = question if isinstance(question, str) and question.strip() else "Additional input is required."
    elif record.status in (RunStatus.error, RunStatus.timeout):
        status_message = record.error or "Run failed."
    elif record.status == RunStatus.interrupted:
        status_message = "Run canceled."
    return final_text, status_message


def _stored_user_prompt(record: RunRecord) -> str | None:
    """Return the complete user prompt stored with the run's admitted input.

    ``first_human_message`` is a journal summary capped at 2,000 characters;
    the persisted run input keeps the original prompt so task history can
    restore it for older run records too.
    """
    kwargs = record.kwargs if isinstance(record.kwargs, dict) else {}
    run_input = kwargs.get("input")
    messages = run_input.get("messages") if isinstance(run_input, dict) else None
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict) or _message_type(message) not in {"human", "user"}:
            continue
        text = _content_text(message.get("content"))
        if text:
            return text
    return None


async def _task_response(
    request: Request,
    record: RunRecord,
    *,
    user_text: str | None = None,
    history_length: int | None = None,
) -> dict[str, Any]:
    status = record.status
    final_text, status_message = await _resolve_task_content(request, record)
    artifact_text = final_text if status == RunStatus.success else None
    if user_text is None:
        user_text = _stored_user_prompt(record)
    history = user_message_history(record, text=user_text, limit=history_length)
    return task_payload(
        record,
        artifact_text=artifact_text,
        status_message=status_message,
        history=history,
    )


# ---------------------------------------------------------------------------
# Task lookup / permissions
# ---------------------------------------------------------------------------


async def _check_thread_access(request: Request, thread_id: str, *, require_existing: bool = False) -> bool:
    user = getattr(getattr(request, "state", None), "user", None)
    thread_store = get_thread_store(request)
    if user is None:
        if not require_existing:
            return True
        return await thread_store.get(thread_id) is not None
    owner_user_id = get_trusted_internal_owner_user_id(request)
    allowed = await thread_store.check_access(thread_id, str(user.id), require_existing=require_existing)
    if not allowed and owner_user_id and getattr(user, "system_role", None) == INTERNAL_SYSTEM_ROLE:
        allowed = await thread_store.check_access(thread_id, owner_user_id, require_existing=require_existing)
    return allowed


async def _load_task_record(request: Request, task_id: str, *, require_existing_thread: bool = False) -> RunRecord:
    run_mgr = get_run_manager(request)
    record = await run_mgr.get(task_id, user_id=_run_owner_scope(request))
    if not isinstance(record, RunRecord):
        raise A2AError(A2A_TASK_NOT_FOUND, f"Task {task_id} not found")
    if not await _check_thread_access(request, record.thread_id, require_existing=require_existing_thread):
        # Do not reveal that another user's task exists.
        raise A2AError(A2A_TASK_NOT_FOUND, f"Task {task_id} not found")
    return record


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


async def _handle_send_message(request: Request, params: dict[str, Any], request_id: Any) -> JSONResponse:
    parsed = parse_send_message_params(params)
    record, _thread_id = await _admit_run(request, parsed, stream_modes=None)
    if parsed.blocking:
        record = await _wait_for_task(request, record)
    task = await _task_response(
        request,
        record,
        user_text=parsed.message.text,
        history_length=parsed.history_length,
    )
    return JSONResponse(content=jsonrpc_result(request_id, task))


async def _handle_get_task(request: Request, params: dict[str, Any], request_id: Any) -> JSONResponse:
    task_id = parse_task_id_params(params)
    history_length = parse_history_length(params)
    record = await _load_task_record(request, task_id)
    task = await _task_response(request, record, history_length=history_length)
    return JSONResponse(content=jsonrpc_result(request_id, task))


async def _handle_cancel_task(request: Request, params: dict[str, Any], request_id: Any) -> JSONResponse:
    task_id = parse_task_id_params(params)
    record = await _load_task_record(request, task_id, require_existing_thread=True)
    if is_terminal_run_status(record.status):
        if record.status == RunStatus.interrupted:
            task = await _task_response(request, record)
            return JSONResponse(content=jsonrpc_result(request_id, task))
        raise A2AError(A2A_TASK_NOT_CANCELABLE, f"Task {task_id} is not cancelable (state: {to_task_state(record.status)})")

    run_mgr = get_run_manager(request)
    outcome = await run_mgr.cancel_with_reason(task_id, action="interrupt")
    outcome_name = getattr(outcome, "value", str(outcome))
    if outcome_name in {"cancelled", "requested", "taken_over"}:
        record = await _refresh_record(request, record)
        task = await _task_response(request, record)
        return JSONResponse(content=jsonrpc_result(request_id, task))
    raise A2AError(A2A_TASK_NOT_CANCELABLE, f"Task {task_id} is not cancelable (outcome: {outcome_name})")


async def _stream_task_events(
    request: Request,
    record: RunRecord,
    *,
    request_id: Any,
    user_text: str | None,
    history_length: int | None,
):
    """Yield A2A JSON-RPC SSE frames for one task."""
    initial_task = await _task_response(request, record, user_text=user_text, history_length=history_length)
    yield _sse(jsonrpc_result(request_id, initial_task))
    # Decide from the snapshot already sent: the shared RunRecord may finish
    # while this generator is suspended at the yield above.
    if is_terminal_task_state(initial_task.get("status", {}).get("state")):
        return

    yield _sse(jsonrpc_result(request_id, status_update_event(record, final=False, state="working")))

    bridge = get_stream_bridge(request)
    artifact_id = f"{record.run_id}-{_A2A_ARTIFACT_NAME}"
    buffers: dict[str, str] = {}
    emitted_lengths: dict[str, int] = {}
    emitted_chunks: list[str] = []
    artifact_started = False
    final_record = record

    entries = None
    try:
        entries = bridge.subscribe(record.run_id)
        run_mgr = get_run_manager(request)
        stream_entry_seen = False
        expired_heartbeat_seen = False
        async for entry in entries:
            if await _client_disconnected(request):
                return
            if entry is END_SENTINEL:
                break
            if isinstance(entry, StreamGap):
                logger.warning("A2A stream for task %s fell behind the retained bridge buffer", record.run_id)
                break
            if entry is HEARTBEAT_SENTINEL:
                # Recheck once the subscription goes quiet: the owner can finish
                # and remove the stream before this subscriber reads anything,
                # even though its store-only snapshot still says running.
                completion_reason = await _orphan_recovery_observed_after_heartbeat(
                    record,
                    run_mgr,
                    bridge,
                    check_missing_stream=not stream_entry_seen,
                )
                if completion_reason in (_TERMINAL_STREAM_MISSING, _TERMINAL_STREAM_RECOVERED) or (completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED and expired_heartbeat_seen):
                    if completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED and not await _cleanup_expired_stream_producer(bridge, record.run_id):
                        expired_heartbeat_seen = False
                        continue
                    break
                expired_heartbeat_seen = completion_reason == _TERMINAL_STREAM_PRODUCER_EXPIRED
                continue
            stream_entry_seen = True
            expired_heartbeat_seen = False
            if getattr(entry, "event", None) != "messages":
                continue
            delta = _stream_text_delta(entry.data, buffers, emitted_lengths)
            if not delta:
                continue
            yield _sse(
                jsonrpc_result(
                    request_id,
                    artifact_update_event(
                        final_record,
                        text=delta,
                        artifact_id=artifact_id,
                        append=artifact_started,
                        last_chunk=False,
                    ),
                )
            )
            emitted_chunks.append(delta)
            artifact_started = True
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("A2A stream for task %s failed; falling back to durable state", record.run_id, exc_info=True)
    finally:
        aclose = getattr(entries, "aclose", None) if entries is not None else None
        if aclose is not None:
            await aclose()

    final_record = await _refresh_record(request, final_record)
    terminal = is_terminal_run_status(final_record.status)
    final_text, status_message = await _resolve_task_content(request, final_record)

    # Reconcile whatever was streamed with the durable final answer: fall back
    # when no chunks arrived, and replace the artifact when streamed text is
    # partial or came from intermediate multi-message output.
    if final_record.status == RunStatus.success and final_text != "".join(emitted_chunks):
        yield _sse(
            jsonrpc_result(
                request_id,
                artifact_update_event(
                    final_record,
                    text=final_text,
                    artifact_id=artifact_id,
                    append=False,
                    last_chunk=True,
                ),
            )
        )
    if terminal:
        yield _sse(jsonrpc_result(request_id, status_update_event(final_record, final=True, status_message=status_message)))
    else:
        yield _sse(jsonrpc_result(request_id, status_update_event(final_record, final=False, state="working")))


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _client_disconnected(request: Request) -> bool:
    is_disconnected = getattr(request, "is_disconnected", None)
    if not callable(is_disconnected):
        return False
    try:
        return bool(await is_disconnected())
    except Exception:
        return False


def _message_payload_type(payload: dict[str, Any]) -> str:
    raw = payload.get("type")
    if isinstance(raw, str) and raw and raw != "constructor":
        return raw
    kwargs = payload.get("kwargs")
    if isinstance(kwargs, dict):
        nested = kwargs.get("type")
        if isinstance(nested, str) and nested:
            return nested
    lc_path = payload.get("id")
    if isinstance(lc_path, list) and lc_path and isinstance(lc_path[-1], str):
        return lc_path[-1]
    return raw if isinstance(raw, str) else ""


def _merge_stream_text(existing: str, chunk: str) -> str:
    if not chunk:
        return existing
    if not existing:
        return chunk
    if len(chunk) > len(existing) and chunk.startswith(existing):
        return chunk
    return existing + chunk


def _stream_text_delta(
    data: Any,
    buffers: dict[str, str],
    emitted_lengths: dict[str, int],
) -> str:
    """Extract the next assistant text delta from one ``messages`` event."""
    payload: Any = data
    event_metadata: Any = None
    if isinstance(data, (list, tuple)):
        if data:
            payload = data[0]
        if len(data) > 1:
            event_metadata = data[1]
    if not isinstance(payload, dict):
        return ""
    payload_type = _message_payload_type(payload).strip().lower()
    if not payload_type.startswith(("ai", "assistant")):
        return ""
    text = _content_text(payload.get("content"))
    if not text and isinstance(payload.get("kwargs"), dict):
        text = _content_text(payload["kwargs"].get("content"))
    if not text:
        return ""
    message_id = payload.get("id")
    if not isinstance(message_id, str) or not message_id:
        message_id = event_metadata.get("id") if isinstance(event_metadata, dict) else None
    if not isinstance(message_id, str) or not message_id:
        message_id = "__default__"
    merged = _merge_stream_text(buffers.get(message_id, ""), text)
    buffers[message_id] = merged
    visible = leading_answer_prefix(merged)
    already = emitted_lengths.get(message_id, 0)
    if already >= len(visible):
        return ""
    delta = visible[already:]
    emitted_lengths[message_id] = len(visible)
    return delta


async def _handle_send_streaming_message(request: Request, params: dict[str, Any], request_id: Any) -> Response:
    parsed = parse_send_message_params(params)
    record, _thread_id = await _admit_run(request, parsed, stream_modes=["messages-tuple"])
    bridge = get_stream_bridge(request)
    if not is_terminal_run_status(record.status) and getattr(record, "store_only", False) and not getattr(bridge, "supports_cross_process", False):
        raise A2AError(A2A_SERVER_ERROR, f"Task {record.run_id} is not active on this worker and cannot be streamed")

    return StreamingResponse(
        _stream_task_events(
            request,
            record,
            request_id=request_id,
            user_text=parsed.message.text,
            history_length=parsed.history_length,
        ),
        media_type="text/event-stream",
        headers=sse_response_headers(),
    )


async def _handle_subscribe_to_task(request: Request, params: dict[str, Any], request_id: Any) -> Response:
    task_id = parse_task_id_params(params)
    record = await _load_task_record(request, task_id)
    bridge = get_stream_bridge(request)
    if not is_terminal_run_status(record.status) and getattr(record, "store_only", False) and not getattr(bridge, "supports_cross_process", False):
        raise A2AError(A2A_SERVER_ERROR, f"Task {task_id} is not active on this worker and cannot be streamed")

    return StreamingResponse(
        _stream_task_events(
            request,
            record,
            request_id=request_id,
            user_text=None,
            history_length=None,
        ),
        media_type="text/event-stream",
        headers=sse_response_headers(),
    )
