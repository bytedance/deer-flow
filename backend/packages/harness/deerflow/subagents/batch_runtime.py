"""Process-local bridge from harness tools to the Gateway batch service."""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NotRequired, Protocol, TypedDict

from deerflow.runtime.user_context import DEFAULT_USER_ID

if TYPE_CHECKING:
    from deerflow.subagents.batch_manifest import BatchTaskManifest
    
# The completion hook and SQL recovery handle rollback and hard stops separately.
BATCH_CANCEL_RUN_STATUSES = ("interrupted", "timeout")
BATCH_IGNORED_STOP_REASON = "goal_wakeup_superseded"

BATCH_CONTINUATION_NAMESPACE = "native-subagent-batches"
BATCH_SUBMISSION_KEY_PREFIX = "batch-v1:"
BATCH_SUBMISSION_DIGEST_KEY = "_submission_digest"
MAX_BATCH_EXPANSION_CHARS = 10_000_000
MAX_BATCH_ITEM_PROMPT_CHARS = 100_000


def batch_execution_owner(user_id: str, spec: dict[str, Any]) -> str | None:
    """Legacy batches only recorded the storage owner, including named 'default'."""
    anonymous = spec.get("anonymous", False)
    if not isinstance(anonymous, bool) or (anonymous and (user_id != DEFAULT_USER_ID or "mcp_agent_auth" in spec)):
        raise ValueError("Invalid batch execution identity")
    return None if anonymous else user_id


def batch_continuation_key(batch_id: str) -> str:
    return "native-batch-followup:" + batch_id


class BatchItemInput(TypedDict):
    key: str
    prompt: str
    acceptance_criteria: NotRequired[list[str] | None]
    depends_on: NotRequired[list[str]]


@dataclass(frozen=True)
class BatchManifestSubmission:
    descriptor: BatchTaskManifest
    read: Callable[[], Awaitable[bytes]]


@dataclass(frozen=True)
class BatchSubmitRequest:
    user_id: str
    thread_id: str
    run_id: str | None
    tool_call_id: str
    submission_key: str
    title: str
    subagent_type: str
    items: list[BatchItemInput]
    max_live_items: int | None
    max_running_items: int | None
    execution_spec: dict[str, Any]
    continuation: str | None = None
    continuation_authority: Any = None
    continuation_context: dict[str, Any] | None = None
    manifest: BatchManifestSubmission | None = None


class SubagentBatchSubmitter(Protocol):
    """Durable batch backend used by the batch tools.

    Optional attributes: ``accepts_continuation_authority`` (bool),
    ``max_items_per_batch`` (int) and ``has_submission`` (async, keyword
    arguments ``user_id``, ``thread_id``, ``submission_key``). With the limit,
    ``batch_task`` rejects an ``item_template`` whose count exceeds it before
    building any item, unless ``has_submission`` reports that the same model
    call already created a batch: that replay is built and submitted, so the
    digest check returns the original batch or a conflict.

    Set ``accepts_manifest = True`` to accept a manifest descriptor and a
    call-local reader. Match replays before invoking the reader; persist only
    the resulting items and the submission digest.
    """

    async def submit(self, request: BatchSubmitRequest) -> dict[str, Any]: ...

    async def get_batch(self, *, batch_id: str, user_id: str) -> dict[str, Any] | None: ...

    async def read_batch_item(self, *, batch_id: str, user_id: str, thread_id: str, position: int) -> dict[str, Any] | None: ...

    async def cancel_batch(self, *, batch_id: str, user_id: str) -> dict[str, Any] | None: ...


_submitter: SubagentBatchSubmitter | None = None
_lock = threading.Lock()


def set_subagent_batch_submitter(submitter: SubagentBatchSubmitter | None) -> None:
    global _submitter
    with _lock:
        _submitter = submitter


def get_subagent_batch_submitter() -> SubagentBatchSubmitter | None:
    with _lock:
        return _submitter


def is_subagent_batch_runtime_available() -> bool:
    return get_subagent_batch_submitter() is not None
