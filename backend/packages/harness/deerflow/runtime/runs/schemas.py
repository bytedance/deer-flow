"""Run status, disconnect modes and host-owned evidence provenance."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

# Shared by Gateway admission and RunManager; values remain wire-format strings.
EVIDENCE_ORIGINS = frozenset({"interactive", "scheduled", "extension_evaluation", "unknown"})
GOAL_RUN_HARD_STOP_REASONS = frozenset({"token_capped", "loop_capped"})

# Both takeover paths end the Run as an error and preserve the owner's pending
# cancellation request. Consumers need the reason to distinguish ordinary errors.
ORPHAN_RECOVERY_STOP_REASON = "orphan_recovered"
SCHEDULED_TASK_ORPHAN_RECOVERY_STOP_REASON = "scheduled_task_orphan_recovered"
ORPHAN_RECOVERY_STOP_REASONS = frozenset({ORPHAN_RECOVERY_STOP_REASON, SCHEDULED_TASK_ORPHAN_RECOVERY_STOP_REASON})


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
