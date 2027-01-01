"""Materialized checkpoint-state access and state-only mutation graphs.

:class:`CheckpointStateAccessor` is the single choke point for thread
checkpoint-state reads and writes. It binds a compiled graph (which carries
the mode-matched channel schema), a checkpointer, and the frozen channel mode:
every operation injects the mode marker into the config and passes the
compatibility gate before touching state. Delta checkpoints store no full
``channel_values`` — raw saver reads see sentinels — so consumers must go
through this accessor instead of calling the checkpointer directly.

:func:`build_state_mutation_graph` compiles a state-only graph (one no-op
node, entry = finish) for wholesale state replacement such as rollback
restore and context compaction: it shares the agent graph's checkpoint
machinery but schedules no pending nodes, so the written head stays idle.
"""

from __future__ import annotations

import binascii
import copy
import inspect
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from langgraph._internal._constants import NULL_TASK_ID, RESUME
from langgraph.checkpoint.base import CheckpointTuple
from langgraph.types import Interrupt

from deerflow.agents.thread_state import get_thread_state_schema
from deerflow.config.database_config import CheckpointChannelMode
from deerflow.runtime.checkpoint_classification import _has_postgres_stamps, is_duration_only_checkpoint
from deerflow.runtime.checkpoint_mode import (
    aensure_checkpoint_mode_compatible,
    ensure_checkpoint_mode_compatible,
    inject_checkpoint_mode,
    raise_if_checkpoint_tuple_incompatible,
    raise_if_snapshot_incompatible,
)
from deerflow.runtime.thread_state_store import HeadClassification, ThreadStateSnapshot
from deerflow.runtime.thread_state_store import ThreadStateRead as CheckpointStateRead

try:
    from langgraph.pregel._task_status import read_task_statuses
except ImportError:  # Private LangGraph API mismatch degrades only raw-write confidence.
    read_task_statuses = None  # type: ignore[assignment]


class CheckpointStateUnavailable(RuntimeError):
    """A delta checkpoint cannot be materialized without the pinned private API."""


def thread_state_snapshot(snapshot: Any) -> ThreadStateSnapshot:
    """Preserve the distinction between a persisted empty state and an echoed selector."""
    if isinstance(snapshot, ThreadStateSnapshot):
        return snapshot
    metadata = getattr(snapshot, "metadata", None)
    created_at = getattr(snapshot, "created_at", None)
    exists = getattr(snapshot, "checkpoint_exists", None)
    if not isinstance(exists, bool):
        exists = metadata is not None or created_at is not None or isinstance(getattr(snapshot, "checkpoint", None), dict)
    return ThreadStateSnapshot(
        checkpoint_exists=exists,
        config=snapshot.config,
        values=snapshot.values,
        metadata=metadata,
        parent_config=getattr(snapshot, "parent_config", None),
        created_at=created_at,
        tasks=tuple(getattr(snapshot, "tasks", None) or ()),
        tasks_known=getattr(snapshot, "tasks_known", True),
        next=tuple(getattr(snapshot, "next", None) or ()),
        interrupts=tuple(getattr(snapshot, "interrupts", None) or ()),
        channel_versions=getattr(snapshot, "channel_versions", None),
    )


def raw_checkpoint_snapshot(config: dict[str, Any], saved: Any | None) -> ThreadStateSnapshot:
    """Full-mode fallback. No compiled graph means task state is unknown."""
    raw_metadata = getattr(saved, "metadata", None)
    if raw_metadata is None or isinstance(raw_metadata, Mapping):
        raise_if_checkpoint_tuple_incompatible(saved, "full")
    saved_config = getattr(saved, "config", None)
    raw_checkpoint = getattr(saved, "checkpoint", None)
    checkpoint = raw_checkpoint if isinstance(raw_checkpoint, Mapping) else {}
    values = checkpoint.get("channel_values")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
    versions = checkpoint.get("channel_versions")
    return ThreadStateSnapshot(
        checkpoint_exists=saved is not None,
        config=(saved_config if isinstance(saved_config, Mapping) else None) or config,
        values=dict(values) if isinstance(values, Mapping) else {},
        metadata=metadata,
        parent_config=getattr(saved, "parent_config", None),
        created_at=checkpoint.get("ts") or metadata.get("created_at", ""),
        tasks_known=False,
        channel_versions=dict(versions) if isinstance(versions, dict) else None,
    )


