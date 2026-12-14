"""On-disk and subprocess protocol shared by the parent and child workers."""

from __future__ import annotations

import os
import sys
import threading
from datetime import UTC, datetime

INPUT_FILE = "trial-input.json"
PROGRESS_FILE = "progress.json"
HOME_DIR = "home"

# Set to ``<phase>:raise``, ``<phase>:exit`` or ``<phase>:hang`` to make the
# trial process fail at the start of that phase. Tests use it; the process logs
# every injection before it acts.
FAULT_ENV = "AGENT_TASKS_FAULT"
# Set to ``1`` to count the wall budget from the start of the run phase instead
# of from the parent's start. Tests use it, so that a slow interpreter or
# Gateway start cannot spend a short budget before the run begins; the process
# logs that it is set.
BUDGET_FROM_RUN_ENV = "AGENT_TASKS_BUDGET_FROM_RUN"


def now_utc() -> str:
    return datetime.now(UTC).isoformat()


def module_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "scripts.benchmark.agent_tasks.trial", *args]


def inject_fault(phase: str) -> None:
    fault = os.environ.get(FAULT_ENV, "")
    target, _, action = fault.partition(":")
    if target != phase:
        return
    print(f"agent-tasks: injected fault {fault}", file=sys.stderr, flush=True)
    if action == "exit":
        os._exit(70)
    if action == "hang":
        threading.Event().wait()
    raise RuntimeError(f"injected fault {fault}")
