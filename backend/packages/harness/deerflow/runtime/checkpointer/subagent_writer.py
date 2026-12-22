"""One native execution's admission, drain and checkpoint completion evidence."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncGenerator, Callable, Collection, Coroutine, Iterator, Sequence
from concurrent.futures import Future
from contextlib import aclosing
from dataclasses import replace
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple

from deerflow.runtime.checkpointer.subagent_closure import ClosureError, ClosureRecord, RegistrationRolledBack, SubagentClosureStore, WriterIdentity
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)


class CheckpointWriter:
    """Shared by all saver clones for one execution on the peer loop.

    An unversioned or direct execution uses the same connection serialization
    and cleanup, but has no authority to register or close a history.
    """

    def __init__(self, store: SubagentClosureStore, expected: WriterIdentity | None) -> None:
        self.loop = asyncio.get_running_loop()
        self.store = store
        self._expected = expected
        self._owner: WriterIdentity | None = None
        self._registration: asyncio.Task[None] | None = None
        self._pending: set[asyncio.Task] = set()
        self._submission_lock = threading.Lock()
        self._submitted: set[Future[Any]] = set()
        self._sealed = False
        self._finished = False
        self._failure: str | None = None
        self._acknowledged = 0
        self._has_checkpoint = False

    def wrap(self, saver: BaseCheckpointSaver) -> BaseCheckpointSaver:
        return _ExecutionSaver(saver, self)

    def _bind(self, config: RunnableConfig) -> None:
        if self._expected is None:
            return
        actual = config.get("configurable", {})
        ns = actual.get("checkpoint_ns")
        prefix = self._expected.checkpoint_ns
        if actual.get("thread_id") != self._expected.thread_id or not isinstance(ns, str) or not (ns == prefix or ns.startswith(prefix + "|")):
            raise ClosureError("Write outside the delegated checkpoint namespace")
        if self._owner is not None and self._owner.checkpoint_ns == ns:
            return
        owner = replace(self._expected, checkpoint_ns=ns)
        owner.validate()
        if self._owner is not None:
            # The first registration proves nothing about a second address.
            # Reject it before the saver can replace another history's rows.
            self._failure = "multiple_namespaces"
            raise ClosureError("Subagent checkpoint writer already bound to another namespace")
        self._owner = owner
        self._registration = self.loop.create_task(self._register(owner))

    async def _register(self, owner: WriterIdentity) -> None:
        try:
            await self.store.register(owner)
        except RegistrationRolledBack:
            # All concurrent first writes share this one decision. Never retry
            # registration after untracked history may have been written.
            self._failure = "registration_rolled_back"

    async def admit[T](
        self,
        config: RunnableConfig,
        operation: Callable[[RunnableConfig, tuple], Coroutine[Any, Any, T]],
        *,
        writes: Sequence[tuple[str, Any]] | None = None,
    ) -> T:
        """Bind the exact address and retain the real operation before yielding."""
        if asyncio.get_running_loop() is not self.loop:
            raise ClosureError("Checkpoint writer called on the wrong loop")
        if self._sealed:
            raise ClosureError("Subagent checkpoint writer is sealed")
        try:
            # Freeze the physical coordinates and input count together. Even
            # malformed calls that fail during preparation invalidate closure.
            bound: RunnableConfig = {**config, "configurable": dict(config["configurable"])}
            batch = tuple(writes) if writes is not None else ()
            items = len(batch) if writes is not None else 1
            if items:
                self._bind(bound)

            async def write() -> T:
                if self._registration is not None:
                    await self._registration
                async with self.store.write_unit():
                    result = await operation(bound, batch)
                self._acknowledged += items
                self._has_checkpoint |= writes is None
                return result

            task = self.loop.create_task(write())
            self._pending.add(task)
            task.add_done_callback(self._settled)
            return await asyncio.shield(task)
        except BaseException:
            # A cancelled waiter is not a cancelled SQLite operation.
            self._failure = self._failure or "write_interrupted"
            raise

    def _settled(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        # Retrieve exceptions even when cancellation detached the caller.
        if task.cancelled() or task.exception() is not None:
            self._failure = self._failure or "write_failed"

    def producer_finished(self) -> None:
        if not self._sealed:
            self._finished = True

    def run_sync[T](self, call: Callable[[], Coroutine[Any, Any, T]]) -> T:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is self.loop:
            raise asyncio.InvalidStateError("Use async checkpoint operations on the owner loop")
        # is_running() is still true in the final turn after loop.stop().
        # Order dispatch with seal, including calls queued before admit runs.
        with self._submission_lock:
            if self._sealed:
                raise ClosureError("Subagent checkpoint writer is sealed")
            if not self.loop.is_running():
                raise ClosureError("Subagent checkpoint owner loop stopped")
            coroutine = call()
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
            except BaseException:
                coroutine.close()
                raise
            self._submitted.add(future)
        try:
            return future.result()
        finally:
            with self._submission_lock:
                self._submitted.discard(future)

    def seal(self) -> None:
        with self._submission_lock:
            self._sealed = True

    async def drain_and_close(self) -> ClosureRecord | None:
        """Finish all admitted work before the caller may relinquish the runtime."""
        if not self._sealed:
            raise ClosureError("Seal the checkpoint writer before draining")
        return await await_drained(self._drain_and_close())

    async def _drain_and_close(self) -> ClosureRecord | None:
        started = time.monotonic()
        with self._submission_lock:
            submitted = tuple(self._submitted)
        if submitted:
            await asyncio.gather(*(asyncio.wrap_future(future) for future in submitted), return_exceptions=True)
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        if self._owner is None:
            return None
        drained = time.monotonic()
        if self._failure or not self._finished or not self._has_checkpoint:
            reason = self._failure or ("producer_incomplete" if not self._finished else "no_checkpoint")
            logger.info("Subagent checkpoint closure unverified execution=%s reason=%s", self._owner.execution_id, reason)
            return None
        record = await self.store.close_writer(self._owner, expected_revision=self._acknowledged)
        logger.debug(
            "Subagent checkpoint closed execution=%s revision=%d drain_ms=%.2f commit_ms=%.2f",
            self._owner.execution_id,
            self._acknowledged,
            (drained - started) * 1000,
            (time.monotonic() - drained) * 1000,
        )
        return record


class _ExecutionSaver(BaseCheckpointSaver):
    """Keep delta reads on the configured saver and mediate both write paths."""

    def __init__(self, saver: BaseCheckpointSaver, writer: CheckpointWriter) -> None:
        super().__init__(serde=saver.serde)
        self._saver = saver
        self._writer = writer

    def with_allowlist(self, extra_allowlist: Collection[tuple[str, ...]]) -> BaseCheckpointSaver:
        return self._writer.wrap(self._saver.with_allowlist(extra_allowlist))

    async def aput(self, config: RunnableConfig, checkpoint: dict, metadata: dict, new_versions: dict) -> RunnableConfig:
        return await self._writer.admit(config, lambda bound, _: self._saver.aput(bound, checkpoint, metadata, new_versions))

    async def aput_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = "") -> None:
        await self._writer.admit(config, lambda bound, batch: self._saver.aput_writes(bound, batch, task_id, task_path), writes=writes)

    def put(self, config: RunnableConfig, checkpoint: dict, metadata: dict, new_versions: dict) -> RunnableConfig:
        return self._writer.run_sync(lambda: self.aput(config, checkpoint, metadata, new_versions))

    def put_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = "") -> None:
        self._writer.run_sync(lambda: self.aput_writes(config, writes, task_id, task_path))

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return self._writer.run_sync(lambda: self.aget_tuple(config))

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        async with self._writer.store.connection_unit():
            return await self._saver.aget_tuple(config)

    def list(self, config: RunnableConfig | None, *, filter=None, before=None, limit=None) -> Iterator[CheckpointTuple]:
        # Finish the cursor on the owner loop. A synchronous caller may stop
        # iterating after seal, when it can no longer submit aclose().
        async def collect():
            return [row async for row in self.alist(config, filter=filter, before=before, limit=limit)]

        yield from self._writer.run_sync(collect)

    async def alist(self, config: RunnableConfig | None, *, filter=None, before=None, limit=None) -> AsyncGenerator[CheckpointTuple, None]:
        async with self._writer.store.connection_unit():
            async with aclosing(self._saver.alist(config, filter=filter, before=before, limit=limit)) as rows:
                async for row in rows:
                    yield row

    def get_next_version(self, current, channel):
        return self._saver.get_next_version(current, channel)

    def get_delta_channel_history(self, *, config: RunnableConfig, channels: Sequence[str]):
        return self._writer.run_sync(lambda: self.aget_delta_channel_history(config=config, channels=channels))

    async def aget_delta_channel_history(self, *, config: RunnableConfig, channels: Sequence[str]):
        async with self._writer.store.connection_unit():
            return await self._saver.aget_delta_channel_history(config=config, channels=channels)
