"""Embedded session wiring for the TUI.

Owns construction of the ``DeerFlowClient`` (with a persistent checkpointer),
thread resolution for ``--continue`` / ``--resume`` (by id **or** title), and the
shared-persistence writer that makes terminal sessions visible in the Web UI (see
``deerflow.tui.persistence``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # avoid importing the heavy client during pure planning
    from deerflow.client import DeerFlowClient

    from .cli import LaunchPlan
    from .persistence import ThreadMetaWriter, _LoopThread


@dataclass
class Session:
    client: DeerFlowClient
    writer: ThreadMetaWriter | None = None
    _loop: _LoopThread | None = None

    def resolve_thread(self, plan: LaunchPlan) -> str | None:
        """Resolve the thread id to run against, honoring --resume / --continue."""
        if plan.thread_id:
            return self.resolve_ref(plan.thread_id)
        if plan.continue_recent:
            threads = self.client.list_threads(limit=1, sort_by="updated_at").get("thread_list", [])
            if threads:
                return threads[0].get("thread_id")
        return None

    def resolve_ref(self, ref: str) -> str:
        """Prefer an existing ID, then the most recently active exact title match, then a valid literal ID."""
        try:
            if self._thread_exists(ref):
                return ref
        except Exception as exc:  # noqa: BLE001 - only a listed ID can confirm a failed direct read
            return self._resolve_recent_ref(ref, id_error=exc)

        find_by_title = getattr(self.client, "find_thread_id_by_title", None)
        if find_by_title is None:
            return self._resolve_recent_ref(ref)
        try:
            thread_id = find_by_title(ref)
        except Exception as exc:  # noqa: BLE001 - a recent match can still confirm the title
            return self._resolve_recent_ref(ref, title_error=exc)
        return thread_id or self._validated_literal_ref(ref)

    def _resolve_recent_ref(self, ref: str, *, id_error: Exception | None = None, title_error: Exception | None = None) -> str:
        try:
            threads = self.recent_threads(limit=100)
        except Exception:  # noqa: BLE001 - resolution is best-effort
            threads = []
        if any(thread.get("thread_id") == ref for thread in threads):
            return self._validated_literal_ref(ref)
        if id_error is not None:
            # The bounded list cannot establish that an unlisted id is absent.
            raise ValueError(f"Could not verify saved thread ID {ref!r}. Please retry.") from id_error
        for thread in threads:
            if (thread.get("title") or "") == ref and thread.get("thread_id"):
                return thread["thread_id"]
        if title_error is not None:
            raise ValueError(f"Could not verify saved thread title {ref!r}. Please retry.") from title_error
        return self._validated_literal_ref(ref)

    def _thread_exists(self, ref: str) -> bool:
        """Whether *ref* is an existing root-namespace thread id.

        Clients with only a listing API use the recent-thread fallback.
        """
        from deerflow.utils.thread_id import validate_thread_id

        try:
            validate_thread_id(ref)
        except ValueError:
            return False
        checker = getattr(self.client, "has_thread", None)
        return bool(checker(ref)) if checker is not None else False

    @staticmethod
    def _validated_literal_ref(ref: str) -> str:
        """Validate a literal ref before it is adopted as a thread id."""
        from deerflow.utils.thread_id import validate_thread_id

        try:
            return validate_thread_id(ref)
        except ValueError as exc:
            raise ValueError(f"Thread reference {ref!r} matches no existing thread and is not a valid thread id (expected 1-64 ASCII letters, digits, hyphens, or underscores).") from exc

    def recent_threads(self, limit: int = 20) -> list[dict]:
        return self.client.list_threads(limit=limit, sort_by="updated_at").get("thread_list", [])

    def list_threads(self, limit: int = 20, *, sort_by: str = "updated_at") -> dict:
        """Return the client's thread listing, newest activity first by default."""
        return self.client.list_threads(limit=limit, sort_by=sort_by)

    def close(self) -> None:
        """Stop the background DB loop and dispose the engine (best-effort)."""
        loop = self._loop
        if loop is None:
            return
        self._loop = None
        try:
            from deerflow.persistence.engine import close_engine

            loop.run(close_engine())
        except Exception:  # noqa: BLE001 - teardown is best-effort
            pass
        loop.close()


def open_session(persistence: bool = True) -> Session:
    """Build an embedded session backed by the configured checkpointer.

    ``persistence`` controls the shared ``threads_meta`` writer (and its background
    DB loop/engine). Headless one-shots never use the writer, so they pass
    ``persistence=False`` to avoid standing up an event loop + connection pool only
    to discard it.
    """
    from deerflow.client import DeerFlowClient
    from deerflow.runtime.checkpointer.provider import get_checkpointer

    checkpointer = get_checkpointer()
    client = DeerFlowClient(checkpointer=checkpointer)
    if not persistence:
        return Session(client=client)

    from .persistence import build_persistence

    loop, writer = build_persistence()
    return Session(client=client, writer=writer, _loop=loop)
