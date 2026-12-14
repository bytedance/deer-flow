"""Render the run lifecycle from parent events and the child's progress file."""

import time
from collections import deque
from pathlib import Path

from ...bundle import ExperimentRecord, TrialRecord, trial_dir
from ...progress import ProgressEvent
from ...spec import ExperimentSpec, TaskSpec
from ...trial import trial_progress
from .experiment import agent_diff, model_info, planned_size, setting
from .formatting import duration, fields, plain, tokens
from .plan import plan_stage
from .progress import Progress
from .run_summary import RunSummary


def trial_stage(phase: str, turn: int, turns: int) -> str:
    if phase == "run":
        return f"Running turn {turn}/{turns}" if turn else "Starting first turn"
    return {"setup": "Starting Gateway", "seed": "Uploading inputs", "collect": "Collecting evidence"}[phase]


class RunView:
    def __init__(self, display: Progress, spec: ExperimentSpec, tasks: list[TaskSpec], out: Path):
        self.display = display
        self.spec = spec
        self.tasks = tasks
        self.summary = RunSummary(spec.name, out, len(tasks) * 2 * spec.trials)
        self.plan: ExperimentRecord | None = None
        self.plan_started = self.trial_started = display.started
        self.trial_seconds = 0.0
        self.recent: deque[str] = deque(maxlen=4)

    def __call__(self, event: ProgressEvent) -> None:
        match event.phase:
            case "planning":
                self.plan_started = time.monotonic()
                self._header()
            case "planned" if event.plan:
                self.plan = event.plan
                self.summary.plan_seconds = round(time.monotonic() - self.plan_started, 3)
                self.display.log(fields([("Plan ready", f"{2 * len(self.plan.tasks)} assemblies in {duration(self.summary.plan_seconds)}"), ("Agent diff", agent_diff(self.plan))]) + "\n")
            case "trial_started":
                self._start(event)
            case "finalizing":
                self.display.show("Sealing evidence")
            case "trial_finished" if event.record:
                self.trial_seconds += time.monotonic() - self.trial_started
                record = event.record
                result = self.summary.add(record, self.plan)
                label = f"{record.task_id}  {record.arm}  rep {record.rep}"
                self.recent.appendleft(f"  {record.arm:<9}  {result}  {record.task_id}  rep {record.rep}")
                done = self.summary.overall.count
                self.display.show(f"[{done}/{self.summary.planned}] {done / self.summary.planned:.0%}  {label}  {result}")
            case _:
                if self.display.enabled:
                    self.display.show(plan_stage(event))

    def result(self, records: list[TrialRecord] | None) -> RunSummary:
        # On interrupt the runner re-raises after sealing the active trial.
        # Otherwise its returned records are authoritative even if an observer failed.
        summary = self.summary
        if records is not None and summary.overall.count != len(records):
            summary = RunSummary(self.spec.name, summary.out, summary.planned, started=len(records), mode=summary.mode, plan_seconds=summary.plan_seconds)
            for record in records:
                summary.add(record, self.plan)
        return summary

    def _header(self) -> None:
        models, self.summary.mode = model_info(self.spec, self.tasks)
        mode = "Scripted (offline)" if self.summary.mode == "scripted" else "LIVE (provider charges may apply)"
        rows = [
            ("Run mode", f"{mode}  |  {models}"),
            ("Setting", setting(self.spec)),
            ("Planned run", planned_size(len(self.tasks), self.spec.trials)),
            ("Output", str(self.summary.out)),
        ]
        self.display.log(f"Agent tasks / Run / {plain(self.spec.name)}\n{fields(rows)}\n")

    def _start(self, event: ProgressEvent) -> None:
        self.trial_started = time.monotonic()
        self.summary.started = event.current
        self.label = f"{event.arm}  rep {event.rep}/{self.spec.trials}  {event.task_id}"
        directory = trial_dir(self.summary.out, event.task_id, event.arm, event.rep)
        stage = "Starting trial"

        def observe() -> str:
            nonlocal stage
            phase, turn = trial_progress(directory)
            if phase:
                stage = trial_stage(phase, turn, event.turns)
            return stage

        if not self.display.tty:
            self.display.log(plain(f"[{event.current}/{event.total}] {self.label}"))
        self.display.watch(observe, self._panel)

    def _panel(self, now: float, width: int, stage: str) -> list[str]:
        stats = self.summary.overall
        done, total = stats.count, self.summary.planned
        elapsed = now - self.trial_started
        eta = "--"
        if done >= 2:
            mean = self.trial_seconds / done
            remaining = mean * (total - done - 1) + max(0, mean - elapsed)
            if remaining > 0:
                eta = duration(remaining) if remaining >= 1 else "<1s"
        ratio = done / total
        size = min(24, max(0, width - 52))
        filled = int(size * ratio)
        bar = f"[{'#' * filled}{'-' * (size - filled)}]  " if size > 4 else ""
        clock = duration(now - self.display.started)
        time_label = f"Elapsed {clock}  ETA {eta}" if width >= 46 else f"{clock} ETA {eta}"
        lines = [
            f"{done}/{total}  {ratio:3.0%}  {bar}{time_label}",
            f"  {stage}  |  Trial {duration(elapsed)}" if width >= 44 else f"  {stage}  {duration(elapsed)}",
            f"  [{self.summary.started}/{total}] {self.label}",
            f"  Tokens {tokens(stats.total_tokens, stats.usage_complete)}  |  {stats.completed} completed  {stats.timeout} timeout  {stats.harness_error} errors",
        ]
        if self.recent:
            lines.extend(["Recent trials", *self.recent])
        return lines
