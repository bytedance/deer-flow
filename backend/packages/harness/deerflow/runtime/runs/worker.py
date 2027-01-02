"""Background agent execution.

Runs an agent graph inside an ``asyncio.Task``, publishing events to
a :class:`StreamBridge` as they are produced.

Uses ``graph.astream(stream_mode=[...])`` which gives correct full-state
snapshots for ``values`` mode, proper ``{node: writes}`` for ``updates``,
and ``(chunk, metadata)`` tuples for ``messages`` mode.

Note: ``events`` mode is rejected by the gateway — it requires
``graph.astream_events()`` which cannot simultaneously produce ``values``
snapshots.  The JS open-source LangGraph API server works around this via
internal checkpoint callbacks that are not exposed in the Python public API.
"""

from __future__ import annotations

import asyncio
import copy
import gc
import inspect
import logging
import math
import os
import sys
import threading
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import Context
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final, Literal, cast
from uuid import uuid4

from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage, convert_to_messages
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.errors import GraphRecursionError
from langgraph.types import Command, Overwrite, StateSnapshot

from deerflow.agents.goal_state import GoalEvaluation, GoalState
from deerflow.agents.interaction_policy import RunInteractionPolicy, resolve_run_interaction_policy
from deerflow.agents.middlewares.input_sanitization_middleware import neutralize_untrusted_tags
from deerflow.capabilities.thread_scope import CHECKPOINT_SCOPE_METADATA_KEY, THREAD_SCOPE_CONTEXT_KEY, ThreadCapabilityScope
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.config.database_config import CheckpointChannelMode
from deerflow.constants import CONVERSATION_READER_CONTEXT_KEY, DELIVERY_PRESENTATION_TOOL_NAMES, RECURSION_LIMIT_EXPLICIT_CONFIG_KEY, TOOL_RESULTS_DIRNAME
from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_RUNTIME_KEY, execution_scope
from deerflow.mcp_scope import (
    THREAD_INCARNATION_CONTEXT_KEY,
    THREAD_INCARNATION_METADATA_GUARD_KEY,
)
from deerflow.runtime.checkpoint_mode import (
    aensure_checkpoint_mode_compatible,
    inject_checkpoint_mode,
)
from deerflow.runtime.checkpoint_state import (
    CheckpointStateAccessor,
    build_state_mutation_graph,
    graph_reducer_channels,
    graph_state_schema,
    graph_writable_channels,
)
from deerflow.runtime.context_keys import (
    AGENT_AUTH_CONTEXT_KEY,
    CHECKPOINT_AGENT_NAME_METADATA_KEY,
    CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY,
    DEFAULT_AGENT_NAME_METADATA_VALUE,
    LEAD_TURN_BUDGET_CONTEXT_KEY,
    MCP_BROWSER_USER_CONTEXT_KEY,
    PROJECT_CONTEXT_KEY,
    checkpoint_agent_binding_metadata,
)
from deerflow.runtime.events.message_identity import attach_message_seq, message_identity
from deerflow.runtime.events.producer import current_producer, publisher_scope, run_producer_context
from deerflow.runtime.events.store.base import RunEventStoreNotCommittedError
from deerflow.runtime.goal import (
    DEFAULT_MAX_GOAL_CONTINUATIONS,
    DEFAULT_MAX_NO_PROGRESS_CONTINUATIONS,
    GoalEvaluationFormatError,
    GoalWriteConflict,
    _call_checkpointer_method,
    _is_visible_message,
    _message_type,
    _visible_message_text,
    attach_goal_evaluation,
    build_goal_outcome,
    build_goal_state,
    compute_no_progress_count,
    create_goal_evaluator_model,
    evaluate_goal_completion,
    goal_thread_lock,
    latest_visible_assistant_message_id,
    latest_visible_assistant_signature,
    make_goal_continuation_message,
    read_thread_goal,
    should_continue_goal,
    visible_conversation_signature,
    wake_goal_after_external_wait,
    write_thread_goal,
)
from deerflow.runtime.goal_progress import observe_goal_operations, starts_goal_turn
from deerflow.runtime.keyed_lock import AsyncKeyedLockTable
from deerflow.runtime.run_origin import origin_kind_of
from deerflow.runtime.runs.schemas import GOAL_RUN_HARD_STOP_REASONS
from deerflow.runtime.runs.stream_cleanup import close_agent_stream
from deerflow.runtime.serialization import serialize
from deerflow.runtime.stream_bridge import StreamBridge
from deerflow.runtime.stream_modes import normalize_stream_modes, to_langgraph_stream_modes
from deerflow.runtime.user_context import get_current_user, get_effective_user_id, resolve_runtime_user_id
from deerflow.runtime.visible_conversation import project_visible_message
from deerflow.sandbox.lease import SANDBOX_SERVER_OWNED_CONTEXT_KEYS, register_sandbox_prewarm_cleanup
from deerflow.scheduler.runtime import SCHEDULER_CAPABILITY_CONTEXT_KEY, SchedulerRunCapability
from deerflow.trace_context import DEERFLOW_TRACE_METADATA_KEY, ensure_trace_id
from deerflow.tracing import inject_langfuse_metadata
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.llm_text import extract_response_text, strip_think_blocks_outside_json_strings
from deerflow.utils.messages import message_to_text
from deerflow.workspace_changes import capture_workspace_snapshot, get_changed_output_paths, record_workspace_changes
from deerflow.workspace_changes.types import WorkspaceSnapshot

from .inputs import GRAPH_INVOCATION_KEY as _GRAPH_INVOCATION_KEY
from .manager import ConflictError, RunManager, RunRecord, RunStartOutcome
from .naming import resolve_root_run_name
from .schemas import GOAL_RUN_HARD_STOP_REASONS as _GOAL_RUN_HARD_STOP_REASONS
from .schemas import RunStatus, ThreadOperationKind
from .store.base import canonical_run_created_at

if TYPE_CHECKING:
    from deerflow.runtime.journal import RunJournal


logger = logging.getLogger(__name__)
_THREAD_INCARNATION_UNSET = object()
_MISSING_BRIDGE_METHOD = object()
_FINALIZING_CLEAR_MAX_FAILURES = 3


def _declared_bridge_method(bridge: Any, name: str) -> Any | None:
    """Return a real bridge method without triggering dynamic mock attributes."""
    if inspect.getattr_static(bridge, name, _MISSING_BRIDGE_METHOD) is _MISSING_BRIDGE_METHOD:
        return None
    method = getattr(bridge, name, None)
    return method if callable(method) else None


def _log_cancelled_stream_close_failure(
    exc: asyncio.CancelledError,
    *,
    run_id: str,
    abort_requested: bool,
) -> None:
    close_failure = exc.__cause__
    if not isinstance(close_failure, Exception):
        return
    log = logger.warning if abort_requested else logger.debug
    message = "Could not close aborted agent stream for run %s" if abort_requested else "Could not close agent stream for run %s"
    log(
        message,
        run_id,
        exc_info=(type(close_failure), close_failure, close_failure.__traceback__),
    )


_checkpoint_locks = AsyncKeyedLockTable[str]()

# Completed LangGraph runs can leave callback Contexts and AsyncPregelLoop
# instances in unreachable reference cycles. They are collectable, but a busy
# Gateway may promote those cycles into older GC generations faster than the
# automatic collector revisits them, producing a rising post-GC heap floor.
# Coalesce terminal full collections so the cycles have a bounded lifetime
# without paying for a stop-the-world collection on every run.
_TERMINAL_CYCLE_COLLECTION_INTERVAL_SECONDS = 10.0
_TERMINAL_CYCLE_COLLECTION_INFO_THRESHOLD_SECONDS = 0.1
_terminal_cycle_collection_guard = threading.Lock()
_terminal_cycle_collection_last_at = time.monotonic()
_terminal_cycle_collection_scheduled_loops: weakref.WeakSet[asyncio.AbstractEventLoop] = weakref.WeakSet()


