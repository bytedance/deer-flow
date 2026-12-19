"""Run status, disconnect modes and host-owned evidence provenance."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

# Shared by Gateway admission and RunManager; values remain wire-format strings.
EVIDENCE_ORIGINS = frozenset({"interactive", "scheduled", "extension_evaluation", "unknown"})
GOAL_RUN_HARD_STOP_REASONS = frozenset({"token_capped", "loop_capped"})

# Severity tiers for guard ``stop_reason`` stamps on ``runtime.context``.
# Higher tiers outrank lower tiers; within the same tier, the first recorded
# reason is preserved.
_STOP_REASON_PRIORITY: dict[str, int] = {
    "subagent_limit_capped": 1,
    "safety_capped": 2,
    "model_length_capped": 2,
    "model_stream_interrupted": 2,
    "token_capped": 3,
    "loop_capped": 3,
}


def stop_reason_priority(reason: str | None) -> int:
    """Return the severity tier of a guard ``stop_reason`` (higher wins)."""
    if not isinstance(reason, str) or not reason:
        return 0
    return _STOP_REASON_PRIORITY.get(reason, 1)


def should_stamp_stop_reason(ctx: object, candidate: str) -> bool:
    """Return whether *candidate* should replace ``ctx['stop_reason']``.

    Run-level hard stops (``token_capped``, ``loop_capped``) outrank
    per-response provider stops (``safety_capped``, ``model_length_capped``,
    ``model_stream_interrupted``), which outrank non-terminal caps
    (``subagent_limit_capped``). Unrecognized nonempty reasons share the lowest
    tier, so they can fill an empty slot and can be replaced by a higher-tier
    reason. Equal-tier reasons preserve the first write.
    """
    if not isinstance(ctx, dict):
        return False
    existing = ctx.get("stop_reason")
    if existing is None:
        return True
    return stop_reason_priority(candidate) > stop_reason_priority(existing)


class ThreadOperationKind(StrEnum):
    """Kind of operation holding exclusive admission for a thread."""

    run = "run"
    checkpoint_write = "checkpoint_write"
    artifact_write = "artifact_write"
    artifact_archive = "artifact_archive"
    branch = "branch"
    delete = "delete"


class RunStatus(StrEnum):
    """Lifecycle status of a single run."""

    pending = "pending"
    running = "running"
    success = "success"
    waiting_for_input = "waiting_for_input"
    error = "error"
    timeout = "timeout"
    interrupted = "interrupted"


# Server-written run metadata, bound to the issuing run (also rejects old,
# untrusted metadata). Never duplicate question content into the list index.
PENDING_INPUT_RUN = "deerflow_pending_input_run"
ThreadExecutionStatus = Literal["queued", "running", "completed", "failed", "waiting", "stopped"]


@dataclass(frozen=True)
class LatestRunStatus:
    status: str
    stop_reason: str | None
    has_input_request: bool
    execution_created_at: str | None
    run_id: str | None = None

    def execution_status(self) -> ThreadExecutionStatus | None:
        match self.status:
            case "pending":
                return "queued"
            case "running":
                return "running"
            case "waiting_for_input":
                return "waiting"
            case "error" | "timeout":
                return "failed"
            case "interrupted":
                return "stopped"
            case "success":
                if self.has_input_request:
                    return "waiting"
                if self.stop_reason == "model_stream_interrupted":
                    return "failed"
                return "stopped" if self.stop_reason else "completed"
            case _:
                return None


class DisconnectMode(StrEnum):
    """Behaviour when the SSE consumer disconnects."""

    cancel = "cancel"
    continue_ = "continue"
