"""Turn evidence requirements into one evidence plan, before any model call.

``plan`` collects the requirements of every evaluator a task uses and the
exploratory requests of the designer, and resolves them once for the whole
experiment: both arms load the plan's observers with the same identity. The
plan's digest goes into the execution plan, and the trial worker checks what it
actually loaded against it (``check_loaded_observers``).

Resolution refuses, with every problem at once, when required evidence has no
provider, more than one approved provider and no choice, only a provider of
another major version, only providers that do not cover the requested callers,
or only providers the runner did not approve. Optional evidence with such a
problem is recorded as unavailable with its reason; a reader then gets that
reason, never an empty list that reads as "nothing happened".

Native evidence wins over an observer: a task that needs only ``run_events.v1``
loads no observer at all.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .contract import CALLERS, Caller, EvidenceRequirement, ProviderDescriptor, canonical_sha256, parse_evidence_id
from .records import ObservationRecord

EVIDENCE_PLAN_VERSION = "evidence-plan.v1"

ProblemCode = Literal[
    "no_provider",
    "ambiguous_provider",
    "version_incompatible",
    "scope_not_covered",
    "not_approved",
    "conflicting_request",
    "provider_conflict",
]


class ResolutionProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence: str
    code: ProblemCode
    detail: str


class EvidenceResolutionError(ValueError):
    """Required evidence cannot be provided. ``plan`` stops before assembling an arm."""

    def __init__(self, problems: list[ResolutionProblem]):
        self.problems = problems
        super().__init__("; ".join(f"{problem.evidence}: {problem.code} ({problem.detail})" for problem in problems))


class ResolvedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence: str
    required: bool
    scope: tuple[Caller, ...]
    requested_by: tuple[str, ...]
    status: Literal["selected", "unavailable"]
    provider: str | None = None
    provider_kind: Literal["native", "observer"] | None = None
    # Why optional evidence is unavailable. Required evidence never is: it stops the plan.
    reason: ProblemCode | None = None
    detail: str = ""


class EvidencePlan(BaseModel):
    """The resolved evidence of one experiment, the same for both arms."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["evidence-plan.v1"] = EVIDENCE_PLAN_VERSION
    entries: tuple[ResolvedEvidence, ...] = ()
    # Each selected observer once, in mounting order, with every field the arms must share.
    observers: tuple[dict[str, Any], ...] = ()

    @property
    def digest(self) -> str:
        return canonical_sha256(self.model_dump(mode="json"))

    def entry(self, evidence: str) -> ResolvedEvidence | None:
        return next((item for item in self.entries if item.evidence == evidence), None)

    def origin_error(self, entry: ResolvedEvidence, record: ObservationRecord) -> str | None:
        """Bind records to the frozen scope and observer position at collection and offline."""
        identity = record.call or record.event
        if identity is None:
            return "an observation needs a caller"
        caller = identity.caller
        kind = "subagent" if caller.startswith("subagent:") and caller.removeprefix("subagent:") else caller
        if kind not in entry.scope:
            return f"{entry.evidence} has a caller outside the planned scope"
        if record.call is not None:
            placement = next((item.get("placement") for item in self.observers if item["name"] == entry.provider), None)
            if record.call.placement != placement:
                return f"{entry.evidence} disagrees with the planned observer placement"
        return None

    def observed(self) -> list[ResolvedEvidence]:
        """The selected entries an observer provides, the ones a trial's manifest must account for."""
        return [item for item in self.entries if item.status == "selected" and item.provider_kind == "observer"]


class _Merged(BaseModel):
    evidence: str
    required: bool
    scope: tuple[Caller, ...]
    requested_by: tuple[str, ...]
    provider: str | None
    conflict: str | None = None


def merge_requirements(requirements: Iterable[EvidenceRequirement]) -> list[_Merged]:
    """One entry per evidence id, sorted. Required wins, scopes and requesters are joined."""
    grouped: dict[str, list[EvidenceRequirement]] = {}
    for item in requirements:
        grouped.setdefault(item.evidence, []).append(item)
    merged = []
    for evidence in sorted(grouped):
        items = grouped[evidence]
        scope = tuple(caller for caller in CALLERS if any(caller in item.scope for item in items))
        named = sorted({item.provider for item in items if item.provider})
        merged.append(
            _Merged(
                evidence=evidence,
                required=any(item.required for item in items),
                scope=scope,
                requested_by=tuple(sorted({item.requested_by for item in items})),
                provider=named[0] if len(named) == 1 else None,
                conflict=f"requesters name different providers: {', '.join(named)}" if len(named) > 1 else None,
            )
        )
    return merged


