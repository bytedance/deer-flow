"""Adapter for route tests that fake run admission."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any


def reporting_reuse(fake_start_run: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Wrap a record-returning fake ``start_run`` as ``start_run_reporting_reuse``.

    The fake marks a replayed admission on ``record.idempotency_reused``, as
    ``RunManager.create_or_reject`` does. The wrapper reads that flag once,
    when the fake returns, which is when the real function decides it.
    """
    from app.gateway.services import RunStart

    async def start(*args, **kwargs) -> RunStart:
        record = await fake_start_run(*args, **kwargs)
        reused = bool(getattr(record, "idempotency_reused", False))
        return RunStart(record, created=not reused, reused=reused)

    return start