def is_global_resume_task(task_id: str) -> bool:
    return task_id == NULL_TASK_ID


def _finish_state_mutation(_state: dict[str, Any]) -> dict[str, Any]:
    return {}


def validate_state_mutation_node(as_node: str) -> str:
    """Return *as_node*, or raise ``ValueError`` when LangGraph refuses it as a node name.

    :func:`build_state_mutation_graph` registers ``as_node`` as the graph's
    only node, and LangGraph refuses ``__start__``, ``__end__``, its other
    reserved names and any name containing a namespace separator (``|``) or
    task separator (``:``). Callers that take the name from a client check it
    here first, so a bad name is an input error and not a failed compile.
    The reserved set is private to LangGraph; recheck this import when
    upgrading LangGraph (verified against 1.2.9 and 1.2.14).
    """
    from langgraph._internal._constants import NS_END, NS_SEP, RESERVED
    from langgraph.constants import END, START

    if as_node in (START, END) or as_node in RESERVED:
        raise ValueError(f"Node name {as_node!r} is reserved by LangGraph")
    for character in (NS_SEP, NS_END):
        if character in as_node:
            raise ValueError(f"Node name must not contain {character!r}")
    return as_node


def build_state_mutation_graph(
    as_node: str,
    mode: CheckpointChannelMode,
    state_schema: Any | None = None,
    *,
    snapshot_frequency: int | None = None,
) -> Any:
    """Compile a state-only graph whose single writer node finishes immediately.

    ``update_state(..., as_node=...)`` requires the node to be registered in
    the graph; a dedicated single-node graph applies reducer writes and
    finishes, so the mutation checkpoint schedules no agent nodes and has no
    pending ``next`` nodes.

    ``state_schema`` must be the thread's *effective* schema (the class the
    assistant graph was compiled with) whenever the write carries materialized
    state: the base ThreadState fallback does not know channels contributed by
    custom middleware, and writes to unknown channels are silently discarded.
    The fallback resolves the delta snapshot cadence explicit arg ->
    process-frozen -> config default; an explicit ``state_schema`` already
    carries its cadence in its identity.
    """
    if not as_node:
        raise ValueError("as_node is required for checkpoint state mutation")
    from langgraph.graph import StateGraph

    builder = StateGraph(state_schema if state_schema is not None else get_thread_state_schema(mode, snapshot_frequency))
    builder.add_node(as_node, _finish_state_mutation)
    builder.set_entry_point(as_node)
    builder.set_finish_point(as_node)
    return builder.compile()


def graph_state_schema(graph: Any) -> Any | None:
    """Return the state schema class a compiled graph was built with.

    The schema is the first entry of ``StateGraph.schemas`` (state schema is
    registered before input/output schemas). Returns ``None`` for stub
    accessors in tests that do not wrap a real compiled graph.
    """
    schemas = getattr(getattr(graph, "builder", None), "schemas", None)
    if not schemas:
        return None
    return next(iter(schemas))


def graph_writable_channels(graph: Any) -> frozenset[str] | None:
    """Return the user-visible state channel names of a compiled graph.

    Excludes Pregel-internal channels (``__*``) and branch fan-in channels
    (``branch:*``). Returns ``None`` when the graph does not expose channels
    (stub accessors), so callers can fall back to the base ThreadState set.
    """
    channels = getattr(graph, "channels", None)
    if not channels:
        return None
    return frozenset(name for name in channels if not name.startswith("__") and not name.startswith("branch:"))