def _create_contextless_task(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """Schedule terminal housekeeping without retaining the run's ContextVars."""
    return asyncio.create_task(coro, context=Context())


def _schedule_terminal_cycle_collection() -> None:
    """Coalesce full cyclic-GC passes after completed LangGraph runs."""
    loop = asyncio.get_running_loop()
    with _terminal_cycle_collection_guard:
        if loop in _terminal_cycle_collection_scheduled_loops:
            return
        elapsed = time.monotonic() - _terminal_cycle_collection_last_at
        delay = max(0.0, _TERMINAL_CYCLE_COLLECTION_INTERVAL_SECONDS - elapsed)
        _terminal_cycle_collection_scheduled_loops.add(loop)

    async def _collect() -> None:
        global _terminal_cycle_collection_last_at

        try:
            with _terminal_cycle_collection_guard:
                now = time.monotonic()
                if now - _terminal_cycle_collection_last_at < _TERMINAL_CYCLE_COLLECTION_INTERVAL_SECONDS:
                    return
                _terminal_cycle_collection_last_at = now

            started_at = time.perf_counter()
            # Do not run a heap walk synchronously from the event-loop timer.
            # CPython's collector can still contend for the GIL, so surface slow
            # passes below rather than claiming this removes every pause.
            collected = await loop.run_in_executor(None, gc.collect)
            duration = time.perf_counter() - started_at
            if duration >= _TERMINAL_CYCLE_COLLECTION_INFO_THRESHOLD_SECONDS:
                logger.info(
                    "Terminal cyclic GC collected %d object(s) in %.3f seconds",
                    collected,
                    duration,
                )
            else:
                logger.debug(
                    "Terminal cyclic GC collected %d object(s) in %.3f seconds",
                    collected,
                    duration,
                )
        finally:
            with _terminal_cycle_collection_guard:
                _terminal_cycle_collection_scheduled_loops.discard(loop)

    def _start_collection() -> None:
        _create_contextless_task(_collect())

    # A blank Context prevents the timer itself from retaining the completed
    # run. The loop owns the TimerHandle; the WeakSet never keeps a test or
    # short-lived embedded-client event loop alive.
    loop.call_later(delay, _start_collection, context=Context())


def _remove_callback(config: dict[str, Any], handler: Any) -> None:
    callbacks = config.get("callbacks")
    if isinstance(callbacks, list):
        callbacks[:] = [callback for callback in callbacks if callback is not handler]
        return
    remove_handler = getattr(callbacks, "remove_handler", None)
    if callable(remove_handler):
        try:
            remove_handler(handler)
        except Exception:
            logger.debug("could not detach terminal callback", exc_info=True)


def _release_run_scoped_references(
    configs: list[dict[str, Any]],
    runtime_context: dict[str, Any] | None,
    journal: Any | None,
) -> None:
    """Remove worker-owned graph references once durable finalization is done."""
    internal_context_keys = {
        "__run_journal",
        "__run_input_control",
        "__tool_approval_runtime",
        CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY,
        CONVERSATION_READER_CONTEXT_KEY,
        SCHEDULER_CAPABILITY_CONTEXT_KEY,
        AGENT_RUNS_CONTEXT_KEY,
    }
    try:
        from deerflow.extensions import EXTENSION_SNAPSHOT_CONTEXT_KEY

        internal_context_keys.add(EXTENSION_SNAPSHOT_CONTEXT_KEY)
    except Exception:
        pass
    try:
        from deerflow_extension_api import EXTENSION_TASK_STORE_KEY

        internal_context_keys.add(EXTENSION_TASK_STORE_KEY)
    except Exception:
        pass

    seen_configs: set[int] = set()
    handlers = [journal] if journal is not None else []
    for runnable_config in configs:
        if not isinstance(runnable_config, dict) or id(runnable_config) in seen_configs:
            continue
        seen_configs.add(id(runnable_config))
        configurable = runnable_config.get("configurable")
        if isinstance(configurable, dict):
            configurable.pop("__pregel_runtime", None)
            configurable.pop(CONVERSATION_READER_CONTEXT_KEY, None)
            configurable.pop(SCHEDULER_CAPABILITY_CONTEXT_KEY, None)
            configurable.pop(AGENT_RUNS_CONTEXT_KEY, None)
        context = runnable_config.get("context")
        if isinstance(context, dict):
            for key in internal_context_keys:
                context.pop(key, None)
        for handler in handlers:
            _remove_callback(runnable_config, handler)

    if isinstance(runtime_context, dict):
        for key in internal_context_keys:
            runtime_context.pop(key, None)


def _checkpoint_thread_lock(thread_id: str) -> AbstractAsyncContextManager[None]:
    """Serialize checkpoint mutations for one thread without blocking goal commands."""
    return _checkpoint_locks.hold(thread_id)


_DELIVERY_RECEIPT_RETRY_DELAYS_SECONDS = (0.1, 0.5)
_EXTENSION_TASK_NOTIFY_TIMEOUT_SECONDS = 3.0


def _project_background_tasks(task_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the bounded model-state projection without trusting display names."""
    return [
        {
            "task_id": row["id"],
            "task_name": neutralize_untrusted_tags(str(row["task_name"])),
            "status": row["status"],
            "updated_at": row["updated_at"],
        }
        for row in task_rows
    ]


async def _persist_delivery_receipt(
    event_store: Any,
    *,
    thread_id: str,
    run_id: str,
    content: dict[str, Any],
) -> bool:
    """Persist a terminal receipt with short bounded retries.

    The owning worker still knows the real terminal outcome and renews its
    lease while this coroutine runs. Retrying here handles transient event
    store failures without handing a successful run to orphan recovery, which
    cannot reconstruct either the terminal status or the detailed receipt.
    """
    attempts = len(_DELIVERY_RECEIPT_RETRY_DELAYS_SECONDS) + 1
    for attempt in range(attempts):
        try:
            with publisher_scope("run.delivery"):
                await event_store.put_if_absent(
                    thread_id=thread_id,
                    run_id=run_id,
                    event_type="run.delivery",
                    category="outputs",
                    content=content,
                )
            return True
        except Exception:
            if attempt == attempts - 1:
                logger.warning(
                    "Failed to persist delivery receipt for run %s after %d attempts; applying terminal delivery semantics without a receipt",
                    run_id,
                    attempts,
                    exc_info=True,
                )
                return False
            delay = _DELIVERY_RECEIPT_RETRY_DELAYS_SECONDS[attempt]
            logger.warning(
                "Failed to persist delivery receipt for run %s (attempt %d/%d); retrying in %.1fs",
                run_id,
                attempt + 1,
                attempts,
                delay,
                exc_info=True,
            )
            await asyncio.sleep(delay)

    return False  # pragma: no cover - loop always returns


_DELIVERY_INCOMPLETE_ERROR = "Artifact delivery incomplete: no produced output artifact was presented"
_DELIVERY_RECEIPT_FAILED_ERROR = "Artifact delivery verification failed: terminal delivery receipt could not be persisted"
_SCHEDULED_GOAL_CLEANUP_FAILED_ERROR = "Scheduled goal cleanup failed"
_RECURSION_CAPPED_STOP_REASON = "recursion_capped"
# Stream error frames and the /wait error envelope share one name for a run that
# ends in error without an exception; the Gateway spells it the same way.
_RUN_ERROR_NAME = "RunError"
_RECURSION_CAPPED_LISTED_OUTPUTS = 5


async def _graph_stream_events(stream: AsyncIterator[Any], accessor: CheckpointStateAccessor, thread_id: str, invocation_id: str, journal: RunJournal | None = None) -> AsyncIterator[Any]:
    """Accept a step-boundary completion only with this invocation's idle root checkpoint."""
    try:
        async for event in stream:
            yield event
    except GraphRecursionError as error:
        completed = None
        try:
            if accessor.checkpointer is not None:
                snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
                if (
                    isinstance(snapshot, StateSnapshot)
                    and snapshot.metadata
                    and snapshot.metadata.get("source") == "loop"
                    and snapshot.metadata.get(_GRAPH_INVOCATION_KEY) == invocation_id
                    and not snapshot.next
                    and not snapshot.tasks
                    and not snapshot.interrupts
                ):
                    completed = snapshot
        except Exception:
            logger.debug("Could not verify the checkpoint at the graph step limit", exc_info=True)
        finally:
            if journal is not None:
                try:
                    journal.record_step_limit_outcome(error, completed)
                except Exception:
                    logger.warning("Could not journal the graph step-limit outcome", exc_info=True)
        if completed is None:
            raise


def _recursion_capped_message(recursion_limit: object, delivery_content: dict[str, Any] | None) -> str:
    """Say a run hit its step budget, listing outputs it created but never presented.

    LangGraph's own text points at a config key and a troubleshooting URL; users
    see it as an unexplained failure and assume the files they waited for are lost.
    """
    limit = f" (recursion_limit={recursion_limit})" if isinstance(recursion_limit, int) and not isinstance(recursion_limit, bool) else ""
    message = f"The run stopped at its step limit{limit} before finishing."
    content = delivery_content or {}
    presented = set(content.get("matched_paths") or [])
    unpresented = [path for path in content.get("produced_paths") or [] if path not in presented]
    if unpresented:
        listed = ", ".join(unpresented[:_RECURSION_CAPPED_LISTED_OUTPUTS])
        more = len(unpresented) - _RECURSION_CAPPED_LISTED_OUTPUTS
        message += f" Created but not presented: {listed}{f' and {more} more' if more > 0 else ''}."
    return f"{message} Send a message to continue."


def _empty_delivery_content() -> dict[str, Any]:
    return {"presented": 0, "paths": [], "by_tool": {}}


def _presented_path_covers_output(presented_path: str, produced_path: str) -> bool:
    presented_path = presented_path.rstrip("/")
    return bool(presented_path) and (produced_path == presented_path or produced_path.startswith(f"{presented_path}/"))


def _delivery_content_with_outputs(
    content: dict[str, Any],
    produced_paths: list[str],
    *,
    pre_run_snapshot: WorkspaceSnapshot | None = None,
    required: bool = False,
) -> dict[str, Any]:
    """Attach a delivery verdict or explain why a truncated scan skipped it.

    ``required`` marks a goal run, where clearing the goal depends on a presented
    deliverable. An ordinary run still records the verdict (``enforcement:
    "advisory"``) but does not fail on it: working files and a local copy of a
    result written to an external system are not deliverables.
    """
    if not produced_paths:
        if pre_run_snapshot is not None and pre_run_snapshot.truncated:
            return {**content, "verification_skipped": "truncated_pre_run_snapshot"}
        return content

    by_tool = content.get("by_tool", {})
    presented_paths = [path for tool_name in DELIVERY_PRESENTATION_TOOL_NAMES for path in by_tool.get(tool_name, [])]
    matched_paths = [produced_path for produced_path in produced_paths if any(_presented_path_covers_output(presented_path, produced_path) for presented_path in presented_paths)]
    satisfied = bool(matched_paths)
    return {
        **content,
        "verification": {
            "source": "outputs_changed",
            "requirement": "verified_presentation_matches_produced_output",
        },
        "produced_paths": produced_paths,
        "presented_paths": presented_paths,
        "matched_paths": matched_paths,
        "stage": "presented" if satisfied else ("mismatched" if presented_paths else "not_started"),
        "satisfied": satisfied,
        "enforcement": "required" if required else "advisory",
    }


def _delivery_error(content: dict[str, Any]) -> str | None:
    """Return the terminal error when a required delivery is missing."""
    if content.get("enforcement") != "required":
        return None
    if not content.get("produced_paths") or content.get("satisfied") is True:
        return None
    return _DELIVERY_INCOMPLETE_ERROR


def _with_delivery_enforcement(content: dict[str, Any], *, required: bool) -> dict[str, Any]:
    """Normalize a receipt's enforcement after the goal verdict is known.

    The recursion-capped path builds its receipt before the goal continuation
    call can record a verdict; without this it would persist ``advisory`` for a
    goal run. Receipts without produced paths carry no enforcement field.
    """
    if not content.get("produced_paths"):
        return content
    return {**content, "enforcement": "required" if required else "advisory"}


def _workspace_excluded_dir_names(app_config: AppConfig | None) -> frozenset[str]:
    """Directory names workspace snapshots must skip for this deployment.

    The tool-output budget middleware externalizes oversized tool outputs into
    a storage subdir under outputs (default ``.tool-results``). Those files are
    process feedback referenced from the budget preview via ``read_file``, not
    deliverables: counting them as produced artifacts would fail run delivery
    verification for any run that externalized a tool output without also
    presenting a real artifact. The default name is excluded by the scanner
    itself; a custom ``tool_output.storage_subdir`` (a single-segment name,
    enforced by ``ToolOutputConfig`` so the scanner's dir-name pruning always
    matches) is threaded through the snapshot capture here so before/after
    diffs stay consistent.
    """
    storage_subdir = app_config.tool_output.storage_subdir if app_config is not None else TOOL_RESULTS_DIRNAME
    return frozenset({storage_subdir})


async def _produced_output_paths(
    before: WorkspaceSnapshot | None,
    *,
    thread_id: str,
    user_id: str | None,
    extra_excluded_dir_names: frozenset[str] | None = None,
) -> list[str]:
    """Detect regular output files created or modified by this run."""
    if before is None:
        return []
    try:
        after = await capture_workspace_snapshot(thread_id, user_id=user_id, include_text=False, extra_excluded_dir_names=extra_excluded_dir_names)
        return get_changed_output_paths(before, after)
    except Exception:
        logger.warning("Could not detect produced output artifacts for run thread %s", thread_id, exc_info=True)
        return []


# Keep this streaming policy separate from middleware write-authorization sets.
_LARGE_FILE_TOOL_NAMES = frozenset({"str_replace", "write_file"})
_LARGE_FILE_TOOL_BATCH_SIZE = 32


@dataclass
class _PartialAssistantResponseAccumulator:
    """Collect root assistant text that was successfully streamed to clients."""

    text_by_id: dict[str, str] = field(default_factory=dict)

    async def publish(self, bridge: Any, run_id: str, event: str, payload: Any, chunk: Any) -> None:
        delta = self._text_delta(chunk)
        if delta is None:
            await bridge.publish(run_id, event, payload)
            return

        message_id, text = delta

        def acknowledge() -> None:
            self.text_by_id[message_id] = self.text_by_id.get(message_id, "") + text

        publish_with_ack = _declared_bridge_method(bridge, "publish_with_ack")
        if publish_with_ack is None:
            await bridge.publish(run_id, event, payload)
            acknowledge()
        else:
            await publish_with_ack(run_id, event, payload, on_ack=acknowledge)

    @staticmethod
    def _text_delta(chunk: Any) -> tuple[str, str] | None:
        if not isinstance(chunk, tuple) or len(chunk) != 2:
            return None
        message, _metadata = chunk
        if not isinstance(message, (AIMessage, AIMessageChunk)):
            return None
        additional_kwargs = getattr(message, "additional_kwargs", None)
        if isinstance(additional_kwargs, Mapping) and additional_kwargs.get("hide_from_ui") is True:
            return None
        message_id = getattr(message, "id", None)
        if not isinstance(message_id, str) or not message_id:
            return None
        text = message_to_text(message, text_attribute_fallback=True)
        return (message_id, text) if text else None

    def messages(self) -> list[AIMessage]:
        return [AIMessage(id=message_id, content=text) for message_id, text in self.text_by_id.items() if text.strip()]


@dataclass
class _LargeFileToolChunkBatcher:
    """Batch file-body argument deltas to avoid quadratic browser parsing.

    Normal assistant text and non-file tool calls remain token-streamed. Large
    file arguments still update progressively, but in bounded batches instead
    of forcing the browser to reparse the growing JSON on every model token.
    """

    batch_size: int = _LARGE_FILE_TOOL_BATCH_SIZE
    tool_names: dict[tuple[str, str, str], str] = field(default_factory=dict)
    pending_identity: tuple[str, str, str] | None = None
    pending_message: Any | None = None
    pending_metadata: dict[str, Any] = field(default_factory=dict)
    pending_count: int = 0

    def push(self, chunk: Any) -> list[Any]:
        if not isinstance(chunk, tuple) or len(chunk) != 2:
            return [*self.flush(), chunk]

        message, metadata = chunk
        message_id = getattr(message, "id", None)
        tool_call_chunks = getattr(message, "tool_call_chunks", None)
        if not isinstance(message_id, str) or not message_id or not isinstance(tool_call_chunks, list) or len(tool_call_chunks) != 1:
            return [*self.flush(), chunk]

        tool_chunk = tool_call_chunks[0]
        if not isinstance(tool_chunk, dict):
            return [*self.flush(), chunk]
        index = tool_chunk.get("index")
        tool_call_id = tool_chunk.get("id")
        if isinstance(index, int):
            discriminator = f"index:{index}"
        elif isinstance(tool_call_id, str) and tool_call_id:
            discriminator = f"id:{tool_call_id}"
        else:
            discriminator = "single"
        raw_namespace = None
        if isinstance(metadata, dict):
            raw_namespace = metadata.get("langgraph_checkpoint_ns") or metadata.get("checkpoint_ns")
        namespace = raw_namespace if isinstance(raw_namespace, str) else ""
        identity = (namespace, message_id, discriminator)
        name_fragment = tool_chunk.get("name")
        tool_name = self.tool_names.get(identity, "")
        if tool_name not in _LARGE_FILE_TOOL_NAMES and isinstance(name_fragment, str) and name_fragment:
            tool_name += name_fragment
            if any(candidate.startswith(tool_name) for candidate in _LARGE_FILE_TOOL_NAMES):
                self.tool_names[identity] = tool_name
            else:
                self.tool_names.pop(identity, None)
        # Batching starts only after the accumulated name matches; split or
        # incomplete name fragments stream per-chunk until then.
        if tool_name not in _LARGE_FILE_TOOL_NAMES:
            return [*self.flush(), chunk]

        model_copy = getattr(message, "model_copy", None)
        if not callable(model_copy):
            return [*self.flush(), chunk]
        additional_kwargs = getattr(message, "additional_kwargs", None)
        sanitized_additional_kwargs = additional_kwargs
        if isinstance(additional_kwargs, dict) and ("function_call" in additional_kwargs or "tool_calls" in additional_kwargs):
            sanitized_additional_kwargs = {key: value for key, value in additional_kwargs.items() if key not in {"function_call", "tool_calls"}}
        has_non_tool_payload = bool(getattr(message, "content", None) or sanitized_additional_kwargs or getattr(message, "usage_metadata", None) or getattr(message, "response_metadata", None))
        outputs: list[Any] = []
        if self.pending_identity is not None and self.pending_identity != identity:
            outputs.extend(self.flush())
        if has_non_tool_payload:
            visible_message = model_copy(
                update={
                    "additional_kwargs": sanitized_additional_kwargs,
                    "invalid_tool_calls": [],
                    "tool_call_chunks": [],
                    "tool_calls": [],
                }
            )
            outputs.append((visible_message, metadata))

        tool_only_message = model_copy(
            update={
                "additional_kwargs": {},
                "content": "",
                "invalid_tool_calls": [],
                "response_metadata": {},
                "tool_calls": [],
                "usage_metadata": None,
            }
        )
        self.pending_identity = identity
        self.pending_message = tool_only_message if self.pending_message is None else self.pending_message + tool_only_message
        if isinstance(metadata, dict):
            self.pending_metadata.update(metadata)
        self.pending_count += 1
        if self.pending_count >= self.batch_size:
            outputs.extend(self.flush())
        return outputs

    def flush(self) -> list[Any]:
        if self.pending_message is None:
            return []
        chunk = (self.pending_message, self.pending_metadata)
        self.pending_identity = None
        self.pending_message = None
        self.pending_metadata = {}
        self.pending_count = 0
        return [chunk]

    def finish(self) -> list[Any]:
        """Flush and release identities at a values or end-of-stream boundary.

        A regular batch-size or interleaved-mode flush must retain identities
        because continuation chunks commonly omit the tool name.
        """
        chunks = self.flush()
        self.tool_names.clear()
        return chunks


# Runtime-context keys the worker owns outright. A same-named key in the
# caller's ``config['context']`` is dropped rather than merged: the Gateway
# strips ``__``-prefixed keys in build_run_config, but embedded harness callers
# have no such filter and ``deerflow_trace_id`` carries no prefix to be caught
# by it anyway.
_SERVER_OWNED_RUNTIME_CONTEXT_KEYS: Final[frozenset[str]] = (
    frozenset(
        {
            CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY,
            DEERFLOW_TRACE_METADATA_KEY,
            CONVERSATION_READER_CONTEXT_KEY,
            SCHEDULER_CAPABILITY_CONTEXT_KEY,
            AGENT_RUNS_CONTEXT_KEY,
            AGENT_AUTH_CONTEXT_KEY,
            MCP_BROWSER_USER_CONTEXT_KEY,
            "__run_input_control",
            "__tool_approval_runtime",
            LEAD_TURN_BUDGET_CONTEXT_KEY,
            "_hitl_disabled_resume_escape",
            "_legacy_approval_rejection",
            THREAD_INCARNATION_CONTEXT_KEY,
            THREAD_INCARNATION_METADATA_GUARD_KEY,
            "is_subagent",
            "agent_id",
            "__run_loop_detection_recorder",
            "__run_tool_promotion_recorder",
            "__run_tool_progress_recorder",
            "__run_guardrail_recorder",
            # The Gateway pins the run's project snapshot under this key at
            # admission (spec §7.1); a caller-supplied value in
            # ``config['context']`` must never be merged (§12).
            PROJECT_CONTEXT_KEY,
            THREAD_SCOPE_CONTEXT_KEY,
            KNOWLEDGE_SCOPE_RUNTIME_KEY,
        }
    )
    | SANDBOX_SERVER_OWNED_CONTEXT_KEYS
)


def _build_runtime_context(
    thread_id: str,
    run_id: str,
    caller_context: Any | None,
    app_config: AppConfig | None = None,
    task_store: Any | None = None,
    extensions: Any | None = None,
    conversation_reader: Any | None = None,
    agent_runs: Any | None = None,
    *,
    thread_incarnation: str | None | object = _THREAD_INCARNATION_UNSET,
    scheduler_capability: SchedulerRunCapability | None = None,
    agent_mcp_authority: Any | None = None,
    mcp_browser_user: str | None = None,
) -> dict[str, Any]:
    """Build the dict that becomes ``ToolRuntime.context`` for the run.

    Always includes ``thread_id`` and ``run_id``. Additional keys from the caller's
    ``config['context']`` (e.g. ``agent_name`` for the bootstrap flow — issue #2677)
    are merged in but never override ``thread_id``/``run_id`` or the server-owned
    keys in ``_SERVER_OWNED_RUNTIME_CONTEXT_KEYS``. The resolved ``AppConfig`` is
    added by the worker so tools can consume it without ambient global lookups.

    langgraph 1.1+ surfaces this as ``runtime.context`` via the parent runtime stored
    under ``config['configurable']['__pregel_runtime']`` — see
    ``langgraph.pregel.main`` where ``parent_runtime.merge(...)`` is invoked.
    """
    runtime_ctx: dict[str, Any] = {"thread_id": thread_id, "run_id": run_id}
    if thread_incarnation is not _THREAD_INCARNATION_UNSET:
        runtime_ctx[THREAD_INCARNATION_CONTEXT_KEY] = thread_incarnation
    if isinstance(caller_context, dict):
        for key, value in caller_context.items():
            if key in _SERVER_OWNED_RUNTIME_CONTEXT_KEYS:
                continue
            runtime_ctx.setdefault(key, value)
    if app_config is not None:
        runtime_ctx["app_config"] = app_config
    if agent_runs is not None:
        runtime_ctx[AGENT_RUNS_CONTEXT_KEY] = agent_runs
    if conversation_reader is not None:
        runtime_ctx[CONVERSATION_READER_CONTEXT_KEY] = conversation_reader
    if scheduler_capability is not None:
        runtime_ctx[SCHEDULER_CAPABILITY_CONTEXT_KEY] = scheduler_capability
    if agent_mcp_authority is not None:
        runtime_ctx[AGENT_AUTH_CONTEXT_KEY] = agent_mcp_authority
    if mcp_browser_user is not None:
        runtime_ctx[MCP_BROWSER_USER_CONTEXT_KEY] = mcp_browser_user
    if task_store is not None:
        from deerflow_extension_api import EXTENSION_TASK_STORE_KEY

        runtime_ctx[EXTENSION_TASK_STORE_KEY] = task_store
    # Publish the run's extension snapshot so work dispatched during graph
    # execution (task delegation) binds the same generation the lead agent was
    # built with, instead of re-reading a singleton that may have been replaced
    # mid-run. Written after the caller merge and popped when absent, because a
    # caller-supplied value for this host-internal key is never authoritative.
    from deerflow.extensions import EXTENSION_SNAPSHOT_CONTEXT_KEY

    if extensions is not None:
        runtime_ctx[EXTENSION_SNAPSHOT_CONTEXT_KEY] = extensions
    else:
        runtime_ctx.pop(EXTENSION_SNAPSHOT_CONTEXT_KEY, None)
    return runtime_ctx


def _pin_admission_project_context(config: dict, runtime_context: dict[str, Any]) -> None:
    """Re-inject the admission-pinned project snapshot into the runtime context.

    The Gateway resolves and stamps ``config['context'][PROJECT_CONTEXT_KEY]``
    after stripping client-supplied values at admission (``build_run_config``
    drops ``__``-prefixed context keys; the services pop-set covers both
    sections), so a value surviving to this point is server-authoritative.
    ``_build_runtime_context`` refuses server-owned keys from the caller
    merge, and ``_install_runtime_context`` treats the runtime context as the
    authoritative view — hoisting here is what lets middleware and tools read
    exactly the snapshot admission pinned.
    """
    caller_context = config.get("context")
    if isinstance(caller_context, dict) and PROJECT_CONTEXT_KEY in caller_context:
        runtime_context[PROJECT_CONTEXT_KEY] = caller_context[PROJECT_CONTEXT_KEY]


@dataclass(frozen=True)
class RunContext:
    """Infrastructure dependencies for a single agent run.

    Groups checkpointer, store, and persistence-related singletons so that
    ``run_agent`` (and any future callers) receive one object instead of a
    growing list of keyword arguments.
    """

    checkpointer: Any
    store: Any | None = field(default=None)
    event_store: Any | None = field(default=None)
    run_events_config: Any | None = field(default=None)
    thread_store: Any | None = field(default=None)
    mcp_task_repo: Any | None = field(default=None)
    approval_store: Any | None = field(default=None)
    app_config: AppConfig | None = field(default=None)
    extensions: Any | None = field(default=None)
    checkpoint_channel_mode: CheckpointChannelMode = "full"
    # Delta snapshot cadence frozen at startup; ``None`` means "not frozen in
    # this process" (embedded/tests) and resolves to the config default.
    checkpoint_snapshot_frequency: int | None = None
    # Called after durable same-thread admission is active and before the first
    # checkpoint read. Failures are isolated from the run outcome.
    on_run_admitted: Any | None = field(default=None)
    on_run_completed: Any | None = field(default=None)
    # The host binds this capability to one run's authenticated reader and references.
    conversation_reader: Any | None = field(default=None)
    agent_runs: Any | None = field(default=None)
    scheduler_capability: SchedulerRunCapability | None = field(default=None)
    agent_mcp_authority: Any | None = field(default=None)
    mcp_browser_user: str | None = None
    # Server-selected occurrence identity. Metadata alone never activates a goal.
    scheduled_task_runtime: Mapping[str, Any] | None = field(default=None)
    # Host-only preflight under durable run ownership; failures reject execution.
    verify_artifacts: Any | None = field(default=None)
    legacy_approval_rejection: bool = False
    # Bound only by the Gateway for a recovered worker approval, never by request config.
    resolve_worker_approval: Callable[[Any, str, str, Any], Awaitable[list[Mapping[str, Any]]]] | None = None


def _install_runtime_context(config: dict, runtime_context: dict[str, Any]) -> None:
    # Configurable participates in lead-agent option merging and checkpoint
    # persistence; the reader capability belongs only to host-owned context.
    configurable = config.get("configurable")
    if isinstance(configurable, dict):
        configurable.pop(CONVERSATION_READER_CONTEXT_KEY, None)
        configurable.pop(SCHEDULER_CAPABILITY_CONTEXT_KEY, None)
        configurable.pop(AGENT_RUNS_CONTEXT_KEY, None)
        configurable.pop(AGENT_AUTH_CONTEXT_KEY, None)
        configurable.pop(MCP_BROWSER_USER_CONTEXT_KEY, None)
        configurable.pop(THREAD_SCOPE_CONTEXT_KEY, None)
    existing_context = config.get("context")
    if isinstance(existing_context, dict):
        existing_context.setdefault("thread_id", runtime_context["thread_id"])
        existing_context.setdefault("run_id", runtime_context["run_id"])
        # Keep both context views authoritative. A server-owned value is
        # assigned from the runtime context when present and removed otherwise,
        # so an embedded caller cannot preserve a forged lifecycle identity in
        # ``config['context']`` after it was rejected by _build_runtime_context.
        for key in _SERVER_OWNED_RUNTIME_CONTEXT_KEYS:
            if key in runtime_context:
                existing_context[key] = runtime_context[key]
            else:
                existing_context.pop(key, None)
        if "app_config" in runtime_context:
            existing_context["app_config"] = runtime_context["app_config"]
        return

    config["context"] = dict(runtime_context)


def _compute_agent_factory_supports_app_config(agent_factory: Any) -> bool:
    try:
        return "app_config" in inspect.signature(agent_factory).parameters
    except (TypeError, ValueError):
        return False


@lru_cache(maxsize=128)
def _cached_agent_factory_supports_app_config(agent_factory: Any) -> bool:
    return _compute_agent_factory_supports_app_config(agent_factory)


def _agent_factory_supports_app_config(agent_factory: Any) -> bool:
    try:
        return _cached_agent_factory_supports_app_config(agent_factory)
    except TypeError:
        # Some callable instances are unhashable; fall back to a direct check.
        return _compute_agent_factory_supports_app_config(agent_factory)


def _agent_graph(agent_result: Any) -> Any:
    """Unwrap the lead assembly, leaving any other factory result untouched."""
    try:
        from deerflow.agents.lead_agent.agent import unwrap_agent_graph
    except Exception:
        # A custom factory must keep working even if importing the lead
        # assembly type fails.
        return agent_result
    return unwrap_agent_graph(agent_result)


def _assembled_model_name(agent_result: Any) -> str | None:
    """Return the selected model only for the trusted lead assembly result."""
    try:
        from deerflow.agents.lead_agent.agent import LeadAgentAssembly
    except Exception:
        return None
    if isinstance(agent_result, LeadAgentAssembly):
        return agent_result.effective_model
    return None


class _SubagentEventBuffer:
    """Buffer subagent ``task_*`` step events and flush them in one locked batch (#3779).

    The live SSE bridge already forwards these events for real-time display; this
    additionally writes them so the subtask card's step history survives a reload.

    ``RunEventStore.put`` is documented as a low-frequency path — on Postgres each
    call opens its own transaction and takes a per-thread advisory lock. A deep
    subagent (``general-purpose`` runs up to ``max_turns=150``) emits hundreds of
    ``task_running`` steps on the hot stream loop, so persisting each with
    ``put()`` would serialize against the run's own message-batch writer. This
    accumulates recognized subagent events and writes them with ``put_batch``,
    which acquires the lock once per batch, honoring the store's contract.

    Best-effort: a missing store (run_events not configured) or an unrecognized
    chunk is a no-op, flush failures are logged but never propagate into the
    stream loop, and terminal ``subagent.end`` events flush eagerly so a completed
    subagent's step history is durable promptly rather than only at run end.
    """

    #: Flush once this many events are buffered, bounding memory and reload lag on
    #: a single deep subagent without paying a per-step lock.
    FLUSH_THRESHOLD = 25
    MAX_WRITE_ATTEMPTS = 3

    def __init__(self, event_store: Any | None, thread_id: str, run_id: str) -> None:
        self._event_store = event_store
        self._thread_id = thread_id
        self._run_id = run_id
        self._pending: list[dict[str, Any]] = []
        self._persistence_stopped = False
        self._consecutive_failures = 0
        self._unconfirmed_events = 0
        self._skipped_events = 0
        #: Set when flush() drains a host-task cancellation (uncancel() brings
        #: the count to zero before re-raising), so callers deciding whether a
        #: CancelledError was an intentional interrupt can still see it.
        self.host_cancellation_seen = False
        self._affected_tasks: set[str] = set()

    async def add(self, chunk: Any) -> None:
        """Buffer one custom stream chunk; flush on a terminal event or threshold."""
        if self._event_store is None:
            return
        # Lazy import: importing deerflow.subagents at module load triggers its
        # package __init__ (executor → agents → tools → task_tool), which imports
        # back from deerflow.subagents and deadlocks at gateway startup. Deferring
        # it to call time (after all modules are loaded) breaks that cycle.
        from deerflow.subagents.step_events import subagent_run_event

        record = subagent_run_event(chunk)
        if record is None:
            return
        if self._persistence_stopped:
            self._skipped_events += 1
            self._remember_task(record)
            return
        self._pending.append({"thread_id": self._thread_id, "run_id": self._run_id, **record})
        if record["event_type"] == "subagent.end" or len(self._pending) >= self.FLUSH_THRESHOLD:
            await self.flush()

    async def flush(self) -> None:
        """Drain one batch; retry only a proven uncommitted write.

        A failed acknowledgement can follow a successful commit. Release that
        batch and fence this buffer's later writes
        instead of duplicating history or overtaking an unknown predecessor.
        Live SSE delivery is independent and remains best-effort throughout.
        """
        if self._event_store is None or not self._pending:
            return
        batch = self._pending
        self._pending = []
        write_task = asyncio.create_task(self._event_store.put_batch(batch))
        cancellation: asyncio.CancelledError | None = None
        while not write_task.done():
            try:
                # wait() neither cancels the owned write nor raises its outcome.
                # This distinguishes caller cancellation from store cancellation
                # even when both happen during the same event-loop iteration.
                await asyncio.wait({write_task})
            except asyncio.CancelledError as exc:
                host_task = asyncio.current_task()
                if cancellation is None:
                    cancellation = exc
                if host_task is not None and host_task.cancelling():
                    # The uncancel() drain below erases the only evidence
                    # that the host task itself was cancelled; remember it
                    # explicitly for the interrupt-vs-error decision.
                    self.host_cancellation_seen = True
                while host_task is not None and host_task.cancelling():
                    host_task.uncancel()

        try:
            write_task.result()
        except (Exception, asyncio.CancelledError) as failure:
            # Only this explicit store contract proves replay is safe. Generic
            # exceptions and store-originated cancellation are ambiguous, even
            # if they look like transient transport failures.
            self._consecutive_failures += 1
            retryable = isinstance(failure, RunEventStoreNotCommittedError)
            self._persistence_stopped = not retryable or self._consecutive_failures >= self.MAX_WRITE_ATTEMPTS
            if self._persistence_stopped:
                self._unconfirmed_events += len(batch) + len(self._pending)
                for event in batch + self._pending:
                    self._remember_task(event)
                self._pending.clear()
            else:
                self._pending = batch + self._pending
            logger.warning(
                "Run %s: failed to persist %d subagent step event(s); %s",
                self._run_id,
                len(batch),
                "persistence stopped (unknown outcome or retry limit)" if self._persistence_stopped else "not committed, retained for retry",
                exc_info=(type(failure), failure, failure.__traceback__),
            )
        else:
            self._consecutive_failures = 0
        if cancellation is not None:
            raise cancellation

    def _remember_task(self, event: dict[str, Any]) -> None:
        task_id = event.get("metadata", {}).get("task_id")
        if isinstance(task_id, str) and len(self._affected_tasks) < 20:
            self._affected_tasks.add(task_id)

    @property
    def writes_confirmed(self) -> bool:
        """Whether the producer can close after the final flush has settled."""
        return not self._persistence_stopped and not self._pending

    def log_summary(self) -> None:
        if not self.writes_confirmed:
            for event in self._pending:
                self._remember_task(event)
            logger.warning(
                "Run %s: subagent history incomplete; unconfirmed=%d skipped=%d task_ids_sample=%s",
                self._run_id,
                self._unconfirmed_events + len(self._pending),
                self._skipped_events,
                sorted(self._affected_tasks),
            )


def _bind_trace_id(config: dict[str, Any], runtime_ctx: dict[str, Any]) -> str:
    """Record the current request trace id on the runtime context and metadata.

    The ContextVar is the only source. A ``deerflow_trace_id`` the caller sent
    in ``config["metadata"]`` is overwritten rather than read: honouring it
    would let the persisted run disagree with the ``X-Trace-Id`` and the log
    lines the same request already produced, which is the correlation the id
    exists to provide in the first place.

    The two destinations serve different purposes. ``runtime_ctx`` is the
    carrier across boundaries the ContextVar does not cross -- subagent
    delegation, the memory update running on a Timer/executor thread -- while
    ``config["metadata"]`` is persisted with the checkpoint and is what makes a
    finished run traceable after the fact.
    """
    trace_id = ensure_trace_id()
    runtime_ctx[DEERFLOW_TRACE_METADATA_KEY] = trace_id
    incoming_metadata = config.get("metadata")
    # Replaced rather than mutated through: this mapping can be shared with the
    # caller's request body.
    merged_metadata = dict(incoming_metadata) if isinstance(incoming_metadata, dict) else {}
    merged_metadata[DEERFLOW_TRACE_METADATA_KEY] = trace_id
    config["metadata"] = merged_metadata
    return trace_id


def _defer_finalization_interrupt(
    deferred: BaseException | None,
    interrupt: BaseException,
) -> BaseException:
    """Preserve the first interrupt while allowing terminal awaits to finish."""
    if isinstance(interrupt, asyncio.CancelledError):
        task = asyncio.current_task()
        if task is not None:
            while task.cancelling():
                task.uncancel()
    return deferred if deferred is not None else interrupt


async def _await_task_stop_after_host_cancellation(
    task: asyncio.Task[None],
    deferred: BaseException | None,
) -> BaseException | None:
    """Wait for one task-stop fan-out despite repeated host cancellation."""
    while True:
        try:
            await asyncio.shield(task)
            return deferred
        except asyncio.CancelledError as exc:
            host = asyncio.current_task()
            if host is None or not host.cancelling():
                # The fan-out task itself was cancelled rather than the host.
                raise
            deferred = _defer_finalization_interrupt(deferred, exc)


async def _clear_run_finalizing_until_done(
    run_manager: Any,
    run_id: str,
    deferred: BaseException | None,
    *,
    record: Any | None = None,
) -> BaseException | None:
    """Clear the finalizing barrier even if the finalizer is cancelled.

    The flag-clear operation runs in its own task so cancellation of the
    finalizer cannot interrupt it while it waits for the registry lock.  A
    cancellation aimed directly at that housekeeping task is also retained
    and retried until the flag is actually cleared.  Ordinary failures are
    retried a bounded number of times while the record still needs clearing.
    The first interrupt is returned so the caller can finish publishing the
    stream end frame before re-raising it.
    """
    failures = 0
    while True:
        clear_finalizing = asyncio.create_task(
            run_manager.set_finalizing(run_id, False),
            name=f"run-clear-finalizing-{run_id}",
        )
        while True:
            try:
                await asyncio.shield(clear_finalizing)
                return deferred
            except asyncio.CancelledError as exc:
                host = asyncio.current_task()
                if host is not None and host.cancelling():
                    deferred = _defer_finalization_interrupt(deferred, exc)
                    continue
                if not clear_finalizing.done():
                    # Shielded work is still in flight; keep waiting for it even
                    # if the host cancellation count was already consumed.
                    deferred = _defer_finalization_interrupt(deferred, exc)
                    continue
                if deferred is None:
                    deferred = exc
                if clear_finalizing.cancelling():
                    # The housekeeping task itself was cancelled before it
                    # could update the flag; retry with a fresh task.
                    logger.warning(
                        "Clearing finalizing state was cancelled for run %s; retrying",
                        run_id,
                    )
                    break
                still_finalizing = record is None or bool(getattr(record, "finalizing", True))
                if still_finalizing and failures < _FINALIZING_CLEAR_MAX_FAILURES:
                    failures += 1
                    logger.warning(
                        "Clearing finalizing state was interrupted for run %s; retrying",
                        run_id,
                    )
                    break
                # The coroutine raised CancelledError itself (for example after
                # clearing the flag); preserve it and continue finalization.
                logger.warning(
                    "Clearing finalizing state was interrupted for run %s; completing cleanup first",
                    run_id,
                )
                return deferred
            except Exception:
                failures += 1
                still_finalizing = record is None or bool(getattr(record, "finalizing", True))
                if not still_finalizing:
                    logger.warning(
                        "Failed to clear finalizing state for run %s, but the flag is already clear",
                        run_id,
                        exc_info=True,
                    )
                    return deferred
                if failures < _FINALIZING_CLEAR_MAX_FAILURES:
                    logger.warning(
                        "Failed to clear finalizing state for run %s (attempt %d of %d); retrying",
                        run_id,
                        failures,
                        _FINALIZING_CLEAR_MAX_FAILURES,
                        exc_info=True,
                    )
                    break
                logger.warning(
                    "Failed to clear finalizing state for run %s after %d attempts (non-fatal)",
                    run_id,
                    failures,
                    exc_info=True,
                )
                return deferred
            except BaseException as exc:
                deferred = _defer_finalization_interrupt(deferred, exc)
                logger.warning(
                    "Clearing finalizing state was interrupted for run %s; completing cleanup first",
                    run_id,
                )
                return deferred


async def _drain_run_finalization(task: asyncio.Task[None], *, on_host_cancel: Callable[[], None] | None = None) -> None:
    """Retain ownership through repeated cancellation, including failed cleanup.

    The registered worker stays alive until its finalizer settles, keeping it
    visible to shutdown. There is deliberately no timeout: abandoning an owned
    write would let resource teardown race it. Backends must bound their own I/O.
    """
    deferred: BaseException | None = None
    while True:
        try:
            await asyncio.shield(task)
            break
        except asyncio.CancelledError as exc:
            host = asyncio.current_task()
            if host is None or not host.cancelling():
                if deferred is not None:
                    raise deferred from exc
                raise
            deferred = _defer_finalization_interrupt(deferred, exc)
            if on_host_cancel is not None:
                on_host_cancel()
        except BaseException as exc:
            if deferred is not None:
                raise deferred from exc
            raise
    if deferred is not None:
        raise deferred


def _run_error_frame(message: str, exc: BaseException) -> dict[str, object]:
    """Build the run ``error`` event, keeping a structured error's retry fields.

    Errors such as ``SandboxCapacityExceededError`` carry a machine-readable
    ``details`` dict. Clients get its code and retry hint as fields instead of
    parsing them out of the message.
    """
    frame: dict[str, object] = {"message": message, "name": type(exc).__name__}
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and isinstance(details.get("code"), str):
        frame["code"] = details["code"]
        if isinstance(details.get("retryable"), bool):
            frame["retryable"] = details["retryable"]
        retry_after = details.get("retry_after_seconds")
        # A NaN or infinite hint would be written as a bare token the SDK
        # rejects, losing the whole frame; omit it and keep the rest.
        if isinstance(retry_after, int | float) and not isinstance(retry_after, bool) and math.isfinite(retry_after):
            frame["retry_after_seconds"] = retry_after
    return frame


@run_producer_context
async def run_agent(
    bridge: StreamBridge,
    run_manager: RunManager,
    record: RunRecord,
    *,
    ctx: RunContext,
    agent_factory: Any,
    graph_input: dict[str, Any] | Command | None,
    config: dict,
    thread_incarnation: str | None | object = _THREAD_INCARNATION_UNSET,
    stream_modes: list[str] | None = None,
    stream_subgraphs: bool = False,
    interrupt_before: list[str] | Literal["*"] | None = None,
    interrupt_after: list[str] | Literal["*"] | None = None,
    knowledge_scope: dict[str, Any] | None = None,
    thread_capability_scope: ThreadCapabilityScope | None = None,
    final_response_schema: str | None = None,
) -> None:
    """Execute an agent in the background, publishing events to *bridge*."""

    # Unpack infrastructure dependencies from RunContext.
    base_checkpointer = ctx.checkpointer
    checkpointer = base_checkpointer
    store = ctx.store
    event_store = ctx.event_store
    run_events_config = ctx.run_events_config
    thread_store = ctx.thread_store
    stage_terminal = final_response_schema is not None or event_store is not None or (checkpointer is not None and run_manager.heartbeat_enabled)
    terminal_status_kwargs = {"persist": False} if stage_terminal else {}
    # The active run row must cover the last run-owned checkpoint write.
    record.terminal_commit_pending = stage_terminal

    run_id = record.run_id
    thread_id = record.thread_id
    if checkpointer is not None and run_manager.heartbeat_enabled:
        from deerflow.runtime.checkpointer.run_owned_saver import RunOwnedSaver

        checkpointer = RunOwnedSaver(checkpointer, run_manager, record)

    from deerflow_extension_api import ExtensionData, TaskInfo

    from deerflow.extensions import get_loaded_extensions
    from deerflow.extensions.notify import (
        lead_task_id,
        lead_task_outcome,
        notify_task_start,
        notify_task_stop,
        read_only_copy,
        stopped_task_info,
    )

    extensions = ctx.extensions if ctx.extensions is not None else get_loaded_extensions()
    task_store: ExtensionData | None = None
    task_info: TaskInfo | None = None
    deferred_finalization_interrupt: BaseException | None = None
    invocation_id: str | None = None
    pre_run_checkpoint_id: str | None = None
    pre_run_workspace_snapshot: WorkspaceSnapshot | None = None
    workspace_changes_user_id: str | None = None
    workspace_excluded_dir_names: frozenset[str] | None = None
    # Fail closed until a pre-run capture completes: a cancellation delivered
    # before or during capture leaves no rollback point, and treating that as
    # "the thread had no pre-run checkpoint" would delete a live thread's
    # checkpoints on a rollback cancel.
    snapshot_capture_failed = True
    llm_error_fallback_message: str | None = None
    checkpoint_rollback_completed = False
    # Message ids checkpointed *before* this run started. The stream loop uses
    # this set to mask out ``deerflow_error_fallback`` markers that belong to
    # earlier runs on the same thread — without it, one stale fallback in
    # history would mark every subsequent run on this thread as ``error``.
    pre_existing_message_ids: set[str] = set()
    # First values frame replayed when the pre-run capture failed. It is an
    # emission boundary, not current output: only later message IDs can decide
    # this run's fallback.
    fallback_boundary_ids: set[str] | None = None

    # Bound agent graph accessor + captured pre-run rollback point; assigned
    # inside the try block so the finally rollback path can fork the pre-run
    # checkpoint lineage (see below).
    accessor: CheckpointStateAccessor | None = None
    rollback_point: RollbackPoint | None = None
    checkpoint_resume_rejected = False
    journal = None
    partial_assistant_response: _PartialAssistantResponseAccumulator | None = None
    unexpected_cancellation = False
    seq_stamper: _MessageSeqStamper | None = None
    runtime_ctx: dict[str, Any] | None = None
    runtime: Any | None = None
    agent: Any | None = None
    runnable_configs: list[dict[str, Any]] = [config]
    goal_evaluator_model: Any | None = None
    delivery_content: dict[str, Any] | None = None
    goal_completion: _GoalCompletionCandidate | None = None
    final_output: dict[str, Any] | None = None
    pending_pause = False
    detected_input_request: dict[str, Any] | None = None
    streamed_input_request = False
    streamed_interrupts: list[Any] = []
    input_control = None
    approval_runtime = None
    scheduled_goal: GoalState | None = None
    final_goal_verdict: dict[str, Any] | None = None
    # Whether this run took part in a goal at all. A verdict can stay unset when
    # persisting the evaluation fails, so delivery enforcement must not depend on
    # the verdict alone.
    goal_participated = False
    produced_output_paths: list[str] | None = None
    terminal_error_frame: dict[str, object] | None = None
    # Journal construction moved ahead of preflight so every terminal run can
    # emit a receipt. Completion persistence keeps its prior boundary: before
    # #4272 the journal did not exist until preflight had succeeded, so early
    # checkpoint failures / cancellation while waiting did not write an empty
    # completion snapshot into RunStore.
    persist_completion = False
    evidence_execution_started = False
    completion_data: dict[str, Any] | None = None
    # Buffers subagent step events for batched persistence (#3779); assigned once
    # streaming starts and flushed in the finally block. Pre-bound to None so the
    # finally is safe even if an exception fires before streaming begins.
    subagent_events: _SubagentEventBuffer | None = None
    started = False
    stream_producer_lease_started = False

    async def _ensure_stream_producer_lease() -> None:
        nonlocal stream_producer_lease_started
        if stream_producer_lease_started:
            return
        start_producer_lease = _declared_bridge_method(
            bridge,
            "start_producer_lease",
        )
        if start_producer_lease is None:
            return
        tracked = await start_producer_lease(run_id)
        if not tracked:
            # A registration failure whose marker rollback was confirmed keeps
            # the historical conservative recovery behavior.
            return
        stream_producer_lease_started = True

    async def _finish_cancellation(
        action: str,
        *,
        restore_checkpoint: bool = True,
    ) -> None:
        nonlocal checkpoint_rollback_completed
        if record.ownership_lost:
            return
        from deerflow.sandbox.lease import cancel_sandbox_execution_lease_async

        cleanup_error = None
        try:
            await cancel_sandbox_execution_lease_async(runtime_ctx)
        except Exception:
            cleanup_error = "Sandbox process cleanup could not be confirmed"
            logger.warning("Run %s: %s", run_id, cleanup_error, exc_info=True)
        await _ensure_stream_producer_lease()
        await run_manager.set_finalizing(run_id, True)
        if record.ownership_lost:
            return
        if action == "rollback":
            record.rollback_finalization_pending = run_manager.heartbeat_enabled and run_manager._store is not None
            await run_manager.set_status(
                run_id,
                RunStatus.error,
                error=f"Rolled back by user; {cleanup_error}" if cleanup_error else "Rolled back by user",
                **({"persist": False} if record.rollback_finalization_pending else terminal_status_kwargs),
            )
            if record.ownership_lost:
                return
            if not restore_checkpoint:
                return
            try:
                checkpoint_rollback_completed = await _rollback_to_pre_run_checkpoint(
                    accessor=accessor,
                    checkpointer=checkpointer,
                    thread_id=thread_id,
                    run_id=run_id,
                    rollback_point=rollback_point,
                    snapshot_capture_failed=snapshot_capture_failed,
                )
                logger.info(
                    "Run %s rolled back to pre-run checkpoint %s",
                    run_id,
                    pre_run_checkpoint_id,
                )
            except Exception as exc:
                from deerflow.runtime.checkpointer.run_owned_saver import CheckpointOwnershipLostError

                if isinstance(exc, CheckpointOwnershipLostError):
                    await run_manager._mark_ownership_lost(
                        record,
                        reason="Checkpoint write lost its active run lease.",
                        require_active=False,
                    )
                    logger.warning("Run %s rollback lost checkpoint ownership: %s", run_id, exc)
                else:
                    logger.warning(
                        "Run %s cancellation rollback failed",
                        run_id,
                        exc_info=True,
                    )
        else:
            from deerflow.persistence.coordination.workers import WORKER_SHUTDOWN

            await _pin_run_checkpoint(record, checkpointer, invocation_id)

            await run_manager.set_status(
                run_id,
                RunStatus.interrupted,
                error=cleanup_error,
                stop_reason=WORKER_SHUTDOWN if record.coordination_shutdown else None,
                **terminal_status_kwargs,
            )
            logger.info("Run %s was cancelled", run_id)

    try:
        normalized_stream_modes = normalize_stream_modes(stream_modes)
        requested_modes: set[str] = set(normalized_stream_modes)
        lg_modes = to_langgraph_stream_modes(normalized_stream_modes)
        # Initialize the run-scoped journal before any fallible or cancellable
        # preflight work. Every terminal run with an event store must reach the
        # shared finally block with a journal available for its run.delivery
        # receipt, including checkpoint validation failures and cancellation
        # while waiting for an earlier run to finish finalizing.
        if event_store is not None:
            from deerflow.runtime.journal import RunJournal

            journal = RunJournal(
                run_id=run_id,
                thread_id=thread_id,
                event_store=event_store,
                admitted_messages=_graph_input_messages(graph_input),
                track_token_usage=getattr(run_events_config, "track_token_usage", True),
                user_id=record.user_id,
                progress_reporter=lambda snapshot: run_manager.update_run_progress(run_id, **snapshot),
            )
            if "messages-tuple" in requested_modes:
                partial_assistant_response = _PartialAssistantResponseAccumulator()

        # Keep cancellable preflight work under the worker's terminal guard so
        # cancellation cannot strand a pending RunRecord or stream subscriber.
        # Continuations keep their checkpointed projection and control input.
        if isinstance(graph_input, dict) and ctx.mcp_task_repo is not None and record.user_id is not None:
            try:
                if thread_incarnation is _THREAD_INCARNATION_UNSET:
                    raise RuntimeError("MCP task projection requires a server-owned thread incarnation")
                assert thread_incarnation is None or isinstance(thread_incarnation, str)
                task_rows = await ctx.mcp_task_repo.list_by_thread(
                    thread_id,
                    user_id=record.user_id,
                    thread_incarnation=thread_incarnation,
                    limit=20,
                )
                graph_input = {
                    **graph_input,
                    "background_tasks": _project_background_tasks(task_rows),
                }
            except Exception:
                logger.warning("Run %s: failed to project MCP task state", run_id, exc_info=True)

        await run_manager.wait_for_prior_finalizing(
            thread_id,
            run_id,
            abort_event=record.abort_event,
        )

        start_outcome = await run_manager.try_start(run_id)
        if start_outcome is not RunStartOutcome.started:
            if record.abort_event.is_set():
                await _finish_cancellation(
                    record.abort_action,
                    restore_checkpoint=False,
                )
            return
        started = True

        goal_wakeup = (record.metadata or {}).get("batch_goal_wakeup") if origin_kind_of(record.metadata) == "subagent_batch" else None
        if goal_wakeup is not None:
            if not await wake_goal_after_external_wait(checkpointer, thread_id, run_id, goal_wakeup):
                await run_manager.set_status(run_id, RunStatus.interrupted, stop_reason="goal_wakeup_superseded")
                return
        if ctx.verify_artifacts is not None:
            await ctx.verify_artifacts()

        if ctx.on_run_admitted is not None:
            try:
                await ctx.on_run_admitted(record, config)
            except Exception:
                logger.warning("Run admission hook failed for %s (non-fatal)", run_id, exc_info=True)

        task_id = lead_task_id(run_id)
        if extensions.needs_task_store:
            identity = TaskInfo(
                task_id=task_id,
                run_id=run_id,
                thread_id=thread_id,
                kind="lead",
                agent_name=record.assistant_id,
                metadata=read_only_copy(record.metadata),
            )
            task_store = ExtensionData(task_id)
            # Seed the identity for every hook handed this store, not only
            # lifecycle contributors: compaction events are named from it.
            task_store.set(identity)
            # A lifecycle contributor always implies a task store.
            if extensions.has_task_lifecycle:
                task_info = identity
                await notify_task_start(
                    extensions,
                    task_store,
                    task_info,
                    timeout=_EXTENSION_TASK_NOTIFY_TIMEOUT_SECONDS,
                )

        if not record.ownership_lost and thread_store is not None:
            try:
                await thread_store.update_status(thread_id, "running")
            except Exception:
                logger.debug("Failed to update thread_meta status for %s (non-fatal)", thread_id)
        mode = ctx.checkpoint_channel_mode
        inject_checkpoint_mode(config, mode)
        checkpoint_config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
            }
        }
        if checkpointer is not None:
            await aensure_checkpoint_mode_compatible(
                checkpointer,
                checkpoint_config,
                mode,
            )
            configurable = config["configurable"]
            selected_configurable = {
                "thread_id": thread_id,
                "checkpoint_ns": configurable.get("checkpoint_ns", ""),
            }
            for selector_key in ("checkpoint_id", "checkpoint_map"):
                if selector_key in configurable:
                    selected_configurable[selector_key] = configurable[selector_key]
            selected_checkpoint_config = {
                "configurable": selected_configurable,
            }
            if selected_checkpoint_config != checkpoint_config:
                await aensure_checkpoint_mode_compatible(
                    checkpointer,
                    selected_checkpoint_config,
                    mode,
                )

        persist_completion = True

        if event_store is not None:
            workspace_changes_user_id = get_effective_user_id()
            # Resolved once per run so the pre-run snapshot, the post-run
            # delivery scan, and the workspace-changes scan all agree on the
            # same exclusion set.
            workspace_excluded_dir_names = _workspace_excluded_dir_names(ctx.app_config)
            try:
                pre_run_workspace_snapshot = await capture_workspace_snapshot(
                    thread_id,
                    user_id=workspace_changes_user_id,
                    extra_excluded_dir_names=workspace_excluded_dir_names,
                )
            except Exception:
                logger.warning("Could not capture pre-run workspace snapshot for run %s", run_id, exc_info=True)

        # 2. Publish metadata — useStream needs both run_id AND thread_id
        await bridge.publish(
            run_id,
            "metadata",
            {
                "run_id": run_id,
                "thread_id": thread_id,
            },
        )

        # 3. Build the agent
        from langchain_core.runnables import RunnableConfig
        from langgraph.runtime import Runtime

        # Inject runtime context so middlewares and tools (via ToolRuntime.context) can
        # access thread-level data. langgraph-cli does this automatically; we must do it
        # manually here because we drive the graph through ``agent.astream(config=...)``
        # without passing the official ``context=`` parameter.
        hitl_app_config = ctx.app_config
        # The v1 node consumes its own pause. Enabling the v2 hook here would
        # also deny new tool calls during goal continuation.
        v2_reject_resume = not ctx.legacy_approval_rejection and _is_all_reject_hitl_resume(graph_input)
        if hitl_app_config is None and v2_reject_resume:
            hitl_app_config = get_app_config()
        hitl_config = getattr(hitl_app_config, "hitl_approval", None)
        hitl_resume_escape = hitl_config is not None and not hitl_config.enabled and v2_reject_resume
        agent_app_config = ctx.app_config
        if hitl_resume_escape:
            agent_app_config = hitl_app_config.model_copy(deep=True)
            agent_app_config.hitl_approval.enabled = True
            agent_app_config.hitl_approval._reject_only = True
        runtime_ctx = _build_runtime_context(
            thread_id,
            run_id,
            config.get("context"),
            agent_app_config,
            task_store,
            extensions,
            ctx.conversation_reader,
            ctx.agent_runs,
            thread_incarnation=thread_incarnation,
            scheduler_capability=ctx.scheduler_capability,
            agent_mcp_authority=ctx.agent_mcp_authority,
            mcp_browser_user=ctx.mcp_browser_user,
        )
        # A disabled all-reject escape still needs the HITL hook to consume the
        # pending interrupt. The assembly marker makes that hook deny rather
        # than pause again; all other runs cannot inject this internal mode.
        if ctx.legacy_approval_rejection:
            runtime_ctx["_legacy_approval_rejection"] = True
        runtime_ctx.pop("_hitl_disabled_resume_escape", None)
        if hitl_resume_escape:
            runtime_ctx["_hitl_disabled_resume_escape"] = True
        register_sandbox_prewarm_cleanup(runtime_ctx)
        # Bind every checkpoint produced by this run to the effective agent
        # identity that produced its state. Manual compaction uses only this
        # server-overwritten value for memory policy; request metadata cannot
        # forge it, and an explicit default sentinel distinguishes new default
        # checkpoints from unbound legacy state.
        if "agent_name" in runtime_ctx:
            checkpoint_agent_name = runtime_ctx["agent_name"]
        else:
            configurable = config.get("configurable")
            checkpoint_agent_name = configurable.get("agent_name") if isinstance(configurable, dict) else None
        checkpoint_metadata = config.get("metadata")
        if not isinstance(checkpoint_metadata, dict):
            checkpoint_metadata = {}
            config["metadata"] = checkpoint_metadata
        checkpoint_metadata[CHECKPOINT_AGENT_NAME_METADATA_KEY] = DEFAULT_AGENT_NAME_METADATA_VALUE if checkpoint_agent_name is None else checkpoint_agent_name
        if thread_capability_scope is not None:
            scope = thread_capability_scope
            if checkpointer is not None and _is_resume_command_input(graph_input):
                paused = await checkpointer.aget_tuple(selected_checkpoint_config)
                if paused is not None and CHECKPOINT_SCOPE_METADATA_KEY in paused.metadata:
                    scope = ThreadCapabilityScope.from_checkpoint_value(paused.metadata[CHECKPOINT_SCOPE_METADATA_KEY])
            runtime_ctx[THREAD_SCOPE_CONTEXT_KEY] = scope
            # LangGraph only carries scalar config metadata into checkpoints.
            checkpoint_metadata[CHECKPOINT_SCOPE_METADATA_KEY] = scope.model_dump_json()
        from deerflow.persistence.coordination.workers import RUN_GRANT_METADATA, WORKER_CHECKPOINT_RUN

        if (record.metadata or {}).get(RUN_GRANT_METADATA):
            checkpoint_metadata[WORKER_CHECKPOINT_RUN] = run_id
        _pin_admission_project_context(config, runtime_ctx)
        if knowledge_scope is not None:
            runtime_ctx[KNOWLEDGE_SCOPE_RUNTIME_KEY] = execution_scope(knowledge_scope)
        deerflow_trace_id = _bind_trace_id(config, runtime_ctx)
        # Expose the run-scoped journal under a sentinel key so middleware can
        # write audit events (e.g. SafetyFinishReasonMiddleware recording
        # suppressed tool calls). Double-underscore prefix marks it as a
        # runtime-internal channel; user code must not depend on the key name.
        if journal is not None:
            runtime_ctx["__run_journal"] = journal
        if ctx.agent_runs is not None and run_manager.input_store is not None and not runtime_ctx.get("non_interactive"):
            from .input_control import RunInputControl
            from .inputs import INPUT_CONTEXT_KEY, RunInputs

            def record_deferred_result(message):
                if journal is not None and not record.ownership_lost:
                    journal.record_deferred_task_result(message)

            def record_steered_response(message):
                if journal is not None and not record.ownership_lost:
                    journal.record_steered_response(message)

            input_control = RunInputControl(
                RunInputs(run_manager.input_store, run_id, record.user_id, run_manager.worker_id),
                agent_runs=ctx.agent_runs,
                thread_id=thread_id,
                checkpointer=checkpointer,
                on_result=record_deferred_result,
                on_replan=record_steered_response,
            )
            runtime_ctx[INPUT_CONTEXT_KEY] = input_control
        if ctx.approval_store is not None and hitl_config is not None and hitl_config.enabled and isinstance(thread_incarnation, str) and record.user_id:
            from deerflow.approvals.policy import resolve_mode
            from deerflow.approvals.runtime import ApprovalRuntime

            approval_runtime = ApprovalRuntime(
                ctx.approval_store,
                scope=(record.user_id, thread_id, thread_incarnation),
                run_id=run_id,
                mode=resolve_mode(hitl_config, runtime_ctx),
                timeout=hitl_config.child_approval_timeout_seconds,
                record=record,
                journal=journal,
                interactive=resolve_run_interaction_policy({"context": runtime_ctx}).allows_clarification and origin_kind_of(record.metadata) is None,
            )
            runtime_ctx["__tool_approval_runtime"] = approval_runtime
        _install_runtime_context(config, runtime_ctx)
        runtime = Runtime(context=cast(Any, runtime_ctx), store=store)
        config.setdefault("configurable", {})["__pregel_runtime"] = runtime

        # Inject RunJournal as a LangChain callback handler.
        # on_llm_end captures token usage; on_chain_start/end captures lifecycle.
        if journal is not None:
            config.setdefault("callbacks", []).append(journal)

        # Resolve after runtime context installation so context/configurable reflect
        # the agent name that this run will actually execute.
        config.setdefault("run_name", resolve_root_run_name(config, record.assistant_id))
        initial_runnable_config = RunnableConfig(**config)
        runnable_configs.append(initial_runnable_config)

        def _continuation_runnable_config() -> RunnableConfig:
            continuation_config = dict(config)
            configurable = dict(continuation_config.get("configurable", {}) or {})
            configurable["checkpoint_ns"] = ""
            configurable.pop("checkpoint_id", None)
            configurable.pop("checkpoint_map", None)
            if runtime_ctx.pop(MCP_BROWSER_USER_CONTEXT_KEY, None) is not None:
                # The worker can continue a Goal after the interactive turn.
                # Keep the same runtime state but retire browser-only authority.
                continuation_config["context"].pop(MCP_BROWSER_USER_CONTEXT_KEY, None)
            continuation_config["configurable"] = configurable
            continuation = RunnableConfig(**continuation_config)
            runnable_configs.append(continuation)
            return continuation

        agent_factory_kwargs: dict[str, Any] = {"config": initial_runnable_config}
        if agent_app_config is not None and _agent_factory_supports_app_config(agent_factory):
            agent_factory_kwargs["app_config"] = agent_app_config
        from deerflow.extensions import bind_agent_build_extensions
        from deerflow.runtime.assembly_evidence import capture_assembly, project_assembly_evidence

        with bind_agent_build_extensions(extensions), capture_assembly():
            # Assemble off-loop: agent construction re-enters
            # get_available_tools(), which may block on MCP cache
            # initialization — it must not stall the calling event loop
            # (issue #5172).
            agent_result = await run_assembly(agent_factory, **agent_factory_kwargs)
            agent = _agent_graph(agent_result)
        # The marker is only for the assembly's precedence decision; pop it
        # before the runnable config reaches LangGraph or any continuation copy.
        config.pop(RECURSION_LIMIT_EXPLICIT_CONFIG_KEY, None)
        initial_runnable_config.pop(RECURSION_LIMIT_EXPLICIT_CONFIG_KEY, None)
        from deerflow.agents.lead_agent.agent import LeadAgentAssembly

        lead_max_turns = None
        if isinstance(agent_result, LeadAgentAssembly):
            evidence = project_assembly_evidence(agent_result.descriptor, thread_id=thread_id, run_id=run_id)
            if evidence is not None:
                await run_manager.record_assembly_evidence(run_id, evidence)
            # The assembly resolved precedence before building its descriptor;
            # apply the same effective budget to the configs the graph runs with
            # so run evidence and the runnable config agree.
            if agent_result.recursion_limit is not None:
                config["recursion_limit"] = agent_result.recursion_limit
                initial_runnable_config["recursion_limit"] = agent_result.recursion_limit
            lead_max_turns = agent_result.max_turns
            if lead_max_turns is not None:
                # One turn budget per run. Each Goal continuation is a new graph
                # invocation on the same run, so the count lives in the run's
                # context rather than in graph state; a new run starts from zero.
                runtime_ctx[LEAD_TURN_BUDGET_CONTEXT_KEY] = {"used": 0}
                _install_runtime_context(config, runtime_ctx)

        # Assembly resolves request, agent, and authorization fallbacks. Trace the
        # model that will run, rather than the model name originally requested.
        effective_model = _assembled_model_name(agent_result) or record.model_name
        for trace_config in (config, initial_runnable_config):
            inject_langfuse_metadata(
                trace_config,
                thread_id=thread_id,
                user_id=resolve_runtime_user_id(runtime),
                assistant_id=record.assistant_id,
                model_name=effective_model,
                environment=os.environ.get("DEER_FLOW_ENV") or os.environ.get("ENVIRONMENT"),
                deerflow_trace_id=deerflow_trace_id,
            )

        accessor = CheckpointStateAccessor.bind(
            agent,
            checkpointer,
            store=store,
            mode=mode,
        )

        # Capture the pre-run rollback point (materialized state + raw pending
        # writes) before this run mutates the thread. Raw checkpoint blobs
        # cannot reconstruct Delta-channel messages (their checkpoints omit
        # channel_values), so rollback forks the pre-run lineage through the
        # graph and needs the materialized messages up front. Any capture
        # failure disables rollback: restoring an empty or partial message
        # history would silently truncate the thread.
        if checkpointer is not None:
            # A previous successful run may still be persisting duration
            # metadata after its active admission slot is released. Share its
            # checkpoint lock so the rollback snapshot and any resume rewrite
            # are one uninterrupted read/write sequence against the head.
            async with _checkpoint_thread_lock(thread_id):
                try:
                    rollback_point = await _capture_rollback_point(accessor, checkpointer, checkpoint_config)
                except Exception:
                    logger.warning("Could not capture pre-run checkpoint snapshot for run %s", run_id, exc_info=True)
                else:
                    # Only a completed capture proves what the pre-run state was.
                    # ``None`` now unambiguously means the thread had no
                    # checkpoint, so rollback may safely reset it to empty.
                    snapshot_capture_failed = False
                if rollback_point is not None:
                    pre_run_checkpoint_id = rollback_point.config.get("configurable", {}).get("checkpoint_id")
                    pre_existing_message_ids = _collect_pre_existing_message_ids({"messages": list(rollback_point.messages)})

                # Recover both execution and journal ownership from the same
                # live pause. A recent-history scan can miss a deep backfill.
                verified_worker_pause_id = None
                target = config.get("configurable", {})
                if resolve_approval := getattr(ctx, "resolve_worker_approval", None):
                    selected_id = target.get("checkpoint_id")
                    if not selected_id or target.get("checkpoint_ns") or not v2_reject_resume:
                        raise CheckpointResumeRejected(f"Run {run_id} cannot recover this worker approval")
                    actions = await resolve_approval(checkpointer, thread_id, selected_id, graph_input.resume)
                    if not actions:
                        raise CheckpointResumeRejected(f"Run {run_id} no longer targets the pending worker approval")
                    verified_worker_pause_id = selected_id
                else:
                    actions = [] if ctx.legacy_approval_rejection else await _pending_hitl_resume_actions(checkpointer, checkpoint_config, graph_input)
                if journal is not None and actions:
                    journal.adopt_resumed_tool_calls(_hitl_action_calls(actions))

                # Only normal user turns on the current head inherit pending
                # results. Check the selector before delta replay consumes it.
                if rollback_point is not None and not _is_edit_replay_run(record) and not target.get("checkpoint_id") and not target.get("checkpoint_ns"):
                    incoming = _graph_input_messages(graph_input)
                    if isinstance(graph_input, dict) and incoming and all(isinstance(message, HumanMessage) for message in incoming):
                        if updates := _pending_tool_updates(rollback_point, agent):
                            graph_input = {**updates, **graph_input, "messages": [*updates["messages"], *incoming]}

                # Full-mode replay selects an older checkpoint directly in the
                # graph config instead of rewriting through the delta path, so
                # the head snapshot above is not the state those runs start
                # from. Use the selected checkpoint's messages as the current-
                # run boundary; otherwise a replayed user message that reuses
                # its client-provided ID would look pre-existing and be skipped
                # by current-run consumers such as dynamic-context injection.
                if mode == "full":
                    selected_configurable = config.get("configurable")
                    selected_checkpoint_id = selected_configurable.get("checkpoint_id") if isinstance(selected_configurable, dict) else None
                    if isinstance(selected_checkpoint_id, str) and selected_checkpoint_id and not selected_configurable.get("checkpoint_ns") and selected_checkpoint_id != pre_run_checkpoint_id:
                        try:
                            selected_snapshot = await accessor.aget(
                                {
                                    "configurable": {
                                        "thread_id": thread_id,
                                        "checkpoint_ns": "",
                                        "checkpoint_id": selected_checkpoint_id,
                                    }
                                }
                            )
                        except Exception:
                            logger.warning(
                                "Could not materialize selected checkpoint %s for run %s",
                                selected_checkpoint_id,
                                run_id,
                                exc_info=True,
                            )
                        else:
                            selected_values = getattr(selected_snapshot, "values", None) or {}
                            selected_messages = selected_values.get("messages") if isinstance(selected_values, dict) else None
                            if isinstance(selected_messages, list):
                                pre_existing_message_ids = _collect_pre_existing_message_ids({"messages": selected_messages})

                # Resuming from an older checkpoint is a fork, and a delta fork
                # materializes the abandoned sibling's writes back into state
                # (#4458). Rewrite it as a linear head write *after* the rollback
                # point is captured, so cancel-with-rollback still restores the
                # real pre-run head rather than the rolled-back one.
                resumed_messages = await _linearize_delta_checkpoint_resume(
                    accessor=accessor,
                    checkpointer=checkpointer,
                    config=config,
                    thread_id=thread_id,
                    run_id=run_id,
                    resume_command=graph_input is None or _is_resume_command_input(graph_input),
                    verified_worker_pause_id=verified_worker_pause_id,
                )
            if resumed_messages is not None:
                # The graph now starts from the selected state, so the
                # current-run message boundary is that state, not the head we
                # captured for rollback.
                pre_existing_message_ids = _collect_pre_existing_message_ids({"messages": list(resumed_messages)})
                initial_runnable_config = RunnableConfig(**config)
                runnable_configs.append(initial_runnable_config)

        runtime_ctx[CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY] = frozenset(pre_existing_message_ids)
        _install_runtime_context(config, runtime_ctx)

        scheduled_objective = _scheduled_goal_objective(record, ctx.scheduled_task_runtime)
        if scheduled_objective is not None:
            # Track the instance before admitting the write: synchronous saver
            # commits are drained even if host cancellation arrives mid-write.
            scheduled_goal = build_goal_state(scheduled_objective, now=canonical_run_created_at(record.created_at))
            record.scheduled_goal_cleanup_pending = True
            terminal_status_kwargs["persist"] = False
            try:
                await _install_scheduled_goal(checkpointer=checkpointer, accessor=accessor, thread_id=thread_id, goal=scheduled_goal)
            except GoalWriteConflict:
                # Rejected before the write was admitted. Even an equal goal
                # snapshot belongs to its original writer, never this run.
                scheduled_goal = None
                record.scheduled_goal_cleanup_pending = False
                if not stage_terminal:
                    terminal_status_kwargs.pop("persist", None)
                raise

        if scheduled_goal is None:
            await _clear_stale_scheduled_goal(record=record, run_manager=run_manager, bridge=bridge, checkpointer=checkpointer, accessor=accessor)

        # Full-mode replay keeps its historical message fork, but the owner's
        # current goal and budget must win. Read after scheduled-goal preflight
        # so a cleaned-up occurrence goal cannot be reintroduced by the input.
        configurable = config.get("configurable", {})
        selected_checkpoint_id = configurable.get("checkpoint_id")
        if checkpointer is not None and mode == "full" and isinstance(graph_input, dict) and isinstance(selected_checkpoint_id, str) and selected_checkpoint_id and not configurable.get("checkpoint_ns"):
            async with _checkpoint_thread_lock(thread_id):
                current = await accessor.aget(checkpoint_config)
                if _checkpoint_id(current) != selected_checkpoint_id:
                    current_values = getattr(current, "values", None) or {}
                    graph_input = dict(graph_input)
                    if graph_input.get("goal") is None:
                        # merge_goal ignores plain None, including a goal that
                        # the user cleared or completed after the selected turn.
                        graph_input["goal"] = Overwrite(copy.deepcopy(current_values.get("goal")))
                    graph_input["goal_outcome"] = None

        # Persist the model assembly resolved — the default when the request
        # named none, or a fallback when the requested model is unavailable —
        # so the stored model_name reflects the actual model used (#3109).
        if effective_model and effective_model != record.model_name:
            await run_manager.update_model_name(record.run_id, effective_model)

        # 4. Attach checkpointer and store
        if checkpointer is not None:
            agent.checkpointer = checkpointer
        if store is not None:
            agent.store = store

        # 5. Set interrupt nodes
        if interrupt_before:
            agent.interrupt_before_nodes = interrupt_before
        if interrupt_after:
            agent.interrupt_after_nodes = interrupt_after

        logger.info("Run %s: streaming with modes %s (requested: %s)", run_id, lg_modes, requested_modes)

        # Buffer subagent step events and persist them in batches (#3779) instead
        # of one low-frequency put() per step on the hot stream loop. Flushed in
        # the finally block so buffered steps survive abort/exception paths too.
        subagent_events = _SubagentEventBuffer(event_store, thread_id, run_id)

        def _get_goal_evaluator_model() -> Any:
            nonlocal goal_evaluator_model
            if goal_evaluator_model is None:
                goal_evaluator_model = create_goal_evaluator_model(
                    model_name=record.model_name,
                    app_config=ctx.app_config,
                )
            return goal_evaluator_model

        # Built once per run, not per _stream_once call: goal continuations
        # re-enter the stream and would otherwise discard the resolved seqs.
        seq_stamper = _build_seq_stamper(event_store, thread_id, journal) if "values" in requested_modes else None

        def observe_stream_pause(mode: str, chunk: Any, namespace: tuple[str, ...]) -> None:
            nonlocal streamed_input_request
            if namespace or mode not in {"values", "updates"} or not isinstance(chunk, Mapping):
                return
            if mode == "values":
                streamed_interrupts.clear()
            if not streamed_input_request:
                # A state frame flags the question; the final snapshot confirms it.
                for update in (chunk,) if mode == "values" else chunk.values():
                    messages = update.get("messages") if isinstance(update, Mapping) else None
                    if isinstance(messages, list) and _ends_on_human_input_request(messages):
                        streamed_input_request = True
                        break
            interrupts = chunk.get("__interrupt__")
            if not interrupts:
                return
            streamed_interrupts.extend(interrupts if isinstance(interrupts, (list, tuple)) else [interrupts])

        def remember_approval(interrupts: Any) -> None:
            from deerflow.approvals.protocol import combine_approval_payloads

            payloads = []
            for pending_interrupt in interrupts:
                value = pending_interrupt.get("value") if isinstance(pending_interrupt, Mapping) else getattr(pending_interrupt, "value", None)
                if isinstance(value, dict) and value.get("kind") == "hitl_approval":
                    payloads.append(value)
            if payloads:
                # The memory store can still hold the original metadata mapping.
                record.metadata = {**record.metadata, "hitl_approval": combine_approval_payloads(payloads)}

        async def detect_pending_pause() -> None:
            nonlocal pending_pause
            if pending_pause or record.abort_event.is_set():
                return
            # Values/update frames expose interrupts directly, so disabled HITL
            # keeps the old hot path there. Message-only streams need the snapshot
            # fallback for generic (non-HITL) interrupts as well.
            hitl_enabled = bool(hitl_config is not None and hitl_config.enabled)
            if streamed_interrupts and not hitl_enabled:
                pending_pause = True
                remember_approval(streamed_interrupts)
                return
            if not hitl_enabled and {"values", "updates"} & requested_modes:
                return
            snapshot_capable = accessor is not None and accessor.checkpointer is not None and callable(getattr(getattr(accessor, "graph", None), "aget_state", None))
            if not snapshot_capable:
                if streamed_interrupts:
                    pending_pause = True
                    remember_approval(streamed_interrupts)
                return
            snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
            snapshot_tasks = getattr(snapshot, "tasks", None) or ()
            pending_pause = any(getattr(task, "interrupts", ()) for task in snapshot_tasks)
            if pending_pause:
                remember_approval([item for task in snapshot_tasks for item in (getattr(task, "interrupts", ()) or ())])
            elif streamed_interrupts:
                pending_pause = True
                remember_approval(streamed_interrupts)

        async def prepare_final_output(schema: str) -> dict[str, Any] | None:
            from deerflow.runtime.runs.structured_output import format_final_response

            if pending_pause or detected_input_request or (record.goal_verdict or {}).get("stand_down_reason") == "blocked:needs_user_input":
                return {"output_status": "needs_input"}
            if not record.final_checkpoint_id or snapshot_capture_failed or (goal_participated and goal_completion is None):
                return None
            snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": record.final_checkpoint_id}})
            if _checkpoint_id(snapshot) != record.final_checkpoint_id:
                return None
            messages = snapshot.values.get("messages") or []
            if snapshot.interrupts or (snapshot.next and (interrupt_before or interrupt_after)) or _ends_on_human_input_request(messages):
                return {"output_status": "needs_input"}
            if snapshot.next or snapshot.tasks or record.abort_event.is_set() or record.ownership_lost:
                return None
            answer = _final_run_answer(messages, pre_existing_message_ids, graph_input)
            if not answer:
                return None
            return await format_final_response(schema, answer, app_config=ctx.app_config, model_name=effective_model, thread_id=thread_id, journal=journal)

        def _fallback_scope(chunk: Any, mode: str) -> set[str] | None:
            """Message IDs allowed to decide this run's fallback for one frame.

            ``None`` means this frame only establishes the boundary and must not
            latch a fallback. Without a captured pre-run snapshot, the first values
            frame can be entirely replayed history; later frames are compared
            against that baseline.
            """
            nonlocal fallback_boundary_ids
            if not snapshot_capture_failed or checkpointer is None:
                return pre_existing_message_ids
            if mode in {"checkpoints", "debug"}:
                # Introspection snapshots can contain the full pre-run state.
                # They seed the boundary but never decide the current status.
                fallback_boundary_ids = (fallback_boundary_ids or set()) | _collect_message_ids_deep(chunk)
                return None
            if mode not in {"values", "updates"}:
                return pre_existing_message_ids
            if fallback_boundary_ids is None:
                # Establish the boundary even when the frame is empty: a new
                # thread's first message-bearing frame can be the current fallback.
                fallback_boundary_ids = _collect_message_ids_deep(chunk)
                return None
            return pre_existing_message_ids | fallback_boundary_ids

        async def _stream_once(input_payload: Any, stream_config: RunnableConfig) -> None:
            nonlocal invocation_id, llm_error_fallback_message
            if input_control is not None:
                await input_control.inputs.reopen()
            file_tool_chunk_batcher = _LargeFileToolChunkBatcher() if "messages-tuple" in requested_modes else None
            # A Goal continuation is a distinct graph invocation on the same run and thread.
            invocation = uuid4()
            invocation_id = invocation.hex
            if input_control is not None:
                input_control.invocation_id = invocation_id
            stream_config["metadata"] = {**(stream_config.get("metadata") or {}), _GRAPH_INVOCATION_KEY: invocation_id}
            if journal is not None:
                root_id = stream_config.get("run_id") or invocation
                stream_config["run_id"] = root_id
                journal.step_limit_root = root_id
            try:
                async with _checkpoint_thread_lock(thread_id):
                    if len(lg_modes) == 1 and not stream_subgraphs:
                        # Single mode, no subgraphs: astream yields raw chunks
                        single_mode = lg_modes[0]
                        stream = agent.astream(input_payload, config=stream_config, stream_mode=single_mode)
                        broke_on_abort = False
                        try:
                            async for chunk in _graph_stream_events(stream, accessor, thread_id, invocation_id, journal):
                                if record.abort_event.is_set():
                                    broke_on_abort = True
                                    logger.info("Run %s abort requested — stopping", run_id)
                                    break
                                if single_mode != "custom":
                                    # Custom frames carry task_* events whose payload can hold a delegated
                                    # subagent's messages; see the multi-mode branch below.
                                    scope_ids = _fallback_scope(chunk, single_mode)
                                    if scope_ids is not None:
                                        llm_error_fallback_message = llm_error_fallback_message or _extract_llm_error_fallback_message(chunk, scope_ids)
                                sse_event = _lg_mode_to_sse_event(single_mode)
                                single_payload = serialize(chunk, mode=single_mode)
                                if single_mode == "values" and seq_stamper is not None:
                                    single_payload = await seq_stamper.stamp(single_payload)
                                if single_mode == "messages" and partial_assistant_response is not None:
                                    await partial_assistant_response.publish(bridge, run_id, sse_event, single_payload, chunk)
                                else:
                                    await bridge.publish(run_id, sse_event, single_payload)
                                observe_stream_pause(single_mode, chunk, ())
                                if single_mode == "custom":
                                    await subagent_events.add(chunk)
                        finally:
                            close_error = sys.exception()
                            try:
                                await close_agent_stream(stream)
                            except asyncio.CancelledError as exc:
                                _log_cancelled_stream_close_failure(
                                    exc,
                                    run_id=run_id,
                                    abort_requested=broke_on_abort or record.abort_event.is_set(),
                                )
                                raise
                            except Exception:
                                abort_requested = broke_on_abort or record.abort_event.is_set()
                                if close_error is None and not abort_requested:
                                    raise
                                if abort_requested:
                                    logger.warning("Could not close aborted agent stream for run %s", run_id, exc_info=True)
                                else:
                                    logger.debug("Could not close agent stream for run %s", run_id, exc_info=True)
                        return
                    # Multiple modes or subgraphs: astream yields tuples
                    stream = agent.astream(
                        input_payload,
                        config=stream_config,
                        stream_mode=lg_modes,
                        subgraphs=stream_subgraphs,
                    )
                    broke_on_abort = False
                    try:
                        async for item in _graph_stream_events(stream, accessor, thread_id, invocation_id, journal):
                            if record.abort_event.is_set():
                                broke_on_abort = True
                                logger.info("Run %s abort requested — stopping", run_id)
                                break

                            mode, chunk, namespace = _unpack_stream_item(item, lg_modes, stream_subgraphs)
                            if mode is None:
                                continue

                            if not namespace and mode != "custom":
                                # Only root-graph frames may decide the parent run's error
                                # fallback: a delegated subagent's marked fallback is the
                                # executor's to map (task_failed), not this run's. That
                                # includes the child messages task_running custom events
                                # carry, which are root frames too.
                                scope_ids = _fallback_scope(chunk, mode)
                                if scope_ids is not None:
                                    llm_error_fallback_message = llm_error_fallback_message or _extract_llm_error_fallback_message(chunk, scope_ids)
                            observe_stream_pause(mode, chunk, namespace)
                            await _publish_stream_item(
                                bridge=bridge,
                                run_id=run_id,
                                mode=mode,
                                chunk=chunk,
                                namespace=namespace,
                                file_tool_chunk_batcher=file_tool_chunk_batcher,
                                subagent_events=subagent_events,
                                seq_stamper=seq_stamper,
                                partial_assistant_response=partial_assistant_response,
                            )
                    finally:
                        close_error = sys.exception()
                        try:
                            await close_agent_stream(stream)
                        except asyncio.CancelledError as exc:
                            _log_cancelled_stream_close_failure(
                                exc,
                                run_id=run_id,
                                abort_requested=broke_on_abort or record.abort_event.is_set(),
                            )
                            raise
                        except Exception:
                            abort_requested = broke_on_abort or record.abort_event.is_set()
                            if close_error is None and not abort_requested:
                                raise
                            if abort_requested:
                                logger.warning("Could not close aborted agent stream for run %s", run_id, exc_info=True)
                            else:
                                logger.debug("Could not close agent stream for run %s", run_id, exc_info=True)
            finally:
                if journal is not None:
                    journal.step_limit_root = None
                stream_error = sys.exception()
                flush = _declared_bridge_method(bridge, "flush_worker_messages") if "messages" in lg_modes else None
                interrupted = record.abort_event.is_set() or isinstance(stream_error, asyncio.CancelledError)
                try:
                    if file_tool_chunk_batcher is not None:
                        for publish_chunk in file_tool_chunk_batcher.finish():
                            # A final tool fragment cannot wait indefinitely for
                            # a slot behind a stalled, full Redis queue.
                            if interrupted and flush is not None:
                                await flush(run_id, interrupted=True)
                            await bridge.publish(run_id, "messages", serialize(publish_chunk, mode="messages"))
                except Exception:
                    if stream_error is None and not interrupted:
                        raise
                    logger.debug("Could not flush pending file-tool chunks for run %s", run_id, exc_info=True)
                finally:
                    if flush is not None:
                        active_error = sys.exception()
                        try:
                            await flush(run_id, interrupted=record.abort_event.is_set() or isinstance(active_error, asyncio.CancelledError))
                        except Exception:
                            if active_error is None and not record.abort_event.is_set():
                                raise
                            logger.warning("Stream write failed while stopping run %s", run_id, exc_info=True)

        # 7. Stream the requested turn, then optionally continue hidden goal turns.
        # Clear any stale stop_reason before the first (user-visible) turn only.
        # Continuation turns preserve a cap reason from the user turn: a run that
        # hits a cap during the user turn IS capped even if hidden goal-evaluator
        # turns complete cleanly afterward (#4176 review).
        if isinstance(runtime.context, dict):
            runtime.context.pop("stop_reason", None)

        def mark_goal_participation(_goal: GoalState | None) -> None:
            """Record that this run took part in a goal, before evaluation persists.

            The verdict callback only fires after the checkpoint write succeeds,
            so a transient write failure must not downgrade delivery enforcement
            to advisory for a run that actually took part in a goal. ``None``
            means the goal state could not be read: unknown is not absent, so
            delivery stays required.
            """
            nonlocal goal_participated
            goal_participated = True

        def capture_goal_verdict(evaluated_goal: GoalState, evaluation: GoalEvaluation, stand_down_reason: str | None) -> None:
            nonlocal final_goal_verdict
            if scheduled_goal is not None and not _goal_instance_matches(scheduled_goal, evaluated_goal):
                return
            final_goal_verdict = dict(evaluation)
            final_goal_verdict["relied_on_assumption"] = bool(evaluation.get("relied_on_assumption", False)) if evaluation["satisfied"] else False
            # Hidden goal turns this run took; the task page shows the count.
            final_goal_verdict["continuations"] = int(evaluated_goal.get("continuation_count", 0))
            if stand_down_reason:
                final_goal_verdict["stand_down_reason"] = stand_down_reason
                if stand_down_reason.startswith("thread_changed"):
                    final_goal_verdict.update(satisfied=False, blocker="missing_evidence", relied_on_assumption=False)

        evidence_execution_started = True
        await _stream_once(graph_input, initial_runnable_config)
        if input_control is not None:
            await input_control.confirm_checkpoint()
        await detect_pending_pause()
        while not pending_pause and not record.abort_event.is_set() and not llm_error_fallback_message and (journal is None or not journal.had_llm_error_fallback):
            continuation_input = await _prepare_goal_continuation_input(
                bridge=bridge,
                accessor=accessor,
                checkpointer=checkpointer,
                thread_id=thread_id,
                run_id=run_id,
                model_name=record.model_name,
                app_config=ctx.app_config,
                evaluator_model_factory=_get_goal_evaluator_model,
                abort_event=record.abort_event,
                user_id=resolve_runtime_user_id(runtime),
                deerflow_trace_id=deerflow_trace_id,
                task_store=task_store,
                extensions=extensions,
                run_stop_reason=runtime.context.get("stop_reason") if isinstance(runtime.context, dict) else None,
                turn_budget_exhausted=lead_max_turns is not None and runtime_ctx[LEAD_TURN_BUDGET_CONTEXT_KEY]["used"] >= lead_max_turns,
                interaction_policy=resolve_run_interaction_policy(config),
                expected_goal=scheduled_goal,
                verdict_callback=capture_goal_verdict,
                participation_callback=mark_goal_participation,
                usage_callback=journal.record_external_llm_usage_records if journal is not None else None,
            )
            if isinstance(continuation_input, _GoalCompletionCandidate):
                goal_completion = continuation_input
                break
            if continuation_input is None or record.abort_event.is_set():
                break
            await _stream_once(continuation_input, _continuation_runnable_config())
            await detect_pending_pause()

        record.goal_verdict = final_goal_verdict

        # 8. Final status
        await _ensure_stream_producer_lease()
        stop_reason = runtime_ctx.get("stop_reason")
        if record.abort_event.is_set():
            await _finish_cancellation(record.abort_action)
        elif llm_error_fallback_message or (journal is not None and journal.had_llm_error_fallback):
            # Deliberately no `error` frame here, unlike the delivery check below.
            # The fallback was streamed and stored as a visible assistant message
            # carrying the provider failure (tagged `deerflow_error_fallback`), so
            # this turn never looked like a silent success; a frame would only
            # duplicate that notice. The record still commits `error` for
            # accounting and retry purposes.
            error_msg = llm_error_fallback_message
            if error_msg is None and journal is not None:
                error_msg = journal.llm_error_fallback_message
            error_msg = error_msg or "LLM provider failed after retries"
            await _ensure_finalizing_before_edit_failure(run_manager, record)
            if stop_reason in GOAL_RUN_HARD_STOP_REASONS:
                from deerflow.sandbox.lease import cancel_sandbox_execution_lease_async

                try:
                    await cancel_sandbox_execution_lease_async(runtime_ctx)
                except Exception:
                    logger.warning("Failed to stop commands after provider fallback for run %s", run_id, exc_info=True)
            cancel_action = await run_manager.set_status_if_not_cancelled(
                run_id,
                RunStatus.error,
                error=error_msg,
                stop_reason=stop_reason if stop_reason in GOAL_RUN_HARD_STOP_REASONS else None,
                **terminal_status_kwargs,
            )
            if cancel_action is not None:
                await _finish_cancellation(cancel_action)
        else:
            # Guard middlewares that hard-stop a run by stripping tool_calls
            # stamp stop_reason into runtime.context so the worker can surface
            # it on the run record:
            #   loop_detection      -> "loop_capped"
            #   token_budget        -> "token_capped"
            #   safety_finish_reason -> "safety_capped"
            #   subagent_limit       -> "subagent_limit_capped"
            #   model_length_finish_reason -> "model_length_capped" / "model_stream_interrupted"
            #
            # If more guards grow stop_reason semantics, consider a publish/
            # collect pattern (e.g. each guard middleware publishes its cap
            # reason to a dedicated runtime.context channel, and the worker
            # collects the most severe / first / all reasons) instead of each
            # guard writing directly to the same key.
            if stop_reason in GOAL_RUN_HARD_STOP_REASONS:
                from deerflow.sandbox.lease import cancel_sandbox_execution_lease_async

                await cancel_sandbox_execution_lease_async(runtime_ctx)
            delivery_error = None
            if not pending_pause:
                produced_output_paths = await _produced_output_paths(
                    pre_run_workspace_snapshot,
                    thread_id=thread_id,
                    user_id=workspace_changes_user_id,
                    extra_excluded_dir_names=workspace_excluded_dir_names,
                )
                delivery_content = _delivery_content_with_outputs(
                    journal.get_delivery_content() if journal is not None else _empty_delivery_content(),
                    produced_output_paths,
                    pre_run_snapshot=pre_run_workspace_snapshot,
                    # A goal run's completion depends on the presented deliverable;
                    # an ordinary run that leaves working files or a local copy of
                    # an external write is still finished (issue #8239).
                    # Participation covers a goal run whose verdict write failed.
                    required=goal_participated or scheduled_goal is not None or record.goal_verdict is not None,
                )
                delivery_error = _delivery_error(delivery_content)
            if not delivery_error:
                await _pin_run_checkpoint(record, checkpointer, invocation_id)
                # Without root state frames, fall back to reading the snapshot.
                should_inspect_input = record.human_input_request is not None or streamed_input_request or not ({"values", "updates"} & requested_modes)
                if should_inspect_input and not pending_pause and accessor is not None and not record.abort_event.is_set() and not record.ownership_lost:
                    # Index structured questions before success is visible to the sidebar.
                    try:
                        from deerflow.agents.human_input import extract_unanswered_human_input_request

                        detected_input_request = record.human_input_request or extract_unanswered_human_input_request(await _materialized_checkpoint_messages(accessor, thread_id))
                        if detected_input_request:
                            await run_manager.index_input_request(run_id)
                    except Exception:
                        logger.debug("Failed to inspect trailing human_input_request for run %s (non-fatal)", run_id, exc_info=True)
                if final_response_schema is not None and not stop_reason and not record.abort_event.is_set() and not record.ownership_lost:
                    try:
                        final_output = await prepare_final_output(final_response_schema)
                    except Exception as exc:
                        logger.warning("Could not determine final output for run %s (%s)", run_id, type(exc).__name__)
            cancel_action = await run_manager.set_status_if_not_cancelled(
                run_id,
                RunStatus.error if delivery_error else (RunStatus.waiting_for_input if pending_pause else RunStatus.success),
                error=delivery_error,
                stop_reason=stop_reason,
                goal_verdict=record.goal_verdict,
                **terminal_status_kwargs,
            )
            if cancel_action is not None:
                await _finish_cancellation(cancel_action)
            elif delivery_error is not None and not record.ownership_lost:
                # The run record is terminal `error`, so the stream must say the
                # same thing: the web UI raises its run-failure toast only for an
                # `error` frame, and streaming IM channels mark a turn failed only
                # on that frame. Without it they report a successful turn while
                # the record (and /wait) report the failure.
                delivery_frame = {"message": delivery_error, "name": _RUN_ERROR_NAME}
                if record.status not in (RunStatus.pending, RunStatus.running) and getattr(record, "terminal_status_persisted", True):
                    await bridge.publish(run_id, "error", delivery_frame)
                else:
                    terminal_error_frame = delivery_frame

    except asyncio.CancelledError as exc:
        # A CancelledError escaping the agent is only an intentional
        # interrupt when a stop was actually requested: the abort flag
        # (user interrupt / rollback / coordinated shutdown sets it) or
        # cancellation of this host task itself. A cancelled child task
        # the agent awaited, or a bare CancelledError raised inside the
        # agent, leaves both untouched — that is a run failure the user
        # can retry, not an interrupt nobody asked for.
        host_task = asyncio.current_task()
        intentional = (
            record.abort_event.is_set()
            or record.coordination_shutdown
            or (host_task is not None and host_task.cancelling() > 0)
            # A host cancellation drained by the subagent-event flush has
            # cancelling() == 0 by the time it re-raises here.
            or (subagent_events is not None and subagent_events.host_cancellation_seen)
        )
        if intentional:
            await _finish_cancellation(record.abort_action)
        else:
            # The run ends as `error`, but text already streamed to the user
            # must still reach the journal (see the finally block).
            unexpected_cancellation = True
            error_msg = "Agent task was cancelled unexpectedly; please retry the run."
            logger.warning("Run %s failed: %s", run_id, error_msg, exc_info=exc)
            try:
                from deerflow.sandbox.lease import cancel_sandbox_execution_lease_async

                await cancel_sandbox_execution_lease_async(runtime_ctx)
            except Exception:
                logger.warning("Failed to stop commands after run failure", exc_info=True)
            await _ensure_stream_producer_lease()
            # Hold the finalizing barrier through terminal publication and
            # the extension task-stop notification, as _finish_cancellation
            # does for an intentional interrupt: this run is still cleaning
            # up, and a same-thread replacement must not overlap it.
            await run_manager.set_finalizing(run_id, True)
            await _ensure_finalizing_before_edit_failure(run_manager, record)
            cancel_action = await run_manager.set_status_if_not_cancelled(
                run_id,
                RunStatus.error,
                error=error_msg,
                **terminal_status_kwargs,
            )
            if cancel_action is not None:
                # A real cancellation raced the terminal write; it wins.
                await _finish_cancellation(cancel_action)
            elif not record.ownership_lost:
                error_frame = _run_error_frame(error_msg, exc)
                if record.status not in (RunStatus.pending, RunStatus.running) and getattr(record, "terminal_status_persisted", True):
                    await bridge.publish(run_id, "error", error_frame)
                else:
                    terminal_error_frame = error_frame

    except Exception as exc:
        from deerflow.runtime.checkpointer.run_owned_saver import CheckpointOwnershipLostError

        if isinstance(exc, CheckpointOwnershipLostError):
            await run_manager._mark_ownership_lost(
                record,
                reason="Checkpoint write lost its active run lease.",
                require_active=False,
            )
            logger.warning("Run %s lost checkpoint ownership: %s", run_id, exc)
            try:
                from deerflow.sandbox.lease import cancel_sandbox_execution_lease_async

                await cancel_sandbox_execution_lease_async(runtime_ctx)
            except Exception:
                logger.warning("Failed to stop commands after checkpoint ownership loss", exc_info=True)
            return
        stop_reason = runtime_ctx.get("stop_reason") if evidence_execution_started and runtime_ctx is not None else None
        hard_stop_reason = stop_reason if stop_reason in GOAL_RUN_HARD_STOP_REASONS else None
        try:
            from deerflow.sandbox.lease import cancel_sandbox_execution_lease_async

            await cancel_sandbox_execution_lease_async(runtime_ctx)
        except Exception:
            logger.warning("Failed to stop commands after run failure", exc_info=True)
        checkpoint_resume_rejected = isinstance(exc, CheckpointResumeRejected)
        error_msg = f"{exc}"
        if not error_msg.strip():
            error_msg = f"{type(exc).__name__} failed without an error message"
        stop_status_kwargs: dict[str, Any] = {}
        if isinstance(exc, GraphRecursionError) and evidence_execution_started:
            # The run used up its step budget: an expected stop, not a crash.
            # Report it plainly with the outputs it never presented, and stand
            # the goal down without an evaluator call.
            logger.warning("Run %s stopped at its step limit: %s", run_id, error_msg)
            produced_output_paths = await _produced_output_paths(
                pre_run_workspace_snapshot,
                thread_id=thread_id,
                user_id=workspace_changes_user_id,
                extra_excluded_dir_names=workspace_excluded_dir_names,
            )
            delivery_content = _delivery_content_with_outputs(
                journal.get_delivery_content() if journal is not None else _empty_delivery_content(),
                produced_output_paths,
                pre_run_snapshot=pre_run_workspace_snapshot,
            )
            error_msg = _recursion_capped_message(config.get("recursion_limit"), delivery_content)
            if not record.abort_event.is_set():
                await _prepare_goal_continuation_input(
                    bridge=bridge,
                    accessor=accessor,
                    checkpointer=checkpointer,
                    thread_id=thread_id,
                    run_id=run_id,
                    model_name=record.model_name,
                    app_config=ctx.app_config,
                    abort_event=record.abort_event,
                    user_id=resolve_runtime_user_id(runtime),
                    deerflow_trace_id=deerflow_trace_id,
                    task_store=task_store,
                    extensions=extensions,
                    run_stop_reason=_RECURSION_CAPPED_STOP_REASON,
                    interaction_policy=resolve_run_interaction_policy(config),
                    expected_goal=scheduled_goal,
                    verdict_callback=capture_goal_verdict,
                    participation_callback=mark_goal_participation,
                )
                record.goal_verdict = final_goal_verdict
            # The receipt was built before the continuation call could record a
            # verdict; normalize its enforcement now so a capped goal run does
            # not persist an advisory verdict. Participation covers a run whose
            # verdict write failed after the evaluator saw an active goal.
            delivery_content = _with_delivery_enforcement(delivery_content, required=goal_participated or scheduled_goal is not None or record.goal_verdict is not None)
            stop_status_kwargs = {"stop_reason": _RECURSION_CAPPED_STOP_REASON, "goal_verdict": record.goal_verdict}
        else:
            logger.exception("Run %s failed: %s", run_id, error_msg)
        if hard_stop_reason is not None:
            stop_status_kwargs["stop_reason"] = hard_stop_reason
        await _ensure_stream_producer_lease()
        await _ensure_finalizing_before_edit_failure(run_manager, record)
        cancel_action = await run_manager.set_status_if_not_cancelled(
            run_id,
            RunStatus.error,
            error=error_msg,
            **stop_status_kwargs,
            **terminal_status_kwargs,
        )
        if cancel_action is not None:
            await _finish_cancellation(cancel_action, restore_checkpoint=not checkpoint_resume_rejected)
        elif not record.ownership_lost:
            error_frame = _run_error_frame(error_msg, exc)
            if record.status not in (RunStatus.pending, RunStatus.running) and getattr(record, "terminal_status_persisted", True):
                await bridge.publish(
                    run_id,
                    "error",
                    error_frame,
                )
            else:
                terminal_error_frame = error_frame

    finally:
        completion_hook_task: asyncio.Task[None] | None = None
        host_interrupted = False

        def interrupt_completion_hook() -> None:
            nonlocal host_interrupted
            host_interrupted = True
            if completion_hook_task is not None:
                completion_hook_task.cancel()

        async def finalize() -> None:
            nonlocal completion_hook_task
            nonlocal journal, seq_stamper, approval_runtime
            nonlocal accessor, agent, agent_result, cancel_action, checkpoint_rollback_completed
            nonlocal completion_data, deferred_finalization_interrupt, delivery_content, goal_completion, goal_evaluator_model
            nonlocal graph_input, pre_run_workspace_snapshot, produced_output_paths, rollback_point, runtime
            nonlocal runtime_ctx, subagent_events, task_info, task_store, terminal_error_frame

            try:
                if input_control is not None:
                    try:
                        await input_control.close()
                        if not record.ownership_lost:
                            await input_control.confirm_checkpoint()
                            if record.status != RunStatus.success or record.stop_reason:
                                await input_control.inputs.pause()
                    except Exception:
                        logger.warning("Could not finalize Run input receipts for %s", run_id, exc_info=True)
                if record.ownership_lost:
                    logger.warning(
                        "Skipping durable finalization for run %s because this worker no longer owns its lease",
                        run_id,
                    )

                # A rejected resume has not written state; compensating it through
                # the state-only graph would itself discard the pending Sends.
                # A native pause has not failed: restoring the pre-run checkpoint
                # would drop the edit and strand the interrupt behind the new head.
                if not record.ownership_lost and _is_edit_replay_run(record) and record.status not in (RunStatus.success, RunStatus.waiting_for_input) and not checkpoint_resume_rejected:
                    if not record.finalizing:
                        await run_manager.set_finalizing(run_id, True)
                    try:
                        if not checkpoint_rollback_completed:
                            checkpoint_rollback_completed = await _rollback_to_pre_run_checkpoint(
                                accessor=accessor,
                                checkpointer=checkpointer,
                                thread_id=thread_id,
                                run_id=run_id,
                                rollback_point=rollback_point,
                                snapshot_capture_failed=snapshot_capture_failed,
                            )
                        if checkpoint_rollback_completed:
                            # The interrupted edit was undone; return the state it restored.
                            record.final_checkpoint_id = pre_run_checkpoint_id
                            logger.info("Run %s edit replay restored pre-run checkpoint %s", run_id, pre_run_checkpoint_id)
                            try:
                                await _publish_restored_checkpoint_values(
                                    bridge=bridge,
                                    run_id=run_id,
                                    accessor=accessor,
                                    thread_id=thread_id,
                                )
                            except Exception:
                                logger.warning("Run %s could not publish restored edit snapshot", run_id, exc_info=True)
                    except Exception:
                        logger.warning("Run %s edit replay rollback failed", run_id, exc_info=True)

                # Persist any subagent step events still buffered (#3779) — including on
                # abort/exception paths, where the stream loop broke before its own flush.
                if not record.ownership_lost and subagent_events is not None:
                    try:
                        await subagent_events.flush()
                    finally:
                        subagent_events.log_summary()

                if not record.ownership_lost and event_store is not None and pre_run_workspace_snapshot is not None:
                    try:
                        await record_workspace_changes(
                            event_store,
                            thread_id,
                            run_id,
                            pre_run_workspace_snapshot,
                            user_id=workspace_changes_user_id,
                            extra_excluded_dir_names=workspace_excluded_dir_names,
                        )
                    except Exception:
                        logger.warning("Failed to record workspace changes for run %s", run_id, exc_info=True)

                # Flush buffered journal events before the terminal receipt. The
                # receipt uses a run-scoped idempotent write shared with recovery, then
                # the staged terminal status is persisted. This ordering closes the
                # crash window where a terminal run could otherwise outlive its receipt.
                # A fenced worker leaves receipt recovery to the peer that claimed it.
                if not record.ownership_lost and journal is not None:
                    if journal.has_unrecorded_prompt:
                        try:
                            paused = record.status == RunStatus.waiting_for_input
                            # Static breakpoints can finish with success and no
                            # interrupt payload. Check this invocation's pinned
                            # checkpoint without changing the run's outcome.
                            if record.status == RunStatus.success and (interrupt_before or interrupt_after) and accessor is not None and record.final_checkpoint_id:
                                snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": record.final_checkpoint_id}})
                                paused = bool(snapshot.next)
                            if paused and not record.ownership_lost:
                                journal.record_initial_prompt(_graph_input_messages(graph_input))
                        except Exception:
                            logger.warning("Failed to journal the paused prompt for run %s", run_id, exc_info=True)
                    if partial_assistant_response is not None and (record.status == RunStatus.interrupted or unexpected_cancellation):
                        journal.record_interrupted_ai_responses(
                            partial_assistant_response.messages(),
                            failed=unexpected_cancellation and record.status != RunStatus.interrupted,
                        )
                    try:
                        await journal.flush()
                    except Exception:
                        logger.warning("Failed to flush journal for run %s", run_id, exc_info=True)

                    if delivery_content is None:
                        if produced_output_paths is None:
                            produced_output_paths = await _produced_output_paths(pre_run_workspace_snapshot, thread_id=thread_id, user_id=workspace_changes_user_id, extra_excluded_dir_names=workspace_excluded_dir_names)
                        delivery_content = _delivery_content_with_outputs(
                            journal.get_delivery_content(),
                            produced_output_paths,
                            pre_run_snapshot=pre_run_workspace_snapshot,
                            required=goal_participated or scheduled_goal is not None or record.goal_verdict is not None,
                        )
                    receipt_persisted = await _persist_delivery_receipt(event_store, thread_id=thread_id, run_id=run_id, content=delivery_content)
                    if produced_output_paths and record.status == RunStatus.success and not receipt_persisted and delivery_content.get("enforcement") == "required":
                        await run_manager.set_status(run_id, RunStatus.error, error=_DELIVERY_RECEIPT_FAILED_ERROR, persist=False)
                        # Same invariant as the completion branch: the record is now
                        # `error`, so the stream must not end as a success. Frames
                        # already deferred and published below the finalizer run
                        # before END.
                        terminal_error_frame = {"message": _DELIVERY_RECEIPT_FAILED_ERROR, "name": _RUN_ERROR_NAME}

                if not record.ownership_lost and journal is not None and persist_completion:
                    try:
                        # Advance the final completion fields and timestamp without
                        # terminalizing the durable row. That active row continues to
                        # fence peer checkpoint writers through the duration write.
                        completion_data = journal.get_completion_data()
                        await run_manager.update_finalizing_progress(run_id, **completion_data)
                    except Exception:
                        logger.warning("Failed to persist finalizing run progress for %s (non-fatal)", run_id, exc_info=True)

                # Keep the durable run row active through its final duration checkpoint
                # write. A peer Gateway admits history migration from the durable row,
                # not this worker's staged terminal status; terminalizing first would
                # let that migration read an unfinished lifetime and race this write.
                if started and not record.ownership_lost and checkpointer is not None and record.status == RunStatus.success:
                    try:
                        created = datetime.fromisoformat(record.created_at.replace("Z", "+00:00"))
                        updated = datetime.fromisoformat(record.updated_at.replace("Z", "+00:00"))
                        # Match legacy history semantics: turn_duration is the whole
                        # RunRecord lifetime in integer seconds, including admission
                        # delay. Persist zero for sub-second successful turns.
                        duration = max(0, int((updated - created).total_seconds()))
                        # A recovered worker can resume below history backfills.
                        # LangGraph drops mapping-valued config metadata, so merge
                        # the pre-run cache into the normal run-owned final write.
                        if rollback_point and selected_checkpoint_id and (record.metadata or {}).get(RUN_GRANT_METADATA) and _is_resume_command_input(graph_input):
                            history = rollback_point.metadata
                            durations = history.get("run_durations")
                            attribution = history.get(RUN_MESSAGE_IDS_METADATA_KEY)
                            await persist_run_history_metadata(
                                checkpointer=checkpointer,
                                thread_id=thread_id,
                                durations={**(durations if isinstance(durations, dict) else {}), run_id: duration},
                                message_run_ids=attribution if isinstance(attribution, dict) else None,
                            )
                        else:
                            await _persist_run_duration(checkpointer=checkpointer, thread_id=thread_id, run_id=run_id, duration_seconds=duration)
                    except Exception:
                        logger.debug("Failed to persist run duration for thread %s run %s (non-fatal)", thread_id, run_id)

                if scheduled_goal is not None and not record.ownership_lost and checkpointer is not None:
                    if record.abort_event.is_set() and record.abort_action == "rollback" and not checkpoint_rollback_completed:
                        await _finish_cancellation("rollback")
                    # Scheduled goals are occurrence-scoped. Keep the real run slot
                    # active through cleanup so a peer's next user turn cannot
                    # inherit this goal. Ordinary goals retain terminal-first cleanup.
                    cleanup_task = asyncio.create_task(
                        _clear_scheduled_goal(goal=scheduled_goal, record=record, run_manager=run_manager, bridge=bridge, checkpointer=checkpointer, owned_admission=True, invocation_id=invocation_id, accessor=accessor),
                        name=f"scheduled-goal-cleanup-{run_id}",
                    )
                    try:
                        deferred_finalization_interrupt = await _await_task_stop_after_host_cancellation(cleanup_task, deferred_finalization_interrupt)
                    except Exception:
                        logger.warning("Could not remove scheduled goal for run %s", run_id, exc_info=True)
                        await run_manager.set_status(run_id, RunStatus.error, error=_SCHEDULED_GOAL_CLEANUP_FAILED_ERROR, persist=False)
                        # Same invariant as the receipt failure above: the record
                        # is now `error`, so the stream must not end as a success.
                        terminal_error_frame = {"message": _SCHEDULED_GOAL_CLEANUP_FAILED_ERROR, "name": _RUN_ERROR_NAME}

                if not record.ownership_lost and (stage_terminal or scheduled_goal is not None or record.rollback_finalization_pending):
                    try:
                        # Even after bounded receipt retries are exhausted, persist the
                        # real worker outcome. Leaving a successful row inflight would
                        # let lease recovery rewrite it as an error with a synthetic
                        # zero receipt.
                        if record.abort_event.is_set():
                            if scheduled_goal is not None or record.status == RunStatus.success or (final_response_schema is not None and record.status == RunStatus.waiting_for_input):
                                # Heartbeat may have observed a cancellation during
                                # receipt or scheduled cleanup, before the terminal CAS.
                                await _finish_cancellation(record.abort_action, restore_checkpoint=not checkpoint_rollback_completed)
                            await run_manager.persist_current_status(run_id)
                        else:
                            output_fields = {"final_output": final_output} if final_output is not None and record.status in (RunStatus.success, RunStatus.waiting_for_input) else {}
                            cancel_action = await run_manager.set_status_if_not_cancelled(run_id, record.status, error=record.error, stop_reason=record.stop_reason, goal_verdict=record.goal_verdict, **output_fields)
                            if cancel_action is not None:
                                await _finish_cancellation(cancel_action)
                                await run_manager.persist_current_status(run_id)
                    except Exception:
                        logger.warning("Failed to persist terminal status for run %s after delivery receipt attempts", run_id, exc_info=True)
                # Only a confirmed terminal write or ownership loss releases the
                # renewal barrier in multi-worker mode. A returned/aborted call is
                # not evidence that this worker committed its terminal outcome.
                if record.terminal_commit_pending and run_manager.can_release_terminal_barrier(record):
                    record.terminal_commit_pending = False

                if not record.ownership_lost and journal is not None and persist_completion:
                    try:
                        # Persist token usage + convenience fields to RunStore
                        completion_data = completion_data or journal.get_completion_data()
                        await run_manager.update_run_completion(run_id, status=record.status.value, **completion_data)
                    except Exception:
                        logger.warning("Failed to persist run completion for %s (non-fatal)", run_id, exc_info=True)

                if scheduled_goal is not None and not record.ownership_lost:
                    status_confirmed = await run_manager.persist_current_status(run_id)
                    if not status_confirmed:
                        await run_manager._mark_ownership_lost(record, reason="Scheduled run terminal status could not be confirmed after goal cleanup.", require_active=False)
                    # Late cancellation can still drain a rollback after goal
                    # cleanup. Retain admission/heartbeat protection through that
                    # rollback and the actual durable terminal acknowledgement.
                    record.scheduled_goal_cleanup_pending = False

                # A satisfied evaluator is only a candidate until artifact delivery,
                # receipt persistence and durable cancellation arbitration have ended.
                # Status writes are best-effort in single-worker mode: confirm the
                # existing outcome before deleting recoverable goal state.
                if scheduled_goal is None and goal_completion is not None and record.status == RunStatus.success and not record.abort_event.is_set() and not record.ownership_lost:
                    try:
                        status_confirmed = await run_manager.persist_current_status(run_id)
                        if status_confirmed:
                            await _clear_completed_goal(
                                candidate=goal_completion,
                                invocation_id=invocation_id,
                                record=record,
                                run_manager=run_manager,
                                bridge=bridge,
                                accessor=accessor,
                                checkpointer=base_checkpointer,
                            )
                    except Exception:
                        logger.warning("Could not finalize satisfied goal for thread %s", thread_id, exc_info=True)

                needs_local_title = record.status == RunStatus.interrupted or (record.status == RunStatus.error and getattr(record, "stop_reason", None) == _RECURSION_CAPPED_STOP_REASON)
                if started and not record.ownership_lost and checkpointer is not None and needs_local_title and not _is_edit_replay_run(record):
                    try:
                        await run_manager.wait_for_prior_finalizing(thread_id, run_id)
                        if not await run_manager.has_later_started_run(thread_id, run_id):
                            if run_manager.heartbeat_enabled:
                                async with (
                                    _checkpoint_thread_lock(thread_id),
                                    run_manager.reserve_thread_operation(thread_id, kind=ThreadOperationKind.checkpoint_write, user_id=record.user_id) as title_operation,
                                ):
                                    title_saver = RunOwnedSaver(base_checkpointer, run_manager, title_operation)
                                    await _ensure_interrupted_title(checkpointer=title_saver, thread_id=thread_id, app_config=ctx.app_config, graph_input=graph_input, accessor=accessor, record=record)
                            else:
                                await _ensure_interrupted_title(checkpointer=base_checkpointer, thread_id=thread_id, app_config=ctx.app_config, graph_input=graph_input, accessor=accessor, record=record)
                    except Exception:
                        logger.debug("Failed to generate interrupted title for thread %s (non-fatal)", thread_id, exc_info=True)

                # Sync title from checkpoint to threads_meta.display_name
                if started and not record.ownership_lost and checkpointer is not None and thread_store is not None:
                    try:
                        ckpt_config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
                        ckpt_tuple = await checkpointer.aget_tuple(ckpt_config)
                        if ckpt_tuple is not None:
                            ckpt = getattr(ckpt_tuple, "checkpoint", {}) or {}
                            title = ckpt.get("channel_values", {}).get("title")
                            if title:
                                await thread_store.update_display_name(thread_id, title)
                    except Exception:
                        logger.debug("Failed to sync title for thread %s (non-fatal)", thread_id)

                # Update threads_meta status based on run outcome
                if started and not record.ownership_lost and thread_store is not None:
                    try:
                        final_status = "idle" if record.status == RunStatus.success else ("interrupted" if record.status == RunStatus.waiting_for_input else record.status.value)
                        await thread_store.update_status(thread_id, final_status)
                    except Exception:
                        logger.debug("Failed to update thread_meta status for %s (non-fatal)", thread_id)

                # Cancellation or final delivery checks may have superseded
                # the staged success. Only forward a question on actual success.
                if detected_input_request is not None and record.status == RunStatus.success and not record.abort_event.is_set() and not record.ownership_lost:
                    record.human_input_request = detected_input_request

                if not record.ownership_lost and not getattr(record, "terminal_status_persisted", True):
                    try:
                        await run_manager.persist_current_status(run_id)
                    except Exception:
                        logger.warning("Failed to confirm terminal status for run %s before completion hook", run_id, exc_info=True)

                if not record.ownership_lost and record.status != RunStatus.waiting_for_input and getattr(record, "terminal_status_persisted", True) and ctx.on_run_completed is not None:
                    try:
                        # Preserve hook liveness without forwarding cancellation
                        # to the finalizer's durable writes or resource cleanup.
                        async def invoke_completion_hook() -> None:
                            await ctx.on_run_completed(record)

                        completion_hook_task = asyncio.create_task(invoke_completion_hook(), name=f"run-completion-hook-{run_id}")
                        if host_interrupted:
                            await asyncio.sleep(0)
                            completion_hook_task.cancel()
                        await completion_hook_task
                    except Exception:
                        logger.warning("Run completion hook failed for %s (non-fatal)", run_id, exc_info=True)
                    except BaseException as exc:
                        # A terminal hook must not leave replacement runs blocked or
                        # stream consumers waiting indefinitely.
                        deferred_finalization_interrupt = _defer_finalization_interrupt(
                            deferred_finalization_interrupt,
                            exc,
                        )
                        logger.warning(
                            "Run completion hook interrupted for %s; completing finalization first",
                            run_id,
                        )
                    finally:
                        completion_hook_task = None

                if task_info is not None and task_store is not None:
                    # Keep the finalizing barrier held until stop observers finish, so
                    # a same-thread replacement cannot overlap this task's lifecycle.
                    task_stop = asyncio.create_task(
                        notify_task_stop(
                            extensions,
                            task_store,
                            stopped_task_info(
                                task_info,
                                status=record.status.value,
                                error=record.error,
                                goal_verdict=record.goal_verdict,
                                persisted=not record.ownership_lost and getattr(record, "terminal_status_persisted", True),
                            ),
                            lead_task_outcome(
                                aborted=(record.abort_event.is_set() or record.status == RunStatus.interrupted),
                                succeeded=record.status == RunStatus.success,
                            ),
                            timeout=_EXTENSION_TASK_NOTIFY_TIMEOUT_SECONDS,
                        ),
                        name=f"extension-task-stop-{run_id}",
                    )
                    try:
                        deferred_finalization_interrupt = await _await_task_stop_after_host_cancellation(
                            task_stop,
                            deferred_finalization_interrupt,
                        )
                    except Exception:
                        logger.warning(
                            "Extension task-stop notification failed for run %s (non-fatal)",
                            run_id,
                            exc_info=True,
                        )
                    except BaseException as exc:
                        # Cancellation here must not strand the finalizing barrier or
                        # leave stream consumers waiting for the end frame.
                        deferred_finalization_interrupt = _defer_finalization_interrupt(
                            deferred_finalization_interrupt,
                            exc,
                        )
                        logger.warning(
                            "Extension task-stop notification interrupted for run %s; completing cleanup first",
                            run_id,
                        )
                if not record.ownership_lost and journal is not None:
                    evidence_failure = None
                    try:

                        async def confirm_terminal() -> None:
                            nonlocal evidence_failure
                            from deerflow.runtime.events.terminal import confirm_terminal_event, publish_run_end

                            status = run_manager.terminal_event_status(record)
                            if status is None:
                                evidence_failure = "Terminal event lacks an attributable final commit ACK"
                                raise RuntimeError(evidence_failure)
                            # The Journal drained its buffered events before this
                            # callback, and the RunRow already reached this
                            # terminal ACK, so this is the single authoritative
                            # ``run.end`` for the Gateway run.
                            try:
                                await publish_run_end(
                                    event_store,
                                    thread_id=thread_id,
                                    run_id=run_id,
                                    user_id=record.user_id,
                                    status=status,
                                    content=journal.latest_root_outputs(),
                                )
                            except Exception:
                                logger.warning(
                                    "Failed to publish authoritative run.end for %s (non-fatal)",
                                    run_id,
                                    exc_info=True,
                                )
                            confirmation = await confirm_terminal_event(
                                event_store,
                                thread_id=thread_id,
                                run_id=run_id,
                                status=status,
                                user_id=record.user_id,
                                authorized=lambda: run_manager.terminal_event_status(record) == status,
                            )
                            if not confirmation.confirmed:
                                evidence_failure = f"Terminal event confirmation: {confirmation.value}."
                                raise RuntimeError(evidence_failure)

                        evidence_receipt = await journal.finish_evidence(before_receipt=confirm_terminal)
                        if evidence_receipt is not None and (subagent_events is None or subagent_events.writes_confirmed):
                            from deerflow.runtime.events.store.db import DbRunEventStore

                            if isinstance(event_store, DbRunEventStore) and current_producer() is not None:
                                if not await event_store.close_producer(current_producer()):
                                    raise RuntimeError("Run evidence producer could not be closed")
                        if evidence_receipt is not None:
                            if not evidence_execution_started:
                                evidence_failure = "Lead graph execution did not begin; producer coverage is partial."
                            elif not await run_manager.seal_completed_evidence(run_id, evidence_receipt):
                                evidence_failure = "The owning worker could not persist the journal seal."
                    except BaseException as exc:
                        evidence_failure = evidence_failure or f"Journal seal failed ({type(exc).__name__})."
                        if not isinstance(exc, Exception):
                            deferred_finalization_interrupt = _defer_finalization_interrupt(deferred_finalization_interrupt, exc)
                        logger.warning("Failed to seal completed-run evidence for %s (non-fatal)", run_id, exc_info=True)
                    if evidence_failure is not None:
                        try:
                            await run_manager.mark_evidence_partial(run_id, error=evidence_failure)
                        except Exception:
                            logger.warning("Failed to persist partial evidence for %s (non-fatal)", run_id, exc_info=True)
                        except BaseException as exc:
                            deferred_finalization_interrupt = _defer_finalization_interrupt(deferred_finalization_interrupt, exc)
                            logger.warning("Partial evidence persistence interrupted for %s; completing cleanup first", run_id)

                if record.finalizing:
                    deferred_finalization_interrupt = await _clear_run_finalizing_until_done(
                        run_manager,
                        run_id,
                        deferred_finalization_interrupt,
                        record=record,
                    )

                terminal_stream_authorized = not record.ownership_lost and record.status not in (RunStatus.pending, RunStatus.running) and getattr(record, "terminal_status_persisted", True)
                if terminal_stream_authorized:
                    # A staged frame predates the final outcome, and a cancellation
                    # can still win after it was staged: an interrupt replaces the
                    # status and a rollback replaces the message (both can land
                    # while scheduled-goal cleanup runs). Publish only the error
                    # the record actually committed.
                    interrupted = record.status == RunStatus.interrupted or record.abort_event.is_set()
                    send_error = terminal_error_frame is not None and record.status == RunStatus.error and record.error == terminal_error_frame.get("message")
                    bounded = _declared_bridge_method(bridge, "interrupted_finalization") if interrupted or send_error else None
                    with bounded(run_id) if bounded is not None else nullcontext():
                        if send_error:
                            try:
                                await bridge.publish(run_id, "error", terminal_error_frame)
                            except (Exception, asyncio.CancelledError) as exc:
                                # END gets a separate attempt before lease release.
                                # Preserve the first failure if both writes fail.
                                deferred_finalization_interrupt = _defer_finalization_interrupt(deferred_finalization_interrupt, exc)
                        if not record.ownership_lost:
                            try:
                                await bridge.publish_end(run_id)
                            except (Exception, asyncio.CancelledError):
                                if deferred_finalization_interrupt is None:
                                    raise
                                logger.warning("Failed to publish END while finalizing run %s", run_id, exc_info=True)
                else:
                    logger.warning(
                        "Skipping stream end for run %s because its durable terminal status is unconfirmed",
                        run_id,
                    )

                if deferred_finalization_interrupt is not None:
                    raise deferred_finalization_interrupt
            finally:
                try:
                    if approval_runtime is not None:
                        try:
                            await approval_runtime.close()
                        except Exception:
                            logger.warning("Failed to cancel pending child approvals for run %s", run_id, exc_info=True)
                        approval_runtime = None
                    if journal is not None:
                        try:
                            await journal.close(flush=not record.ownership_lost)
                        except Exception:
                            logger.warning("Failed to close journal for run %s", run_id, exc_info=True)
                finally:
                    if stream_producer_lease_started:
                        try:
                            await bridge.finish_producer_lease(run_id)
                        except Exception:
                            logger.warning(
                                "Failed to finish stream producer lease for run %s",
                                run_id,
                                exc_info=True,
                            )
                    lease_cleanup_interrupt: BaseException | None = None
                    try:
                        from deerflow.sandbox.lease import release_sandbox_execution_lease_async

                        await release_sandbox_execution_lease_async(runtime_ctx)
                    except Exception:
                        logger.warning("Failed to release sandbox execution lease for run %s", run_id, exc_info=True)
                    except BaseException as exc:
                        # release_async completes the underlying cleanup before it
                        # re-raises cancellation. Defer that interruption until the
                        # worker has dropped all other run-scoped references too.
                        lease_cleanup_interrupt = exc
                        logger.warning(
                            "Sandbox execution lease cleanup was interrupted for run %s; completing local cleanup first",
                            run_id,
                        )
                    finally:
                        _release_run_scoped_references(
                            runnable_configs,
                            runtime_ctx,
                            journal,
                        )
                    # Drop graph and per-run payload references before the terminal
                    # worker task itself becomes collectable.
                    # Diagnostic tracebacks can retain this frame. Release both
                    # the journal and the stamper callback that closes over it.
                    seq_stamper = None
                    journal = None
                    agent = None
                    agent_result = None
                    accessor = None
                    runtime = None
                    runtime_ctx = None
                    rollback_point = None
                    subagent_events = None
                    goal_evaluator_model = None
                    goal_completion = None
                    task_store = None
                    task_info = None
                    pre_run_workspace_snapshot = None
                    delivery_content = None
                    produced_output_paths = None
                    graph_input = {}

                    # Durable finalization and terminal publication may depend on
                    # external backends, but local housekeeping must always run.
                    record.scheduled_goal_cleanup_pending = False
                    _create_contextless_task(bridge.cleanup(run_id, delay=60))
                    # Preserve the existing five-minute grace period for local
                    # join/status paths, then release the terminal record, completed
                    # task, and request payload. Durable run history remains available
                    # through RunStore.
                    _create_contextless_task(run_manager.cleanup(run_id))
                    _schedule_terminal_cycle_collection()

                    if lease_cleanup_interrupt is not None:
                        raise lease_cleanup_interrupt

        # The registered worker remains the owner until every terminal and
        # resource-cleanup await settles. Never cancel or detach this task.
        finalizer = asyncio.create_task(finalize(), name=f"run-finalization-{run_id}")
        if stream_producer_lease_started:
            transfer_producer_lease = _declared_bridge_method(
                bridge,
                "transfer_producer_lease",
            )
            if transfer_producer_lease is not None:
                transfer_producer_lease(run_id, finalizer)
        await _drain_run_finalization(finalizer, on_host_cancel=interrupt_completion_hook)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Stops that end the run with an error before the turn has a final reply: the
