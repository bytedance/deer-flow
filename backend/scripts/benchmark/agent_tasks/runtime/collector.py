"""Collect observation records inside one trial process.

The trial worker opens one ``ObservationCollector`` for the trial, under the
evidence plan, before the Gateway assembles the agent, and makes it the
process's active collector. An approved observer finds it with ``active()``,
registers once when it is mounted, and hands it facts. The worker closes it
after collecting the Gateway's evidence; ``close`` writes the manifest.

The collector numbers calls itself. ``begin_logical_call`` is called from the
MODEL_LOGICAL boundary, once per decision; ``next_attempt`` from MODEL_PHYSICAL,
once per provider call, so a retry gets the same logical call and the next
attempt. Without a logical boundary every physical call opens a new logical
call, and the entry says so instead of claiming that no call was retried.

Records are appended as they arrive, so a trial process that dies keeps what
it saw. The parent then calls ``salvage_manifest``, which marks every entry
partial with the reason, instead of leaving a directory that reads as
tampered or as a clean zero.

An observer that fails calls ``note_gap``; the entry becomes partial with the
reason. A record for evidence the plan does not observe is refused.
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.evidence.compaction import EVIDENCE as COMPACTION
from ..core.evidence.compaction import CompactionReconciliation, CompactionSources, compaction_sources, event_ownership_problems, reconcile_compactions
from ..core.evidence.manifest import ManifestEntry, ObservationManifest, observations_dir, record_file_name, write_manifest
from ..core.evidence.records import CallIdentity, EventIdentity, ObservationRecord, TrialIdentity, identity_kind
from ..core.evidence.resolve import EvidencePlan, LoadedObserver, check_loaded_observers

NO_LOGICAL_BOUNDARY = "no MODEL_LOGICAL boundary was observed; each physical call was counted as its own logical call"
NOT_CLOSED = "the trial process ended before the collector closed"
NOT_LOADED = "the planned observer was not loaded in this trial"

_ACTIVE: ObservationCollector | None = None
_ACTIVE_LOCK = threading.Lock()


class ObserverPreflightError(RuntimeError):
    """The mounted observers are not the evidence plan's. The trial must not reach a model call."""


@dataclass
class _CallState:
    """One caller's current logical call and the attempts made in it."""

    logical: int = 0
    attempt: int = 0
    # Whether a MODEL_LOGICAL boundary opened the current logical call.
    bounded: bool = False


