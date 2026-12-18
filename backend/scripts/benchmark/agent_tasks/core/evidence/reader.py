"""Offline, read-only access to a trial's observations, for graders and probes.

``open_evidence`` verifies the manifest first and refuses a trial whose
observations do not verify; the caller grades that trial as an evaluation
error, as it does a broken seal. A verified reader then answers each request
with a view whose status says what is known:

- ``available``: the observer was mounted and these are its records, possibly
  none. ``complete`` is false when the collector recorded a gap. For event
  evidence ``expected`` and ``basis`` say what count sources apart from the
  observer established, and from which sealed files; a complete view with no
  record is then a confirmed zero.
- ``unobserved``: the evidence was planned and cannot be read, with the reason.
- ``not_requested``: the evidence plan never asked for it.

A grader asks only for the evidence its evaluator declared; any other id is an
``EvidenceAccessError``, so a check cannot depend on evidence it did not
declare and that the plan therefore did not guarantee. Nothing here starts the
harness or a model.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .contract import NATIVE_EVIDENCE
from .manifest import ObservationManifest, observations_dir, read_manifest, verify_manifest
from .records import ObservationRecord, TrialIdentity
from .resolve import EvidencePlan


class EvidenceIntegrityError(ValueError):
    """The trial's observations do not verify. The reason names files, never their content."""


class EvidenceAccessError(LookupError):
    """A caller asked for evidence it did not declare."""


class EvidenceView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence: str
    status: Literal["available", "unobserved", "not_requested"]
    # Set when ``status`` is not ``available``, or when ``complete`` is false.
    reason: str = ""
    complete: bool = False
    records: tuple[ObservationRecord, ...] = ()
    # Event evidence only: the count other sources establish, and their names.
    expected: int | None = None
    basis: tuple[str, ...] = ()
    # False when the plan did not ask, or could not provide optional evidence.
    selected: bool = True

    @property
    def state(self) -> Literal["not_selected", "missing", "partial", "complete"]:
        """Which of the contract's states the view is in. ``complete`` with no record is a confirmed zero.

        The fifth state, failed verification, never reaches a view: ``open_evidence`` raises.
        """
        if not self.selected:
            return "not_selected"
        if self.status == "unobserved":
            return "missing"
        return "complete" if self.complete else "partial"

    @property
    def observed(self) -> bool:
        return self.status == "available"

    def require(self) -> tuple[ObservationRecord, ...]:
        """The records, or ``EvidenceIntegrityError`` when nothing was observed.

        Use it where a missing observation must not read as "no calls".
        """
        if self.status != "available":
            raise EvidenceIntegrityError(f"{self.evidence} is {self.status}: {self.reason}")
        return self.records


class EvidenceReader:
    def __init__(self, trial_directory: Path, plan: EvidencePlan, manifest: ObservationManifest | None, allowed: frozenset[str]):
        self._directory = Path(trial_directory)
        self._plan = plan
        self._manifest = manifest
        self._allowed = allowed
        self._cache: dict[str, EvidenceView] = {}

    @property
    def allowed(self) -> frozenset[str]:
        return self._allowed

    def get(self, evidence: str) -> EvidenceView:
        if evidence not in self._allowed:
            raise EvidenceAccessError(f"{evidence} was not declared by this evaluator; declare it so the plan provides it")
        if evidence in NATIVE_EVIDENCE:
            raise EvidenceAccessError(f"{evidence} is native; read it from the trial bundle")
        if evidence not in self._cache:
            self._cache[evidence] = self._view(evidence)
        return self._cache[evidence]

    def _view(self, evidence: str) -> EvidenceView:
        planned = self._plan.entry(evidence)
        if planned is None:
            return EvidenceView(evidence=evidence, status="not_requested", reason="the evidence plan does not request it", selected=False)
        if planned.status == "unavailable":
            return EvidenceView(evidence=evidence, status="unobserved", reason=f"{planned.reason}: {planned.detail}", selected=False)
        assert self._manifest is not None
        entry = next(item for item in self._manifest.entries if item.evidence == evidence)
        if entry.status == "missing" or entry.file is None:
            return EvidenceView(evidence=evidence, status="unobserved", reason=entry.reason or "the collector wrote no records")
        lines = (observations_dir(self._directory) / entry.file).read_text(encoding="utf-8").splitlines()
        records = tuple(ObservationRecord.model_validate(json.loads(line)) for line in lines if line.strip())
        return EvidenceView(evidence=evidence, status="available", complete=entry.status == "complete", reason=entry.reason, records=records, expected=entry.expected, basis=entry.basis)


def open_evidence(
    trial_directory: Path,
    trial: TrialIdentity,
    plan: EvidencePlan,
    allowed: Iterable[str],
    *,
    run_ids: tuple[str, ...] | None = None,
    thread_id: str | None = None,
) -> EvidenceReader:
    """A reader over the verified observations of one trial, limited to ``allowed`` evidence ids.

    ``run_ids`` and ``thread_id`` come from the trial record, as ``verify_seal`` passes them.
    """
    reason = verify_manifest(trial_directory, trial, plan, run_ids=run_ids, thread_id=thread_id)
    if reason is not None:
        raise EvidenceIntegrityError(reason)
    manifest = read_manifest(trial_directory) if plan.observed() else None
    return EvidenceReader(trial_directory, plan, manifest, frozenset(allowed))