# goal stands down without an evaluator call, since there is nothing to judge.
_GOAL_RUN_ERROR_STOP_REASONS = frozenset({_RECURSION_CAPPED_STOP_REASON})


@dataclass(frozen=True)
class _GoalCompletionCandidate:
    goal: GoalState
    conversation_signature: str
    evaluation: GoalEvaluation


def _scheduled_goal_objective(record: RunRecord, scheduled_runtime: Mapping[str, Any] | None) -> str | None:
    if scheduled_runtime is None or scheduled_runtime.get("goal_objective") is None:
        return None
    metadata = record.metadata or {}
    if not record.user_id or scheduled_runtime.get("user_id") != record.user_id or scheduled_runtime.get("task_id") != metadata.get("scheduled_task_id") or scheduled_runtime.get("occurrence_id") != metadata.get("scheduled_task_run_id"):
        raise ValueError("Scheduled goal authority does not match the admitted occurrence")
    objective = metadata.get("scheduled_goal_objective")
    if not isinstance(objective, str) or objective != scheduled_runtime.get("goal_objective"):
        raise ValueError("Scheduled goal snapshot does not match the admitted objective")
    return objective


async def _install_scheduled_goal(*, checkpointer: Any, accessor: CheckpointStateAccessor, thread_id: str, goal: GoalState) -> None:
    if checkpointer is None:
        raise RuntimeError("Scheduled goals require a checkpointer")
    async with goal_thread_lock(thread_id), _checkpoint_thread_lock(thread_id):
        checkpoint = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
        if checkpoint is not None:
            if _read_checkpoint_goal(checkpoint) is not None or any(_is_visible_message(message) for message in await _materialized_checkpoint_messages(accessor, thread_id)):
                raise GoalWriteConflict("A scheduled goal requires a fresh conversation")
        await write_thread_goal(checkpointer, thread_id, goal, as_node="scheduled_goal", create_if_missing=True, expected_checkpoint_id=_checkpoint_id(checkpoint))


