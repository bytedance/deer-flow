"""Loop-owned checkpoint resources for opt-in native task history and batch resume.

The registry associates a parent storage owner with its isolated-loop peer. It
does not infer a database from a request or hot-reload infrastructure settings.
Ordinary task history remains SQLite-only; durable ``retry``-policy batch resume
additionally supports PostgreSQL.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.runnables.config import var_child_runnable_config
from langgraph._internal._constants import CONFIG_KEY_CHECKPOINTER, CONFIG_KEY_TASK_ID, NS_SEP
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.config.app_config import AppConfig
from deerflow.runtime.checkpointer import async_provider
from deerflow.utils.file_io import await_drained

BATCH_CHECKPOINT_NS_PREFIX = "deerflow_batch:"
BATCH_RESUME_CONTINUATION_PROMPT = (
    "This task execution resumed from a saved checkpoint after an interruption. "
    "Prior messages and tool results are already in this conversation; do not restart from scratch. "
    "Verify any external side effects for interrupted tool calls before repeating them, then continue to completion."
)
_INTERRUPTED_TOOL_MESSAGE = "Interrupted before tool result was recorded; re-verify any external side effects before retrying."

_runtimes: dict[int, SubagentCheckpointRuntime] = {}
_registry_lock = threading.Lock()
_AMBIGUOUS_BATCH_RUNTIME = object()
_captured_runtime: ContextVar[SubagentCheckpointRuntime | None] = ContextVar("subagent_checkpoint_runtime", default=None)
_captured_batch_runtime: ContextVar[SubagentCheckpointRuntime | object | None] = ContextVar("subagent_batch_checkpoint_runtime", default=None)
_active_runtime: ContextVar[SubagentCheckpointRuntime | None] = ContextVar("active_subagent_checkpoint_runtime", default=None)


class SubagentCheckpointError(RuntimeError):
    """Checkpoint admission failed before a native graph could start."""


def batch_checkpoint_namespace(*, batch_id: str, item_id: str, retry_generation: int) -> str:
    """Return the stable checkpoint namespace for one batch item generation."""
    if not batch_id or not item_id:
        raise ValueError("batch_id and item_id must be non-empty")
    if isinstance(retry_generation, bool) or not isinstance(retry_generation, int) or retry_generation < 0:
        raise ValueError("retry_generation must be a non-negative integer")
    if NS_SEP in batch_id or NS_SEP in item_id or ":" in batch_id or ":" in item_id:
        raise ValueError("batch_id and item_id must not contain namespace separators")
    return f"{BATCH_CHECKPOINT_NS_PREFIX}{batch_id}:{item_id}:g{retry_generation}"


@dataclass(frozen=True)
class BatchResumeKey:
    """Stable checkpoint coordinates for a durable batch item execution."""

    thread_id: str
    batch_id: str
    item_id: str
    retry_generation: int = 0
    recovery_policy: str = "retry"

    def __post_init__(self) -> None:
        if not self.thread_id:
            raise ValueError("thread_id must be non-empty")
        batch_checkpoint_namespace(
            batch_id=self.batch_id,
            item_id=self.item_id,
            retry_generation=self.retry_generation,
        )

    @property
    def checkpoint_ns(self) -> str:
        return batch_checkpoint_namespace(
            batch_id=self.batch_id,
            item_id=self.item_id,
            retry_generation=self.retry_generation,
        )


@dataclass(frozen=True)
class BatchResumePlan:
    """Result of inspecting a saved batch checkpoint before invoking the graph."""

    mode: Literal["fresh", "continue_pending", "resume"]
    input_payload: dict[str, Any] | None
    tool_executed: bool
    repaired_tool_call_ids: tuple[str, ...]


def _is_error_fallback(message: BaseMessage) -> bool:
    extra = getattr(message, "additional_kwargs", None)
    return isinstance(extra, dict) and bool(extra.get("deerflow_error_fallback"))


def checkpoint_has_tool_activity(messages: Sequence[BaseMessage]) -> bool:
    """Return True if any saved message executed or requested a tool call."""
    for message in messages:
        if isinstance(message, ToolMessage):
            return True
        if isinstance(message, AIMessage) and bool(message.tool_calls):
            return True
    return False


def repair_dangling_tool_calls(messages: Sequence[BaseMessage]) -> list[ToolMessage]:
    """Synthesize interrupted ToolMessages for unanswered calls on the tail AIMessage.

    Inspects only the trailing ToolMessage run back to its immediately preceding
    AIMessage so reused tool-call IDs from earlier turns cannot mask an
    interrupted call on the latest assistant turn.
    """
    if not messages:
        return []
    index = len(messages) - 1
    answered_ids: set[str] = set()
    while index >= 0 and isinstance(messages[index], ToolMessage):
        call_id = getattr(messages[index], "tool_call_id", None)
        if call_id:
            answered_ids.add(str(call_id))
        index -= 1
    if index < 0 or not isinstance(messages[index], AIMessage):
        return []
    assistant = messages[index]
    repairs: list[ToolMessage] = []
    seen_missing: set[str] = set()
    for call in assistant.tool_calls or ():
        call_id = call.get("id")
        if not call_id:
            continue
        cid = str(call_id)
        if cid in answered_ids or cid in seen_missing:
            continue
        seen_missing.add(cid)
        tool_name = call.get("name")
        kwargs: dict[str, Any] = {
            "content": _INTERRUPTED_TOOL_MESSAGE,
            "tool_call_id": cid,
            "status": "error",
            "additional_kwargs": {"deerflow_interrupted_tool_call": True},
        }
        if isinstance(tool_name, str) and tool_name:
            kwargs["name"] = tool_name
        repairs.append(ToolMessage(**kwargs))
    return repairs


def prepare_batch_resume_input(messages: Sequence[BaseMessage]) -> BatchResumePlan:
    """Build the minimal graph input required to resume saved batch history safely."""
    if not messages:
        return BatchResumePlan(mode="fresh", input_payload=None, tool_executed=False, repaired_tool_call_ids=())

    trailing_fallbacks: list[AIMessage] = []
    cutoff = len(messages)
    while cutoff > 0:
        candidate = messages[cutoff - 1]
        if isinstance(candidate, AIMessage) and _is_error_fallback(candidate) and getattr(candidate, "id", None):
            trailing_fallbacks.append(candidate)
            cutoff -= 1
        else:
            break
    trailing_fallbacks.reverse()
    removals = [RemoveMessage(id=str(msg.id)) for msg in trailing_fallbacks]
    remaining = messages[:cutoff]

    has_progress = any((isinstance(msg, AIMessage) and not _is_error_fallback(msg)) or isinstance(msg, ToolMessage) for msg in remaining)
    if not has_progress:
        if removals:
            return BatchResumePlan(mode="resume", input_payload={"messages": removals}, tool_executed=False, repaired_tool_call_ids=())
        return BatchResumePlan(mode="continue_pending", input_payload=None, tool_executed=False, repaired_tool_call_ids=())

    repairs = repair_dangling_tool_calls(remaining)
    tool_executed = checkpoint_has_tool_activity(remaining)
    continuation = HumanMessage(
        content=BATCH_RESUME_CONTINUATION_PROMPT,
        additional_kwargs={"hide_from_ui": True, "deerflow_resumed": True},
    )
    return BatchResumePlan(
        mode="resume",
        input_payload={"messages": [*removals, *repairs, continuation]},
        tool_executed=tool_executed,
        repaired_tool_call_ids=tuple(str(msg.tool_call_id) for msg in repairs),
    )


async def _on_isolated_loop[T](factory: Callable[[], Coroutine[Any, Any, T]], *, loop: asyncio.AbstractEventLoop | None = None) -> T:
    # Infrastructure startup/teardown must not inherit a run's graph context.
    from deerflow.subagents.executor import _submit_to_isolated_loop_in_context

    if loop is None:
        # First use may start a thread and wait for its loop-ready handshake.
        future = await asyncio.to_thread(_submit_to_isolated_loop_in_context, Context(), factory)
    else:
        if loop.is_closed() or not loop.is_running():
            raise RuntimeError("Subagent checkpoint owner loop stopped before its resources were drained")

        def submit():
            coroutine = factory()
            try:
                return asyncio.run_coroutine_threadsafe(coroutine, loop)
            except BaseException:
                coroutine.close()
                raise

        future = Context().run(submit)
    return await asyncio.wrap_future(future)


class SubagentCheckpointRuntime:
    """One saver shared by native children on their persistent execution loop."""

    def __init__(
        self,
        config: AppConfig,
        parent_saver: BaseCheckpointSaver,
        *,
        history_enabled: bool = True,
        batch_resume_enabled: bool = False,
    ) -> None:
        self.config = config.model_copy(deep=True)
        self.parent_saver = parent_saver
        self.mode = config.database.checkpoint_channel_mode
        self.history_enabled = history_enabled
        self.batch_resume_enabled = batch_resume_enabled
        self.loop: asyncio.AbstractEventLoop | None = None
        self.saver: BaseCheckpointSaver | None = None
        self.closed = False
        self.closing = False
        self._stack: AsyncExitStack | None = None
        self._executions: set[asyncio.Task] = set()
        self._stop_task: asyncio.Task | None = None

    def owns_parent_saver(self, saver: BaseCheckpointSaver | None) -> bool:
        # Strict msgpack support makes shallow saver clones with a derived
        # serializer. They still share the parent's connection or pool.
        source = getattr(saver, "source_saver", saver)
        owner = getattr(self.parent_saver, "source_saver", self.parent_saver)
        if source is owner:
            return True
        connection = getattr(source, "conn", None)
        return connection is not None and connection is getattr(owner, "conn", None)

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._stack = AsyncExitStack()
        self.saver = await self._stack.enter_async_context(async_provider.make_checkpointer(self.config))

    async def stop(self) -> None:
        if self.closed:
            return
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("Subagent checkpoint resources must close on their owning event loop")
        self.closing = True
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop())
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        # These tasks own their complete stream/checkpoint cleanup tails, not
        # just their public terminal status. Do not close storage until they exit.
        tasks = tuple(self._executions)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._stack is not None:
            await self._stack.aclose()
        self.closed = True


@asynccontextmanager
async def subagent_checkpoint_runtime(config: AppConfig, parent_saver: BaseCheckpointSaver) -> AsyncIterator[SubagentCheckpointRuntime | None]:
    """Own the isolated saver inside the parent saver's application lifetime.

    Admission is captured at dispatch; shutdown fences new leases, cancels and
    drains existing executions, and closes the peer on its owning loop. The
    parent connection must remain open until this context exits.
    """
    runtime_cfg = getattr(config, "subagent_runtime", None)
    history_enabled = getattr(runtime_cfg, "checkpoint_enabled", False) is True
    batch_resume_enabled = getattr(runtime_cfg, "batch_resume_enabled", False) is True
    if not history_enabled and not batch_resume_enabled:
        yield None
        return
    source = getattr(parent_saver, "source_saver", parent_saver)
    legacy = config.checkpointer
    backend = legacy.type if legacy is not None else config.database.backend
    if isinstance(source, InMemorySaver):
        raise ValueError("subagent_runtime checkpoint persistence requires persistent checkpoint storage")
    if backend == "sqlite":
        if legacy is not None and legacy.type == "sqlite" and legacy.connection_string == ":memory:":
            raise ValueError("subagent_runtime.checkpoint_enabled requires file-backed SQLite, not :memory:")
    elif backend == "postgres":
        if not batch_resume_enabled:
            raise ValueError("subagent_runtime.checkpoint_enabled only supports file-backed SQLite checkpoint storage")
    else:
        if not batch_resume_enabled:
            raise ValueError("subagent_runtime.checkpoint_enabled only supports file-backed SQLite checkpoint storage")
        raise ValueError("subagent_runtime.batch_resume_enabled only supports persistent SQLite or PostgreSQL checkpoint storage")

    runtime = SubagentCheckpointRuntime(
        config,
        parent_saver,
        history_enabled=history_enabled,
        batch_resume_enabled=batch_resume_enabled,
    )
    registered = False
    try:
        await await_drained(_on_isolated_loop(runtime.start))
        with _registry_lock:
            if id(parent_saver) in _runtimes:
                raise RuntimeError("Subagent checkpoint runtime is already installed for this parent saver")
            _runtimes[id(parent_saver)] = runtime
            registered = True
        yield runtime
    finally:
        try:
            if runtime.loop is not None and not runtime.closed:
                await await_drained(_on_isolated_loop(runtime.stop, loop=runtime.loop))
        finally:
            # Drop the registration even when teardown could not complete on
            # its owner loop: a stale entry keeps has_checkpoint_runtimes() and
            # capture_checkpoint_runtime() pointing at a dead runtime and blocks
            # a later registration on a reused id(parent_saver). Capture fences
            # already-held references through ``closing`` instead.
            runtime.closing = True
            if registered:
                with _registry_lock:
                    _runtimes.pop(id(parent_saver), None)


def has_checkpoint_runtimes(loop: asyncio.AbstractEventLoop) -> bool:
    with _registry_lock:
        return any(runtime.loop is loop and not runtime.closed for runtime in _runtimes.values())


async def drain_checkpoint_runtimes() -> None:
    """Last-resort loop shutdown still drains its registered storage owners."""
    loop = asyncio.get_running_loop()
    with _registry_lock:
        runtimes = [runtime for runtime in _runtimes.values() if runtime.loop is loop]
    for runtime in runtimes:
        await runtime.stop()


def capture_checkpoint_runtime(context: Context) -> None:
    """Pin an installed runtime before a copied context crosses to the worker."""
    inherited = context.get(var_child_runnable_config) or {}
    parent = inherited.get("configurable", {}).get(CONFIG_KEY_CHECKPOINTER)
    with _registry_lock:
        runtime = _runtimes.get(id(parent))
        if runtime is None:
            runtime = next((candidate for candidate in _runtimes.values() if candidate.owns_parent_saver(parent)), None)
    captured = context.get(_captured_runtime)
    if runtime is None and captured is not None and captured.owns_parent_saver(parent):
        runtime = captured
    # A captured runtime remains fenced after its registration is removed.
    context.run(_captured_runtime.set, runtime)


def capture_batch_checkpoint_runtime(
    context: Context,
    *,
    explicit_runtime: SubagentCheckpointRuntime | None = None,
) -> None:
    """Pin the active batch-resume runtime before crossing to the isolated loop."""
    if explicit_runtime is not None:
        context.run(_captured_batch_runtime.set, explicit_runtime)
        return
    with _registry_lock:
        candidates = [candidate for candidate in _runtimes.values() if candidate.batch_resume_enabled and not candidate.closed]
    captured = context.get(_captured_batch_runtime)
    runtime: SubagentCheckpointRuntime | object | None
    if len(candidates) == 1:
        runtime = candidates[0]
    elif len(candidates) == 0:
        runtime = captured if isinstance(captured, SubagentCheckpointRuntime) else None
    else:
        runtime = _AMBIGUOUS_BATCH_RUNTIME
    context.run(_captured_batch_runtime.set, runtime)


def checkpoint_runtime() -> SubagentCheckpointRuntime | None:
    """Return only a runtime leased by the current native execution."""
    return _active_runtime.get()


@asynccontextmanager
async def subagent_checkpoint_scope(*, execution_id: str, run_id: str | None, tool_call_id: str | None, agent_name: str) -> AsyncIterator[None]:
    runtime = _captured_runtime.get()
    if runtime is None or not runtime.history_enabled:
        yield
        return
    if runtime.closing or runtime.closed:
        raise SubagentCheckpointError("Subagent checkpoint runtime is shutting down")
    if asyncio.get_running_loop() is not runtime.loop:
        raise SubagentCheckpointError("Subagent checkpoint runtime must be used on its owning event loop")
    inherited = var_child_runnable_config.get() or {}
    configurable = inherited.get("configurable", {})
    if not runtime.owns_parent_saver(configurable.get(CONFIG_KEY_CHECKPOINTER)):
        raise SubagentCheckpointError("Subagent checkpoint runtime does not match the inherited parent saver")
    if not configurable.get("thread_id") or not configurable.get("checkpoint_ns"):
        raise SubagentCheckpointError("Subagent checkpoint history requires an inherited parent graph namespace")

    # Replace the inherited saver, not just the compile-time argument:
    # LangGraph gives CONFIG_KEY_CHECKPOINTER precedence over that argument.
    # A server execution ID also gives each independent attempt a fresh history,
    # even if a provider reuses a tool ID or a parent node is replayed.
    child_configurable = {
        **configurable,
        CONFIG_KEY_CHECKPOINTER: runtime.saver,
        "checkpoint_ns": NS_SEP.join((configurable["checkpoint_ns"], f"deerflow_subagent:{execution_id}")),
    }
    metadata = {
        **inherited.get("metadata", {}),
        "deerflow_subagent_execution_id": execution_id,
        "deerflow_subagent_name": agent_name,
    }
    if run_id:
        metadata["deerflow_parent_run_id"] = run_id
    if tool_call_id:
        metadata["deerflow_subagent_tool_call_id"] = tool_call_id
    config_token = var_child_runnable_config.set({**inherited, "configurable": child_configurable, "metadata": metadata})
    runtime_token = _active_runtime.set(runtime)
    task = asyncio.current_task()
    runtime._executions.add(task)
    try:
        yield
    finally:
        runtime._executions.discard(task)
        _active_runtime.reset(runtime_token)
        var_child_runnable_config.reset(config_token)


@asynccontextmanager
async def subagent_batch_checkpoint_scope(*, batch_resume: BatchResumeKey, run_id: str | None, agent_name: str) -> AsyncIterator[None]:
    """Bind a stable checkpoint namespace for a retry-policy durable batch item."""
    if batch_resume.recovery_policy != "retry":
        raise SubagentCheckpointError("Batch checkpoint resume is only permitted for retry-policy items")
    captured = _captured_batch_runtime.get()
    if captured is _AMBIGUOUS_BATCH_RUNTIME:
        raise SubagentCheckpointError("Multiple subagent batch checkpoint runtimes are active; bind one explicitly")
    if captured is None:
        yield
        return
    runtime = captured
    assert isinstance(runtime, SubagentCheckpointRuntime)
    if not runtime.batch_resume_enabled:
        yield
        return
    if runtime.closing or runtime.closed:
        raise SubagentCheckpointError("Subagent checkpoint runtime is shutting down")
    if asyncio.get_running_loop() is not runtime.loop:
        raise SubagentCheckpointError("Subagent checkpoint runtime must be used on its owning event loop")

    # LangGraph clears checkpoint_ns to "" on non-nested loops. Providing a
    # stable task ID marks the batch execution as a namespaced subgraph loop
    # so checkpoints stay isolated under deerflow_batch:... rather than
    # overwriting the parent thread's root conversation history.
    child_configurable = {
        CONFIG_KEY_CHECKPOINTER: runtime.saver,
        CONFIG_KEY_TASK_ID: f"batch-{batch_resume.item_id}-g{batch_resume.retry_generation}",
        "thread_id": batch_resume.thread_id,
        "checkpoint_ns": batch_resume.checkpoint_ns,
    }
    metadata = {
        "deerflow_batch_id": batch_resume.batch_id,
        "deerflow_batch_item_id": batch_resume.item_id,
        "deerflow_batch_retry_generation": batch_resume.retry_generation,
        "deerflow_subagent_name": agent_name,
    }
    if run_id:
        metadata["deerflow_parent_run_id"] = run_id
    config_token = var_child_runnable_config.set({"configurable": child_configurable, "metadata": metadata})
    runtime_token = _active_runtime.set(runtime)
    task = asyncio.current_task()
    runtime._executions.add(task)
    try:
        yield
    finally:
        runtime._executions.discard(task)
        _active_runtime.reset(runtime_token)
        var_child_runnable_config.reset(config_token)
