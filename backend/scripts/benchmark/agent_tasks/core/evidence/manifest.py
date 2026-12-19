"""The observation manifest of one trial, and its verification.

    trials/<task>/<arm>/<rep>/observations/
      manifest.json             ObservationManifest
      <evidence>.jsonl          ObservationRecord, one per line, ascending seq

The trial worker's collector writes the records and the manifest. The parent
redacts the trial directory, then calls ``restamp_manifest`` so the file
digests describe the redacted files, then seals the trial with the manifest
among the sealed files. ``verify_manifest`` checks every member against the
manifest and the manifest against the trial and the evidence plan, so a seal
that covers the manifest covers the records.

A manifest entry tells "observed, and nothing happened" from "not observed":
``complete`` with zero records means the observer was mounted and saw no call;
``missing`` means it could not observe, with the reason. A reader must not
turn either into a zero or a false.

A trial of a plan that observes nothing has no ``observations/`` directory, as
every trial before this contract did.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .compaction import EVIDENCE as COMPACTION_EVIDENCE
from .compaction import compaction_sources, event_ownership_problems, reconcile_compactions
from .records import ObservationRecord, TrialIdentity, identity_kind
from .resolve import EvidencePlan, LoadedObserver, check_loaded_observers

OBSERVATIONS_DIR = "observations"
MANIFEST_FILE = "manifest.json"
# The path a seal lists, relative to the trial directory.
MANIFEST_PATH = f"{OBSERVATIONS_DIR}/{MANIFEST_FILE}"
MANIFEST_VERSION = "observation-manifest.v1"
# The native files that event evidence is reconciled with. They are
# ``bundle.EVENTS_FILE`` and ``bundle.STATE_FILE``, named again here because
# the bundle imports this package; a test keeps the names in step.
EVENTS_FILE = "events.jsonl"
STATE_FILE = "state.json"

EntryStatus = Literal["complete", "partial", "missing"]


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence: str
    provider: str
    status: EntryStatus
    # Why the entry is partial or missing. Empty when complete.
    reason: str = ""
    records: int = Field(ge=0)
    # ``<evidence>.jsonl``, or ``None`` when no record file was written.
    file: str | None = None
    sha256: str | None = None
    bytes: int | None = Field(default=None, ge=0)
    # Event evidence only, and left out of the dump otherwise. ``expected`` is
    # the record count that sources apart from the observer establish, and
    # ``basis`` names those sources. Both are the collector's claim: offline
    # verification derives them again from the sealed files.
    expected: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    basis: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class ObservationManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    manifest_version: Literal["observation-manifest.v1"] = MANIFEST_VERSION
    trial: TrialIdentity
    evidence_plan_sha256: str
    observers: tuple[LoadedObserver, ...]
    entries: tuple[ManifestEntry, ...]
    # Run ids in turn order, as the collector knew them when it closed.
    run_ids: tuple[str, ...] = ()


def observations_dir(trial_directory: Path) -> Path:
    return Path(trial_directory) / OBSERVATIONS_DIR


def record_file_name(evidence: str) -> str:
    return f"{evidence}.jsonl"


def _sha256(path: Path) -> tuple[str, int]:
    content = path.read_bytes()
    return hashlib.sha256(content).hexdigest(), len(content)


def write_manifest(trial_directory: Path, manifest: ObservationManifest) -> None:
    """Write ``manifest.json`` whole and rename it into place."""
    path = observations_dir(trial_directory) / MANIFEST_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}.partial")
    try:
        partial.write_text(json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def read_manifest(trial_directory: Path) -> ObservationManifest:
    path = observations_dir(trial_directory) / MANIFEST_FILE
    return ObservationManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))


def restamp_manifest(trial_directory: Path) -> list[str]:
    """Recompute each member's digest after redaction. Returns the members it changed.

    The parent calls it after ``redact_tree`` and before ``seal_trial``. It
    changes only ``sha256`` and ``bytes``; counts and statuses stay what the
    collector wrote. A member that redaction changed should also be listed in
    the trial's ``redacted_files``.
    """
    manifest = read_manifest(trial_directory)
    changed = []
    entries = []
    for entry in manifest.entries:
        if entry.file is None:
            entries.append(entry)
            continue
        digest, size = _sha256(observations_dir(trial_directory) / entry.file)
        if (digest, size) != (entry.sha256, entry.bytes):
            changed.append(f"{OBSERVATIONS_DIR}/{entry.file}")
        entries.append(entry.model_copy(update={"sha256": digest, "bytes": size}))
    if changed:
        write_manifest(trial_directory, manifest.model_copy(update={"entries": tuple(entries)}))
    return changed


def _is_plain_name(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and name not in (".", "..") and not name.startswith(".")


def verify_manifest(trial_directory: Path, trial: TrialIdentity, plan: EvidencePlan, *, run_ids: tuple[str, ...] | None = None, thread_id: str | None = None) -> str | None:
    """Why the trial's observations are not what its collector recorded under ``plan``, or ``None``.

    ``trial`` comes from the trial's place in the output directory and the
    execution plan, never from a record. The check refuses a manifest of
    another trial or another evidence plan, a member that is missing, added,
    replaced, linked or named outside the directory, a record that names
    another trial, evidence or provider, a count that does not match, and an
    observer set that is not the plan's.

    A record of a host event is also bound to the trial by the host's ids:
    its run must be one of ``run_ids`` (the manifest's own run order when the
    caller has none), its thread ``thread_id`` and its host task the lead run.
    That holds for a partial entry too; the turn is required only when the
    entry is complete. A complete event entry is derived again from the sealed
    run events and conversation state, so it cannot claim a count, a basis or a
    completeness that the trial's own files do not support. A partial or
    missing entry is believed as such.
    """
    directory = observations_dir(trial_directory)
    observed = {entry.evidence: entry for entry in plan.observed()}
    if not observed:
        if directory.exists() or directory.is_symlink():
            return f"{OBSERVATIONS_DIR}/ exists and the evidence plan observes nothing"
        return None
    if directory.is_symlink() or not directory.is_dir():
        return f"{OBSERVATIONS_DIR}/ is missing and the evidence plan observes {', '.join(sorted(observed))}"
    manifest_path = directory / MANIFEST_FILE
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return f"{MANIFEST_PATH} is missing"
    try:
        manifest = read_manifest(trial_directory)
    except (OSError, ValueError, ValidationError):
        return f"{MANIFEST_PATH} cannot be read"
    if run_ids is not None and (manifest.run_ids != run_ids or len(set(run_ids)) != len(run_ids)):
        return f"{MANIFEST_PATH} run order disagrees with the trial"
    if manifest.trial != trial:
        return f"{MANIFEST_PATH} names trial {manifest.trial.task_id}/{manifest.trial.arm}/{manifest.trial.rep} of execution {manifest.trial.execution_id[:12]}"
    if manifest.evidence_plan_sha256 != plan.digest:
        return f"{MANIFEST_PATH} was written under another evidence plan"
    entries = {entry.evidence: entry for entry in manifest.entries}
    if len(entries) != len(manifest.entries) or set(entries) != set(observed):
        return f"{MANIFEST_PATH} lists {', '.join(sorted(entries)) or 'nothing'} and the evidence plan observes {', '.join(sorted(observed))}"
    # An observer that was never mounted is a gap the entries must admit, not
    # tampering: its entries are missing or partial and a reader reports them
    # unobserved. Anything else that differs from the plan fails.
    registered = {str(item.identity.get("name")) for item in manifest.observers}
    absent = {name for name in (item["name"] for item in plan.observers) if name not in registered}
    claimed = sorted(entry.evidence for entry in entries.values() if entry.provider in absent and entry.status == "complete")
    if claimed:
        return f"{', '.join(claimed)} is complete and its observer was not loaded"
    loaded = check_loaded_observers(plan.model_copy(update={"observers": tuple(item for item in plan.observers if item["name"] not in absent)}), manifest.observers)
    if loaded:
        return "; ".join(loaded)
    named = {MANIFEST_FILE}
    for evidence, entry in sorted(entries.items()):
        if entry.provider != observed[evidence].provider:
            return f"{evidence} names provider {entry.provider}, the plan selected {observed[evidence].provider}"
        if identity_kind(evidence) == "call" and (entry.expected is not None or entry.basis):
            return f"{evidence} observes model calls and claims a count from other sources"
        if entry.file is None:
            if entry.records or entry.status != "missing":
                return f"{evidence} has no record file and claims {entry.records} records ({entry.status})"
            continue
        if entry.file != record_file_name(evidence) or not _is_plain_name(entry.file):
            return f"{evidence} names a record file outside its place: {entry.file!r}"
        named.add(entry.file)
        reason, records = _verify_records(directory / entry.file, entry, trial, run_ids if entry.status == "complete" else None)
        if reason:
            return reason
        if identity_kind(evidence) == "event":
            if any(record.event is not None and record.event.caller not in observed[evidence].scope for record in records):
                return f"{evidence} has an event caller outside the planned scope"
            reason = _verify_events(Path(trial_directory), entry, records, run_ids if run_ids is not None else manifest.run_ids, thread_id)
            if reason:
                return reason
    present = {path.name for path in directory.iterdir()}
    links = sorted(name for name in present if (directory / name).is_symlink())
    if links:
        return f"a symbolic link stands in for {', '.join(links)} in {OBSERVATIONS_DIR}/"
    if present - named:
        return f"{', '.join(sorted(present - named))} was added to {OBSERVATIONS_DIR}/ after the collector closed"
    lost = sorted(named - present)
    if lost:
        return f"{', '.join(lost)} was recorded and is missing"
    return None


def _verify_records(path: Path, entry: ManifestEntry, trial: TrialIdentity, run_ids: tuple[str, ...] | None) -> tuple[str | None, list[ObservationRecord]]:
    name = f"{OBSERVATIONS_DIR}/{entry.file}"
    if path.is_symlink() or not path.is_file():
        return f"{name} was recorded and is missing", []
    digest, size = _sha256(path)
    if (digest, size) != (entry.sha256, entry.bytes):
        return f"{name} was changed after the collector closed", []
    records = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = ObservationRecord.model_validate(json.loads(line))
        except (ValueError, ValidationError):
            return f"{name} line {number} is not an observation record", []
        records.append(record)
        if record.trial != trial or record.evidence != entry.evidence or record.provider != entry.provider:
            return f"{name} line {number} names another trial, evidence or provider", []
        if run_ids is not None and entry.evidence == "model_requests.v1":
            turn = record.call.turn
            if not turn or turn > len(run_ids) or record.call.run_id != run_ids[turn - 1]:
                return f"{name} line {number} does not identify its run and turn", []
        if record.seq != len(records):
            return f"{name} line {number} has seq {record.seq}; records are numbered from 1 without gaps", []
    if len(records) != entry.records:
        return f"{name} holds {len(records)} records and the manifest counts {entry.records}", []
    return None, records


def _read_native(trial_directory: Path) -> tuple[list[dict] | None, dict | None]:
    """The sealed run events and conversation state; ``None`` for a file the trial lacks.

    ``ValueError`` when a file is there and cannot be read.
    """
    events = state = None
    path = trial_directory / EVENTS_FILE
    if path.is_file() and not path.is_symlink():
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not all(isinstance(event, dict) for event in events):
            raise ValueError("an event is not an object")
    path = trial_directory / STATE_FILE
    if path.is_file() and not path.is_symlink():
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("the state is not an object")
    return events, state


def _verify_events(trial_directory: Path, entry: ManifestEntry, records: list[ObservationRecord], run_ids: tuple[str, ...], thread_id: str | None) -> str | None:
    name = f"{OBSERVATIONS_DIR}/{entry.file}"
    problems = event_ownership_problems(records, run_ids=run_ids, thread_id=thread_id, turns_required=entry.status == "complete")
    if problems:
        return f"{name}: {problems[0]}"
    if entry.status != "complete":
        return None
    if entry.expected is None or entry.records != entry.expected:
        return f"{entry.evidence} is complete with {entry.records} records and establishes {entry.expected} from other sources"
    try:
        events, state = _read_native(trial_directory)
    except (OSError, ValueError, RecursionError):
        return f"{entry.evidence} is complete and {EVENTS_FILE} or {STATE_FILE} cannot be read to confirm it"
    if entry.evidence != COMPACTION_EVIDENCE:
        return f"{entry.evidence} is complete and no source apart from its observer can confirm it"
    derived = reconcile_compactions(records, compaction_sources(events, state))
    if not derived.complete:
        return f"{entry.evidence} is complete and the sealed files do not confirm it: {'; '.join(derived.unconfirmed)}"
    if (derived.expected, derived.basis) != (entry.expected, entry.basis):
        return f"{entry.evidence} claims {entry.expected} records on {', '.join(entry.basis) or 'no basis'}; the sealed files establish {derived.expected} on {', '.join(derived.basis)}"
    return None
