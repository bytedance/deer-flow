"""LangGraph implementation of the thread state read boundary."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from typing import Any

from deerflow.agents.goal_state import GoalState
from deerflow.config.database_config import CheckpointChannelMode
from deerflow.runtime.checkpoint_history import recent_checkpoint_history
from deerflow.runtime.checkpoint_state import CheckpointStateAccessor, CheckpointStateUnavailable, raw_checkpoint_snapshot, thread_state_snapshot
from deerflow.runtime.checkpoint_state import is_global_resume_task as is_global_resume_task
from deerflow.runtime.goal import read_thread_goal
from deerflow.runtime.thread_state_store import ThreadCheckpointRecord, ThreadStateRead, ThreadStateSnapshot, ThreadStateStore


def _record(saved: Any) -> ThreadCheckpointRecord:
    checkpoint = getattr(saved, "checkpoint", None)
    checkpoint = checkpoint if isinstance(checkpoint, Mapping) else {}
    values = checkpoint.get("channel_values")
    raw_metadata = getattr(saved, "metadata", None)
    raw_versions = checkpoint.get("channel_versions")
    return ThreadCheckpointRecord(
        checkpoint_id=checkpoint.get("id"),
        metadata=dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {},
        parent_config=getattr(saved, "parent_config", None),
        pending_writes=tuple(getattr(saved, "pending_writes", None) or ()),
        channel_versions=dict(raw_versions) if isinstance(raw_versions, Mapping) else None,
        title=values.get("title") if isinstance(values, Mapping) else None,
    )


def thread_state_store_for_accessor(accessor: Any) -> ThreadStateStore | None:
    """Also accept state mutation accessors bound to their own saver."""
    if isinstance(accessor, ThreadStateStore):
        return accessor
    saver = getattr(accessor, "checkpointer", None)
    if saver is None:
        return None
    return LangGraphThreadStateStore(saver, getattr(accessor, "mode", "full"))


class LangGraphThreadStateStore:
    """Read checkpoint evidence directly and materialize state with the effective graph.

    A saver alone suffices for identity, goal and approval reads in either mode.
    Only full checkpoints can also supply snapshots without the graph.
    """

    def __init__(self, checkpointer: Any, mode: CheckpointChannelMode = "full", *, graph: Any = None, store: Any = None) -> None:
        self.checkpointer = checkpointer
        self.mode = mode
        self.graph = graph
        if graph is None:
            self._accessor = CheckpointStateAccessor(graph=None, checkpointer=checkpointer, mode=mode)
        else:
            self._accessor = CheckpointStateAccessor.bind(graph, checkpointer, store=store, mode=mode)

    def _require_full_fallback(self) -> None:
        if self.graph is None and self.mode != "full":
            raise CheckpointStateUnavailable("Delta checkpoint materialization requires a graph")

    async def aget(self, config: dict[str, Any]) -> ThreadStateSnapshot:
        if self.graph is not None:
            return thread_state_snapshot(await self._accessor.aget(config))
        self._require_full_fallback()
        return raw_checkpoint_snapshot(config, await self.checkpointer.aget_tuple(config))

    async def aget_with_pending_writes(self, config: dict[str, Any]) -> ThreadStateRead:
        self._require_full_fallback()
        return await self._accessor.aget_with_pending_writes(config)

    async def ahistory(self, config: dict[str, Any], *, limit: int | None = None) -> list[ThreadStateSnapshot]:
        if self.graph is not None:
            return [thread_state_snapshot(item) for item in await self._accessor.ahistory(config, limit=limit)]
        self._require_full_fallback()
        if limit is not None and limit <= 0:
            return []
        result = []
        before = None
        walk_config = config
        if config.get("configurable", {}).get("checkpoint_id"):
            # Saver pagination excludes the cursor. Match the graph's inclusive walk.
            before = config
            walk_config = {**config, "configurable": {k: v for k, v in config["configurable"].items() if k != "checkpoint_id"}}
            anchor = await self.aget(config)
            if anchor.checkpoint_exists:
                result.append(anchor)
            if limit is not None and len(result) >= limit:
                return result
        remaining = None if limit is None else limit - len(result)
        async for saved in self.checkpointer.alist(walk_config, before=before, limit=remaining):
            result.append(raw_checkpoint_snapshot(config, saved))
            if limit is not None and len(result) >= limit:
                break
        return result

    async def aexists(self, config: dict[str, Any]) -> bool:
        return await self.checkpointer.aget_tuple(config) is not None

    async def aget_checkpoint(self, config: dict[str, Any]) -> ThreadCheckpointRecord | None:
        saved = await self.checkpointer.aget_tuple(config)
        return _record(saved) if saved is not None else None

    async def acheckpoint_history(
        self,
        config: dict[str, Any],
        *,
        start_config: dict[str, Any] | None = None,
        metadata_filter: Mapping[str, Any] | None = None,
        limit: int | None = 20,
    ) -> AsyncIterator[ThreadCheckpointRecord]:
        if limit is not None and limit <= 0:
            return
        if start_config is None:
            if metadata_filter is not None:
                async for saved in self.checkpointer.alist(config, filter=dict(metadata_filter), limit=limit):
                    yield _record(saved)
                return
            # Only bounded approval searches may degrade to a head-only read.
            history = self.checkpointer.alist(config, limit=None) if limit is None else recent_checkpoint_history(self.checkpointer, config, limit=limit)
            async for saved in history:
                yield _record(saved)
            return

        # A selected snapshot may already have a new sibling. Never fall back
        # to the latest head or chronological history after selecting a parent.
        visited = set()
        yielded = 0
        base = config.get("configurable", {})
        current = start_config
        while limit is None or yielded < limit:
            if not isinstance(current, Mapping):
                return
            selector = current.get("configurable")
            configurable = {**base, **(selector if isinstance(selector, Mapping) else {})}
            checkpoint_id = configurable.get("checkpoint_id")
            if not isinstance(checkpoint_id, str) or not checkpoint_id:
                return
            identity = (configurable.get("thread_id"), configurable.get("checkpoint_ns", ""), checkpoint_id)
            if identity in visited:
                return
            visited.add(identity)
            record = await self.aget_checkpoint({**current, "configurable": configurable})
            if record is None:
                return
            if metadata_filter is None or all(record.metadata.get(key) == value for key, value in metadata_filter.items()):
                yield record
                yielded += 1
            current = record.parent_config

    async def apending_writes(self, config: dict[str, Any]) -> tuple[Any, ...]:
        """Read only the pinned loop head, even on a partially async saver."""
        read = getattr(self.checkpointer, "aget_tuple", None)
        if callable(read):
            try:
                saved = await read(config)
                return tuple(getattr(saved, "pending_writes", None) or ())
            except NotImplementedError:
                pass
        saved = await asyncio.to_thread(self.checkpointer.get_tuple, config)
        return tuple(getattr(saved, "pending_writes", None) or ())

    async def aread_goal(self, thread_id: str) -> GoalState | None:
        return await read_thread_goal(self.checkpointer, thread_id)
