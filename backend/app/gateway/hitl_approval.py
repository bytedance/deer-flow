"""Server-side validation for HITL tool-approval resume and admission.

All checks live here (called from ``services.start_run``) so every entry point
— HTTP routes, extension host, internal launchers — shares one choke point.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.gateway.checkpoint_lineage import hitl_approval_payloads, is_hitl_approval_payload
from deerflow.approvals.protocol import ApprovalIdentity, LegacyRejection, approval_responses, combine_approval_payloads, legacy_rejection
from deerflow.runtime.checkpoint_classification import is_duration_only_checkpoint
from deerflow.runtime.checkpoint_history import recent_checkpoint_history

logger = logging.getLogger(__name__)


class ApprovalRequestIds(dict):
    """Identity map plus the validated LangGraph interrupt-ID resume map."""

    resume_map: dict | None = None
    resume_checkpoint_id: str | None = None
    resume_title: str | None = None


if TYPE_CHECKING:
    from deerflow.runtime.checkpoint_state import CheckpointStateRead
    from deerflow.runtime.runs.manager import ApprovalAnswerHandle


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _responses_of(command: Any) -> list[Any] | None:
    if not isinstance(command, Mapping):
        return None
    resume = command.get("resume")
    if not isinstance(resume, Mapping):
        return None
    responses = resume.get("responses")
    return responses if isinstance(responses, list) else None


def _all_reject(responses: list[Any] | None) -> bool:
    return bool(responses) and all(isinstance(r, Mapping) and r.get("option_id") == "reject" for r in responses)


async def has_any_pending_interrupt(accessor: Any, read_config: dict[str, Any]) -> bool:
    """Whether a recent checkpoint has an unconsumed interrupt write.
    Used for generic (non-hitl) resume admission where snapshot.next may be
    empty after a head-moving write. The newest resume/interrupt marker wins,
    so an answered pause cannot be resurrected by its older interrupt write.
    """
    async for checkpoint in _current_turn_checkpoints(accessor.checkpointer, read_config):
        writes = list(getattr(checkpoint, "pending_writes", ()) or ())
        if any(len(write) >= 2 and write[1] == "__resume__" for write in writes):
            return False
        if any(len(write) >= 2 and write[1] == "__interrupt__" for write in writes):
            return True
    return False


async def _selected_checkpoint_ancestry(checkpointer: Any, read_config: dict[str, Any], *, start_config: dict[str, Any] | None = None):
    """Yield one pinned lineage, newest first, without consulting latest head."""

    visited: set[tuple[Any, Any, Any]] = set()
    base_configurable = read_config.get("configurable", {})
    current = start_config if start_config is not None else read_config
    for _ in range(20):
        if not isinstance(current, Mapping):
            return
        current_configurable = current.get("configurable", {}) if isinstance(current, Mapping) else {}
        configurable = {
            **base_configurable,
            **(current_configurable if isinstance(current_configurable, Mapping) else {}),
        }
        current = {**current, "configurable": configurable}
        checkpoint_id = configurable.get("checkpoint_id")
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            return
        identity = (configurable.get("thread_id"), configurable.get("checkpoint_ns", ""), checkpoint_id)
        if identity in visited:
            return
        visited.add(identity)
        checkpoint = await checkpointer.aget_tuple(current)
        if checkpoint is None:
            return
        yield checkpoint
        current = getattr(checkpoint, "parent_config", None)


async def _current_turn_checkpoints(checkpointer: Any, read_config: dict[str, Any], *, start_config: dict[str, Any] | None = None):
    """Look through state updates, including the execution checkpoint they cover.

    A fresh input can supersede an earlier pause without writing __resume__.
    Inspect the newest execution checkpoint's own writes before stopping.
    """
    history = _selected_checkpoint_ancestry(checkpointer, read_config, start_config=start_config) if start_config is not None else recent_checkpoint_history(checkpointer, read_config)
    async for checkpoint in history:
        yield checkpoint
        if (getattr(checkpoint, "metadata", None) or {}).get("source") in ("loop", "input"):
            return


def _preserves_worker_approval(head: Any, parent: Any) -> bool:
    if head.pending_writes:
        return False
    if "writes" in head.metadata:
        writes = head.metadata["writes"]
        if not isinstance(writes, Mapping) or len(writes) != 1:
            return False
        if "runtime_interrupt_title" not in writes and "runtime_run_duration" not in writes:
            return False

    versions = head.checkpoint.get("channel_versions")
    previous = parent.checkpoint.get("channel_versions")
    if not isinstance(versions, dict) or not isinstance(previous, dict) or not previous:
        return False
    # History reads can cache durations or message attribution above a pause.
    # Even with an explicit marker, require an unchanged channel map.
    if is_duration_only_checkpoint(head, parent=parent):
        return versions == previous

    # Postgres drops writes. _ensure_interrupted_title fills an empty title
    # and advances only that channel on a copy of the pinned parent.
    title = (head.checkpoint.get("channel_values") or {}).get("title")
    return (
        isinstance(title, str)
        and bool(title)
        and not (parent.checkpoint.get("channel_values") or {}).get("title")
        and versions.get("title") is not None
        and versions["title"] != previous.get("title")
        and versions == {**previous, "title": versions["title"]}
    )


async def worker_approval_checkpoint(saver: Any, thread_id: str, checkpoint_id: str) -> Any:
    """Find the original worker pause through title and history updates."""
    head = await saver.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
    if head is None or not checkpoint_id:
        return None
    # A history read can append a cache update after the driver read state.
    # Accept only a verified path that still contains that exact checkpoint.
    return await _worker_pause_ancestor(saver, thread_id, head, required_id=checkpoint_id)


async def _worker_pause_ancestor(saver: Any, thread_id: str, head: Any, *, required_id: str | None = None) -> Any:
    """Follow only the asking run's pinned parents, never a chronological sibling."""
    from deerflow.persistence.coordination.workers import WORKER_CHECKPOINT_RUN

    scope = {"thread_id": thread_id, "checkpoint_ns": ""}
    run_id = head.metadata.get(WORKER_CHECKPOINT_RUN)
    seen = {head.checkpoint["id"]}
    while not any(len(write) >= 2 and write[1] in ("__resume__", "__interrupt__") for write in head.pending_writes or ()):
        if not run_id or head.metadata.get("source") != "update":
            return None
        parent = (head.parent_config or {}).get("configurable", {})
        parent_id = parent.get("checkpoint_id")
        if not parent_id or parent_id in seen or parent.get("thread_id") != thread_id or parent.get("checkpoint_ns", "") != "":
            return None
        seen.add(parent_id)
        previous = await saver.aget_tuple({"configurable": {**scope, "checkpoint_id": parent_id}})
        if previous is None or previous.checkpoint["id"] != parent_id or previous.metadata.get(WORKER_CHECKPOINT_RUN) != run_id:
            return None
        if not _preserves_worker_approval(head, previous):
            return None
        head = previous
    return head if required_id is None or required_id in seen else None