class ObservationCollector:
    def __init__(self, trial_directory: Path | None, trial: TrialIdentity, plan: EvidencePlan, *, persist: bool = True):
        """``persist=False`` makes a preview collector: observers register and
        ``preflight`` works, nothing is written, and a record is refused, since
        a preview makes no model call. ``trial_directory`` may then be ``None``.
        """
        if persist and trial_directory is None:
            raise ValueError("a collector that writes records needs the trial directory")
        self.persist = persist
        self.trial_directory = Path(trial_directory) if trial_directory is not None else None
        self.trial = trial
        self.plan = plan
        self._lock = threading.Lock()
        self._observed = {entry.evidence: entry for entry in plan.observed()}
        self._planned_observers = {item["name"]: item for item in plan.observers}
        self._registrations: dict[str, list[tuple[dict[str, Any], int]]] = {}
        self._counts: dict[str, int] = dict.fromkeys(self._observed, 0)
        self._gaps: dict[str, list[str]] = {}
        self._calls: dict[str, _CallState] = {}
        self._run_ids: list[str] = []
        self._closed = False
        if self._observed and self.trial_directory is not None and persist:
            observations_dir(self.trial_directory).mkdir(parents=True, exist_ok=True)

    # -- observer side ---------------------------------------------------

    def register(self, identity: Mapping[str, Any], *, mounts: int = 1) -> None:
        """An observer calls this once per assembly that mounts it.

        ``mounts`` is how often it sits in that assembly. The worker can report
        it from the assembly descriptor; more than one is never hidden.
        """
        with self._lock:
            self._registrations.setdefault(str(identity.get("name")), []).append((dict(identity), mounts))

    def begin_logical_call(self, caller: str) -> int:
        with self._lock:
            state = self._calls.setdefault(caller, _CallState())
            state.logical += 1
            state.attempt = 0
            state.bounded = True
            return state.logical

    def next_attempt(self, caller: str) -> tuple[int, int, bool]:
        """``(logical_call, attempt, boundary_seen)`` for the next physical call of ``caller``."""
        with self._lock:
            state = self._calls.setdefault(caller, _CallState())
            if not state.bounded:
                state.logical += 1
                state.attempt = 0
            state.attempt += 1
            return state.logical, state.attempt, state.bounded

    def preflight(self) -> list[str]:
        """Why the observers mounted so far are not the plan's, or ``[]``.

        Call it after the lead agent is assembled and before its first model
        call: the worker's assembly capture (``runtime/assembly.py``) is that
        point, since the middleware chain, and with it every observer's
        registration, is built before the assembly descriptor. A multi-turn
        trial assembles once per run; call it after each assembly.
        """
        with self._lock:
            return check_loaded_observers(self.plan, self._loaded())

    def require_planned_observers(self) -> None:
        """``ObserverPreflightError`` unless ``preflight`` is clean. Raise it to stop the run before any model call."""
        reasons = self.preflight()
        if reasons:
            raise ObserverPreflightError("; ".join(reasons))

    def note_run(self, run_id: str) -> None:
        """The worker calls this when it starts a run, so records can be placed in turns."""
        with self._lock:
            if run_id not in self._run_ids:
                self._run_ids.append(run_id)

    def record(self, evidence: str, provider: str, call: CallIdentity, facts: Mapping[str, Any]) -> ObservationRecord:
        return self._append(evidence, provider, facts, call=call)

    def record_event(self, evidence: str, provider: str, event: EventIdentity, facts: Mapping[str, Any]) -> ObservationRecord:
        return self._append(evidence, provider, facts, event=event)

    def _append(self, evidence: str, provider: str, facts: Mapping[str, Any], *, call: CallIdentity | None = None, event: EventIdentity | None = None) -> ObservationRecord:
        with self._lock:
            if self._closed:
                if event is not None:
                    print("agent-tasks: late event refused after the collector closed", file=sys.stderr, flush=True)
                raise RuntimeError("the collector is closed")
            if not self.persist:
                raise RuntimeError("a preview collector records nothing; a preview makes no model call")
            planned = self._observed.get(evidence)
            if planned is None:
                raise ValueError(f"{evidence} is not observed in this trial's evidence plan")
            if planned.provider != provider:
                raise ValueError(f"{evidence} is planned from {planned.provider}, not {provider}")
            if call is not None and call.turn is None and call.run_id in self._run_ids:
                call = call.model_copy(update={"turn": self._run_ids.index(call.run_id) + 1})
            if event is not None and event.caller not in planned.scope:
                raise ValueError("the event caller is outside the planned scope")
            record = ObservationRecord(evidence=evidence, provider=provider, seq=self._counts[evidence] + 1, trial=self.trial, call=call, event=event, facts=dict(facts))
            path = observations_dir(self.trial_directory) / record_file_name(evidence)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record.model_dump(mode="json"), ensure_ascii=False) + "\n")
            self._counts[evidence] = record.seq
            return record

    def note_gap(self, evidence: str, reason: str) -> None:
        with self._lock:
            if evidence in self._observed:
                reasons = self._gaps.setdefault(evidence, [])
                if reason not in reasons:
                    reasons.append(reason)

    # -- worker side -----------------------------------------------------

    def close(self, run_ids: list[str] | None = None, *, thread_id: str | None = None, gateway_exited: bool = False, sources: CompactionSources | None = None) -> ObservationManifest | None:
        """Fill in turns, write the manifest and return it. ``None`` when the plan observes nothing."""
        with self._lock:
            if self._closed:
                raise RuntimeError("the collector is already closed")
            self._closed = True
            if not self._observed or not self.persist:
                return None
            order = list(run_ids) if run_ids is not None else list(self._run_ids)
            reconciliation = None
            for evidence in self._observed:
                records = self._fill_turns(evidence, order)
                if evidence == COMPACTION:
                    reconciliation = reconcile_compactions(records, sources or compaction_sources(None, None))
                    gaps = self._gaps.setdefault(evidence, [])
                    if not gateway_exited:
                        gaps.append("the collector closed before the Gateway shut down")
                    if not thread_id or not order:
                        gaps.append("the trial has no confirmed thread and run order")
                    gaps.extend(event_ownership_problems(records, run_ids=order, thread_id=thread_id))
                    gaps.extend(reconciliation.unconfirmed)
            manifest = _manifest(self.trial_directory, self.trial, self.plan, self._loaded(), self._counts, self._gaps, order, reason_if_absent=NOT_LOADED, reconciliation=reconciliation)
        write_manifest(self.trial_directory, manifest)
        return manifest

    def loaded(self) -> tuple[LoadedObserver, ...]:
        """A snapshot of the registrations so far, one entry per distinct identity."""
        with self._lock:
            return self._loaded()

    def _loaded(self) -> tuple[LoadedObserver, ...]:
        loaded = []
        for _, registrations in sorted(self._registrations.items()):
            # One entry per distinct identity, so a mount with another identity is visible on its own.
            by_identity: dict[str, list[tuple[dict[str, Any], int]]] = {}
            for identity, mounts in registrations:
                by_identity.setdefault(json.dumps(identity, sort_keys=True, default=str), []).append((identity, mounts))
            for items in by_identity.values():
                loaded.append(LoadedObserver(identity=items[0][0], assemblies=len(items), max_mounts=max(mounts for _, mounts in items)))
        return tuple(loaded)

    def _fill_turns(self, evidence: str, order: list[str]) -> list[ObservationRecord]:
        path = observations_dir(self.trial_directory) / record_file_name(evidence)
        if not path.is_file():
            return []
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        changed = False
        kind = identity_kind(evidence)
        for line in lines:
            identity = line[kind]
            if identity.get("turn") is None and identity.get("run_id") in order:
                identity["turn"] = order.index(identity["run_id"]) + 1
                changed = True
        if changed:
            path.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8", newline="\n")
        return [ObservationRecord.model_validate(line) for line in lines] if kind == "event" else []


