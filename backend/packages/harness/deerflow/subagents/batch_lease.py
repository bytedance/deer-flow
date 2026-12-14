"""Owned lease heartbeat for one durable batch execution."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

batch_item_admission: ContextVar[Callable[[], Awaitable[bool]] | None] = ContextVar("batch_item_admission", default=None)


@dataclass(frozen=True)
class BatchDelegationScope:
    """Lead restrictions for an explicitly exposed task tool in a durable item."""

    allowed_subagents: list[str]
    tool_groups: list[str] | None
    mcp_plugins: list[str] | None
    scoped: bool


batch_delegation_scope: ContextVar[BatchDelegationScope | None] = ContextVar("batch_delegation_scope", default=None)


def batch_item_time(repository, now: datetime | None = None) -> datetime | None:
    """Existing host repositories require UTC datetimes for all item writes."""
    if now is not None or getattr(repository, "uses_database_item_clock", False) is True:
        return now
    return datetime.now(UTC)


class BatchItemLease:
    """Keep initialization and execution leased until their supervisor exits."""

    def __init__(self, repository, *, item_id: str, owner: str, seconds: int) -> None:
        self._repository = repository
        self.item_id = item_id
        self.owner = owner
        self._seconds = seconds
        self.valid = True
        self.invalidated = threading.Event()
        self._stop = asyncio.Event()
        self._renew_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._expiry: asyncio.TimerHandle | None = None
        self._on_invalidated: Callable[[], None] | None = None

    def on_invalidated(self, callback: Callable[[], None] | None) -> None:
        self._on_invalidated = callback
        if callback is not None and not self.valid:
            callback()

    def _invalidate(self) -> None:
        if self.valid:
            self.valid = False
            self.invalidated.set()
            if self._on_invalidated is not None:
                self._on_invalidated()

    async def renew(self) -> bool:
        async with self._renew_lock:
            if not self.valid:
                return False
            loop = asyncio.get_running_loop()
            # A delayed reply does not extend the last confirmed lease. The
            # request start conservatively bounds the next confirmed expiry.
            expires_at = loop.time() + self._seconds
            try:
                result = await self._repository.renew_item_lease(self.item_id, lease_owner=self.owner, lease_seconds=self._seconds, now=batch_item_time(self._repository))
            except Exception:
                self._invalidate()
                logger.exception("Durable batch lease renewal failed (item_id=%s)", self.item_id)
                return False
            now = loop.time()
            if not result["valid"] or not self.valid or now >= expires_at or (self._expiry is not None and now >= self._expiry.when()):
                self._invalidate()
                return False
            if self._expiry is not None:
                self._expiry.cancel()
            self._expiry = loop.call_at(expires_at, self._invalidate)
            return True

    async def _heartbeat(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=max(1.0, self._seconds / 3))
            except TimeoutError:
                if not await self.renew():
                    return

    async def __aenter__(self) -> BatchItemLease:
        if await self.renew():
            self._task = asyncio.create_task(self._heartbeat(), name=f"batch-item-lease-{self.item_id}")
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._expiry is not None:
            self._expiry.cancel()
        self._invalidate()
        if self._task is None:
            return
        cancellation: asyncio.CancelledError | None = None
        # Never leave a renewal writing after this execution releases ownership.
        # Database calls retain their normal connection/statement timeouts.
        while not self._task.done():
            try:
                await asyncio.wait({self._task})
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
        self._task.result()
        if cancellation is not None:
            raise cancellation