def _earlier_approval_replies(writes: list[Any], grouped: dict[str, list[Any]]) -> bool:
    from langgraph._internal._constants import NULL_TASK_ID

    # Consecutive questions in one node can share a LangGraph interrupt id.
    # LangGraph records a question's answer globally and in the interrupted
    # task's resume history. Only that history can corroborate a global answer.
    payloads = hitl_approval_payloads(grouped)
    if not payloads or len(payloads) != sum(len(items) for items in grouped.values()):
        return False
    try:
        expected = _approval_request_ids(combine_approval_payloads(payloads))
    except HTTPException:
        return False

    def question_answer(value):
        if isinstance(value, str):
            return bool(value)
        return isinstance(value, Mapping) and bool(value) and "responses" not in value and approval_responses(value) is None

    prior_answers = [value for write in writes if len(write) >= 3 and write[1] == "__resume__" and str(write[0]) in grouped and isinstance(write[2], (tuple, list)) for value in write[2] if question_answer(value)]
    for write in writes:
        # Postgres can keep the old control rows when the same task later
        # commits output. An interrupted task writes only interrupt/resume.
        if len(write) >= 2 and str(write[0]) in grouped and write[1] not in ("__interrupt__", "__resume__"):
            return False
        if len(write) < 2 or write[1] != "__resume__":
            continue
        # A missing or unidentifiable answer cannot prove a recoverable pause.
        values = write[2] if len(write) >= 3 else None
        if write[0] == NULL_TASK_ID and values in prior_answers:
            continue
        if not isinstance(values, (tuple, list)) or not values:
            return False
        for value in values:
            if str(write[0]) in grouped and question_answer(value):
                continue
            prior = approval_responses(value)
            if not prior:
                return False
            for item in prior:
                if not isinstance(item, Mapping):
                    return False
                call_id, request_id = item.get("tool_call_id"), item.get("request_id")
                if not isinstance(call_id, str) or not call_id or not isinstance(request_id, str) or not request_id or expected.get(call_id) == request_id:
                    return False
    return True