def _choose(want: _Merged, providers: list[ProviderDescriptor]) -> tuple[ProviderDescriptor | None, ResolutionProblem | None]:
    def problem(code: ProblemCode, detail: str) -> tuple[None, ResolutionProblem]:
        return None, ResolutionProblem(evidence=want.evidence, code=code, detail=detail)

    if want.conflict:
        return problem("conflicting_request", want.conflict)
    name, major = parse_evidence_id(want.evidence)
    offering = [item for item in providers if want.evidence in item.provides]
    if not offering:
        other = sorted({evidence for item in providers for evidence in item.provides if parse_evidence_id(evidence)[0] == name and parse_evidence_id(evidence)[1] != major})
        if other:
            return problem("version_incompatible", f"only {', '.join(other)} is provided")
        return problem("no_provider", "no native or approved provider offers it")
    if want.provider is not None:
        offering = [item for item in offering if item.name == want.provider]
        if not offering:
            return problem("no_provider", f"the named provider {want.provider} does not offer it")
    approved = [item for item in offering if item.approved]
    if not approved:
        return problem("not_approved", f"the runner has not approved {', '.join(sorted(item.name for item in offering))}")
    covering = [item for item in approved if set(want.scope) <= set(item.scope)]
    if not covering:
        offered = "; ".join(f"{item.name}: {'+'.join(item.scope)}" for item in approved)
        return problem("scope_not_covered", f"needs {'+'.join(want.scope)}; offered for {offered}")
    native = [item for item in covering if item.kind == "native"]
    if native:
        return native[0], None
    if len(covering) > 1:
        return problem("ambiguous_provider", f"name one of {', '.join(sorted(item.name for item in covering))}")
    return covering[0], None


def resolve_evidence(requirements: Iterable[EvidenceRequirement], providers: Iterable[ProviderDescriptor]) -> EvidencePlan:
    """The evidence plan for ``requirements``, or ``EvidenceResolutionError`` naming every required gap.

    ``providers`` is the native providers (``contract.native_providers``) and
    the observer descriptors the runner offers. Only approved ones are chosen.
    Nothing is imported or loaded here.
    """
    catalog = list(providers)
    names: dict[str, ProviderDescriptor] = {}
    problems: list[ResolutionProblem] = []
    for item in catalog:
        if item.name in names and names[item.name] != item:
            problems.append(ResolutionProblem(evidence="*", code="provider_conflict", detail=f"two descriptors are named {item.name}"))
        names[item.name] = item
    entries: list[ResolvedEvidence] = []
    selected: dict[str, ProviderDescriptor] = {}
    for want in merge_requirements(requirements):
        chosen, problem = _choose(want, catalog)
        common = {"evidence": want.evidence, "required": want.required, "scope": want.scope, "requested_by": want.requested_by}
        if problem is not None:
            if want.required:
                problems.append(problem)
            entries.append(ResolvedEvidence(**common, status="unavailable", reason=problem.code, detail=problem.detail))
            continue
        assert chosen is not None
        selected[chosen.name] = chosen
        entries.append(ResolvedEvidence(**common, status="selected", provider=chosen.name, provider_kind=chosen.kind))
    if problems:
        raise EvidenceResolutionError(problems)
    observers = sorted((item for item in selected.values() if item.kind == "observer"), key=lambda item: (item.placement or item.registration or "", item.order, item.name))
    return EvidencePlan(entries=tuple(entries), observers=tuple(item.identity() for item in observers))


class LoadedObserver(BaseModel):
    """What the trial worker reports about one observer it mounted.

    A multi-turn trial assembles the agent once per run, so ``assemblies`` can
    exceed one. ``max_mounts`` is the most times the observer sat in any one
    assembly; above one, every call it saw was recorded more than once.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: dict[str, Any]
    assemblies: int = Field(ge=0)
    max_mounts: int = Field(default=1, ge=0)


def check_loaded_observers(plan: EvidencePlan, loaded: Iterable[LoadedObserver]) -> list[str]:
    """Why what a trial mounted is not the plan's observer set, or ``[]`` when it is.

    A trial passes only when every planned observer was mounted, at most once
    per assembly, with the planned identity, and nothing else was. The worker
    calls it after assembly and before the first model call; ``grade`` calls it
    again through ``verify_manifest``.
    """
    planned = {item["name"]: item for item in plan.observers}
    found: dict[str, list[LoadedObserver]] = {}
    for item in loaded:
        found.setdefault(str(item.identity.get("name")), []).append(item)
    reasons = []
    for name in sorted(set(planned) | set(found)):
        items = found.get(name, [])
        if name not in planned:
            reasons.append(f"observer {name} was loaded and is not in the evidence plan")
            continue
        if sum(item.assemblies for item in items) == 0:
            reasons.append(f"observer {name} is planned and was not loaded")
        mounts = max((item.max_mounts for item in items), default=0)
        if mounts > 1:
            reasons.append(f"observer {name} was mounted {mounts} times in one assembly")
        if any(item.identity != planned[name] for item in items):
            changed = sorted({key for item in items for key in set(item.identity) | set(planned[name]) if item.identity.get(key) != planned[name].get(key)})
            reasons.append(f"observer {name} was loaded with another {', '.join(changed)}")
    return reasons


def evidence_plan_from(data: Mapping[str, Any] | None) -> EvidencePlan:
    """Read the evidence plan an execution plan stored. A plan without one requested nothing.

    Old execution plans have no evidence plan; they read as the empty plan,
    which needs no observer and no manifest, so old evidence stays readable.
    """
    return EvidencePlan() if data is None else EvidencePlan.model_validate(dict(data))
