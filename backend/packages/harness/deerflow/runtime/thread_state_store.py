"""Read-only thread state shared by the runtime and its consumers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from deerflow.agents.goal_state import GoalState

HeadClassification = Literal["empty", "normal", "duration_only", "unresolved"]


@dataclass(frozen=True, slots=True)
class ThreadStateSnapshot:
    """A selected state. A missing checkpoint can still echo the requested config."""

    checkpoint_exists: bool
    config: dict[str, Any]
    values: dict[str, Any]
    metadata: dict[str, Any] | None
    parent_config: dict[str, Any] | None
    created_at: str | None
    tasks: tuple[Any, ...] = ()
    tasks_known: bool = True
    next: tuple[str, ...] = ()
    interrupts: tuple[Any, ...] = ()
    channel_versions: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ThreadStateRead:
    """State and pending work selected together, with independent confidence flags."""

    snapshot: ThreadStateSnapshot | None
    checkpoint_id: str | None
    pending_writes: tuple[Any, ...]
    pending_writes_known: bool
    tasks_known: bool
    materialized: bool
    head_classification: HeadClassification
    task_statuses: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ThreadCheckpointRecord:
    """Checkpoint evidence for admission and approval recovery, without message state."""

    checkpoint_id: str | None
    metadata: dict[str, Any]
    parent_config: dict[str, Any] | None
    pending_writes: tuple[Any, ...]
    channel_versions: dict[str, Any] | None
    title: str | None


@runtime_checkable
class ThreadStateStore(Protocol):
    """Read state with a thread's schema, or inspect checkpoint evidence without one."""

    async def aget(self, config: dict[str, Any]) -> ThreadStateSnapshot: ...

    async def aget_with_pending_writes(self, config: dict[str, Any]) -> ThreadStateRead: ...

    async def ahistory(self, config: dict[str, Any], *, limit: int | None = None) -> list[ThreadStateSnapshot]:
        """Walk newest first, including the selected checkpoint if it still exists."""
        ...

    async def aexists(self, config: dict[str, Any]) -> bool: ...

    async def aget_checkpoint(self, config: dict[str, Any]) -> ThreadCheckpointRecord | None: ...

    def acheckpoint_history(
        self,
        config: dict[str, Any],
        *,
        start_config: dict[str, Any] | None = None,
        metadata_filter: Mapping[str, Any] | None = None,
        limit: int | None = 20,
    ) -> AsyncIterator[ThreadCheckpointRecord]:
        """Read newest first, following only pinned parents when given a start.

        With no start and ``limit=None``, require a complete listing. A fallback
        to just the head cannot establish the original import checkpoint. When
        ``metadata_filter`` is supplied, yield only records whose metadata
        matches every key/value pair.
        """
        ...

    async def apending_writes(self, config: dict[str, Any]) -> tuple[Any, ...]: ...

    async def aread_goal(self, thread_id: str) -> GoalState | None: ...