async def _clear_scheduled_goal(
    *,
    goal: GoalState,
    record: RunRecord,
    run_manager: RunManager,
    bridge: StreamBridge | None,
    checkpointer: Any,
    owned_admission: bool = False,
    invocation_id: str | None = None,
    accessor: CheckpointStateAccessor | None = None,
) -> None:
    """Release only this occurrence's goal under a real run/checkpoint slot."""
    try:
        reservation = _checkpoint_thread_lock(record.thread_id) if owned_admission else run_manager.reserve_thread_operation(record.thread_id, kind=ThreadOperationKind.checkpoint_write, user_id=record.user_id)
        async with goal_thread_lock(record.thread_id), reservation:
            if owned_admission and not await run_manager.owns_active_admission(record):
                return
            checkpoint = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", {"configurable": {"thread_id": record.thread_id, "checkpoint_ns": ""}})
            if checkpoint is None or not _goal_instance_matches(goal, _read_checkpoint_goal(checkpoint)) or record.ownership_lost:
                return
            values = await write_thread_goal(checkpointer, record.thread_id, None, as_node="scheduled_goal", expected_checkpoint_id=_checkpoint_id(checkpoint))
            await _pin_run_checkpoint(record, checkpointer, invocation_id)
            if bridge is not None:
                published_values = await _materialized_goal_checkpoint_values(accessor=accessor, thread_id=record.thread_id, fallback_values=values)
                if published_values is not None:
                    await bridge.publish(record.run_id, "values", serialize(published_values, mode="values"))
    except (GoalWriteConflict, ConflictError):
        return


