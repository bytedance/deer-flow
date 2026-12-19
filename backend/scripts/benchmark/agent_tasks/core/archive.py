"""Versioned execution batches. Only the index is replaced, never a completed stage."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import grade, plan, report, run
from .bundle import EXPERIMENT_FILE, file_sha256, iter_trials, new_execution_id, read_experiment, read_json, write_json, write_text_atomic
from .checks import validate_task
from .config import model_info
from .diagnostics import controlled_reason, validation_detail
from .materials.git import tree
from .materials.harness import HOST_PARTS
from .progress import ProgressCallback, ProgressEvent
from .spec import ROOT, PlanRefused, experiment_file, load_experiment, load_tasks, resolve_experiment, stage_task
from .stages import StageCallback, notify
from .summary import summarize_run

VERSION = "agent-task-archive.v1"
BATCHES = ("smoke", "pilot", "formal")


class Refusal(ValueError):
    """A safe diagnostic with no experiment content or host variables."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _fingerprint(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise Refusal("missing or linked archive member")
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise Refusal("unexpected archive member")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = file_sha256(path)
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _require_same(path: Path, digest: str) -> None:
    if _fingerprint(path) != digest:
        raise Refusal("recorded files changed")


def _load(name: str):
    path = resolve_experiment(name)
    spec = load_experiment(path)
    return experiment_file(path), spec, spec.load_tasks()


def code_drift(frozen: Any, current: Mapping[str, Any]) -> list[str]:
    """The parts of ``plan.execution_code()`` that differ from a frozen value.

    The names are ``code.host.<part>`` for ``harness.HOST_PARTS``,
    ``code.harness`` and ``code.dependencies``. With ``definition`` and
    ``plan.FROZEN_DRIFTS`` they are the closed set a refusal may name.

    A plan event written before the host had parts holds one host string. Its
    gateway and extension-API parts cannot be compared, and the runner code
    that computes the identity has changed since, so it is runner drift.
    """
    frozen = frozen if isinstance(frozen, Mapping) else {}
    old, new = frozen.get("host"), current.get("host")
    drifted = []
    if isinstance(old, Mapping) and isinstance(new, Mapping) and set(old) == set(new) == set(HOST_PARTS):
        drifted += [f"code.host.{part}" for part in HOST_PARTS if old[part] != new[part]]
    elif old != new:
        drifted.append("code.host.runner")
    return drifted + [f"code.{key}" for key in ("harness", "dependencies") if frozen.get(key) != current.get(key)]


def _drift(names: list[str]) -> Refusal:
    return Refusal(f"{', '.join(names)} drift")


def _reason(stage: str, error: Exception) -> str:
    if isinstance(error, Refusal):
        return str(error)
    # A harness failure that a reader must recognize keeps its fixed reason and nothing else of its message.
    if (known := controlled_reason(error)) is not None:
        return f"{stage} failed: {known}"
    # Free text can contain the entire input, including credentials: keep the class only.
    reason = f"{stage} failed ({type(error).__name__})"
    if isinstance(error, ValidationError):
        reason += f": {validation_detail(error)}"
    return reason


def _identifier(value: str) -> str:
    if not re.fullmatch("[a-f0-9]{32}", value):
        raise Refusal("expected an archive version ID")
    return value


def _entries(root: Path, identifier: str) -> list[dict[str, Any]]:
    """The entries of an archive index of this version, read without the writer lock; none for anything else."""
    if not re.fullmatch("[a-f0-9]{32}", identifier):
        return []
    try:
        data = read_json(root / "index.json")
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("entries"), list):
        return []
    return [entry for entry in data["entries"] if isinstance(entry, dict)]


def holds(root: Path, design_id: str) -> bool:
    """Whether the index of ``root`` names this design or a run of it.

    A directory ``runs/<id>`` beside some ``index.json`` is not yet a run of an
    archive: an ordinary output directory can have that shape.
    """
    return any(entry.get("run") == design_id or (entry.get("stage") == "plan" and entry.get("id") == design_id) for entry in _entries(root, design_id))


# What ``versions`` passes on of an index entry: identifiers, a closed set of names and counters.
_VERSION_FIELDS = ("id", "stage", "status", "batch", "run", "grade", "recorded", "completed", "planned", "not_started", "passed", "failed", "unscored", "grader_source", "pairs", "cost_pairs")