def _manifest(
    trial_directory: Path,
    trial: TrialIdentity,
    plan: EvidencePlan,
    loaded: tuple[LoadedObserver, ...],
    counts: Mapping[str, int],
    gaps: Mapping[str, list[str]],
    run_ids: list[str],
    *,
    reason_if_absent: str,
    forced_gap: str | None = None,
    reconciliation: CompactionReconciliation | None = None,
) -> ObservationManifest:
    registered = {str(item.identity.get("name")) for item in loaded}
    entries = []
    for planned in plan.observed():
        path = observations_dir(trial_directory) / record_file_name(planned.evidence)
        reasons = list(gaps.get(planned.evidence, []))
        check = reconciliation if planned.evidence == COMPACTION else None
        expected, basis = (check.expected, check.basis) if check else (None, ())
        if forced_gap:
            reasons.insert(0, forced_gap)
        if planned.provider not in registered:
            reasons.insert(0, reason_if_absent)
        if planned.provider not in registered and not counts.get(planned.evidence):
            entries.append(ManifestEntry(evidence=planned.evidence, provider=str(planned.provider), status="missing", reason="; ".join(reasons), records=0, expected=expected, basis=basis))
            path.unlink(missing_ok=True)
            continue
        if not path.is_file():
            path.write_text("", encoding="utf-8", newline="\n")
        content = path.read_bytes()
        entries.append(
            ManifestEntry(
                evidence=planned.evidence,
                provider=str(planned.provider),
                status="partial" if reasons else "complete",
                reason="; ".join(reasons),
                records=counts.get(planned.evidence, 0),
                file=path.name,
                sha256=hashlib.sha256(content).hexdigest(),
                bytes=len(content),
                expected=expected,
                basis=basis,
            )
        )
    return ObservationManifest(trial=trial, evidence_plan_sha256=plan.digest, observers=loaded, entries=tuple(entries), run_ids=tuple(run_ids))


def salvage_manifest(trial_directory: Path, trial: TrialIdentity, plan: EvidencePlan, loaded: tuple[LoadedObserver, ...] = (), *, run_ids: tuple[str, ...] | None = None) -> ObservationManifest | None:
    """Write a manifest for a trial whose process died before ``close``.

    The parent calls it when ``observations/`` has no manifest. Records that
    parse and name this trial are kept and counted; every entry is partial or
    missing with ``NOT_CLOSED``. The observer set is what the parent knows,
    usually nothing, so a missing registration shows as a verification
    failure, never as a clean run.
    """
    if not plan.observed():
        return None
    counts: dict[str, int] = {}
    for planned in plan.observed():
        path = observations_dir(trial_directory) / record_file_name(planned.evidence)
        kept = []
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    record = ObservationRecord.model_validate(json.loads(line))
                except ValueError:
                    break
                if record.trial != trial or record.seq != len(kept) + 1:
                    break
                kept.append(line)
            path.write_text("".join(line + "\n" for line in kept), encoding="utf-8", newline="\n")
        counts[planned.evidence] = len(kept)
    observations_dir(trial_directory).mkdir(parents=True, exist_ok=True)
    manifest = _manifest(trial_directory, trial, plan, loaded, counts, {}, list(run_ids or ()), reason_if_absent=NOT_CLOSED, forced_gap=NOT_CLOSED if loaded else None)
    write_manifest(trial_directory, manifest)
    return manifest


@contextmanager
def activate(collector: ObservationCollector) -> Iterator[ObservationCollector]:
    """Make ``collector`` the process's active collector for the duration of the trial."""
    global _ACTIVE
    with _ACTIVE_LOCK:
        if _ACTIVE is not None:
            raise RuntimeError("a trial process has one active collector")
        _ACTIVE = collector
    try:
        yield collector
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE = None


def active() -> ObservationCollector | None:
    return _ACTIVE