async def clear_recovered_scheduled_goal(record: RunRecord, *, run_manager: RunManager, checkpointer: Any) -> None:
    """Clean an idle recovered occurrence; an admitted new run wins safely.

    Verify durable owner/thread/timestamp/objective identity before acquiring
    the existing checkpoint reservation. Busy threads defer to worker preflight.
    No ORM writer transaction spans a checkpointer write.
    """
    metadata = record.metadata or {}
    objective = metadata.get("scheduled_goal_objective")
    if checkpointer is None or not record.user_id or not isinstance(objective, str):
        return
    try:
        timestamp = canonical_run_created_at(record.created_at)
        expected = build_goal_state(objective, now=timestamp)
        source = await run_manager.scheduled_goal_source(record.thread_id, user_id=record.user_id, created_at=timestamp, objective=expected["objective"])
        if source is None or source.run_id != record.run_id:
            return
        await _clear_scheduled_goal(goal=expected, record=record, run_manager=run_manager, bridge=None, checkpointer=checkpointer)
    except Exception:
        logger.warning("Unable to remove recovered scheduled goal for run %s; preserving it for guarded worker preflight", record.run_id, exc_info=True)


async def _clear_stale_scheduled_goal(*, record: RunRecord, run_manager: RunManager, bridge: StreamBridge, checkpointer: Any, accessor: CheckpointStateAccessor | None = None) -> None:
    """Before a new turn, remove a provably terminal predecessor's goal only."""
    if checkpointer is None or not record.user_id:
        return
    async with goal_thread_lock(record.thread_id), _checkpoint_thread_lock(record.thread_id):
        checkpoint = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", {"configurable": {"thread_id": record.thread_id, "checkpoint_ns": ""}})
        current = _read_checkpoint_goal(checkpoint) if checkpoint is not None else None
        if current is None:
            return
        try:
            created_at = canonical_run_created_at(current.get("created_at", ""))
        except (TypeError, ValueError):
            return
        if current.get("created_at") != created_at:
            # Only this canonical representation is emitted by the scheduled
            # installer; equivalent user timestamps are not provenance.
            return
        try:
            source = await run_manager.scheduled_goal_source(record.thread_id, user_id=record.user_id, created_at=created_at, objective=current["objective"])
        except Exception as exc:
            # Idle recovery can defer cleanup, but a new run must not inherit
            # an unverified goal. Keep cancellation and the checkpoint intact.
            raise RuntimeError("Scheduled goal recovery could not verify the existing goal's ownership. Agent execution did not start; the goal was preserved.") from exc
        if source is None or not await run_manager.owns_active_admission(record):
            return
        try:
            values = await write_thread_goal(checkpointer, record.thread_id, None, as_node="scheduled_goal_recovery", expected_checkpoint_id=_checkpoint_id(checkpoint))
            published_values = await _materialized_goal_checkpoint_values(accessor=accessor, thread_id=record.thread_id, fallback_values=values)
            if published_values is not None:
                await bridge.publish(record.run_id, "values", serialize(published_values, mode="values"))
        except GoalWriteConflict:
            return