def graph_reducer_channels(graph: Any) -> frozenset[str] | None:
    """Return channel names whose writes merge through a reducer.

    Covers classic reducers (``BinaryOperatorAggregate``) and delta channels:
    both require ``Overwrite`` wrapping for replace-style writes, in any mode.
    Returns ``None`` when the graph does not expose channels (stub
    accessors), so callers can fall back to the base ThreadState set.
    """
    from langgraph.channels import BinaryOperatorAggregate, DeltaChannel

    channels = getattr(graph, "channels", None)
    if channels is None:
        return None
    return frozenset(name for name, channel in channels.items() if isinstance(channel, (BinaryOperatorAggregate, DeltaChannel)))


@dataclass
class CheckpointStateAccessor:
    graph: Any
    checkpointer: Any
    mode: CheckpointChannelMode
    direct_namespace: bool = False

    @classmethod
    def bind(
        cls,
        graph: Any,
        checkpointer: Any,
        *,
        store: Any | None = None,
        mode: CheckpointChannelMode = "full",
        direct_namespace: bool = False,
    ) -> CheckpointStateAccessor:
        graph.checkpointer = checkpointer
        if store is not None:
            graph.store = store
        return cls(graph=graph, checkpointer=checkpointer, mode=mode, direct_namespace=direct_namespace)

    def _prepare_config(self, config: dict[str, Any]) -> dict[str, Any]:
        prepared = {
            **config,
            "configurable": dict(config.get("configurable", {})),
            "metadata": dict(config.get("metadata", {})),
        }
        if self.direct_namespace and prepared["configurable"].get("checkpoint_ns"):
            # A state-only mutation graph has no subgraphs to delegate to. Bind
            # the saver explicitly so LangGraph reads/writes this namespace on
            # the graph itself, including when reading back an updated config.
            # This private key is verified against LangGraph 1.2.9; recheck it
            # when upgrading LangGraph because its internal location may move.
            from langgraph._internal._constants import CONFIG_KEY_CHECKPOINTER

            prepared["configurable"][CONFIG_KEY_CHECKPOINTER] = self.checkpointer
        inject_checkpoint_mode(prepared, self.mode)
        return prepared

    def get(self, config: dict[str, Any]) -> Any:
        prepared = self._prepare_config(config)
        snapshot = self.graph.get_state(prepared)
        raise_if_snapshot_incompatible(snapshot, self.mode)
        return snapshot

    async def _latest_target_exists(self, prepared: dict[str, Any], target_config: Any, *, saver: Any | None = None) -> bool:
        """Verify a delta target after materialization, including pinned reads."""

        if self.mode != "delta":
            return True
        if not isinstance(target_config, Mapping):
            return True
        configurable = target_config.get("configurable", {})
        if not isinstance(configurable, Mapping):
            return True
        checkpoint_id = configurable.get("checkpoint_id")
        effective_saver = saver if saver is not None else self.checkpointer
        return not checkpoint_id or await effective_saver.aget_tuple(target_config) is not None

    async def aget(self, config: dict[str, Any]) -> Any:
        prepared = self._prepare_config(config)
        pinned = bool(prepared["configurable"].get("checkpoint_id"))
        for attempt in range(2):
            snapshot = await self.graph.aget_state(prepared)
            raise_if_snapshot_incompatible(snapshot, self.mode)
            # Delta materialization may perform a second saver read after
            # LangGraph has resolved the checkpoint. Retention can remove that
            # target in the interval. Only an unpinned latest-state read may
            # retry once from the new head; a historical selector must never
            # silently move to another checkpoint.
            if await self._latest_target_exists(prepared, getattr(snapshot, "config", None)):
                return snapshot
            if pinned or attempt == 1:
                raise CheckpointStateUnavailable("Delta checkpoint target disappeared during materialization")
        raise AssertionError("bounded checkpoint retry exhausted")

    def get_tuple(self, config: dict[str, Any]) -> Any | None:
        """Raw checkpoint tuple for a config, without materializing state."""

        return self.checkpointer.get_tuple(self._prepare_config(config))

    async def aget_tuple(self, config: dict[str, Any]) -> Any | None:
        """Raw checkpoint tuple for a config, without materializing state."""

        return await self.checkpointer.aget_tuple(self._prepare_config(config))

    @staticmethod
    def _copy_saved_tuple(saved: Any) -> CheckpointTuple:
        """Isolate LangGraph migration from saver-owned checkpoint objects."""

        raw_writes = getattr(saved, "pending_writes", None)
        valid_container = raw_writes is None or isinstance(raw_writes, (list, tuple))
        valid_items = valid_container and all(isinstance(write, tuple) and len(write) == 3 and isinstance(write[0], str) and isinstance(write[1], str) for write in (raw_writes or ()))
        copied_writes = (list(raw_writes) if isinstance(raw_writes, list) else tuple(raw_writes)) if valid_items and raw_writes is not None else None
        return CheckpointTuple(
            config=getattr(saved, "config", None) or {},
            checkpoint=copy.deepcopy(saved.checkpoint),
            metadata=copy.deepcopy(getattr(saved, "metadata", None) or {}),
            parent_config=getattr(saved, "parent_config", None),
            pending_writes=copied_writes,
        )

    @staticmethod
    def _has_materializable_shape(saved: Any) -> bool:
        """Reject saver tuples whose state containers cannot enter LangGraph."""

        config = getattr(saved, "config", None)
        if not isinstance(config, Mapping) or not isinstance(config.get("configurable"), Mapping):
            return False
        configurable = config["configurable"]
        if not isinstance(configurable.get("checkpoint_ns", ""), str):
            return False
        parent_config = getattr(saved, "parent_config", None)
        if parent_config is not None:
            if not isinstance(parent_config, Mapping) or not isinstance(parent_config.get("configurable"), Mapping):
                return False
            if not isinstance(parent_config["configurable"].get("checkpoint_ns", ""), str):
                return False
        checkpoint = getattr(saved, "checkpoint", None)
        if not isinstance(checkpoint, Mapping):
            return False
        if type(checkpoint.get("v")) is not int or not isinstance(checkpoint.get("id"), str):
            return False
        try:
            binascii.unhexlify(checkpoint["id"].replace("-", ""))
        except (binascii.Error, ValueError):
            return False
        channel_versions = checkpoint.get("channel_versions")
        if not isinstance(checkpoint.get("channel_values"), Mapping) or not isinstance(channel_versions, Mapping):
            return False
        if any(type(version) not in (int, float, str) for version in channel_versions.values()):
            return False
        versions_seen = checkpoint.get("versions_seen")
        if not isinstance(versions_seen, Mapping) or not isinstance(checkpoint.get("ts"), str):
            return False
        for versions in versions_seen.values():
            if not isinstance(versions, Mapping) or any(type(version) not in (int, float, str) for version in versions.values()):
                return False
        metadata = getattr(saved, "metadata", None)
        if metadata is not None and not isinstance(metadata, Mapping):
            return False
        if isinstance(metadata, Mapping) and "step" in metadata and type(metadata["step"]) is not int:
            return False
        if isinstance(metadata, Mapping) and "parents" in metadata and not isinstance(metadata["parents"], Mapping):
            return False
        return True

    def _resolve_materialization_target(self, prepared: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        graph = self.graph
        resolver = getattr(graph, "_subgraph_for_namespace", None)
        if callable(resolver):
            resolved = resolver(prepared, self.checkpointer)
            if resolved is not None:
                graph, prepared = resolved
        own_config = getattr(graph, "_own_checkpoint_config", None)
        if callable(own_config):
            prepared = own_config(prepared)
        return graph, prepared

    async def _classify_head(self, saved: Any, *, saver: Any | None = None) -> HeadClassification:
        metadata = getattr(saved, "metadata", None) or {}
        if not isinstance(metadata, dict):
            return "unresolved"
        source = metadata.get("source")
        if not isinstance(source, str):
            return "unresolved"
        if source in {"input", "loop", "step", "fork"}:
            return "normal"
        if source != "update":
            return "unresolved"
        if isinstance(metadata.get("writes"), dict):
            return "duration_only" if is_duration_only_checkpoint(saved) else "unresolved"
        if "writes" in metadata or not _has_postgres_stamps(metadata):
            return "unresolved"
        parent_config = getattr(saved, "parent_config", None)
        if not isinstance(parent_config, dict):
            return "unresolved"
        parent_configurable = parent_config.get("configurable", {})
        if not isinstance(parent_configurable, Mapping):
            return "unresolved"
        parent_id = parent_configurable.get("checkpoint_id")
        head_config = getattr(saved, "config", None) or {}
        if not isinstance(head_config, Mapping):
            return "unresolved"
        head_configurable = head_config.get("configurable", {})
        if not isinstance(head_configurable, Mapping):
            return "unresolved"
        checkpoint = getattr(saved, "checkpoint", None)
        checkpoint_id = checkpoint.get("id") if isinstance(checkpoint, Mapping) else None
        head_id = head_configurable.get("checkpoint_id") or checkpoint_id
        if not isinstance(parent_id, str) or not parent_id or parent_id == head_id:
            return "unresolved"
        try:
            parent = await (saver if saver is not None else self.checkpointer).aget_tuple(self._prepare_config(parent_config))
        except Exception:
            return "unresolved"
        if parent is None:
            return "unresolved"
        return "duration_only" if is_duration_only_checkpoint(saved, parent=parent) else "unresolved"

    async def _materialize_saved(self, graph: Any, prepared: dict[str, Any], saved_copy: CheckpointTuple, *, live: bool, saver: Any) -> tuple[Any, bool, bool]:
        materialize = getattr(graph, "_aprepare_state_snapshot", None)
        compatible = inspect.iscoroutinefunction(materialize)
        kwargs: dict[str, Any] = {}
        if compatible:
            try:
                signature = inspect.signature(materialize)
                if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values()):
                    kwargs = {"saver": saver, "recurse": False, "live": live}
                elif "apply_pending_writes" in signature.parameters:
                    # LangGraph 1.2.9-1.2.11 names the saver parameter
                    # ``recurse`` and the live switch ``apply_pending_writes``.
                    kwargs = {"recurse": saver, "apply_pending_writes": live}
                elif "saver" in signature.parameters and "live" in signature.parameters:
                    kwargs = {"saver": saver, "recurse": False, "live": live}
                else:
                    compatible = False
                if compatible:
                    signature.bind(prepared, saved_copy, **kwargs)
            except (TypeError, ValueError):
                compatible = False
        if not compatible:
            if self.mode == "delta":
                raise CheckpointStateUnavailable("Delta checkpoint materialization requires the pinned LangGraph snapshot API")
            read_state = getattr(graph, "aget_state", None)
            if callable(read_state):
                read_config = prepared
                if not live:
                    read_config = self._prepare_config(prepared)
                    read_config["configurable"]["checkpoint_id"] = saved_copy.checkpoint["id"]
                snapshot = await read_state(read_config)
                if snapshot is None:
                    raise RuntimeError("LangGraph snapshot materialization returned no snapshot")
                if live:
                    snapshot_config = getattr(snapshot, "config", None)
                    configurable = snapshot_config.get("configurable", {}) if isinstance(snapshot_config, Mapping) else {}
                    if configurable.get("checkpoint_id") != saved_copy.checkpoint["id"]:
                        # A latest high-level read may select a newer head. Discard
                        # it so the caller can retry; never mix it with saved_copy.
                        return None, False, False
                    current = await saver.aget_tuple(saved_copy.config)
                    current_writes = self._writes_fingerprint(saver, tuple(getattr(current, "pending_writes", None) or ()))
                    selected_writes = self._writes_fingerprint(saver, tuple(saved_copy.pending_writes or ()))
                    if current is None or current_writes != selected_writes:
                        # Resuming a task can change pending writes while retaining
                        # the checkpoint ID. Retry rather than mix old writes with
                        # the live snapshot produced by the new execution state.
                        return None, False, False
                elif await saver.aget_tuple(read_config) is None:
                    raise CheckpointStateUnavailable("Full checkpoint target disappeared during pinned materialization")
                raise_if_snapshot_incompatible(snapshot, self.mode)
                return snapshot, True, bool(getattr(snapshot, "tasks_known", True))
            return raw_checkpoint_snapshot(prepared, saved_copy), False, False
        snapshot = await materialize(prepared, saved_copy, **kwargs)
        if snapshot is None:
            raise RuntimeError("LangGraph snapshot materialization returned no snapshot")
        raise_if_snapshot_incompatible(snapshot, self.mode)
        return snapshot, True, True

    @staticmethod
    def _snapshot_interrupt_ids(snapshot: Any) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for task in getattr(snapshot, "tasks", None) or ():
            task_id = getattr(task, "id", None)
            if not isinstance(task_id, str):
                continue
            ids = result.setdefault(task_id, set())
            for interrupt in getattr(task, "interrupts", None) or ():
                interrupt_id = getattr(interrupt, "id", None)
                if isinstance(interrupt_id, str):
                    ids.add(interrupt_id)
        return result

    @staticmethod
    def _writes_fingerprint(saver: Any, writes: tuple[Any, ...]) -> Any:
        """Compare persisted writes without identity-based exception equality."""

        dumps = getattr(getattr(saver, "serde", None), "dumps", None)
        if callable(dumps):
            try:
                return dumps(writes)
            except Exception:
                pass
        return tuple(
            (
                task_id,
                channel,
                (type(value).__module__, type(value).__qualname__, value.args) if isinstance(value, BaseException) else value,
            )
            for task_id, channel, value in writes
        )

    def _read_pending_task_statuses(self, saved: Any, snapshot: Any) -> tuple[tuple[Any, ...], bool, dict[str, Any]]:
        raw_writes = getattr(saved, "pending_writes", None)
        if raw_writes is None:
            writes: tuple[Any, ...] = ()
        elif isinstance(raw_writes, (list, tuple)):
            writes = tuple(raw_writes)
        else:
            return (), False, {}
        if any(not isinstance(write, tuple) or len(write) != 3 or not isinstance(write[0], str) or not isinstance(write[1], str) for write in writes):
            return writes, False, {}
        if not writes:
            return writes, True, {}
        if read_task_statuses is None:
            return writes, False, {}
        try:
            statuses = read_task_statuses(writes)
            if not isinstance(statuses, dict):
                return writes, False, {}
            normalized: dict[str, Any] = {}
            for task_id, status in statuses.items():
                if not isinstance(task_id, str):
                    return writes, False, {}
                output = getattr(status, "output")
                raw_interrupts = getattr(status, "interrupts")
                error = getattr(status, "error")
                if not isinstance(output, (list, tuple)) or (error is not None and not isinstance(error, (BaseException, str))):
                    return writes, False, {}
                if isinstance(raw_interrupts, Interrupt):
                    interrupts = (raw_interrupts,)
                elif isinstance(raw_interrupts, (list, tuple)) and all(isinstance(interrupt, Interrupt) for interrupt in raw_interrupts):
                    interrupts = tuple(raw_interrupts)
                else:
                    return writes, False, {}
                normalized[task_id] = replace(status, interrupts=interrupts) if interrupts is not raw_interrupts else status

            known = True
            snapshot_ids = self._snapshot_interrupt_ids(snapshot)
            resumed_task_ids = {task_id for task_id, channel, _ in writes if channel == RESUME}
            global_resume = any(task_id == NULL_TASK_ID and channel == RESUME for task_id, channel, _ in writes)
            for task_id, status in tuple(normalized.items()):
                interrupts = tuple(status.interrupts)
                if interrupts and (bool(status.output) or status.error is not None):
                    known = False
                if (not global_resume and task_id not in resumed_task_ids) or not interrupts:
                    continue
                if not getattr(snapshot, "tasks_known", True):
                    known = False
                    continue
                matched = tuple(interrupt for interrupt in interrupts if isinstance(getattr(interrupt, "id", None), str) and interrupt.id in snapshot_ids.get(task_id, set()))
                if len(matched) != len(interrupts):
                    known = False
                    normalized[task_id] = replace(status, interrupts=matched)
            return writes, known, normalized
        except Exception:
            return writes, False, {}

    def _state_read(self, saved: Any, snapshot: Any, head_classification: HeadClassification, *, materialized: bool, tasks_known: bool) -> CheckpointStateRead:
        writes, writes_known, statuses = self._read_pending_task_statuses(saved, snapshot)
        saved_config = getattr(saved, "config", None)
        saved_config = saved_config if isinstance(saved_config, Mapping) else {}
        configurable = saved_config.get("configurable", {})
        checkpoint_id = configurable.get("checkpoint_id") if isinstance(configurable, Mapping) else None
        raw_checkpoint = getattr(saved, "checkpoint", None)
        raw_checkpoint = raw_checkpoint if isinstance(raw_checkpoint, Mapping) else {}
        checkpoint_id = checkpoint_id or raw_checkpoint.get("id")
        return CheckpointStateRead(
            snapshot=thread_state_snapshot(snapshot),
            checkpoint_id=checkpoint_id if isinstance(checkpoint_id, str) else None,
            pending_writes=writes,
            pending_writes_known=writes_known,
            tasks_known=tasks_known,
            materialized=materialized,
            head_classification=head_classification,
            task_statuses=statuses,
        )

    async def aget_with_pending_writes(self, config: dict[str, Any]) -> CheckpointStateRead:
        """Read one head tuple, materialize it, and safely project raw task writes.

        A markerless Postgres-shaped update may read its parent once solely for
        duration classification. Custom full-mode graphs may use a high-level
        state read only with selected-checkpoint identity enforcement.
        """

        degraded = self.graph is None and self.mode == "full"
        prepared = config if degraded else self._prepare_config(config)
        graph, prepared = self._resolve_materialization_target(prepared)
        resolve_saver = getattr(graph, "_state_checkpointer", None)
        try:
            if callable(resolve_saver):
                saver = resolve_saver(prepared)
            else:
                apply_allowlist = getattr(graph, "_apply_checkpointer_allowlist", None)
                saver = apply_allowlist(self.checkpointer) if callable(apply_allowlist) else self.checkpointer
        except ValueError:
            # Lightweight/custom graph doubles may not bind a BaseCheckpointSaver;
            # retain the explicitly accessor-bound saver in that case.
            saver = self.checkpointer
        for attempt in range(2):
            saved = await saver.aget_tuple(prepared)
            if saved is None:
                if self.mode == "delta" and prepared["configurable"].get("checkpoint_id"):
                    raise CheckpointStateUnavailable("Delta pinned checkpoint target is unavailable")
                return CheckpointStateRead(None, None, (), True, True, False, "empty", {})
            metadata = getattr(saved, "metadata", None)
            if metadata is None or isinstance(metadata, Mapping):
                raise_if_checkpoint_tuple_incompatible(saved, self.mode)

            materializable = self._has_materializable_shape(saved)
            head_classification = await self._classify_head(saved, saver=saver) if materializable else "unresolved"
            if degraded:
                # Preserve the exact selector and avoid graph migration or a second head read.
                return self._state_read(saved, raw_checkpoint_snapshot(config, saved), head_classification, materialized=False, tasks_known=False)
            saved_copy = self._copy_saved_tuple(saved)
            live = not bool(prepared["configurable"].get("checkpoint_id"))
            if materializable:
                snapshot, materialized, tasks_known = await self._materialize_saved(graph, prepared, saved_copy, live=live, saver=saver)
                if snapshot is None:
                    if attempt == 0 and live:
                        continue
                    raise CheckpointStateUnavailable("Checkpoint head changed repeatedly during materialization")
            else:
                if self.mode == "delta":
                    raise CheckpointStateUnavailable("Cannot materialize a malformed checkpoint tuple")
                snapshot = raw_checkpoint_snapshot(prepared, saved_copy)
                materialized = False
                tasks_known = False
            if not await self._latest_target_exists(prepared, saved_copy.config, saver=saver):
                if attempt == 0 and not prepared["configurable"].get("checkpoint_id"):
                    continue
                raise CheckpointStateUnavailable("Delta checkpoint target disappeared during materialization")
            return self._state_read(saved, snapshot, head_classification, materialized=materialized, tasks_known=tasks_known)
        raise AssertionError("bounded checkpoint retry exhausted")

    def get_metadata(self, config: dict[str, Any]) -> dict[str, Any]:
        """Read checkpoint metadata without materializing channel state."""
        checkpoint_tuple = self.checkpointer.get_tuple(self._prepare_config(config))
        raise_if_checkpoint_tuple_incompatible(checkpoint_tuple, self.mode)
        return dict(getattr(checkpoint_tuple, "metadata", {}) or {})

    async def aget_metadata(self, config: dict[str, Any]) -> dict[str, Any]:
        """Read checkpoint metadata without materializing channel state."""
        checkpoint_tuple = await self.checkpointer.aget_tuple(self._prepare_config(config))
        raise_if_checkpoint_tuple_incompatible(checkpoint_tuple, self.mode)
        return dict(getattr(checkpoint_tuple, "metadata", {}) or {})

    def history(self, config: dict[str, Any], *, limit: int | None = None) -> list[Any]:
        prepared = self._prepare_config(config)
        if limit is not None and limit <= 0:
            return []
        result = []
        for snapshot in self.graph.get_state_history(prepared, limit=limit):
            raise_if_snapshot_incompatible(snapshot, self.mode)
            result.append(snapshot)
            if limit is not None and len(result) >= limit:
                break
        return result

    async def ahistory(self, config: dict[str, Any], *, limit: int | None = None) -> list[Any]:
        prepared = self._prepare_config(config)
        if limit is not None and limit <= 0:
            return []
        result = []
        walk_config = prepared
        before = None
        if prepared["configurable"].get("checkpoint_id"):
            # Savers match config.checkpoint_id exactly in ``list``, so
            # get_state_history would return only the anchor. Treat it as the
            # inclusive start of the walk, like the full-mode fallback.
            async for anchor in self.graph.aget_state_history(prepared, limit=1):
                raise_if_snapshot_incompatible(anchor, self.mode)
                result.append(anchor)
            before = prepared
            walk_config = {**prepared, "configurable": {k: v for k, v in prepared["configurable"].items() if k != "checkpoint_id"}}
            if limit is not None and len(result) >= limit:
                return result
        remaining = None if limit is None else limit - len(result)
        walk_kwargs = {"before": before} if before is not None else {}
        async for snapshot in self.graph.aget_state_history(walk_config, limit=remaining, **walk_kwargs):
            raise_if_snapshot_incompatible(snapshot, self.mode)
            result.append(snapshot)
            if limit is not None and len(result) >= limit:
                break
        return result

    def update(
        self,
        config: dict[str, Any],
        values: dict[str, Any],
        *,
        as_node: str | None = None,
    ) -> dict[str, Any]:
        prepared = self._prepare_config(config)
        ensure_checkpoint_mode_compatible(self.checkpointer, prepared, self.mode)
        return self.graph.update_state(prepared, values, as_node=as_node)

    async def aupdate(
        self,
        config: dict[str, Any],
        values: dict[str, Any],
        *,
        as_node: str | None = None,
    ) -> dict[str, Any]:
        prepared = self._prepare_config(config)
        await aensure_checkpoint_mode_compatible(self.checkpointer, prepared, self.mode)
        return await self.graph.aupdate_state(prepared, values, as_node=as_node)
