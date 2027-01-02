"""Manual thread-context compaction helpers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from types import SimpleNamespace

from langgraph._internal._constants import ERROR, ERROR_SOURCE_NODE, INTERRUPT, NULL_TASK_ID, RESUME, TASKS
from langgraph.constants import START
from langgraph.types import Overwrite

from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware, SummaryGenerationError, create_summarization_middleware
from deerflow.config.agents_config import validate_agent_name
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.extensions import EXTENSION_SNAPSHOT_CONTEXT_KEY, LoadedExtensions, get_bound_agent_build_extensions
from deerflow.runtime.checkpoint_history import recent_checkpoint_history
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor
from deerflow.runtime.context_keys import CHECKPOINT_AGENT_NAME_METADATA_KEY, DEFAULT_AGENT_NAME_METADATA_VALUE
from deerflow.runtime.goal import _call_checkpointer_method
from deerflow.utils.assembly_io import run_assembly
from deerflow.utils.messages import IMPORTED_HISTORY_CHANNEL

logger = logging.getLogger(__name__)
_AGENT_CONFIG_NOT_LOADED = object()
_CONTROL_CHANNELS = frozenset((ERROR, ERROR_SOURCE_NODE, INTERRUPT, RESUME))


def _analyze_checkpoint_interrupt_writes(
    pending_writes: object,
    resumed_in_newer_checkpoints: set[object],
) -> tuple[bool, bool, bool, set[object]]:
    """Inspect one checkpoint's pending writes for unresolved task interrupts.

    Returns ``(has_pending, stop_history, has_terminal_error, new_resumed_task_ids)``.
    Per LangGraph's task-status rules, a ``__resume__`` write alone does not
    settle a checkpoint's interrupts: a parallel sibling task can remain paused,
    or the same task can pause on a later ``interrupt()`` call while retaining
    its earlier ``__resume__`` entry. A task's interrupt on a checkpoint is
    settled only by a non-control output write (channel write or
    ``__no_writes__``) on that checkpoint, or by a matching task ``__resume__``
    write on a newer checkpoint. Control writes (``__resume__``, ``__error__``)
    alone do not settle it.

    An unsettled ``__error__`` write (no non-control output write for that task)
    is surfaced via ``has_terminal_error`` so a failed step's stale unseen
    trigger channel is not mistaken for a live pause. Unresolved interrupts
    always take precedence over ``has_terminal_error``.
    """
    writes = pending_writes if isinstance(pending_writes, (list, tuple)) else ()
    interrupted_task_ids: set[object] = set()
    resumed_task_ids: set[object] = set()
    error_task_ids: set[object] = set()
    output_task_ids: set[object] = set()
    global_resume = False

    for write in writes:
        if not isinstance(write, (list, tuple)) or len(write) < 2:
            continue
        task_id, channel = write[0], write[1]
        if task_id == NULL_TASK_ID:
            if channel == RESUME:
                global_resume = True
            continue
        if channel == INTERRUPT:
            interrupted_task_ids.add(task_id)
        elif channel == RESUME:
            resumed_task_ids.add(task_id)
        elif channel == ERROR:
            error_task_ids.add(task_id)
        elif channel not in _CONTROL_CHANNELS:
            output_task_ids.add(task_id)

    unresolved = interrupted_task_ids - output_task_ids - resumed_in_newer_checkpoints
    has_terminal_error = bool(error_task_ids - output_task_ids)
    if unresolved:
        return True, True, has_terminal_error, set()
    if interrupted_task_ids or global_resume or has_terminal_error:
        return False, True, has_terminal_error, set()
    return False, False, False, resumed_task_ids


def _checkpoint_id_from_config(config: object) -> str | None:
    if not isinstance(config, Mapping):
        return None
    configurable = config.get("configurable")
    if not isinstance(configurable, Mapping):
        return None
    checkpoint_id = configurable.get("checkpoint_id")
    return checkpoint_id if isinstance(checkpoint_id, str) and checkpoint_id else None


def _checkpoint_parent_read_config(read_config: Mapping[str, object], parent_config: object) -> dict[str, object] | None:
    parent_id = _checkpoint_id_from_config(parent_config)
    if parent_id is None:
        return None
    base_configurable = read_config.get("configurable")
    parent_configurable = parent_config.get("configurable") if isinstance(parent_config, Mapping) else None
    configurable = {
        **(base_configurable if isinstance(base_configurable, Mapping) else {}),
        **(parent_configurable if isinstance(parent_configurable, Mapping) else {}),
        "checkpoint_id": parent_id,
    }
    return {**read_config, "configurable": configurable}


def _is_channel_version_unseen(
    node: str,
    channel: str,
    channel_versions: Mapping[object, object],
    versions_seen: Mapping[object, object],
) -> bool:
    node_seen = versions_seen.get(node)
    seen_version = node_seen.get(channel) if isinstance(node_seen, Mapping) else None
    if seen_version is None:
        return True
    current_version = channel_versions.get(channel)
    if current_version is None:
        return False
    try:
        return bool(current_version > seen_version)
    except TypeError:
        return current_version != seen_version


def _channel_spec_is_available(channel_spec: object, value: object) -> bool | None:
    """Ask a compiled LangGraph channel spec whether a checkpoint value is available."""
    from_checkpoint = getattr(channel_spec, "from_checkpoint", None)
    if not callable(from_checkpoint):
        return None
    try:
        restored = from_checkpoint(value)
    except (TypeError, ValueError):
        return None
    is_available = getattr(restored, "is_available", None)
    if not callable(is_available):
        return None
    return bool(is_available())


def _join_barrier_covers_starts(starts_str: str, seen_nodes: set[str]) -> bool:
    """Check whether ``seen_nodes`` can partition ``starts_str`` on ``+`` boundaries.

    Node names may themselves contain ``+``, so naive ``starts_str.split("+")``
    invents false predecessors. Without the compiled channel's exact barrier
    set, accept any valid concatenation of seen node names separated by ``+``
    (conservatively treating genuinely ambiguous joins as ready).
    """
    if not starts_str or not seen_nodes:
        return False
    target_len = len(starts_str)
    reachable = [False] * (target_len + 1)
    reachable[0] = True
    for i in range(target_len):
        if not reachable[i]:
            continue
        if i > 0:
            if starts_str[i] != "+":
                continue
            start = i + 1
        else:
            start = 0
        for name in seen_nodes:
            end = start + len(name)
            if end <= target_len and starts_str.startswith(name, start):
                reachable[end] = True
    return reachable[target_len]


def _is_join_barrier_ready(starts_str: str, value: object) -> bool:
    """Check join barrier readiness for both standard and deferred checkpoints.

    ``NamedBarrierValue`` checkpoints store ``set[str]`` (or sequence of node
    names). ``NamedBarrierValueAfterFinish`` checkpoints store
    ``(seen, finished)`` (deserialized as a 2-element list/tuple whose second
    element is a ``bool``) and are ready only when ``finished`` is ``True``.
    """
    if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[1], bool):
        seen_part, finished = value
        if not finished:
            return False
        raw_seen = seen_part
    else:
        raw_seen = value
    if not isinstance(raw_seen, (set, frozenset, list, tuple)):
        return False
    seen_nodes: set[str] = set()
    for item in raw_seen:
        if not isinstance(item, str) or not item:
            return False
        seen_nodes.add(item)
    return _join_barrier_covers_starts(starts_str, seen_nodes)


def _checkpoint_pending_execution(
    checkpoint: object,
    *,
    graph_channels: Mapping[object, object] | None = None,
) -> tuple[bool, bool]:
    """Detect pending sends and unseen node triggers on a checkpoint itself.

    Returns ``(has_pending_sends, has_pending_triggers)``. Pending sends in
    ``__pregel_tasks`` always block compaction. Unseen trigger channels
    (``__start__``, ``branch:to:*``, ready ``join:*``) catch live execution on
    ``as_node="__copy__"`` (``source="fork"``) copies and static breakpoints
    without treating unrelated sibling interrupts as pending, while letting the
    caller distinguish a terminal ``__error__`` step that left a stale trigger
    behind.
    """
    if not isinstance(checkpoint, Mapping):
        return False, False
    channel_values = checkpoint.get("channel_values")
    if not isinstance(channel_values, Mapping):
        return False, False
    if channel_values.get(TASKS):
        return True, False
    raw_versions = checkpoint.get("channel_versions")
    channel_versions = raw_versions if isinstance(raw_versions, Mapping) else {}
    raw_seen = checkpoint.get("versions_seen")
    versions_seen = raw_seen if isinstance(raw_seen, Mapping) else {}
    for channel, value in channel_values.items():
        if not isinstance(channel, str):
            continue
        starts_str = ""
        if channel == START:
            node = START
        elif channel.startswith("branch:to:"):
            node = channel[len("branch:to:") :]
        elif channel.startswith("join:"):
            starts_str, sep, node = channel[len("join:") :].rpartition(":")
            if not sep or not starts_str or not node:
                continue
        else:
            continue
        if not node or not _is_channel_version_unseen(node, channel, channel_versions, versions_seen):
            continue
        if graph_channels is not None and channel in graph_channels:
            available = _channel_spec_is_available(graph_channels[channel], value)
            if available is not None:
                if available:
                    return False, True
                continue
        if channel.startswith("join:"):
            if _is_join_barrier_ready(starts_str, value):
                return False, True
        elif channel.startswith("branch:to:"):
            if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[1], bool) and not value[1]:
                continue
            return False, True
        else:
            return False, True
    return False, False


def _checkpoint_agent_binding(metadata: object) -> tuple[bool, str | None]:
    """Resolve the server-authored agent binding carried by a checkpoint."""
    if not isinstance(metadata, Mapping) or CHECKPOINT_AGENT_NAME_METADATA_KEY not in metadata:
        logger.warning("Skipping memory flush: checkpoint carries no agent binding (pre-binding state)")
        return False, None
    value = metadata[CHECKPOINT_AGENT_NAME_METADATA_KEY]
    if value == DEFAULT_AGENT_NAME_METADATA_VALUE:
        return True, None
    if not isinstance(value, str):
        logger.warning("Ignoring non-string checkpoint agent binding; memory flush will be skipped")
        return False, None
    try:
        return True, validate_agent_name(value)
    except ValueError:
        logger.warning("Ignoring invalid checkpoint agent binding; memory flush will be skipped")
        return False, None


class ContextCompactionDisabled(RuntimeError):
    """Raised when manual compaction is requested while summarization is disabled."""


class ContextCompactionFailed(RuntimeError):
    """Raised when a compressible thread cannot be summarized."""


class ContextCompactionPendingWork(RuntimeError):
    """Raised when pending execution cannot be ruled out before compaction.

    A thread paused at a static breakpoint (e.g. ``interrupt_before=["tools"]``)
    keeps the pending node send in the checkpoint's ``__pregel_tasks`` channel.
    The state-mutation write below schedules no tasks and LangGraph drops
    pending sends whose target node is unknown to the mutation graph, so
    compacting such a thread would silently discard the pending send and a
    resumed run would finish without ever executing it. Fail closed instead.
    An unavailable raw checkpoint also fails closed: its pending sends cannot
    be checked.
    """


@dataclass(frozen=True)
class ThreadCompactionResult:
    """Result returned after a manual context-compaction attempt."""

    thread_id: str
    compacted: bool
    reason: str | None = None
    removed_message_count: int = 0
    preserved_message_count: int = 0
    summary_updated: bool = False
    checkpoint_id: str | None = None
    total_tokens: int = 0


def _create_compaction_middleware(
    *,
    app_config: AppConfig,
    keep: tuple[str, int | float] | None,
    run_model_name: str | None = None,
    skip_memory_flush: bool = False,
    extensions: LoadedExtensions | None = None,
) -> DeerFlowSummarizationMiddleware:
    middleware = create_summarization_middleware(
        app_config=app_config,
        keep=keep,
        run_model_name=run_model_name,
        skip_memory_flush=skip_memory_flush,
        **({"extensions": extensions} if extensions is not None else {}),
    )
    if middleware is None:
        raise ContextCompactionDisabled("Context compaction is disabled.")
    return middleware


def _safe_load_agent_config(agent_name: str, user_id: str | None):
    """Load a custom agent's config, returning ``None`` on any failure.

    A missing / unparseable agent config must not fail compaction. Model resolution
    falls back to the default, while the optional memory flush fails closed because
    an unreadable policy cannot authorize a durable write. The caller runs this off
    the event loop via ``asyncio.to_thread``, so the strict blocking-IO detector does
    not flag the filesystem read and the broad ``except`` here cannot mask a
    ``BlockingError`` raised on the loop.
    """
    from deerflow.config.agents_config import load_agent_config

    try:
        return load_agent_config(agent_name, user_id=user_id)
    except Exception:
        logger.warning("Could not load agent config for %r; using the default model and skipping memory flush", agent_name, exc_info=True)
        return None


async def _aresolve_thread_model_name(
    model_name: str | None,
    agent_name: str | None,
    user_id: str | None,
    app_config: AppConfig,
    *,
    agent_config: object = _AGENT_CONFIG_NOT_LOADED,
) -> str | None:
    """Resolve the model a thread should summarize with, mirroring lead resolution.

    Precedence matches ``lead_agent._resolve_model_name``: an explicit request model
    override (validated against configured models) wins, else the thread's custom-agent
    configured model, else ``config.models[0]``. Manual ``/compact`` does not execute
    the agent, so there is no live runtime carrying the selected model — the caller
    (route / client) supplies it as ``model_name`` the same way a normal run submits
    ``context.model_name``. The custom-agent config read happens only when no request
    model was supplied, runs off the event loop, and passes the owning ``user_id`` so
    the per-user agent directory resolves.
    """
    default = app_config.models[0].name if getattr(app_config, "models", None) else None
    candidate = model_name
    if not candidate and agent_name:
        if agent_config is _AGENT_CONFIG_NOT_LOADED:
            agent_config = await asyncio.to_thread(_safe_load_agent_config, agent_name, user_id)
        configured_model = getattr(agent_config, "model", None)
        if configured_model:
            candidate = configured_model
    if candidate and app_config.get_model_config(candidate):
        return candidate
    return default


async def compact_thread_context(
    accessor: CheckpointStateAccessor,
    thread_id: str,
    *,
    keep: tuple[str, int | float] | None = None,
    force: bool = True,
    user_id: str | None = None,
    agent_name: str | None = None,
    model_name: str | None = None,
    app_config: AppConfig | None = None,
    memory_flush: bool = True,
    extensions: LoadedExtensions | None = None,
) -> ThreadCompactionResult:
    """Summarize old messages in a thread and write a compacted checkpoint.

    ``memory_flush=False`` compacts without handing the removed messages to
    memory, for a caller that cannot tell which of them the user wrote.
    """
    resolved_extensions = extensions if extensions is not None else get_bound_agent_build_extensions()
    # Off the event loop (see utils/AGENTS.md): reading the live config stats
    # and hashes config.yaml. The route passes no app_config.
    resolved_app_config = app_config or await run_assembly(get_app_config)
    read_config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    snapshot = await accessor.aget(read_config)
    snapshot_config = snapshot.config or {}
    checkpoint_id = snapshot_config.get("configurable", {}).get("checkpoint_id")
    if not checkpoint_id:
        raise LookupError(f"Thread {thread_id} checkpoint not found")
    checkpoint_tuple = await _call_checkpointer_method(accessor, "aget_tuple", "get_tuple", read_config)
    if checkpoint_tuple is None:
        raise ContextCompactionPendingWork("Thread checkpoint is unavailable. Cannot verify pending execution before compacting.")
    raw_graph_channels = getattr(getattr(accessor, "graph", None), "channels", None)
    pending_sends, pending_triggers = _checkpoint_pending_execution(
        checkpoint_tuple.checkpoint,
        graph_channels=raw_graph_channels if isinstance(raw_graph_channels, Mapping) else None,
    )
    # Static breakpoints retain pending sends and copied paused checkpoints
    # (``source="fork"``) retain unseen trigger channels (``__pregel_tasks``,
    # ``branch:to:*``, ready ``join:*``, ``__start__``). Terminal failure steps
    # (``__error__`` with no output write, no unresolved interrupt, and no
    # pending sends) can also leave a stale unseen trigger channel behind and
    # must remain compactable. A dynamic/HITL pause is durable as a task's
    # ``__interrupt__`` write; the production state-mutation accessor does not
    # know the agent nodes and therefore can return empty snapshot.next/tasks
    # even while that write is genuinely resumable. Walk active
    # ``parent_config`` lineage because a head-moving state write can hide the
    # pause or terminal error. The newest checkpoint carrying either marker
    # wins, so an answered pause is not revived by its older interrupt write.
    # Scanning stops after checking a committed ``source="loop"`` step, a fresh
    # ``source="input"`` checkpoint, or a ``source="fork"`` copy (its parent
    # belongs to the copied checkpoint, not the fork's own pending state),
    # while continuing through ``source="update"`` checkpoints — and following
    # ``parent_config`` by ID past the default history window when updates fill
    # it.
    history_checked = False
    history_pending = False
    history_settled = False
    history_terminal_error = False
    resumed_in_newer_checkpoints: set[object] = set()
    visited_checkpoint_ids: set[str] = set()
    expected_checkpoint_id = _checkpoint_id_from_config(getattr(checkpoint_tuple, "config", None))
    next_parent_config: dict[str, object] | None = None
    checkpointer = getattr(accessor, "checkpointer", None)

    def _inspect_tuple(historical_tuple: object) -> bool:
        """Analyze one lineage checkpoint; return True when scanning should stop."""
        nonlocal history_checked, history_pending, history_settled, history_terminal_error, expected_checkpoint_id, next_parent_config
        tuple_checkpoint_id = _checkpoint_id_from_config(getattr(historical_tuple, "config", None))
        if tuple_checkpoint_id is not None:
            if tuple_checkpoint_id in visited_checkpoint_ids:
                history_settled = True
                next_parent_config = None
                return True
            visited_checkpoint_ids.add(tuple_checkpoint_id)
        history_checked = True
        has_pending, stop_history, has_terminal_error, new_resumed = _analyze_checkpoint_interrupt_writes(
            list(getattr(historical_tuple, "pending_writes", ()) or ()),
            resumed_in_newer_checkpoints,
        )
        if has_pending:
            history_pending = True
            next_parent_config = None
            return True
        if has_terminal_error:
            history_terminal_error = True
        metadata = getattr(historical_tuple, "metadata", None)
        parent_config = getattr(historical_tuple, "parent_config", None)
        reached_root = parent_config is None and tuple_checkpoint_id is not None
        if stop_history or reached_root or (isinstance(metadata, Mapping) and metadata.get("source") in {"input", "loop", "fork"}):
            history_settled = True
            next_parent_config = None
            return True
        resumed_in_newer_checkpoints.update(new_resumed)
        next_parent_config = _checkpoint_parent_read_config(read_config, parent_config)
        expected_checkpoint_id = _checkpoint_id_from_config(parent_config) if parent_config is not None else None
        return False

    async for historical_tuple in recent_checkpoint_history(checkpointer, read_config):
        tuple_checkpoint_id = _checkpoint_id_from_config(getattr(historical_tuple, "config", None))
        if expected_checkpoint_id is not None and tuple_checkpoint_id is not None and tuple_checkpoint_id != expected_checkpoint_id:
            continue
        if _inspect_tuple(historical_tuple):
            break
    if not history_pending and not history_settled and next_parent_config is not None and checkpointer is not None and (callable(getattr(checkpointer, "aget_tuple", None)) or callable(getattr(checkpointer, "get_tuple", None))):
        while not history_pending and not history_settled and next_parent_config is not None:
            parent_id = _checkpoint_id_from_config(next_parent_config)
            if parent_id is None or parent_id in visited_checkpoint_ids:
                break
            parent_tuple = await _call_checkpointer_method(checkpointer, "aget_tuple", "get_tuple", next_parent_config)
            if parent_tuple is None:
                break
            if _inspect_tuple(parent_tuple):
                break
    if not history_checked:
        history_pending, _, history_terminal_error, _ = _analyze_checkpoint_interrupt_writes(
            list(getattr(checkpoint_tuple, "pending_writes", ()) or ()),
            set(),
        )
    pending_next = getattr(snapshot, "next", None) or ()
    snapshot_interrupts = bool(pending_next) and any(getattr(task, "interrupts", None) or () for task in (getattr(snapshot, "tasks", None) or ()))
    if pending_sends or snapshot_interrupts or history_pending or (pending_triggers and not history_terminal_error):
        raise ContextCompactionPendingWork("Thread has resumable pending execution. Resume the paused run before compacting.")

    binding_known, checkpoint_agent_name = _checkpoint_agent_binding(getattr(snapshot, "metadata", None))
    # The body hint may still select a compatible summarization model for
    # legacy state, but it never authorizes or attributes a memory write.
    effective_agent_name = checkpoint_agent_name if binding_known else agent_name
    agent_config = await asyncio.to_thread(_safe_load_agent_config, effective_agent_name, user_id) if effective_agent_name else None
    run_model_name = await _aresolve_thread_model_name(
        model_name,
        effective_agent_name,
        user_id,
        resolved_app_config,
        agent_config=agent_config,
    )
    memory_enabled = binding_known and (checkpoint_agent_name is None or (agent_config is not None and getattr(agent_config, "memory_enabled", True) is not False))
    # Building the middleware constructs its summarization models, and provider
    # construction can read local credentials; keep it off the loop too.
    middleware = await run_assembly(
        _create_compaction_middleware,
        app_config=resolved_app_config,
        keep=keep,
        run_model_name=run_model_name,
        skip_memory_flush=not (memory_enabled and memory_flush),
        **({"extensions": resolved_extensions} if resolved_extensions is not None else {}),
    )

    channel_values = snapshot.values or {}
    messages = channel_values.get("messages")
    if not isinstance(messages, list) or not messages:
        return ThreadCompactionResult(thread_id=thread_id, compacted=False, reason="not_enough_messages")

    state = {
        "messages": list(messages),
        "summary_text": channel_values.get("summary_text"),
        "task_history": channel_values.get("task_history"),
        IMPORTED_HISTORY_CHANNEL: channel_values.get(IMPORTED_HISTORY_CHANNEL),
    }

    runtime_context: dict[str, object] = {"thread_id": thread_id, "user_id": user_id}
    if effective_agent_name:
        runtime_context["agent_name"] = effective_agent_name
    if resolved_extensions is not None:
        runtime_context[EXTENSION_SNAPSHOT_CONTEXT_KEY] = resolved_extensions
    runtime = SimpleNamespace(context=runtime_context)
    try:
        # ``raise_on_failure`` is independent of ``force``: a manual caller always wants
        # a generation failure surfaced (even a force=False call that met the threshold),
        # so it must not collapse into the force=False "nothing to compact" branch below.
        result = await middleware.acompact_state(state, runtime, force=force, raise_on_failure=True)  # type: ignore[arg-type]
    except SummaryGenerationError as exc:
        # A compressible thread whose summary LLM failed (after the run-model fallback)
        # is a real failure, distinct from "nothing to compact". Route it to the
        # already-consumed ContextCompactionFailed path (HTTP 500 -> frontend error
        # toast) instead of a compacted=False result that reads as "does not need
        # compaction".
        raise ContextCompactionFailed("summary generation failed") from exc
    if result is None:
        return ThreadCompactionResult(thread_id=thread_id, compacted=False, reason="not_enough_messages")

    update_config = dict(snapshot.config)
    if binding_known:
        update_config["metadata"] = {CHECKPOINT_AGENT_NAME_METADATA_KEY: (DEFAULT_AGENT_NAME_METADATA_VALUE if checkpoint_agent_name is None else checkpoint_agent_name)}
    # The retained AIMessage carries a stamp for the request that produced it,
    # which counted messages compaction is now removing. Clear it so the thread
    # endpoint shows the placeholder instead of a stale composition.
    from deerflow.agents.middlewares.context_usage_middleware import strip_context_usage_stamps

    preserved_messages = strip_context_usage_stamps(result.preserved_messages)
    updated_config = await accessor.aupdate(
        update_config,
        {
            "messages": Overwrite(list(preserved_messages)),
            "summary_text": result.summary_text,
            **({"task_history": result.task_history} if getattr(result, "task_history", None) is not None else {}),
        },
        as_node="manual_compaction",
    )
    new_checkpoint_id = updated_config.get("configurable", {}).get("checkpoint_id")

    return ThreadCompactionResult(
        thread_id=thread_id,
        compacted=True,
        removed_message_count=len(result.messages_to_summarize),
        preserved_message_count=len(preserved_messages),
        summary_updated=True,
        checkpoint_id=new_checkpoint_id,
        total_tokens=result.total_tokens,
    )
