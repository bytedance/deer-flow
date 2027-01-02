"""Shared checkpoint-history traversal for partially asynchronous savers."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from typing import Any


async def recent_checkpoint_history(checkpointer: Any, read_config: dict[str, Any], *, limit: int = 20, before: dict[str, Any] | None = None) -> AsyncIterator[Any]:
    """Yield checkpoints newest-first, degrading to the current tuple when needed.

    ``BaseCheckpointSaver`` exposes asynchronous methods even when a saver only
    implements their synchronous counterparts. Each stage therefore treats
    ``NotImplementedError`` as a capability signal and moves to the next one.
    Synchronous iteration and reads are kept off the event loop. With an
    exclusive ``before`` cursor, a saver without pagination yields no page so
    the caller can look up the exact parent instead.
    """
    if checkpointer is None:
        return

    options: dict[str, Any] = {"limit": limit}
    if before is not None:
        options["before"] = before

    def supports_page(method: Any) -> bool:
        if not callable(method):
            return False
        if before is not None:
            try:
                inspect.signature(method).bind(read_config, **options)
            except (TypeError, ValueError):
                return False
        return True

    async_history = getattr(checkpointer, "alist", None)
    if supports_page(async_history):
        try:
            async for checkpoint_tuple in async_history(read_config, **options):
                yield checkpoint_tuple
            return
        except NotImplementedError:
            pass

    sync_history = getattr(checkpointer, "list", None)
    if supports_page(sync_history):
        try:
            checkpoints = await asyncio.to_thread(lambda: list(sync_history(read_config, **options)))
        except NotImplementedError:
            pass
        else:
            for checkpoint_tuple in checkpoints:
                yield checkpoint_tuple
            return

    # A point read of the head cannot supply a page before a cursor.
    if before is not None:
        return

    async_get_tuple = getattr(checkpointer, "aget_tuple", None)
    if callable(async_get_tuple):
        try:
            checkpoint_tuple = await async_get_tuple(read_config)
        except NotImplementedError:
            pass
        else:
            if checkpoint_tuple is not None:
                yield checkpoint_tuple
            return

    sync_get_tuple = getattr(checkpointer, "get_tuple", None)
    if callable(sync_get_tuple):
        try:
            checkpoint_tuple = await asyncio.to_thread(sync_get_tuple, read_config)
        except NotImplementedError:
            return
        if checkpoint_tuple is not None:
            yield checkpoint_tuple