async def _clear_completed_goal(
    *,
    candidate: _GoalCompletionCandidate,
    invocation_id: str | None = None,
    record: RunRecord,
    run_manager: RunManager,
    bridge: StreamBridge,
    accessor: CheckpointStateAccessor,
    checkpointer: Any,
) -> None:
    """Clear only the evaluated goal after the run has successfully finalized."""
    try:
        # Terminal status has released the run's admission. Use the same durable
        # reservation as other out-of-run checkpoint writers; a peer that already
        # admitted a new run wins, even before it has written any checkpoint.
        async with (
            goal_thread_lock(record.thread_id),
            run_manager.reserve_thread_operation(record.thread_id, kind=ThreadOperationKind.checkpoint_write, user_id=record.user_id) as goal_operation,
        ):
            if run_manager.heartbeat_enabled:
                from deerflow.runtime.checkpointer.run_owned_saver import RunOwnedSaver

                checkpointer = RunOwnedSaver(checkpointer, run_manager, goal_operation)
            checkpoint_tuple = await _call_checkpointer_method(
                checkpointer,
                "aget_tuple",
                "get_tuple",
                {"configurable": {"thread_id": record.thread_id, "checkpoint_ns": ""}},
            )
            if checkpoint_tuple is None:
                logger.debug("Skipping goal completion for run %s: checkpoint is unavailable", record.run_id)
                return
            # Full equality is intentional: even same-instance goal updates must win over clearing.
            if _read_checkpoint_goal(checkpoint_tuple) != candidate.goal:
                logger.debug("Skipping goal completion for run %s: goal snapshot changed", record.run_id)
                return
            messages = await _materialized_checkpoint_messages(accessor, record.thread_id)
            if visible_conversation_signature(messages) != candidate.conversation_signature:
                logger.debug("Skipping goal completion for run %s: visible conversation changed", record.run_id)
                return
            if record.status != RunStatus.success or record.abort_event.is_set() or record.ownership_lost:
                logger.debug(
                    "Skipping goal completion for run %s: status=%s, aborted=%s, ownership_lost=%s",
                    record.run_id,
                    record.status.value,
                    record.abort_event.is_set(),
                    record.ownership_lost,
                )
                return
            # Duration bookkeeping may advance the checkpoint after evaluation.
            # Compare goal/conversation above, then guard against stale writes.
            # The record lands in the same checkpoint as the clear, or not at all.
            values = await write_thread_goal(
                checkpointer,
                record.thread_id,
                None,
                as_node="goal_evaluator",
                expected_checkpoint_id=_checkpoint_id(checkpoint_tuple),
                outcome=build_goal_outcome(candidate.goal, candidate.evaluation, reply_message_id=latest_visible_assistant_message_id(messages)),
            )
            await _pin_run_checkpoint(record, checkpointer, invocation_id)
            published_values = await _materialized_goal_checkpoint_values(accessor=accessor, thread_id=record.thread_id, fallback_values=values)
            if published_values is not None:
                await bridge.publish(record.run_id, "values", serialize(published_values, mode="values"))
    except GoalWriteConflict:
        logger.debug("Skipping goal completion for run %s: checkpoint changed before the goal write", record.run_id)
        return
    except ConflictError:
        return


def _final_run_answer(messages: list[Any], existing_ids: set[str], graph_input: Any) -> str | None:
    """Never fall back to a previous answer, a caller-supplied message or a tool result."""
    from deerflow.runtime.runs.structured_output import is_complete_answer

    if not messages or not isinstance(last := messages[-1], AIMessage) or not is_complete_answer(last):
        return None
    if not last.id or last.id in existing_ids or any(_message_id(message) == last.id for message in _graph_input_messages(graph_input)):
        return None
    if project_visible_message(last, include_provider_text=True) is None:
        return None
    # The conversation preview strips literal <think> tags even inside JSON strings.
    return strip_think_blocks_outside_json_strings(extract_response_text(last.content)).strip()


async def _pin_run_checkpoint(record: RunRecord, checkpointer: Any, invocation_id: str | None) -> None:
    """Keep the root state of this graph invocation for the creating /wait request."""
    if checkpointer is None or invocation_id is None or record.ownership_lost:
        return
    config = {"configurable": {"thread_id": record.thread_id, "checkpoint_ns": ""}}
    try:
        checkpoint = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", config)
        if checkpoint is not None and checkpoint.metadata.get(_GRAPH_INVOCATION_KEY) == invocation_id:
            record.final_checkpoint_id = _checkpoint_id(checkpoint)
    except Exception:
        logger.warning("Could not identify final checkpoint for run %s", record.run_id, exc_info=True)


def _checkpoint_id(checkpoint_tuple: Any) -> str | None:
    config = getattr(checkpoint_tuple, "config", {}) or {}
    configurable = config.get("configurable", {}) if isinstance(config, dict) else {}
    checkpoint_id = configurable.get("checkpoint_id") if isinstance(configurable, dict) else None
    if isinstance(checkpoint_id, str):
        return checkpoint_id
    checkpoint = getattr(checkpoint_tuple, "checkpoint", {}) or {}
    if isinstance(checkpoint, dict) and isinstance(checkpoint.get("id"), str):
        return checkpoint["id"]
    return None


def _goal_instance_matches(left: GoalState | None, right: GoalState | None) -> bool:
    if not left or not right:
        return False
    same_status = left.get("status") == right.get("status") == "active"
    same_objective = left.get("objective") == right.get("objective")
    same_created_at = left.get("created_at") == right.get("created_at")
    return same_status and same_objective and same_created_at


async def _materialized_checkpoint_messages(accessor: CheckpointStateAccessor, thread_id: str) -> list[Any]:
    """Read ``messages`` through the mode-matched accessor.

    Raw ``channel_values`` reads see a sentinel in delta mode; only a
    materialized read reconstructs the list.  Raw checkpoint tuples remain
    valid for tuple-level metadata (checkpoint id, ``pending_writes``).
    """
    snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
    values = getattr(snapshot, "values", None) or {}
    messages = values.get("messages") if isinstance(values, dict) else None
    return list(messages) if isinstance(messages, list) else []


def _read_checkpoint_goal(checkpoint_tuple: Any) -> GoalState | None:
    checkpoint = getattr(checkpoint_tuple, "checkpoint", {}) or {}
    channel_values = checkpoint.get("channel_values", {}) if isinstance(checkpoint, dict) else {}
    raw_goal = channel_values.get("goal") if isinstance(channel_values, dict) else None
    return copy.deepcopy(raw_goal) if isinstance(raw_goal, dict) else None


def _has_durable_goal_turn_receipt(checkpoint_tuple: Any, messages: list[Any]) -> bool:
    """Return true when a completed visible assistant turn is safely checkpointed.

    ``pending_writes`` is the durability signal: a ``CheckpointTuple`` carries no
    ``tasks`` field (those live on a ``StateSnapshot``), so the presence of any
    queued writes is what tells us the turn is still in flight.
    """
    if _checkpoint_id(checkpoint_tuple) is None:
        return False
    if getattr(checkpoint_tuple, "pending_writes", None):
        return False
    for message in reversed(messages):
        # Hidden continuations and non-text input also begin a new turn.
        if starts_goal_turn(message):
            return False
        if _is_visible_message(message) and _visible_message_text(message):
            return _message_type(message) == "ai"
    return False


def _goal_turn_has_tool_result(messages: list[Any]) -> bool:
    """A model may append an empty or thinking-only reply after a tool result."""
    for message in reversed(messages):
        if starts_goal_turn(message):
            return False
        if _message_type(message) == "tool":
            return True
    return False


def _ends_on_human_input_request(messages: list[Any]) -> bool:
    """Return true when the turn ended on a Human Input Card the user has not answered.

    ``ask_clarification`` and the sandbox network prompt put the request in a
    ToolMessage artifact and end the graph there, so it sits in the trailing run of
    tool results. Continuing would tell the agent to keep going while the question is
    still open, so the evaluator is not asked.
    """
    for message in reversed(messages):
        if _message_type(message) != "tool":
            return False
        artifact = message.get("artifact") if isinstance(message, dict) else getattr(message, "artifact", None)
        human_input = artifact.get("human_input") if isinstance(artifact, Mapping) else None
        if isinstance(human_input, Mapping) and human_input.get("kind") == "human_input_request":
            return True
    return False


def _stand_down_reason(goal: GoalState, evaluation: GoalEvaluation, no_progress_count: int) -> str | None:
    if evaluation["satisfied"]:
        return None
    if evaluation["blocker"] != "goal_not_met_yet":
        return f"blocked:{evaluation['blocker']}"
    # Default caps mirror should_continue_goal so the two gate functions agree on
    # a goal dict that is missing these fields.
    if int(goal.get("continuation_count", 0)) >= int(goal.get("max_continuations", DEFAULT_MAX_GOAL_CONTINUATIONS)):
        return "max_continuations_reached"
    if no_progress_count >= int(goal.get("max_no_progress_continuations", DEFAULT_MAX_NO_PROGRESS_CONTINUATIONS)):
        return "no_progress_detected"
    return None


async def _persist_goal_evaluation(
    *,
    bridge: StreamBridge,
    checkpointer: Any,
    thread_id: str,
    run_id: str,
    goal: GoalState,
    evaluation: GoalEvaluation,
    no_progress_count: int,
    continuation_count: int | None = None,
    stand_down_reason: str | None = None,
    evidence_signature: str = "",
    operation_progress: dict[str, Any] | None = None,
    accessor: CheckpointStateAccessor | None = None,
) -> GoalState | None:
    try:
        async with goal_thread_lock(thread_id):
            checkpoint_tuple = await _call_checkpointer_method(
                checkpointer,
                "aget_tuple",
                "get_tuple",
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            )
            if checkpoint_tuple is None:
                return None
            current_goal = _read_checkpoint_goal(checkpoint_tuple)
            if current_goal is None or not _goal_instance_matches(goal, current_goal):
                return None
            # Defensive: compute continuation_count from the fresh current_goal
            # inside the lock.  The caller computed it from a possibly-stale goal
            # snapshot; a racing continuation may have already bumped the count.
            if continuation_count is not None:
                current_count = int(current_goal.get("continuation_count", 0))
                continuation_count = max(continuation_count, current_count + 1)
            expected_checkpoint_id = _checkpoint_id(checkpoint_tuple)
            updated_goal = attach_goal_evaluation(
                current_goal,
                evaluation,
                run_id=run_id,
                continuation_count=continuation_count,
                no_progress_count=no_progress_count,
                stand_down_reason=stand_down_reason,
                evidence_signature=evidence_signature,
                operation_progress=operation_progress,
            )
            values = await write_thread_goal(
                checkpointer,
                thread_id,
                updated_goal,
                as_node="goal_evaluator",
                expected_checkpoint_id=expected_checkpoint_id,
            )
            published_values = await _materialized_goal_checkpoint_values(accessor=accessor, thread_id=thread_id, fallback_values=values)
        if published_values is not None:
            await bridge.publish(run_id, "values", serialize(published_values, mode="values"))
        return updated_goal
    except GoalWriteConflict:
        return None
    except Exception:
        logger.warning("Could not persist goal evaluation for thread %s", thread_id, exc_info=True)
        return None