def versions(root: Path, run_id: str) -> list[dict[str, Any]]:
    """The run, grade and report events of one archived run, oldest first, read without the writer lock.

    For a reader that must name the versions instead of guessing one. An
    unreadable or unknown index gives an empty list: the caller then names
    no version at all.
    """
    rows = []
    for entry in _entries(root, run_id):
        if entry.get("run") != run_id or entry.get("stage") not in ("run", "grade", "report"):
            continue
        if not re.fullmatch("[a-f0-9]{32}", str(entry.get("id"))):
            continue
        rows.append({key: entry[key] for key in _VERSION_FIELDS if key in entry and isinstance(entry[key], (str, int, type(None)))})
    return rows


class Archive:
    """One append-only stage history per archive, with one writer at a time.

    ``progress`` follows each stage as the ordinary commands follow theirs.
    ``observer`` receives each stage's in-memory result (``stages.StageResult``):
    the frozen plan, the run summary, the grade summary and the report. A run
    hands its result twice: before its first trial, without a summary, and
    after its last, partial or not. Neither callback can change an event or a
    file of the archive.
    """

    def __init__(self, root: Path, *, progress: ProgressCallback | None = None, observer: StageCallback | None = None):
        self.root = root.resolve()
        self.entries: list[dict[str, Any]] = []
        self.progress = progress
        self.observer = observer

    @contextmanager
    def writer(self) -> Iterator[None]:
        if self.root.is_relative_to(ROOT.resolve()):
            raise Refusal("place the archive outside the benchmark")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self.root / ".writer"
        try:
            lock.mkdir()
        except FileExistsError:
            raise Refusal("archive already has a writer") from None
        try:
            index = self.root / "index.json"
            if any(p.is_symlink() for p in self.root.iterdir()):
                raise Refusal("linked archive entry")
            if index.is_file():
                data = read_json(index)
                if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("entries"), list):
                    raise Refusal("unknown archive version")
                self.entries = data["entries"]
                for prior in self.entries:
                    event_dir = self.root / "events" / _identifier(prior["id"])
                    if event_dir.is_symlink() or prior != read_json(event_dir / "event.json"):
                        raise Refusal("archive event disagrees with index")
            elif any(p != lock for p in self.root.iterdir()):
                raise Refusal("nonempty directory without archive index")
            for section in ("designs", "runs", "grades", "reports", "events", "analysis", "conclusions"):
                (self.root / section).mkdir(exist_ok=True)
            self._publish()
            yield
        finally:
            lock.rmdir()

    def _publish(self) -> None:
        selected = {}
        lines = ["# Execution batches", "", "[Additional analysis](analysis/) · [Research conclusions](conclusions/)", ""]
        for event in self.entries:
            run_id = event.get("run")
            if event["stage"] == "report" and event["status"] == "complete":
                selected[run_id] = {"grade": event["grade"], "report": event["id"]}
            lines.append(f"- {event.get('batch') or 'unassigned'} · [{event['stage']}](events/{event['id']}/event.json) · {event['status']} · exit {event['exit']}")
            if event.get("design") and event["stage"] == "plan":
                lines.append(f"  · [Design](designs/{event['design']}/experiment.json)")
            if event.get("recorded"):
                lines.append(f"  · [Evidence](runs/{event['run']}/trials/) · Completed {event['completed']}/{event['planned']} · Unstarted {event['not_started']}")
            if event["stage"] == "grade" and event.get("grade"):
                lines.append(f"  · [Grade](grades/{event['grade']}/grades.jsonl)")
            if event["stage"] == "report" and event["status"] == "complete":
                lines.append(f"  · [Report](reports/{event['id']}/report.md)")
            if event.get("reason"):
                lines.append(f"  · {event['reason']}")
        for name, versions in selected.items():
            row = next(e for e in self.entries if e["id"] == versions["report"])
            execution = next(e for e in self.entries if e["stage"] == "run" and e["id"] == row["run_event"])
            lines.extend(
                [
                    "",
                    f"## {row['batch']} · {name}",
                    "",
                    f"[Design](designs/{name}/experiment.json) · [Staged inputs](designs/{name}/staged/) · [Evidence](runs/{name}/trials/) · [Grade](grades/{row['grade']}/grades.jsonl) · [Report](reports/{row['id']}/report.md)",
                    "",
                    f"Completed {execution['completed']}/{execution['planned']} · Valid pairs {row['pairs']} · Pairs with complete usage {row['cost_pairs']}",
                ]
            )
        write_json(self.root / "index.json", {"version": VERSION, "entries": self.entries, "selected": selected})
        write_text_atomic(self.root / "index.md", "\n".join(lines) + "\n")

    def record(self, stage: str, command: str, action: Callable[[dict], None] | None, *, batch: str | None = None, reason: str = "") -> dict:
        event = {"id": new_execution_id(), "stage": stage, "batch": batch, "command": command, "started": _now(), "exit": 0, "status": "complete"}
        directory = self.root / "events" / event["id"]
        directory.mkdir()
        write_json(directory / "start.json", event | {"status": "started", "exit": None})
        try:
            if action is None:
                event.update(status="skipped", exit=None, reason=reason)
            else:
                action(event)
        except KeyboardInterrupt:
            event.update(status="interrupted", exit=130, reason="interrupted by operator")
        except Exception as error:
            event.update(status="failed", exit=2 if isinstance(error, ValueError) else 1, reason=_reason(stage, error))
        event["ended"] = _now()
        write_text_atomic(directory / "stdout", json.dumps(event, sort_keys=True) + "\n" if action else "")
        write_text_atomic(directory / "stderr", event["reason"] + "\n" if event.get("reason") else "")
        write_json(directory / "event.json", event)
        self.entries.append(event)
        self._publish()
        return event

    def validate(self, event: dict, name: str) -> None:
        _, spec, tasks = _load(name)
        failures = {task.id: len(issues) for task in tasks if (issues := validate_task(task))}
        event.update(experiment=spec.name, invalid_tasks=failures, tasks=len(tasks))
        notify(self.observer, "validate", spec=spec, tasks=tuple(tasks))
        if failures:
            raise Refusal("validation failed for the listed tasks")

    def freeze(self, event: dict, name: str) -> None:
        if event["batch"] not in BATCHES:
            raise Refusal("choose smoke, pilot or formal")
        path, spec, tasks = _load(name)
        design = self.root / "designs" / event["id"]
        code = plan.execution_code()
        source = file_sha256(path)
        plan.plan_experiment(spec, tasks, out=design, progress=self.progress)
        result = read_experiment(design)
        if result is None:
            raise Refusal("plan did not produce an experiment")
        changed = (["definition"] if source != file_sha256(path) else []) + code_drift(code, plan.execution_code())
        if changed:
            raise Refusal(f"{', '.join(changed)} changed during planning")
        result.batch = event["batch"]
        write_json(design / EXPERIMENT_FILE, result)
        event.update(experiment=spec.name, design=event["id"], execution_id=result.execution_id, definition_sha256=source, code=code, sha256=_fingerprint(design), planned=len(tasks) * 2 * spec.trials)
        notify(self.observer, "plan", directory=design, spec=spec, tasks=tuple(tasks), plan=result)

    def _entry(self, stage: str, identifier: str) -> dict:
        _identifier(identifier)
        for row in self.entries:
            if row["id"] == identifier and row["stage"] == stage and row["status"] == "complete":
                return row
        raise Refusal(f"unknown or incomplete {stage} version")

    def execute(self, event: dict, name: str, design: Path, live: bool) -> None:
        frozen = self._entry("plan", design.name)
        if design != self.root / "designs" / design.name:
            raise Refusal("foreign design")
        event.update(batch=frozen["batch"], design=design.name, run=design.name, live=live, planned=frozen["planned"])
        dest = self.root / "runs" / design.name
        if dest.exists() or any(e["stage"] == "run" and e.get("run") == design.name and "execution_id" in e for e in self.entries):
            raise Refusal("this design has already been executed")
        _require_same(design, frozen["sha256"])
        # Compare the hashes before parsing: an edited definition, or code that
        # reads it differently, is drift even when the file no longer loads.
        try:
            path = resolve_experiment(name)
            definition = file_sha256(experiment_file(path))
        except (OSError, ValueError):
            definition = None
        drifted = (["definition"] if definition != frozen["definition_sha256"] else []) + code_drift(frozen.get("code"), plan.execution_code())
        if drifted:
            event["drift"] = drifted
            raise _drift(drifted)
        spec = load_experiment(path)
        try:
            tasks = spec.load_tasks()
        except (OSError, ValueError):
            # A selected task whose file is broken or gone. The error text can quote the file.
            event["drift"] = ["task or evaluator"]
            raise _drift(event["drift"]) from None
        frozen_plan = read_experiment(design)
        if not frozen_plan or frozen_plan.execution_id != frozen["execution_id"] or frozen_plan.batch != frozen["batch"]:
            raise Refusal("execution identity mismatch")
        try:
            plan.check_frozen_plan(design, frozen_plan, spec, tasks, live=live)
        except PlanRefused as error:
            if error.drift not in plan.FROZEN_DRIFTS:
                raise Refusal("frozen plan check failed") from None
            event["drift"] = [error.drift]
            raise _drift([error.drift]) from None
        except ValueError as error:
            if "pass live=True" in str(error):
                raise Refusal("a provider call needs explicit --live") from None
            raise Refusal("frozen plan check failed") from None
        shutil.copytree(design, dest, symlinks=True)
        _require_same(dest, frozen["sha256"])
        event.update(execution_id=frozen_plan.execution_id)
        # The frozen plan was assembled once, when it was frozen: the run starts at ``planned``.
        notify(self.observer, "run", directory=dest, spec=spec, tasks=tuple(tasks), plan=frozen_plan)
        # Resolved before the first trial: a failure here must not replace the error of a trial.
        mode = model_info(spec, tasks)[1]
        started = 0

        def follow(event: ProgressEvent) -> None:
            # A trial that started and left no record is not a trial that never started.
            nonlocal started
            if event.phase == "trial_started":
                started = max(started, event.current)
            if self.progress is not None:
                self.progress(event)

        try:
            run._execute_plan(spec, tasks, out=dest, progress=follow)
        finally:
            records = [trial.record for trial in iter_trials(dest)]
            summary = summarize_run(dest, records, mode=mode)
            summary.started = max(summary.started, min(started, summary.planned))
            event.update(sha256=_fingerprint(dest), completed=summary.overall.completed, recorded=len(records), not_started=summary.not_started, usage_complete=summary.overall.usage_complete)
            if summary.overall.completed != summary.planned:
                event.update(status="partial", exit=1, reason="one or more planned trials did not complete")
            notify(self.observer, "run", directory=dest, spec=spec, tasks=tuple(tasks), plan=frozen_plan, run=summary)

    def _evidence(self, event: dict, directory: Path) -> str:
        key = _identifier(directory.name)
        if directory != self.root / "runs" / key:
            raise Refusal("foreign execution directory")
        row = next((r for r in self.entries if r["stage"] == "run" and r.get("run") == key and r.get("recorded")), None)
        if not row:
            raise Refusal("no recorded trials for this execution")
        event.update(batch=row["batch"], run=key, run_event=row["id"], execution_id=row["execution_id"], evidence_sha256=row["sha256"])
        _require_same(directory, row["sha256"])
        return row["sha256"]

    def score(self, event: dict, directory: Path, tasks_dir: Path | None) -> None:
        digest = self._evidence(event, directory)
        target = self.root / "grades" / event["id"]
        target.mkdir()
        if tasks_dir is not None:
            record = read_experiment(directory)
            for task in load_tasks(list(record.tasks), tasks_dir=tasks_dir):
                if task.probe_path.is_file() and not task.probe_path.resolve().is_relative_to(task.root.resolve()):
                    raise Refusal("linked grader outside task")
                stage_task(task, target / "grader")
            tasks_dir = target / "grader"
        event["grader_code"] = plan._sha256_json(tree(ROOT / "core"))
        _, summary = grade.grade_with_summary(directory, tasks_dir=tasks_dir, destination=target, progress=self.progress)
        _require_same(directory, digest)
        if not summary.found:
            raise Refusal("no trials were graded")
        event.update(grade=event["id"], sha256=_fingerprint(target), passed=summary.passed, failed=summary.failed, unscored=summary.unscored, grader_source=summary.grader_source)
        notify(self.observer, "grade", directory=target, grade=summary)

    def render(self, event: dict, directory: Path, grade_id: str) -> None:
        digest = self._evidence(event, directory)
        graded = self._entry("grade", grade_id)
        if graded["run"] != directory.name or graded["evidence_sha256"] != digest:
            raise Refusal("grade belongs to a different run")
        source = self.root / "grades" / grade_id
        _require_same(source, graded["sha256"])
        target = self.root / "reports" / event["id"]
        target.mkdir()
        event["report_code"] = plan._sha256_json(tree(ROOT / "core"))
        reference = {"run": directory.name, "report": event["id"], "grade": grade_id, "grade_sha256": graded["sha256"], "execution_id": event["execution_id"], "evidence_sha256": digest, "batch": event["batch"]}
        result = report.build_report(directory, grade_dir=source, destination=target, archive_ref=reference, progress=self.progress)
        _require_same(directory, digest)
        _require_same(source, graded["sha256"])
        event.update(grade=grade_id, grade_sha256=graded["sha256"], sha256=_fingerprint(target), pairs=result["paired"]["pairs"], cost_pairs=result["paired"]["cost_pairs"])
        notify(self.observer, "report", directory=target, report=result)