def _interrupts_from_writes(writes: Sequence[Any], *, worker: bool = False) -> dict[str, list[Any]] | None:
    """None means no marker. An empty mapping means the pause was consumed."""
    grouped: dict[str, list[Any]] = {}
    for write in writes:
        if len(write) >= 3 and write[1] == "__interrupt__":
            interrupts = write[2] if isinstance(write[2], (list, tuple)) else (write[2],)
            grouped.setdefault(str(write[0]), []).extend(interrupts)
    if any(len(write) >= 2 and write[1] == "__resume__" for write in writes):
        if not worker or not _earlier_approval_replies(writes, grouped):
            return {}
    return grouped or None


async def _pending_interrupts_from_checkpoint_history(checkpointer: Any, read_config: dict[str, Any], *, start_config: dict[str, Any] | None = None) -> dict[str, list[Any]]:
    """Read pending interrupts without materializing a graph state snapshot."""
    from deerflow.persistence.coordination.workers import WORKER_CHECKPOINT_RUN

    async for checkpoint in _current_turn_checkpoints(checkpointer, read_config, start_config=start_config):
        writes = list(getattr(checkpoint, "pending_writes", ()) or ())
        worker = bool((getattr(checkpoint, "metadata", None) or {}).get(WORKER_CHECKPOINT_RUN))
        if (pending := _interrupts_from_writes(writes, worker=worker)) is not None:
            return pending
    return {}


async def has_waiting_for_input_run(request: Any, thread_id: str) -> bool:
    """Whether any run in the thread is paused for input (any interrupt kind)."""
    from app.gateway.deps import get_run_store

    try:
        run_store = get_run_store(request)
    except (HTTPException, AttributeError) as exc:
        if isinstance(exc, AttributeError) or exc.status_code == 503:
            return False
        raise
    runs = await run_store.list_by_thread(thread_id, status="waiting_for_input", limit=1)
    return any(run.get("status") == "waiting_for_input" for run in runs)