async def _reread_goal_and_checkpoint(checkpointer: Any, thread_id: str) -> tuple[GoalState | None, Any]:
    """Re-read the goal and latest checkpoint together for a concurrency re-check."""
    goal = await read_thread_goal(checkpointer, thread_id)
    checkpoint_tuple = await _call_checkpointer_method(
        checkpointer,
        "aget_tuple",
        "get_tuple",
        {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
    )
    return goal, checkpoint_tuple


async def _prepare_goal_continuation_input(
    *,
    bridge: StreamBridge,
    accessor: CheckpointStateAccessor,
    checkpointer: Any,
    thread_id: str,
    run_id: str,
    model_name: str | None,
    app_config: AppConfig | None,
    evaluator_model_factory: Any | None = None,
    abort_event: asyncio.Event | None = None,
    user_id: str | None = None,
    deerflow_trace_id: str | None = None,
    task_store: Any | None = None,
    extensions: Any | None = None,
    run_stop_reason: str | None = None,
    turn_budget_exhausted: bool = False,
    interaction_policy: RunInteractionPolicy | None = None,
    expected_goal: GoalState | None = None,
    verdict_callback: Callable[[GoalState, GoalEvaluation, str | None], None] | None = None,
    participation_callback: Callable[[GoalState | None], None] | None = None,
    usage_callback: Callable[[list[dict[str, int | str | None]]], None] | None = None,
) -> dict[str, Any] | _GoalCompletionCandidate | None:
    """Return a continuation input or a completion candidate for finalization.

    NOTE: The re-reads below catch a racing user message or ``/goal clear``
    before we queue a continuation. Goal writes then serialize per thread and
    pass the checkpoint id they read from, so stale evaluator writes stand down
    instead of clobbering a newer goal change.
    """
    if checkpointer is None:
        return None
    if abort_event is not None and abort_event.is_set():
        return None

    goal: GoalState | None = None
    for attempt in range(2):
        try:
            goal = await read_thread_goal(checkpointer, thread_id)
            break
        except Exception:
            if attempt == 0:
                continue
            logger.warning("Could not read goal for thread %s after run %s", thread_id, run_id, exc_info=True)
            # The goal state is unknown, not absent: keep delivery required for
            # this run instead of downgrading an interactive goal run to
            # advisory when a transient checkpoint read fails.
            if participation_callback is not None:
                participation_callback(None)
            return None
    if not goal or goal.get("status") != "active":
        return None
    if expected_goal is not None and not _goal_instance_matches(expected_goal, goal):
        return None

    # This run took part in a goal. Record it before any evaluation write: the
    # verdict callback only fires after the write succeeds, and delivery
    # enforcement must stay required even when that write fails.
    if participation_callback is not None:
        participation_callback(goal)

    async def _persist(
        goal: GoalState,
        evaluation: GoalEvaluation,
        no_progress_count: int,
        *,
        stand_down_reason: str | None = None,
        continuation_count: int | None = None,
    ) -> GoalState | None:
        """Record the evaluation against the still-current goal instance."""
        updated = await _persist_goal_evaluation(
            bridge=bridge,
            checkpointer=checkpointer,
            thread_id=thread_id,
            run_id=run_id,
            goal=goal,
            evaluation=evaluation,
            no_progress_count=no_progress_count,
            continuation_count=continuation_count,
            stand_down_reason=stand_down_reason,
            evidence_signature=evidence_signature,
            operation_progress=operation_progress,
            accessor=accessor,
        )
        if updated is not None and verdict_callback is not None:
            verdict_callback(updated, evaluation, stand_down_reason)
        return updated

    try:
        checkpoint_tuple = await _call_checkpointer_method(
            checkpointer,
            "aget_tuple",
            "get_tuple",
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        )
        if checkpoint_tuple is None:
            return None
        checkpoint_id_before = _checkpoint_id(checkpoint_tuple)
        messages = await _materialized_checkpoint_messages(accessor, thread_id)
        conversation_signature_before = visible_conversation_signature(messages)
        evidence_signature = latest_visible_assistant_signature(messages)
        operation_progress = observe_goal_operations(goal, messages)

        if run_stop_reason in _GOAL_RUN_ERROR_STOP_REASONS:
            # Checked first: otherwise the stop would read as a missing receipt
            # or cost an evaluator call, depending on the last message's text.
            # Keep it ahead of the evaluator section: the step-limit caller in
            # run_agent passes no evaluator_model_factory or usage_callback.
            evaluation = GoalEvaluation(
                satisfied=False,
                blocker="run_failed",
                reason="The run reached its step limit before finishing.",
                evidence_summary="",
            )
            no_progress_count = compute_no_progress_count(goal, evaluation, evidence_signature=evidence_signature, operation_progress=operation_progress)
            await _persist(goal, evaluation, no_progress_count, stand_down_reason=run_stop_reason)
            return None

        if _ends_on_human_input_request(messages):
            # The agent asked the user something. Continuing would tell it to keep
            # going while the question is still open on screen.
            evaluation = GoalEvaluation(
                satisfied=False,
                blocker="needs_user_input",
                reason="The turn ended on a question to the user that has not been answered.",
                evidence_summary="",
            )
            no_progress_count = compute_no_progress_count(goal, evaluation, evidence_signature=evidence_signature, operation_progress=operation_progress)
            await _persist(goal, evaluation, no_progress_count, stand_down_reason=_stand_down_reason(goal, evaluation, no_progress_count))
            return None

        if not _has_durable_goal_turn_receipt(checkpoint_tuple, messages):
            evaluation = GoalEvaluation(
                satisfied=False,
                blocker="run_failed",
                reason="No durable assistant end-of-turn receipt was available.",
                evidence_summary="",
            )
            stand_down_reason = "no_durable_end_of_turn"
            # A tool-only batch wake can itself submit the next batch. Keep waiting
            # for its result without evaluating a reply from before this wake.
            previous = goal.get("last_evaluation") or {}
            if (
                goal.get("last_batch_wakeup_run_id") == run_id
                and previous.get("blocker") == "external_wait"
                and previous.get("stand_down_reason") == "blocked:external_wait"
                and checkpoint_id_before is not None
                and not getattr(checkpoint_tuple, "pending_writes", None)
                and _goal_turn_has_tool_result(messages)
            ):
                evaluation["blocker"] = "external_wait"
                stand_down_reason = "blocked:external_wait"
            no_progress_count = compute_no_progress_count(goal, evaluation, evidence_signature=evidence_signature, operation_progress=operation_progress)
            await _persist(goal, evaluation, no_progress_count, stand_down_reason=stand_down_reason)
            return None

        if abort_event is not None and abort_event.is_set():
            return None
    except Exception:
        logger.warning("Could not prepare goal evaluation for thread %s after run %s", thread_id, run_id, exc_info=True)
        return None

    try:
        # The factory builds the evaluator on first use, which can read local
        # credentials; keep that off the event loop (see utils/AGENTS.md).
        evaluator_model = await run_assembly(evaluator_model_factory) if evaluator_model_factory is not None else None
        for attempt in range(2):
            try:
                evaluation = await evaluate_goal_completion(
                    goal,
                    messages,
                    model=evaluator_model,
                    model_name=model_name,
                    app_config=app_config,
                    thread_id=thread_id,
                    user_id=user_id,
                    deerflow_trace_id=deerflow_trace_id,
                    task_store=task_store,
                    extensions=extensions,
                    interaction_policy=interaction_policy,
                    usage_callback=usage_callback,
                )
                break
            except GoalEvaluationFormatError:
                if attempt:
                    raise
                if abort_event is not None and abort_event.is_set():
                    return None
                current_goal, current_checkpoint = await _reread_goal_and_checkpoint(checkpointer, thread_id)
                if not _goal_instance_matches(goal, current_goal) or current_checkpoint is None:
                    return None
                if _checkpoint_id(current_checkpoint) != checkpoint_id_before or visible_conversation_signature(await _materialized_checkpoint_messages(accessor, thread_id)) != conversation_signature_before:
                    return None
                if abort_event is not None and abort_event.is_set():
                    return None
                logger.info("Retrying one malformed goal evaluation for thread %s after run %s", thread_id, run_id)
    except Exception as exc:
        logger.warning("Goal evaluator failed for thread %s after run %s", thread_id, run_id, exc_info=True)
        if abort_event is not None and abort_event.is_set():
            return None
        # Record the failure like the other stand-downs; otherwise the goal keeps the
        # previous run's verdict, or none. Only the exception type is stored: a provider's
        # error message can carry request details, and the traceback is logged above.
        evaluation = GoalEvaluation(
            satisfied=False,
            blocker="run_failed",
            reason=f"The goal evaluator did not return a verdict ({type(exc).__name__}).",
            evidence_summary="",
        )
        no_progress_count = compute_no_progress_count(goal, evaluation, evidence_signature=evidence_signature, operation_progress=operation_progress)
        await _persist(goal, evaluation, no_progress_count, stand_down_reason="evaluator_failed")
        return None
    if abort_event is not None and abort_event.is_set():
        return None

    no_progress_count = compute_no_progress_count(goal, evaluation, evidence_signature=evidence_signature, operation_progress=operation_progress)

    # Re-check that neither the goal nor the visible conversation changed while the
    # evaluator ran — a user message or /goal clear racing the evaluation must win.
    try:
        current_goal, current_checkpoint_tuple = await _reread_goal_and_checkpoint(checkpointer, thread_id)
    except Exception:
        logger.warning("Could not re-check goal state for thread %s after evaluation", thread_id, exc_info=True)
        return None

    if not _goal_instance_matches(goal, current_goal) or current_checkpoint_tuple is None:
        return None

    checkpoint_changed = _checkpoint_id(current_checkpoint_tuple) != checkpoint_id_before
    messages_changed = visible_conversation_signature(await _materialized_checkpoint_messages(accessor, thread_id)) != conversation_signature_before
    if checkpoint_changed or messages_changed:
        await _persist(current_goal, evaluation, no_progress_count, stand_down_reason="thread_changed_after_evaluation")
        return None

    if evaluation["satisfied"]:
        if verdict_callback is not None:
            verdict_callback(current_goal, evaluation, None)
        return _GoalCompletionCandidate(copy.deepcopy(current_goal), conversation_signature_before, evaluation)

    stand_down_reason = _stand_down_reason(goal, evaluation, no_progress_count)
    if stand_down_reason is None and run_stop_reason in _GOAL_RUN_HARD_STOP_REASONS:
        # Both guards keep their safety state across hidden turns in this run.
        # Respect the hard stop instead of re-entering the same run budget.
        stand_down_reason = run_stop_reason
    if stand_down_reason is not None or not should_continue_goal(goal, evaluation, no_progress_count=no_progress_count):
        await _persist(goal, evaluation, no_progress_count, stand_down_reason=stand_down_reason)
        return None

    # A final answer can still satisfy the goal on the last turn. Only stop
    # when another turn is needed, before charging it to the thread.
    if turn_budget_exhausted:
        raise GraphRecursionError("Lead Agent reached its turn budget before a goal continuation")

    # Built before the continuation is counted: the message is redacted under the run's
    # pii_redaction, and a redaction error fails the check as an evaluator redaction error
    # does, so the raw objective and reason are never sent and the budget is not spent.
    try:
        continuation_message = make_goal_continuation_message(goal, evaluation, pii_redaction=getattr(app_config, "pii_redaction", None))
    except Exception as exc:
        logger.warning("Could not redact the goal continuation for thread %s after run %s", thread_id, run_id, exc_info=True)
        # Only the exception type is stored: the error message could quote the text.
        evaluation = GoalEvaluation(
            satisfied=False,
            blocker="run_failed",
            reason=f"The goal continuation could not be redacted ({type(exc).__name__}).",
            evidence_summary="",
        )
        await _persist(goal, evaluation, compute_no_progress_count(goal, evaluation, evidence_signature=evidence_signature, operation_progress=operation_progress), stand_down_reason="evaluator_failed")
        return None

    next_count = int(goal.get("continuation_count", 0)) + 1
    updated_goal = await _persist(goal, evaluation, no_progress_count, continuation_count=next_count)
    if updated_goal is None:
        return None

    # Final guard: the persist above bumped the checkpoint id, so only the visible
    # conversation signature is meaningful for detecting a racing user turn here.
    try:
        latest_goal, latest_checkpoint_tuple = await _reread_goal_and_checkpoint(checkpointer, thread_id)
    except Exception:
        logger.warning("Could not verify queued goal continuation for thread %s", thread_id, exc_info=True)
        return None
    if not _goal_instance_matches(updated_goal, latest_goal) or latest_checkpoint_tuple is None:
        return None
    if visible_conversation_signature(await _materialized_checkpoint_messages(accessor, thread_id)) != conversation_signature_before:
        # Do not pass continuation_count here: the persist above already
        # committed it (as next_count). Re-passing next_count would make
        # _persist_goal_evaluation's race guard (#4088) see that same write as
        # a "current_count" bump and add another +1 on top of it, silently
        # double-counting this single continuation attempt against the
        # continuation budget even though it is being stood down, not
        # delivered. Omitting it leaves the already-committed count untouched,
        # matching every other stand-down call site in this function.
        await _persist(
            latest_goal,
            evaluation,
            no_progress_count,
            stand_down_reason="thread_changed_before_continuation",
        )
        return None

    logger.info(
        "Run %s continuing thread %s for active goal (%d/%d)",
        run_id,
        thread_id,
        updated_goal.get("continuation_count", next_count),
        updated_goal.get("max_continuations", 0),
    )
    return {"messages": [continuation_message]}


def _is_edit_replay_run(record: RunRecord) -> bool:
    metadata = record.metadata or {}
    return metadata.get("replay_kind") == "edit"


async def _ensure_finalizing_before_edit_failure(run_manager: RunManager, record: RunRecord) -> None:
    if _is_edit_replay_run(record) and not record.finalizing:
        await run_manager.set_finalizing(record.run_id, True)


async def _materialized_goal_checkpoint_values(
    *,
    accessor: CheckpointStateAccessor | None,
    thread_id: str,
    fallback_values: dict[str, Any],
) -> dict[str, Any] | None:
    if accessor is None:
        return fallback_values
    try:
        snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
    except Exception:
        logger.warning("Could not materialize goal checkpoint values for thread %s; skipping values frame", thread_id, exc_info=True)
        return None
    snapshot_values = getattr(snapshot, "values", None)
    return snapshot_values if isinstance(snapshot_values, dict) else None


async def _publish_restored_checkpoint_values(
    *,
    bridge: StreamBridge,
    run_id: str,
    accessor: CheckpointStateAccessor | None,
    thread_id: str,
) -> None:
    if accessor is None:
        return
    snapshot = await accessor.aget({"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}})
    values = getattr(snapshot, "values", None)
    if isinstance(values, dict):
        # The rollback has already succeeded. A missing Redis reply must not
        # prevent the interrupted reply and terminal receipt from being saved.
        bounded = _declared_bridge_method(bridge, "interrupted_finalization")
        with bounded(run_id) if bounded is not None else nullcontext():
            await bridge.publish(run_id, "values", serialize(values, mode="values"))


@dataclass(frozen=True)
class RollbackPoint:
    """Materialized pre-run state used to restore the thread after cancellation.

    Raw checkpoint blobs cannot reconstruct Delta-channel messages (their
    checkpoints omit the materialized value). Alongside messages and raw
    pending writes, full mode captures companion fields of pending tool
    results and delta mode captures all other materialized state.
    """

    config: dict[str, Any]
    state_values: dict[str, Any]
    messages: tuple[Any, ...]
    metadata: dict[str, Any]
    pending_writes: tuple[tuple[str, str, Any], ...]


def _pending_tool_updates(point: RollbackPoint, graph: Any) -> dict[str, Any]:
    """Carry only outputs of the trailing tool batch, in materialized graph order.

    A fresh input discards the previous step's pending writes. Replaying the
    step instead could execute unfinished tools. Match against the live view
    so older turns (including reused call IDs) and unrelated writes stay out.
    """
    if not point.pending_writes or not point.messages or not isinstance(point.messages[-1], ToolMessage):
        return {}

    start = len(point.messages)
    while start and isinstance(point.messages[start - 1], ToolMessage):
        start -= 1
    if not start or not isinstance(batch := point.messages[start - 1], AIMessage):
        return {}

    pending: dict[str, str] = {}
    for task_id, channel, value in point.pending_writes:
        if channel != "messages":
            continue
        # Full checkpoints can retain raw Command dictionaries even though
        # the thread view already contains ToolMessages. Coerce independently
        # so a malformed entry cannot hide another result in the same write.
        for raw in value if isinstance(value, (list, tuple)) else [value]:
            try:
                (message,) = convert_to_messages([raw])
            except (KeyError, TypeError, ValueError, NotImplementedError):
                continue
            if isinstance(message, ToolMessage) and message.tool_call_id:
                if message.tool_call_id in pending:
                    return {}
                pending[message.tool_call_id] = task_id

    calls = {call["id"] for call in batch.tool_calls if call.get("id")}
    if len(calls) != len(batch.tool_calls):
        return {}
    eligible = calls & pending.keys()
    results = [message for message in point.messages[start:] if isinstance(message, ToolMessage) and message.tool_call_id in eligible]
    if not results or len({message.tool_call_id for message in results}) != len(results):
        return {}
    # A tool can update state alongside its receipt (e.g. view_image).
    # Use the already reduced values, never re-apply the entire history
    # through an additive reducer. Leave scheduling and resume writes alone.
    completed = {pending[message.tool_call_id] for message in results}
    fields = {key for task, key, _ in point.pending_writes if task in completed and key != "messages"}
    writable = graph_writable_channels(graph) or frozenset()
    reducers = graph_reducer_channels(graph) or frozenset()
    updates: dict[str, Any] = {"messages": results}
    for key in fields & writable & point.state_values.keys():
        value = copy.deepcopy(point.state_values[key])
        updates[key] = Overwrite(value) if key in reducers else value
    return updates


async def _capture_rollback_point(
    accessor: CheckpointStateAccessor,
    checkpointer: Any,
    read_config: dict[str, Any],
) -> RollbackPoint | None:
    """Materialize the pre-run checkpoint state and its raw pending writes.

    Returns ``None`` when the thread has no checkpoint yet; the caller keeps
    the existing delete/reset rollback contract for that case.
    """
    snapshot = await accessor.aget(read_config)
    snapshot_config = getattr(snapshot, "config", None) or {}
    configurable = snapshot_config.get("configurable") or {}
    if not configurable.get("checkpoint_id"):
        return None
    checkpoint_tuple = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", snapshot_config)
    raw_values = getattr(snapshot, "values", None) or {}
    messages = raw_values.get("messages") if isinstance(raw_values, dict) else None
    pending_writes = tuple(getattr(checkpoint_tuple, "pending_writes", ()) or ())
    # Delta rollback needs the entire view. Full mode only needs companion
    # fields of pending tool writes, not a copy of every channel on each run.
    state_values = {}
    if isinstance(raw_values, dict):
        if accessor.mode == "delta":
            state_values = copy.deepcopy({key: value for key, value in raw_values.items() if key != "messages"})
        elif pending_writes and messages and isinstance(messages[-1], ToolMessage):
            state_values = {key: raw_values[key] for _, key, _ in pending_writes if key != "messages" and key in raw_values}
    return RollbackPoint(
        config={
            "configurable": {
                "thread_id": configurable.get("thread_id"),
                "checkpoint_ns": configurable.get("checkpoint_ns") or "",
                "checkpoint_id": configurable.get("checkpoint_id"),
            }
        },
        state_values=state_values,
        messages=tuple(messages or ()),
        metadata=dict(getattr(snapshot, "metadata", None) or {}),
        pending_writes=pending_writes,
    )


def _complete_state_replacement_values(
    *,
    mutation_graph: Any,
    selected_values: dict[str, Any],
    current_values: dict[str, Any],
    run_id: str,
    operation: str,
) -> dict[str, Any]:
    """Build a whole-state replacement through the graph's effective schema."""
    writable_fields = graph_writable_channels(mutation_graph)
    reducer_fields = graph_reducer_channels(mutation_graph)
    if writable_fields is None or reducer_fields is None:
        raise RuntimeError(f"Run {run_id} could not inspect the state schema for {operation}")

    replacement_values: dict[str, Any] = {}
    for field_name in writable_fields:
        if field_name in selected_values:
            replacement = copy.deepcopy(selected_values[field_name])
        elif field_name in current_values:
            # LangGraph has no public "unset channel" update. A fresh channel
            # exposes its schema default when one exists (for example [] / {});
            # optional and otherwise-unconstructible channels reset to None.
            channel = mutation_graph.channels.get(field_name)
            replacement = copy.deepcopy(channel.get()) if channel is not None and channel.is_available() else None
        else:
            continue
        replacement_values[field_name] = Overwrite(replacement) if field_name in reducer_fields else replacement
    return replacement_values


def _is_resume_command_input(graph_input: Any) -> bool:
    """Identify requests that need to preserve interrupted execution position."""
    return isinstance(graph_input, Command) and graph_input.resume is not None


def _hitl_action_calls(actions: list[Mapping[str, Any]]) -> dict[str, str]:
    """Calls for journal adoption: only actions that also carry a usable ``tool_call_id``.

    The calls were dispatched by the paused Run, but the resume Run produces
    their results: a rejection is returned by the approval gate without a tool
    callback, so the resume journal must adopt these calls to persist it.
    """
    return {action["tool_call_id"]: action["tool_name"] for action in actions if isinstance(action.get("tool_call_id"), str) and action["tool_call_id"] and isinstance(action.get("tool_name"), str)}


async def _pending_hitl_resume_actions(checkpointer: Any, checkpoint_config: dict[str, Any], graph_input: Any) -> list[Mapping[str, Any]]:
    """Return the actions of the live durable pause this resume answers."""
    if checkpointer is None or not _is_resume_command_input(graph_input) or not isinstance(graph_input.resume, Mapping):
        return []
    from deerflow.approvals.protocol import approval_responses
    from deerflow.runtime.checkpoint_history import recent_checkpoint_history

    responses = approval_responses(graph_input.resume)
    if not isinstance(responses, list):
        return []
    response_ids = {response.get("tool_call_id") for response in responses if isinstance(response, Mapping) and isinstance(response.get("tool_call_id"), str)}
    if not response_ids:
        return []
    async for checkpoint_tuple in recent_checkpoint_history(checkpointer, checkpoint_config):
        writes = list(getattr(checkpoint_tuple, "pending_writes", ()) or ())
        # The newest checkpoint carrying either marker decides whether the pause
        # is still live. A newer head-moving write must not hide an interrupt;
        # a newer resume must not resurrect an older one.
        if any(isinstance(write, (list, tuple)) and len(write) >= 2 and write[1] == "__resume__" for write in writes):
            return []
        interrupt_writes = [write for write in writes if isinstance(write, (list, tuple)) and len(write) >= 3 and write[1] == "__interrupt__"]
        if not interrupt_writes:
            continue
        matched: list[Mapping[str, Any]] = []
        for write in interrupt_writes:
            interrupts = write[2] if isinstance(write[2], (list, tuple)) else (write[2],)
            for pending_interrupt in interrupts:
                payload = getattr(pending_interrupt, "value", None)
                if not isinstance(payload, Mapping) or payload.get("kind") != "hitl_approval":
                    continue
                # Version 2 routes parallel decisions by LangGraph interrupt
                # ID. Match each pause against its own response group, rather
                # than comparing every action with the flattened batch.
                interrupt_id = getattr(pending_interrupt, "id", None)
                grouped_responses = responses if "responses" in graph_input.resume else approval_responses(graph_input.resume.get(interrupt_id))
                if not isinstance(grouped_responses, list):
                    continue
                group_ids = {response.get("tool_call_id") for response in grouped_responses if isinstance(response, Mapping) and isinstance(response.get("tool_call_id"), str)}
                pending_ids = payload.get("pending_tool_call_ids")
                actions = payload.get("actions")
                if not isinstance(pending_ids, list) or set(pending_ids) != group_ids or not isinstance(actions, list):
                    continue
                matched.extend(action for action in actions if isinstance(action, Mapping))
        return matched
    return []


def _is_all_reject_hitl_resume(graph_input: Any) -> bool:
    """Return whether this is a well-formed reject-only HITL resume payload."""
    if not isinstance(graph_input, Command) or not isinstance(graph_input.resume, dict):
        return False
    from deerflow.approvals.protocol import approval_responses

    responses = approval_responses(graph_input.resume)
    return (
        isinstance(responses, list)
        and bool(responses)
        and all(isinstance(response, dict) and response.get("option_id") == "reject" and isinstance(response.get("tool_call_id"), str) and bool(response["tool_call_id"]) for response in responses)
    )


class CheckpointResumeRejected(RuntimeError):
    """Checkpoint preparation was rejected before any state write."""


async def _linearize_delta_checkpoint_resume(
    *,
    accessor: CheckpointStateAccessor,
    checkpointer: Any,
    config: dict[str, Any],
    thread_id: str,
    run_id: str,
    resume_command: bool = False,
    verified_worker_pause_id: str | None = None,
) -> list[Any] | None:
    """Replace a delta-mode checkpoint fork with an equivalent linear write.

    Resuming from an older checkpoint forks the lineage, and in ``delta`` mode
    the fork's state cannot be materialized correctly: the delta history walk
    collects **every** ``pending_writes`` entry stored on each on-path
    ancestor, but a shared parent also carries the writes of the sibling child
    that was abandoned. Those writes are replayed into the fork, so the run
    starts from a message list that still contains the answer it was supposed
    to replace — regenerating in a branched thread surfaced this as the old
    assistant message reappearing beside the new one after a reload (#4458).
    Reproduced on postgres, sqlite, and the in-memory saver; ``full`` mode is
    unaffected because its checkpoints carry complete ``channel_values`` and
    need no replay.

    The upstream contract (`BaseCheckpointSaver.get_delta_channel_history` and
    the savers overriding it) is where write-to-child ownership belongs, so
    this does not reimplement it. Instead the fork is expressed as what it
    means: materialize the requested checkpoint's state and write it with
    replace semantics on the **current head**, which has no other children,
    then run linearly. Every materialized channel is restored; channels that
    exist only on the newer head are reset to their schema default (or
    ``None`` when the channel has no constructible default). The abandoned
    turn stays in checkpoint history as the rewritten head's ancestry.

    The owner's current goal and continuation budget survive replay; the old
    achievement record cannot certify the new answer. Full mode applies that
    policy through the run input after scheduled-goal preflight instead.

    Returns the materialized messages when the resume was linearized, or
    ``None`` when there was nothing to do (full mode, no checkpoint selector,
    a non-root namespace, or a selector that already names the head). Failures
    propagate: silently falling back to the fork would persist the corrupted
    history this exists to prevent. The worker call site holds
    ``_checkpoint_thread_lock`` across rollback capture and this rewrite; do
    not reacquire that non-reentrant lock inside this helper.
    """
    if checkpointer is None or accessor.mode != "delta":
        return None
    configurable = config.get("configurable")
    if not isinstance(configurable, dict):
        return None
    checkpoint_id = configurable.get("checkpoint_id")
    if not isinstance(checkpoint_id, str) or not checkpoint_id:
        return None
    if configurable.get("checkpoint_ns"):
        # Subgraph namespaces have their own lineage; the Gateway only selects
        # root checkpoints, so leave anything else untouched.
        return None

    if resume_command and checkpoint_id == verified_worker_pause_id:
        # Only title/history copies separate this pause from the head. No
        # sibling wrote messages, and a state rewrite would discard the task
        # and its earlier answers. Resume it with its pending writes intact.
        return None

    head_config: dict[str, Any] = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    head = await accessor.aget(head_config)
    if _checkpoint_id(head) == checkpoint_id:
        # Selecting the head is already linear — no sibling can exist yet.
        return None

    source_config: dict[str, Any] = {"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}}
    snapshot = await accessor.aget(source_config)
    values = getattr(snapshot, "values", None) or {}
    messages = values.get("messages") if isinstance(values, dict) else None
    if not isinstance(messages, list):
        raise RuntimeError(f"Run {run_id} could not materialize resume checkpoint {checkpoint_id}")
    # Pending Sends cannot survive the state-only rewrite for any input shape.
    # Resume commands also need branch-triggered execution positions preserved;
    # fresh input may regenerate those nodes. Check both the selected state and
    # the head that would be overwritten. The synthetic input entry is not work.
    for location, checkpoint_config, inspected_snapshot in (("selected", source_config, snapshot), ("head", head.config, head)):
        inspected_id = checkpoint_config["configurable"]["checkpoint_id"]
        checkpoint_tuple = await accessor.aget_tuple(checkpoint_config)
        if checkpoint_tuple is None:
            raise CheckpointResumeRejected(f"Run {run_id} could not inspect pending execution for {location} checkpoint {inspected_id} while resuming checkpoint {checkpoint_id}")
        pending_nodes = tuple(sorted(node for node in (getattr(inspected_snapshot, "next", None) or ()) if node != "__start__")) if resume_command else ()
        if (checkpoint_tuple.checkpoint.get("channel_values") or {}).get("__pregel_tasks") or pending_nodes:
            pending_detail = f" for {pending_nodes}" if pending_nodes else ""
            raise CheckpointResumeRejected(
                f"Run {run_id} cannot resume an older delta checkpoint {checkpoint_id}: the {location} checkpoint {inspected_id} has pending execution{pending_detail}. "
                "Resume pending work from the latest checkpoint; to regenerate completed work, submit new input from the latest checkpoint."
            )
    head_config["metadata"] = _checkpoint_execution_metadata(getattr(snapshot, "metadata", None))

    # Write through the thread's effective schema so every application and
    # middleware channel can be restored. Reducer channels need Overwrite to
    # replace their already-aggregated value instead of merging it again.
    mutation_graph = build_state_mutation_graph("checkpoint_resume", accessor.mode, graph_state_schema(getattr(accessor, "graph", None)))
    selected_values = dict(values)
    head_values = getattr(head, "values", None) or {}
    head_values = dict(head_values) if isinstance(head_values, dict) else {}
    selected_values["goal"] = head_values.get("goal")
    selected_values["goal_outcome"] = None
    replacement_values = _complete_state_replacement_values(
        mutation_graph=mutation_graph,
        selected_values=selected_values,
        current_values=head_values,
        run_id=run_id,
        operation="checkpoint resume",
    )

    mutation_accessor = CheckpointStateAccessor.bind(mutation_graph, checkpointer, mode=accessor.mode)
    await mutation_accessor.aupdate(head_config, replacement_values, as_node="checkpoint_resume")
    configurable.pop("checkpoint_id", None)
    configurable.pop("checkpoint_map", None)
    logger.info("Run %s linearized a delta-mode resume of checkpoint %s onto thread %s", run_id, checkpoint_id, thread_id)
    return list(messages)


def _checkpoint_execution_metadata(metadata: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep the server-owned execution metadata when rewriting a checkpoint."""
    preserved = checkpoint_agent_binding_metadata(metadata)
    if metadata is not None and CHECKPOINT_SCOPE_METADATA_KEY in metadata:
        scope = ThreadCapabilityScope.from_checkpoint_value(metadata[CHECKPOINT_SCOPE_METADATA_KEY])
        preserved[CHECKPOINT_SCOPE_METADATA_KEY] = scope.model_dump_json()
    return preserved


async def _rollback_to_pre_run_checkpoint(
    *,
    accessor: CheckpointStateAccessor | None,
    checkpointer: Any,
    thread_id: str,
    run_id: str,
    rollback_point: RollbackPoint | None,
    snapshot_capture_failed: bool,
) -> bool:
    """Restore the complete pre-run state and report whether it completed.

    Full mode forks the pre-run checkpoint and restores messages and pending
    tool updates. Other channels inherit from the parent. Delta mode cannot safely fork
    once the cancelled path has attached writes to the same parent, so it
    replaces every captured channel on the current head instead. Both writes
    use a state-only mutation graph whose synthetic ``rollback_restore`` node
    finishes immediately and schedules no agent work.
    """
    if checkpointer is None:
        logger.info("Run %s rollback requested but no checkpointer is configured", run_id)
        return False

    if snapshot_capture_failed:
        logger.warning("Run %s rollback skipped: pre-run checkpoint capture failed", run_id)
        return False

    if rollback_point is None:
        await _call_checkpointer_method(checkpointer, "adelete_thread", "delete_thread", thread_id)
        logger.info("Run %s rollback reset thread %s to empty state", run_id, thread_id)
        return True

    configurable = rollback_point.config.get("configurable", {})
    if not configurable.get("checkpoint_id"):
        logger.warning("Run %s rollback skipped: pre-run checkpoint has no checkpoint id", run_id)
        return False

    if accessor is None:
        # Unreachable in practice: a rollback point can only be captured
        # through the bound accessor. Stay fail-closed.
        logger.warning("Run %s rollback skipped: agent accessor unavailable", run_id)
        return False

    # Compile with the thread's effective schema so middleware-contributed
    # channels survive (the base ThreadState fallback would silently drop
    # them).
    mutation_graph = build_state_mutation_graph("rollback_restore", accessor.mode, graph_state_schema(getattr(accessor, "graph", None)))
    mutation_accessor = CheckpointStateAccessor.bind(mutation_graph, checkpointer, mode=accessor.mode)
    if accessor.mode == "delta":
        # A delta rollback fork has the same write-ownership problem as a
        # checkpoint resume: the captured parent now carries writes from the
        # cancelled sibling. Restore linearly on the current head instead.
        restore_config: dict[str, Any] = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        current = await accessor.aget(restore_config)
        raw_current_values = getattr(current, "values", None) or {}
        current_values = dict(raw_current_values) if isinstance(raw_current_values, dict) else {}
        selected_values = copy.deepcopy(rollback_point.state_values)
        selected_values["messages"] = list(rollback_point.messages)
        replacement_values = _complete_state_replacement_values(
            mutation_graph=mutation_graph,
            selected_values=selected_values,
            current_values=current_values,
            run_id=run_id,
            operation="rollback",
        )
    else:
        restore_config = {
            **rollback_point.config,
            "configurable": dict(rollback_point.config.get("configurable", {})),
        }
        # The parent blobs predate pending tool writes. Restore their companion
        # fields alongside the entire pre-run message history.
        replacement_values = _pending_tool_updates(rollback_point, mutation_graph)
        replacement_values["messages"] = Overwrite(list(rollback_point.messages))

    restore_config["metadata"] = _checkpoint_execution_metadata(rollback_point.metadata)

    restored_config = await mutation_accessor.aupdate(
        restore_config,
        replacement_values,
        as_node="rollback_restore",
    )
    if not isinstance(restored_config, dict):
        raise RuntimeError(f"Run {run_id} rollback restore returned invalid config: expected dict")
    restored_configurable = restored_config.get("configurable", {})
    if not isinstance(restored_configurable, dict):
        raise RuntimeError(f"Run {run_id} rollback restore returned invalid config payload")
    restored_checkpoint_id = restored_configurable.get("checkpoint_id")
    if not restored_checkpoint_id:
        raise RuntimeError(f"Run {run_id} rollback restore did not return checkpoint_id")

    pending_writes = rollback_point.pending_writes
    if not pending_writes:
        return True

    writes_by_task: dict[str, list[tuple[str, Any]]] = {}
    for item in pending_writes:
        if not isinstance(item, (tuple, list)) or len(item) != 3:
            raise RuntimeError(f"Run {run_id} rollback failed: pending_write is not a 3-tuple: {item!r}")
        task_id, channel, value = item
        if not isinstance(channel, str):
            raise RuntimeError(f"Run {run_id} rollback failed: pending_write has non-string channel: task_id={task_id!r}, channel={channel!r}")
        writes_by_task.setdefault(str(task_id), []).append((channel, value))

    for task_id, writes in writes_by_task.items():
        await _call_checkpointer_method(
            checkpointer,
            "aput_writes",
            "put_writes",
            restored_config,
            writes,
            task_id=task_id,
        )
    return True


def _new_checkpoint_marker() -> dict[str, str]:
    marker = empty_checkpoint()
    return {"id": marker["id"], "ts": marker["ts"]}


def _bump_channel_version(checkpointer: Any, current_version: Any) -> Any:
    """Return a strictly-different next version for a checkpoint channel.

    DB-backed LangGraph savers (PostgresSaver / v4 SqliteSaver blob layout)
    persist channel blobs keyed by ``channel_versions[<channel>]``, so the
    new value MUST differ from the prior value. We delegate to the
    checkpointer's ``get_next_version`` when available — that is the canonical
    versioning scheme each saver picks (int, monotonic float, or
    UUID-shaped string). When the checkpointer doesn't expose it (or it
    returns ``None``/an unchanged value), fall back to a defensive bump that
    still guarantees inequality.
    """
    get_next_version = getattr(checkpointer, "get_next_version", None)
    if callable(get_next_version):
        try:
            next_version = get_next_version(current_version, None)
        except Exception:
            next_version = None
        if next_version is not None and next_version != current_version:
            return next_version
        # fall through to defensive bump

    if isinstance(current_version, bool):
        # ``bool`` is a subclass of ``int``; treat True/False as 1/0 instead of
        # adding to the boolean itself, which would produce an int anyway but
        # via a path that surprises readers.
        return int(current_version) + 1
    if isinstance(current_version, int):
        return current_version + 1
    if isinstance(current_version, float):
        # Match LangGraph's default float versioning (monotonic increment).
        return current_version + 1.0
    if isinstance(current_version, str):
        try:
            return str(int(current_version) + 1)
        except ValueError:
            return f"{current_version}.1"
    return 1


def _checkpoint_identity(ckpt_tuple: Any | None, checkpoint: dict[str, Any]) -> str | None:
    tuple_config = getattr(ckpt_tuple, "config", {}) or {}
    tuple_configurable = tuple_config.get("configurable", {}) if isinstance(tuple_config, dict) else {}
    if isinstance(tuple_configurable, dict):
        checkpoint_id = tuple_configurable.get("checkpoint_id")
        if isinstance(checkpoint_id, str) and checkpoint_id:
            return checkpoint_id
    checkpoint_id = checkpoint.get("id")
    return checkpoint_id if isinstance(checkpoint_id, str) and checkpoint_id else None


def _checkpoint_namespace(ckpt_tuple: Any | None) -> str:
    tuple_config = getattr(ckpt_tuple, "config", {}) or {}
    tuple_configurable = tuple_config.get("configurable", {}) if isinstance(tuple_config, dict) else {}
    checkpoint_ns = tuple_configurable.get("checkpoint_ns", "") if isinstance(tuple_configurable, dict) else ""
    return checkpoint_ns if isinstance(checkpoint_ns, str) else ""


def _graph_input_messages(graph_input: Any | None) -> list[Any]:
    if not isinstance(graph_input, dict):
        return []
    messages = graph_input.get("messages")
    if isinstance(messages, list):
        return messages
    if isinstance(messages, tuple):
        return list(messages)
    return []


def _title_generation_state(channel_values: dict[str, Any], graph_input: Any | None) -> dict[str, Any]:
    state = dict(channel_values)
    messages = state.get("messages")
    if not messages:
        fallback_messages = _graph_input_messages(graph_input)
        if fallback_messages:
            state["messages"] = fallback_messages
    return state


def valid_duration_entry(run_id: Any, duration_seconds: Any) -> bool:
    """Check that (run_id, duration_seconds) is a well-formed duration entry."""
    return isinstance(run_id, str) and bool(run_id) and isinstance(duration_seconds, int) and not isinstance(duration_seconds, bool)


RUN_MESSAGE_IDS_METADATA_KEY = "run_message_ids"


def valid_run_message_id_entry(message_id: Any, run_id: Any) -> bool:
    """Check that a persisted legacy message-to-run attribution is well formed."""
    return isinstance(message_id, str) and bool(message_id) and isinstance(run_id, str) and bool(run_id)


async def persist_run_history_metadata(
    *,
    checkpointer: Any,
    thread_id: str,
    durations: dict[str, int] | None = None,
    message_run_ids: dict[str, str] | None = None,
) -> bool:
    """Merge validated run history indexes into a metadata-only checkpoint.

    Durations accumulate so the history fast path can serve every known turn
    from the latest checkpoint. Legacy AI-message attributions are persisted
    alongside them for every audited AI ID, including boundary fallbacks whose
    event lookup was exhaustively empty. The full mapping is deliberate: it is
    both the exact-attribution cache and the negative-result coverage proof.
    While the materialized message set at the head remains unchanged, later
    reads query only uncached IDs. This metadata-only merge retains existing
    entries, so compaction timing or historical migration may leave stale IDs;
    reads ignore them because they only consult IDs in the materialized history.
    """
    duration_updates = {run_id: max(0, duration_seconds) for run_id, duration_seconds in (durations or {}).items() if valid_duration_entry(run_id, duration_seconds)}
    message_run_id_updates = {message_id: run_id for message_id, run_id in (message_run_ids or {}).items() if valid_run_message_id_entry(message_id, run_id)}
    if not duration_updates and not message_run_id_updates:
        return False

    ckpt_config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    async with _checkpoint_thread_lock(thread_id):
        for _attempt in range(3):
            ckpt_tuple = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", ckpt_config)
            if ckpt_tuple is None:
                return False

            checkpoint = dict(getattr(ckpt_tuple, "checkpoint", {}) or {})
            metadata = dict(getattr(ckpt_tuple, "metadata", {}) or {})
            raw_run_durations = metadata.get("run_durations")
            run_durations = {key: value for key, value in raw_run_durations.items() if valid_duration_entry(key, value)} if isinstance(raw_run_durations, dict) else {}
            raw_message_run_ids = metadata.get(RUN_MESSAGE_IDS_METADATA_KEY)
            run_message_ids = {message_id: run_id for message_id, run_id in raw_message_run_ids.items() if valid_run_message_id_entry(message_id, run_id)} if isinstance(raw_message_run_ids, dict) else {}
            changed_durations = {run_id: duration for run_id, duration in duration_updates.items() if run_durations.get(run_id) != duration}
            changed_message_run_ids = {message_id: run_id for message_id, run_id in message_run_id_updates.items() if run_message_ids.get(message_id) != run_id}
            if not changed_durations and not changed_message_run_ids:
                return False

            run_durations.update(changed_durations)
            run_message_ids.update(changed_message_run_ids)
            parent_checkpoint_id = _checkpoint_identity(ckpt_tuple, checkpoint)
            latest_tuple = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", ckpt_config)
            latest_checkpoint = dict(getattr(latest_tuple, "checkpoint", {}) or {}) if latest_tuple is not None else {}
            if _checkpoint_identity(latest_tuple, latest_checkpoint) != parent_checkpoint_id:
                continue

            checkpoint.update(_new_checkpoint_marker())
            metadata["source"] = "update"
            prev_step = metadata.get("step")
            metadata["step"] = (prev_step + 1) if isinstance(prev_step, int) else 1
            metadata["run_durations"] = run_durations
            if run_message_ids:
                metadata[RUN_MESSAGE_IDS_METADATA_KEY] = run_message_ids
            else:
                metadata.pop(RUN_MESSAGE_IDS_METADATA_KEY, None)
            metadata["writes"] = {
                "runtime_run_duration": {
                    "run_ids": sorted(changed_durations),
                    "message_ids": sorted(changed_message_run_ids),
                }
            }

            checkpoint_ns = _checkpoint_namespace(ckpt_tuple)
            write_config = {
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": checkpoint_ns,
                    "checkpoint_id": parent_checkpoint_id,
                }
            }
            await _call_checkpointer_method(
                checkpointer,
                "aput",
                "put",
                write_config,
                checkpoint,
                metadata,
                {},
            )
            return True
    return False


async def persist_run_durations(
    *,
    checkpointer: Any,
    thread_id: str,
    durations: dict[str, int],
) -> bool:
    """Merge validated run durations into a metadata-only checkpoint."""
    return await persist_run_history_metadata(
        checkpointer=checkpointer,
        thread_id=thread_id,
        durations=durations,
    )


async def _persist_run_duration(
    *,
    checkpointer: Any,
    thread_id: str,
    run_id: str,
    duration_seconds: int,
) -> None:
    """Persist one completed run duration in the thread checkpoint metadata."""
    await persist_run_durations(
        checkpointer=checkpointer,
        thread_id=thread_id,
        durations={run_id: duration_seconds},
    )


async def _ensure_interrupted_title(*, checkpointer: Any, thread_id: str, app_config: AppConfig | None, graph_input: Any | None = None, accessor: CheckpointStateAccessor | None = None, record: RunRecord | None = None) -> str | None:
    """Persist a local fallback title for interrupted or recursion-capped first turns.

    Returns the title that is now persisted (existing or newly written), or
    ``None`` when no checkpoint is available or no title text can be derived.
    Idempotent: re-invoking against a checkpoint that already carries a title
    short-circuits without writing a new checkpoint.
    """
    from deerflow.agents.middlewares.title_middleware import TitleMiddleware

    middleware = TitleMiddleware(app_config=app_config) if app_config is not None else TitleMiddleware()
    ckpt_config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}

    for _attempt in range(3):
        ckpt_tuple = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", ckpt_config)
        checkpoint = copy.deepcopy(getattr(ckpt_tuple, "checkpoint", {}) or {}) if ckpt_tuple is not None else empty_checkpoint()
        channel_values = dict(checkpoint.get("channel_values", {}) or {})
        existing_title = channel_values.get("title")
        if existing_title:
            return existing_title

        if ckpt_tuple is not None and accessor is not None and accessor.mode == "delta":
            # Reconstruct messages at this exact checkpoint before checking which turn stopped.
            snapshot = await accessor.aget(ckpt_tuple.config)
            channel_values = snapshot.values
        result = middleware._generate_title_result(_title_generation_state(channel_values, graph_input), allow_partial_exchange=True)
        title = result.get("title") if isinstance(result, dict) else None
        if not title:
            return None

        # ``empty_checkpoint()`` creates a fresh id every time; only real tuples
        # carry an identity stable enough for the stale-snapshot comparison.
        base_identity = _checkpoint_identity(ckpt_tuple, checkpoint) if ckpt_tuple is not None else None
        latest_tuple = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", ckpt_config)
        latest_checkpoint = copy.deepcopy(getattr(latest_tuple, "checkpoint", {}) or {}) if latest_tuple is not None else empty_checkpoint()
        latest_identity = _checkpoint_identity(latest_tuple, latest_checkpoint) if latest_tuple is not None else None
        if base_identity is None:
            if latest_identity is not None:
                continue
        elif latest_identity != base_identity:
            continue

        checkpoint = latest_checkpoint
        channel_values = dict(checkpoint.get("channel_values", {}) or {})
        existing_title = channel_values.get("title")
        if existing_title:
            return existing_title

        channel_values["title"] = title
        marker = _new_checkpoint_marker()
        checkpoint.update({"id": marker["id"], "ts": marker["ts"], "channel_values": channel_values})

        # Bump ``channel_versions["title"]`` and declare the bump in ``new_versions``
        # so DB-backed savers (SqliteSaver v4 / PostgresSaver) actually persist the
        # new blob — those savers strip inline ``channel_values`` from ``put`` and
        # only write blobs for channels listed in ``new_versions``. The legacy
        # single-table sqlite saver ignores ``new_versions`` and inlines the
        # snapshot, so this path is correct for both layouts. Mirrors
        # ``_rollback_to_pre_run_checkpoint`` in the same file.
        channel_versions = dict(checkpoint.get("channel_versions", {}) or {})
        next_title_version = _bump_channel_version(checkpointer, channel_versions.get("title"))
        channel_versions["title"] = next_title_version
        checkpoint["channel_versions"] = channel_versions

        metadata = dict(getattr(latest_tuple, "metadata", {}) or {})
        metadata["source"] = "update"
        prev_step = metadata.get("step")
        metadata["step"] = (prev_step + 1) if isinstance(prev_step, int) else 1
        metadata["writes"] = {"runtime_interrupt_title": {"title": title}}

        checkpoint_ns = _checkpoint_namespace(latest_tuple)
        # Parent to the checkpoint this write was derived from - a parentless
        # raw write would sever Delta-channel replay ancestry (and truncate
        # full-mode history walks).
        write_config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns, "checkpoint_id": latest_identity}}
        await _call_checkpointer_method(
            checkpointer,
            "aput",
            "put",
            write_config,
            checkpoint,
            metadata,
            {"title": next_title_version},
        )
        if record is not None and record.final_checkpoint_id and record.final_checkpoint_id == latest_identity:
            record.final_checkpoint_id = marker["id"]
        return title

    return None


def _lg_mode_to_sse_event(mode: str) -> str:
    """Map LangGraph internal stream_mode name to SSE event name.

    LangGraph's ``astream(stream_mode="messages")`` produces message
    tuples.  The SSE protocol calls this ``messages-tuple`` when the
    client explicitly requests it, but the default SSE event name used
    by LangGraph Platform is simply ``"messages"``.
    """
    # All LG modes map 1:1 to SSE event names — "messages" stays "messages"
    return mode


def _error_fallback_message_from_metadata(metadata: dict[str, Any], content: Any) -> str:
    detail = metadata.get("error_detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    reason = metadata.get("error_reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    if isinstance(content, str) and content.strip():
        return content.strip()[:2000]
    return "LLM provider failed after retries"


def _message_id(obj: Any) -> str | None:
    """Best-effort extraction of a stable message id from a message-like object."""
    msg_id = getattr(obj, "id", None)
    if isinstance(msg_id, str) and msg_id:
        return msg_id
    if isinstance(obj, dict):
        raw = obj.get("id")
        if isinstance(raw, str) and raw:
            return raw
    return None


def _try_extract_from_message(obj: Any, pre_existing_ids: set[str] | None = None) -> str | None:
    """Try to extract fallback marker from a single message object or dict.

    Messages whose id appears in ``pre_existing_ids`` are skipped — those are
    history checkpointed by a *prior* run on this thread and any fallback
    marker on them was already accounted for when that earlier run finished.
    Without this filter, a single past run that ended with a fallback marker
    would mark every subsequent run on the same thread as ``error``, because
    LangGraph replays the full message history through ``stream_mode="values"``.
    """
    if pre_existing_ids:
        msg_id = _message_id(obj)
        if msg_id is not None and msg_id in pre_existing_ids:
            return None

    additional_kwargs = getattr(obj, "additional_kwargs", None)
    if isinstance(additional_kwargs, dict) and additional_kwargs.get("deerflow_error_fallback"):
        return _error_fallback_message_from_metadata(additional_kwargs, getattr(obj, "content", None))

    if isinstance(obj, dict):
        nested_kwargs = obj.get("additional_kwargs")
        if isinstance(nested_kwargs, dict) and nested_kwargs.get("deerflow_error_fallback"):
            return _error_fallback_message_from_metadata(nested_kwargs, obj.get("content"))
    return None


def _extract_llm_error_fallback_message(value: Any, pre_existing_ids: set[str] | None = None) -> str | None:
    """Find LLM fallback markers in streamed LangGraph chunks.

    Error fallback messages returned by model-call middleware are not guaranteed
    to pass through LLM end callbacks, but they do appear in graph state chunks.

    Messages whose id appears in ``pre_existing_ids`` are ignored — they are
    history from prior runs on the same thread (LangGraph replays the full
    messages channel in ``stream_mode="values"`` chunks), and any error
    fallback in that history was already resolved when its run finished.
    """
    # Fast path: large state chunks produced by stream_mode="values" have a
    # top-level "messages" list. Scanning only that list avoids expensive deep
    # recursion into large state dicts.
    if isinstance(value, dict):
        messages = value.get("messages")
        if isinstance(messages, (list, tuple)):
            for msg in messages:
                result = _try_extract_from_message(msg, pre_existing_ids)
                if result is not None:
                    return result
            # Fallback marker is attached to an AI message in the messages
            # channel; it will never appear elsewhere in a values chunk.
            return None
        # No top-level "messages" — this is likely an "updates" chunk (small
        # dict keyed by node name). Fall through to deep walk, which is cheap
        # for these payloads.

    # Deep walk for updates / messages / tuple / list modes. Payloads are
    # small, so full recursion is acceptable here.
    seen: set[int] = set()

    def walk(obj: Any) -> str | None:
        oid = id(obj)
        if oid in seen:
            return None
        seen.add(oid)

        result = _try_extract_from_message(obj, pre_existing_ids)
        if result is not None:
            return result

        if isinstance(obj, dict):
            for item in obj.values():
                result = walk(item)
                if result is not None:
                    return result
            return None

        if isinstance(obj, (list, tuple, set)):
            for item in obj:
                result = walk(item)
                if result is not None:
                    return result
        return None

    return walk(value)


def _collect_pre_existing_message_ids(values: Any) -> set[str]:
    """Collect stable message IDs from graph-materialized channel values."""
    if not isinstance(values, dict):
        return set()
    messages = values.get("messages")
    if not isinstance(messages, (list, tuple)):
        return set()
    return {message_id for message in messages if (message_id := _message_id(message)) is not None}


def _collect_message_ids_deep(value: Any) -> set[str]:
    """Collect message IDs from values or nested updates frames."""
    ids: set[str] = set()
    seen: set[int] = set()

    def walk(obj: Any) -> None:
        oid = id(obj)
        if oid in seen:
            return
        seen.add(oid)
        if isinstance(obj, dict):
            message_id = _message_id(obj)
            if message_id is not None:
                ids.add(message_id)
            for item in obj.values():
                walk(item)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                walk(item)
        else:
            message_id = _message_id(obj)
            if message_id is not None:
                ids.add(message_id)

    walk(value)
    return ids


def _unpack_stream_item(
    item: Any,
    lg_modes: list[str],
    stream_subgraphs: bool,
) -> tuple[str | None, Any, tuple[str, ...]]:
    """Unpack a multi-mode or subgraph stream item into (mode, chunk, namespace).

    ``namespace`` is the subgraph namespace tuple LangGraph prefixes onto each
    frame when ``subgraphs=True``; it is empty for root-graph frames. Delegated
    subagent graphs inherit the parent's checkpoint namespace (see
    ``subagents/executor.py``), so their frames arrive here with a non-empty
    namespace and must not be mistaken for root frames.

    Returns ``(None, None, ())`` if the item cannot be parsed.
    """
    if stream_subgraphs:
        if isinstance(item, tuple) and len(item) == 3:
            ns, mode, chunk = item
            namespace = tuple(str(part) for part in ns) if isinstance(ns, (list, tuple)) else (str(ns),)
            return str(mode), chunk, namespace
        if isinstance(item, tuple) and len(item) == 2:
            mode, chunk = item
            return str(mode), chunk, ()
        return None, None, ()

    if isinstance(item, tuple) and len(item) == 2:
        mode, chunk = item
        return str(mode), chunk, ()

    # Fallback: single-element output from first mode
    return lg_modes[0] if lg_modes else None, item, ()


def _compose_sse_event(sse_event: str, namespace: tuple[str, ...]) -> str:
    """Namespace-qualified SSE event name, LangGraph Platform style.

    Root frames keep the bare event name; subgraph frames become
    ``mode|ns1|ns2`` so clients can tell them apart. The LangGraph SDK parses
    exactly this shape (``event.split("|").slice(1)``) and routes
    subagent-namespaced values away from the thread view.
    """
    if not namespace:
        return sse_event
    return "|".join((sse_event, *namespace))


#: Sentinel generation for an identity no lookup has missed at yet. Below every
#: real generation, so it never reads as "already asked at this generation".
_NEVER_LOOKED_UP = -1


def _NO_FEED_WRITES() -> int:  # noqa: N802 — a callable constant, not a class
    """Generation source for a path with no journal: the feed never moves."""
    return 0


class _MessageSeqStamper:
    """Attach each already-persisted message's feed seq to a ``values`` frame.

    A checkpoint carries no seq of its own and loses messages to summarization,
    so a client merging it with the seq-ordered thread feed cannot place a
    surviving old message once the feed's loaded page window no longer reaches
    back to it (#4666). The seq exists in the event store keyed by message
    identity; this carries it to the client and writes nothing back to the
    checkpoint.

    Cost is bounded to frames that introduce identities it has not resolved
    yet: a resolved seq is final (the feed's earliest-seq-wins rule), so it is
    never looked up twice, and in a real run the only frame that pays for a
    query is the one where compaction brings older messages back into view.

    A miss, unlike a hit, is only provisional. A message this run produces
    reaches a frame before ``RunJournal`` flushes it, so it legitimately misses
    and would stay unstamped for the whole run if that answer were kept — the
    long run that then rolls past the history page and compacts is exactly the
    case this stamper exists for. Misses are therefore re-asked, but only once
    the feed has actually gained rows, which *feed_generation* reports; frames
    alone never trigger a retry. A failed lookup is a miss under the same rule,
    so a transient store error costs one generation, not the run.

    An unstamped message needs no seq while it is still streaming: appending it
    at the tail is already its correct position.
    """

    __slots__ = ("_store", "_thread_id", "_user_id", "_seqs", "_missing", "_feed_generation")

    def __init__(self, event_store: Any, thread_id: str, *, feed_generation: Callable[[], int] | None = None) -> None:
        self._store = event_store
        self._thread_id = thread_id
        # Without a generation source (no journal on this path) nothing can
        # report a feed write, so a miss stays cached rather than being re-asked
        # on every frame: a constant reads as "the feed has not moved".
        self._feed_generation = feed_generation if feed_generation is not None else _NO_FEED_WRITES
        # Soft-resolved once at build time, like the worker's write paths: a
        # launch path that never inherits the auth contextvar (e.g. a
        # null-owner scheduled task) writes rows with no user_id, so the
        # lookup filters by the same id the writes stamped — or not at all —
        # instead of the db store's strict AUTO default raising per frame.
        user = get_current_user()
        self._user_id: str | None = str(user.id) if user is not None else None
        self._seqs: dict[str, int] = {}
        # identity -> the feed generation its last lookup missed at.
        self._missing: dict[str, int] = {}

    async def stamp(self, payload: Any) -> Any:
        if self._store is None or not isinstance(payload, Mapping):
            return payload
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return payload

        identities = [message_identity(m) if isinstance(m, Mapping) else None for m in messages]
        # Read before the lookup, never after: a write landing mid-query then
        # advances past the generation the miss is recorded under, so the next
        # frame re-asks. The reverse order could bury such a write.
        generation = self._feed_generation()
        unresolved = {i for i in identities if i is not None and i not in self._seqs and self._missing.get(i, _NEVER_LOOKED_UP) != generation}
        if unresolved:
            try:
                found = await self._store.get_message_seqs(self._thread_id, sorted(unresolved), user_id=self._user_id)
            except Exception:
                # Placement is an enhancement: a client without seq falls back
                # to its own ordering rule. Never fail the frame over it.
                logger.warning("Failed to resolve message seqs for thread %s", self._thread_id, exc_info=True)
                found = {}
            self._seqs.update(found)
            self._missing.update(dict.fromkeys(unresolved - found.keys(), generation))

        stamped = [attach_message_seq(message, seq) if identity is not None and (seq := self._seqs.get(identity)) is not None else message for message, identity in zip(messages, identities, strict=True)]
        return {**payload, "messages": stamped}


def _build_seq_stamper(event_store: Any, thread_id: str, journal: Any) -> _MessageSeqStamper:
    """Build the run's stamper, reading feed writes from *journal*.

    The journal owns the writes that turn a lookup miss into a hit, so it is
    also what can tell the stamper that a cached miss is worth re-asking. A run
    without one has no writer to report, and the stamper falls back to keeping
    its misses.
    """
    return _MessageSeqStamper(
        event_store,
        thread_id,
        feed_generation=(lambda: journal.feed_generation) if journal is not None else None,
    )


async def _publish_stream_item(
    *,
    bridge: Any,
    run_id: str,
    mode: str,
    chunk: Any,
    namespace: tuple[str, ...],
    file_tool_chunk_batcher: Any,
    subagent_events: Any,
    seq_stamper: Any = None,
    partial_assistant_response: _PartialAssistantResponseAccumulator | None = None,
) -> None:
    """Publish one stream frame, preserving the subgraph namespace.

    A subgraph frame published under a bare event name impersonates the root
    graph: a delegated subagent's ``values`` snapshot then replaces the whole
    thread view in SDK clients and its token chunks flood the parent message
    stream (#4399). Subgraph frames therefore keep their namespace in the event
    name and bypass the root-only consumers (file-tool chunk batcher, subagent
    event persistence — task_* lifecycle events are root frames already).
    """
    sse_event = _compose_sse_event(_lg_mode_to_sse_event(mode), namespace)
    if namespace:
        await bridge.publish(run_id, sse_event, serialize(chunk, mode=mode))
        return
    if file_tool_chunk_batcher is not None and mode != "messages":
        pending_chunks = file_tool_chunk_batcher.finish() if mode == "values" else file_tool_chunk_batcher.flush()
        for publish_chunk in pending_chunks:
            await bridge.publish(run_id, "messages", serialize(publish_chunk, mode="messages"))
    chunks_to_publish = file_tool_chunk_batcher.push(chunk) if mode == "messages" and file_tool_chunk_batcher is not None else [chunk]
    for publish_chunk in chunks_to_publish:
        payload = serialize(publish_chunk, mode=mode)
        if mode == "values" and seq_stamper is not None:
            # Root frames only: a subagent's snapshot is not part of this
            # thread's feed ordering (the namespaced branch returned above).
            payload = await seq_stamper.stamp(payload)
        if mode == "messages" and partial_assistant_response is not None:
            await partial_assistant_response.publish(bridge, run_id, sse_event, payload, publish_chunk)
        else:
            await bridge.publish(run_id, sse_event, payload)
    if mode == "custom":
        await subagent_events.add(chunk)