async def mark_approval_answered(request: Any, thread_id: str, *, expected_request_ids: ApprovalIdentity | None = None) -> ApprovalAnswerHandle | None:
    """Mark the validated paused run as answered and return its recovery handle."""
    from app.gateway.deps import get_run_manager, get_run_store

    try:
        run_manager = get_run_manager(request)
    except (HTTPException, AttributeError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code != 503:
            raise
        # Lightweight compositions may provide only a store. Keep their
        # persistence on RunManager's retry and in-memory mutation path too.
        from deerflow.runtime import RunManager

        try:
            run_manager = RunManager(store=get_run_store(request))
        except (HTTPException, AttributeError) as store_exc:
            if isinstance(store_exc, AttributeError) or store_exc.status_code == 503:
                return None
            raise
    return await run_manager.mark_approval_answered(thread_id, expected_request_ids=expected_request_ids)


async def _interrupt_from_checkpoint_history(accessor: Any, read_config: dict[str, Any], payload: dict[str, Any], *, start_config: dict[str, Any] | None = None) -> tuple[str, Any] | None:
    """Recover the original LangGraph task identity after the head has moved."""
    if accessor is None:
        return None
    if getattr(accessor, "checkpointer", None) is None:
        return None
    async for checkpoint in _current_turn_checkpoints(accessor.checkpointer, read_config, start_config=start_config):
        writes = list(getattr(checkpoint, "pending_writes", ()) or ())
        if any(len(write) >= 2 and write[1] == "__resume__" for write in writes):
            return None
        for write in writes:
            if len(write) < 3 or write[1] != "__interrupt__":
                continue
            interrupts = write[2] if isinstance(write[2], (list, tuple)) else (write[2],)
            for pending_interrupt in interrupts:
                if getattr(pending_interrupt, "value", None) == payload:
                    return str(write[0]), pending_interrupt
    return None


def _is_current_loop(snapshot: Any, read_config: dict[str, Any] | None) -> bool:
    return bool(
        snapshot is not None
        and (getattr(snapshot, "metadata", None) or {}).get("source") == "loop"
        and (getattr(snapshot, "config", None) or {}).get("configurable", {}).get("checkpoint_id")
        and not (read_config or {}).get("configurable", {}).get("checkpoint_id")
    )


async def _loop_head_writes(checkpointer: Any, config: dict[str, Any]) -> Sequence[Any]:
    """Read only the snapshot's pinned checkpoint, including on sync-only savers."""
    read = getattr(checkpointer, "aget_tuple", None)
    if callable(read):
        try:
            checkpoint = await read(config)
            return getattr(checkpoint, "pending_writes", None) or ()
        except NotImplementedError:
            pass
    checkpoint = await asyncio.to_thread(checkpointer.get_tuple, config)
    return getattr(checkpoint, "pending_writes", None) or ()


async def find_pending_interrupts(
    request: Any,
    thread_id: str,
    *,
    accessor: Any = None,
    read_config: dict[str, Any] | None = None,
    snapshot: Any = None,
    state_read: CheckpointStateRead | None = None,
    for_resume: bool = False,
) -> dict[str, list[Any]]:
    """Find pending interrupts from an existing snapshot or raw checkpoints.

    The live snapshot catches a pause before the worker has finalized the run;
    raw pending writes cover head-moving writes and restricted mutation graphs;
    the durable run record remains the final fallback.
    """
    from langgraph.types import Interrupt

    from app.gateway.checkpoint_lineage import task_interrupts_by_id
    from app.gateway.deps import get_checkpointer, get_run_store
    from deerflow.persistence.coordination.workers import WORKER_CHECKPOINT_RUN

    if state_read is not None:
        snapshot = state_read.snapshot
    if state_read is None and snapshot is None and accessor is not None and read_config is not None:
        snapshot = await accessor.aget(read_config)
    if snapshot is not None:
        grouped = task_interrupts_by_id(snapshot)
        if grouped:
            return grouped
    if state_read is not None and state_read.pending_writes_known:
        grouped = {task_id: list(status.pending_interrupts) for task_id, status in state_read.task_statuses.items() if getattr(status, "pending_interrupts", ())}
        if grouped:
            return grouped

    if state_read is not None and any(isinstance(write, (list, tuple)) and len(write) >= 2 and write[1] == "__resume__" for write in state_read.pending_writes):
        # The selected checkpoint already consumed its pause. Do not resurrect
        # that question from an ancestor or a durable-run reconstruction.
        return {}

    try:
        run_store = get_run_store(request)
    except (HTTPException, AttributeError) as exc:
        if not isinstance(exc, AttributeError) and exc.status_code != 503:
            raise
        runs = []
    else:
        runs = await run_store.list_by_thread(thread_id, status="waiting_for_input", limit=10)
    checkpointer = getattr(accessor, "checkpointer", None)
    # A retired v1 task can disappear from the snapshot before its interrupt
    # is consumed. After the run row is answered, check only this loop head
    # for both polling and resume. A fresh input may have superseded an
    # older interrupt without ever writing a __resume__ marker for it.
    if _is_current_loop(snapshot, read_config) and (state_read is None or state_read.pending_writes_known) and not any(run.get("status") == "waiting_for_input" for run in runs):
        pending_writes = state_read.pending_writes if state_read is not None else None
        if pending_writes is None:
            messages = (getattr(snapshot, "values", None) or {}).get("messages") or []
            if checkpointer is None or (not for_resume and (not messages or not getattr(messages[-1], "tool_calls", None))):
                return {}
            pending_writes = await _loop_head_writes(checkpointer, snapshot.config)
        grouped = _interrupts_from_writes(pending_writes) or {}
        return grouped if for_resume or _legacy_pause(grouped, hitl_approval_payloads(grouped)) else {}

    empty_read = state_read is not None and state_read.head_classification == "empty"
    selected_parent = getattr(snapshot, "parent_config", None) if state_read is not None else None
    allow_checkpoint_history = not empty_read and (state_read is None or state_read.pending_writes_known) and (state_read is None or isinstance(selected_parent, dict))
    checkpointer = getattr(accessor, "checkpointer", None) if allow_checkpoint_history else None
    if checkpointer is None and allow_checkpoint_history:
        try:
            checkpointer = get_checkpointer(request)
        except (HTTPException, AttributeError) as exc:
            if not isinstance(exc, AttributeError) and exc.status_code != 503:
                raise
    if checkpointer is not None:
        # A worker pause may be older than the recent history window. Read
        # from the selected snapshot, even if the live head has since moved.
        metadata = getattr(snapshot, "metadata", None) or {}
        selected = (getattr(snapshot, "config", None) or {}).get("configurable", {})
        checkpoint_id = selected.get("checkpoint_id")
        if metadata.get(WORKER_CHECKPOINT_RUN) and metadata.get("source") == "update" and checkpoint_id and not selected.get("checkpoint_ns"):
            head = await checkpointer.aget_tuple({"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}})
            if head is not None and head.checkpoint["id"] == checkpoint_id:
                pause = await _worker_pause_ancestor(checkpointer, thread_id, head)
                if pause is not None:
                    return _interrupts_from_writes(list(pause.pending_writes or ()), worker=True) or {}

        grouped = await _pending_interrupts_from_checkpoint_history(
            checkpointer,
            read_config or {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            start_config=selected_parent,
        )
        if grouped:
            return grouped

    for run in runs:
        if run.get("status") != "waiting_for_input":
            continue
        payload = (run.get("metadata") or {}).get("hitl_approval")
        if payload:
            recovered = await _interrupt_from_checkpoint_history(accessor, read_config, payload, start_config=selected_parent) if read_config is not None and allow_checkpoint_history else None
            if recovered is not None:
                task_id, pending_interrupt = recovered
                return {task_id: [pending_interrupt]}
            task_id = run.get("run_id") or "approval"
            return {task_id: [Interrupt(value=payload, id=payload.get("request_id", task_id))]}
    return {}


def _approval_request_ids(payload: dict[str, Any]) -> dict[str, str]:
    """Extract and validate the action identity binding for one HITL pause."""
    expected_ids = payload.get("pending_tool_call_ids")
    if not isinstance(expected_ids, list) or any(not isinstance(call_id, str) for call_id in expected_ids) or len(set(expected_ids)) != len(expected_ids):
        raise _error(422, "invalid_approval_response", "pending approval has invalid tool_call_ids")
    expected_set = set(expected_ids)
    actions = payload.get("actions")
    if not isinstance(actions, list):
        raise _error(422, "invalid_approval_response", "pending approval has invalid actions")
    expected_request_ids: dict[str, str] = {}
    for action in actions:
        if not isinstance(action, Mapping):
            raise _error(422, "invalid_approval_response", "pending approval has invalid actions")
        call_id = action.get("tool_call_id")
        request_id = action.get("request_id")
        if not isinstance(call_id, str) or call_id not in expected_set or call_id in expected_request_ids or not isinstance(request_id, str) or not request_id:
            raise _error(422, "invalid_approval_response", "pending approval has invalid actions")
        expected_request_ids[call_id] = request_id
    if set(expected_request_ids) != expected_set:
        raise _error(422, "invalid_approval_response", "pending approval has invalid actions")
    return expected_request_ids


def _legacy_pause(pending: dict[str, list[Any]], payloads: list[dict[str, Any]]) -> LegacyRejection | None:
    # A v1 pause was a single interrupt. Never merge parallel decisions for recovery.
    if len(payloads) == 1 and sum(map(len, pending.values())) == 1:
        return legacy_rejection(payloads[0])
    return None


def matches_unconsumed_approval(checkpoint: Any, command: Any, interrupt_id: str | None) -> bool:
    """A failed node can leave both the old interrupt and its resume on the same checkpoint."""
    return bool(_matching_approval_actions(checkpoint, _responses_of(command), interrupt_id))


async def recovered_worker_approval_actions(saver: Any, thread_id: str, checkpoint_id: str, resume: Any) -> list[Mapping[str, Any]]:
    """Recheck the selected pause under the worker's checkpoint lock before graph entry."""
    checkpoint = await worker_approval_checkpoint(saver, thread_id, checkpoint_id)
    if checkpoint is None or checkpoint.checkpoint["id"] != checkpoint_id:
        return []
    responses = approval_responses(resume)
    return _matching_approval_actions(checkpoint, responses, None) if _all_reject(responses) else []


def _matching_approval_actions(checkpoint: Any, responses: list[Any] | None, interrupt_id: str | None) -> list[Mapping[str, Any]]:
    if not responses:
        return []
    pending = _interrupts_from_writes(list(checkpoint.pending_writes or ()), worker=True)
    if not pending:
        return []
    approvals = [item for items in pending.values() for item in items if is_hitl_approval_payload(item.value)]
    if not approvals:
        return []
    payload = combine_approval_payloads([item.value for item in approvals])
    try:
        expected = _approval_request_ids(payload)
    except HTTPException:
        return []
    if interrupt_id is not None and interrupt_id not in expected.values() and not any(interrupt_id in (item.id, item.value.get("request_id")) for item in approvals):
        return []
    answered = {item["tool_call_id"]: item.get("request_id") for item in responses if isinstance(item, Mapping) and isinstance(item.get("tool_call_id"), str)}
    return payload["actions"] if len(responses) == len(expected) and answered == expected else []


async def current_approval_request_ids(
    request: Any,
    thread_id: str,
    *,
    accessor: Any,
    read_config: dict[str, Any],
) -> ApprovalIdentity | None:
    """Read the current live pause's identity for checkpoint-only recovery."""
    pending = await find_pending_interrupts(request, thread_id, accessor=accessor, read_config=read_config, for_resume=True)
    payloads = hitl_approval_payloads(pending)
    if not payloads:
        return None
    return _legacy_pause(pending, payloads) or _approval_request_ids(combine_approval_payloads(payloads))


async def validate_resume_request(*, request: Any, thread_id: str, accessor: Any, read_config: dict[str, Any], enabled: bool, body: Any, worker: bool = False) -> ApprovalIdentity | None:
    """Validate a command.resume against the current pause, or raise 409/422.

    Static breakpoints (next non-empty, no approval payload) pass through
    unchanged. All-reject remains the escape hatch for the validated pause when
    the feature is disabled or the payload was lost; attachment later verifies
    that checkpoint-only recovery still targets that same pause.
    """
    snapshot = await accessor.aget(read_config)
    responses = _responses_of(getattr(body, "command", None))
    all_reject = _all_reject(responses)
    pending = await find_pending_interrupts(request, thread_id, accessor=accessor, read_config=read_config, snapshot=snapshot, for_resume=True)
    payloads = hitl_approval_payloads(pending)
    has_waiting_run = await has_waiting_for_input_run(request, thread_id)
    has_pending_interrupt = not pending and not _is_current_loop(snapshot, read_config) and await has_any_pending_interrupt(accessor, read_config)
    head_checkpoint_id = (getattr(snapshot, "config", None) or {}).get("configurable", {}).get("checkpoint_id")
    if not pending and not has_waiting_run and not (getattr(snapshot, "next", None) or ()) and not has_pending_interrupt:
        raise _error(409, "no_pending_approval", "No resumable pause exists for this thread")

    if not payloads:
        return None

    if responses is None:
        raise _error(422, "invalid_approval_response", "resume must carry a 'responses' list for hitl_approval")
    if legacy := _legacy_pause(pending, payloads):
        actions = payloads[0]["actions"]
        if not all_reject or len(responses) != len(actions):
            raise _error(422, "invalid_approval_response", "Reject every legacy action in its original order")
        for reply, action in zip(responses, actions, strict=True):
            if "tool_call_id" not in reply or reply["tool_call_id"] != action["tool_call_id"] or reply.get("request_id") != action["request_id"]:
                raise _error(422, "invalid_approval_response", "Response does not match the pending legacy action")
        # LangGraph also promotes extra top-level config keys into configurable.
        config = getattr(body, "config", None) or {}
        selectors = ("checkpoint_id", "checkpoint_ns", "checkpoint_map")
        pinned = any(section.get(key) for section in (config, config.get("configurable") or {}) for key in selectors)
        if pinned or getattr(body, "checkpoint_id", None) or getattr(body, "checkpoint", None):
            raise _error(422, "checkpoint_not_head", "Legacy recovery must use the current thread head")
        return legacy

    expected_request_ids = ApprovalRequestIds(_approval_request_ids(combine_approval_payloads(payloads)))
    action_by_request = {action["request_id"]: action for payload in payloads for action in payload["actions"]}
    expected_ids = list(expected_request_ids)
    expected_set = set(expected_ids)
    if len(responses) != len(expected_ids):
        raise _error(422, "invalid_approval_response", f"expected {len(expected_ids)} responses, got {len(responses)}")
    seen_ids: set[str] = set()
    for response in responses:
        if not isinstance(response, Mapping):
            raise _error(422, "invalid_approval_response", "each response must be an object")
        response_id = response.get("tool_call_id")
        if not isinstance(response_id, str) or response_id not in expected_set:
            raise _error(422, "invalid_approval_response", "unknown tool_call_id")
        if response.get("request_id") != expected_request_ids[response_id]:
            raise _error(422, "invalid_approval_response", "stale or mismatched request_id")
        if response_id in seen_ids:
            raise _error(422, "invalid_approval_response", "duplicate tool_call_id")
        seen_ids.add(response_id)
        action = action_by_request[response["request_id"]]
        supported = ("approve", "reject", "edit", "approve_thread") if all(payload.get("version") == 2 for payload in payloads) else ("approve", "reject")
        if response.get("option_id") not in supported:
            raise _error(422, "invalid_approval_response", f"unsupported option_id; expected one of {', '.join(repr(option) for option in supported)}")
        if response.get("option_id") == "approve_thread" and not action.get("grant_allowed"):
            raise _error(422, "invalid_approval_response", "This operation does not permit a thread grant")
        if response.get("option_id") == "edit":
            from jsonschema import Draft202012Validator

            from deerflow.approvals.policy import canonical_json

            args, schema = response.get("args"), action.get("args_schema")
            try:
                limit = min(payload.get("max_payload_bytes", 512 * 1024) for payload in payloads)
                if not isinstance(args, dict) or not isinstance(schema, dict) or len(canonical_json(args).encode()) > limit:
                    raise ValueError("Invalid arguments")
                Draft202012Validator(schema).validate(args)
                if isinstance(schema.get("properties"), dict) and set(args) - set(schema["properties"]):
                    raise ValueError("Unknown or injected arguments")
            except Exception as exc:
                raise _error(422, "invalid_approval_arguments", "Edited arguments do not match the tool schema") from exc

    if all(payload.get("version") == 2 for payload in payloads):
        expected_request_ids.resume_map = {
            item.id: {"responses": [response for response in responses if response["request_id"] in {action["request_id"] for action in item.value["actions"]}]}
            for interrupts in pending.values()
            for item in interrupts
            if isinstance(getattr(item, "value", None), dict) and item.value.get("kind") == "hitl_approval"
        }

    if all_reject:
        # Pin the original task for execution and journal adoption, even at
        # the head. Its earlier replies can mask the current interrupt.
        if worker and not has_waiting_run:
            checkpoint = await worker_approval_checkpoint(accessor.checkpointer, thread_id, head_checkpoint_id)
            if checkpoint is None or not matches_unconsumed_approval(checkpoint, body.command, None):
                raise _error(409, "no_pending_approval", "Worker pause changed")
            expected_request_ids.resume_checkpoint_id = checkpoint.checkpoint["id"]
            title = (getattr(snapshot, "values", None) or {}).get("title")
            if isinstance(title, str) and title and not checkpoint.checkpoint["channel_values"].get("title"):
                expected_request_ids.resume_title = title
        return expected_request_ids

    if not enabled:
        raise _error(409, "hitl_approval_disabled", "hitl_approval is currently disabled; resume with all-reject to clear the pause")

    if worker and not has_waiting_run:
        # Reject before creating a worker execution. Only an all-reject reply
        # can be attached without the original waiting run in services.py.
        raise _error(409, "no_pending_approval", "Only rejection can clear a checkpoint-only approval")

    requested_checkpoint_id = getattr(body, "checkpoint_id", None)
    body_checkpoint = getattr(body, "checkpoint", None)
    if requested_checkpoint_id is None and isinstance(body_checkpoint, Mapping):
        requested_checkpoint_id = body_checkpoint.get("checkpoint_id")
    if requested_checkpoint_id and head_checkpoint_id and str(requested_checkpoint_id) != str(head_checkpoint_id):
        raise _error(422, "checkpoint_not_head", "A resume must target the current head checkpoint, never an older pause checkpoint")
    return expected_request_ids


async def reject_new_run_when_approval_pending(
    request: Any,
    thread_id: str,
    *,
    accessor: Any = None,
    read_config: dict[str, Any] | None = None,
) -> None:
    """Reject a brand-new (non-resume) run while an approval is pending.

    Without this guard a fresh input silently discards the pending approval
    (measured behavior of LangGraph). Internal launchers catch this specific
    error code to implement skip-and-retry semantics.
    """
    pending = await find_pending_interrupts(request, thread_id, accessor=accessor, read_config=read_config)
    if hitl_approval_payloads(pending):
        raise _error(409, "approval_pending", "Thread has a pending tool approval; resume or reject it before starting a new run")
