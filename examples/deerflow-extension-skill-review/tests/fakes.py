"""A fake host that implements only the public contract, plus run fixtures.

CI installs this package with the extension-api alone (no harness), so these
fakes mirror what the host guarantees: sealed snapshots, bounded event pages,
a schema-validated model call, and the stage / check / commit / revert
lifecycle with content-addressed revisions.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any

import yaml
from deerflow_extension_api import (
    AssessmentRef,
    AssetRevision,
    BundleFile,
    CompletedRunEvent,
    CompletedRunEventPage,
    CompletedRunSnapshot,
    EvidenceLimits,
    ExtensionRuntimeDeps,
    HostCapabilityError,
    HostCheckResult,
    ModelInvocationFailed,
    ModelInvocationRequest,
    ModelInvocationResult,
    MutationCapabilities,
    Operation,
    Proposal,
    ProposalBundle,
    SkillRevisionView,
)
from deerflow_extension_api.run_evidence import RunPage

OWNER = "owner-1"
SKILL = "csv-report"
SKILL_PATH = f"/mnt/skills/custom/{SKILL}/SKILL.md"
BASE_MAIN = f"---\nname: {SKILL}\ndescription: Build a CSV report\n---\n\nRun `python scripts/report.py --fmt csv`.\n"
FIXED_MAIN = BASE_MAIN.replace("--fmt csv", "--format csv")


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def tool_round(seq: int, *calls: tuple[str, dict[str, Any]]) -> CompletedRunEvent:
    content = {"type": "ai", "content": "", "tool_calls": [{"name": name, "args": args, "id": f"call-{seq}-{i}", "type": "tool_call"} for i, (name, args) in enumerate(calls)]}
    return CompletedRunEvent(event_id=f"e{seq}", seq=seq, event_type="llm.ai.response", category="message", content_json=json.dumps(content))


def tool_result(seq: int, name: str, text: str, status: str = "success") -> CompletedRunEvent:
    content = {"type": "tool", "name": name, "content": text, "status": status}
    return CompletedRunEvent(event_id=f"e{seq}", seq=seq, event_type="llm.tool.result", category="message", content_json=json.dumps(content))


def human(seq: int, text: str) -> CompletedRunEvent:
    return CompletedRunEvent(event_id=f"e{seq}", seq=seq, event_type="llm.human.input", category="message", content_json=json.dumps({"type": "human", "content": text}))


def tool_heavy_run() -> list[CompletedRunEvent]:
    """A run that loads the skill, hits the wrong flag twice, then finds the right one."""
    return [
        human(1, "Build the weekly CSV report."),
        tool_round(2, ("read_file", {"path": SKILL_PATH})),
        tool_result(3, "read_file", BASE_MAIN),
        tool_round(4, ("bash", {"command": "python /mnt/skills/custom/csv-report/scripts/report.py --fmt csv"})),
        tool_result(5, "bash", "error: unrecognized arguments: --fmt", status="error"),
        tool_round(6, ("bash", {"command": "python /mnt/skills/custom/csv-report/scripts/report.py --help"})),
        tool_result(7, "bash", "usage: report.py --format {csv,json}"),
        tool_round(8, ("bash", {"command": "python /mnt/skills/custom/csv-report/scripts/report.py --format csv"})),
        tool_result(9, "bash", "wrote report.csv"),
        CompletedRunEvent(event_id="e10", seq=10, event_type="llm.ai.response", category="message", content_json=json.dumps({"type": "ai", "content": "The report is ready."})),
    ]


class FakeEvidence:
    """Completed-run evidence for one run; ``seal_states`` plays the sealing timeline."""

    def __init__(self, events: list[CompletedRunEvent] | None = None, *, seal_states: tuple[str, ...] = ("sealed",), owner_id: str = OWNER, page_size: int = 4) -> None:
        self.events = events if events is not None else tool_heavy_run()
        self.seal_states = list(seal_states)
        self.owner_id = owner_id
        self.page_size = page_size
        self.snapshot_calls = 0

    async def list_changed_runs(self, *, cursor: str | None = None, limit: int = 200) -> RunPage:
        return RunPage((), None, False)

    async def get_snapshot(self, *, thread_id: str, run_id: str, limits: EvidenceLimits = EvidenceLimits()) -> CompletedRunSnapshot:
        state = self.seal_states[min(self.snapshot_calls, len(self.seal_states) - 1)]
        self.snapshot_calls += 1
        return CompletedRunSnapshot(
            snapshot_ref=f"snap-{run_id}-{self.snapshot_calls}",
            evidence_revision=f"rev-{self.snapshot_calls}",
            thread_id=thread_id,
            run_id=run_id,
            owner_id=self.owner_id,
            agent_id="lead_agent",
            origin="interactive",
            status="success",
            seal_state=state,
            upper_event_seq=len(self.events),
            event_count=len(self.events),
        )

    async def read_events(self, *, snapshot_ref: str, cursor: str | None = None, limits: EvidenceLimits = EvidenceLimits()) -> CompletedRunEventPage:
        start = int(cursor or 0)
        end = min(start + self.page_size, len(self.events))
        has_more = end < len(self.events)
        return CompletedRunEventPage(items=tuple(self.events[start:end]), next_cursor=str(end) if has_more else None, has_more=has_more)


class FakeModel:
    """A scripted model. Each call pops the next output and records the request."""

    def __init__(self, *outputs: dict[str, Any] | Exception) -> None:
        self.outputs = list(outputs)
        self.requests: list[ModelInvocationRequest] = []

    async def invoke(self, request: ModelInvocationRequest) -> ModelInvocationResult:
        self.requests.append(request)
        output = self.outputs.pop(0) if self.outputs else {"decision": "no_change", "rationale": "nothing to change", "evidence_seqs": []}
        if isinstance(output, Exception):
            raise output
        return ModelInvocationResult(content=json.dumps(output), structured_output=output, resolved_model="fake")


def revise(content: str = FIXED_MAIN, seqs: tuple[int, ...] = (5, 7)) -> dict[str, Any]:
    return {"decision": "revise", "revised_content": content, "rationale": "The script rejects --fmt; it takes --format.", "evidence_seqs": list(seqs)}


MODEL_DOWN = ModelInvocationFailed("provider timeout")


@dataclass
class _OpRow:
    operation: Operation
    assessment: AssessmentRef | None
    key: str
    #: Bytes a PREPARED operation writes when recovery finishes it.
    publishes: str | None = None


def _metadata(main: str) -> dict[str, Any]:
    """Front matter as YAML, like the host parser (an inline comment is not part of a value)."""
    if not main.startswith("---\n"):
        return {}
    end = main.find("\n---", 4)
    loaded = yaml.safe_load(main[4:end]) if end > 0 else None
    return loaded if isinstance(loaded, dict) else {}


class FakeMutations:
    """An in-memory host with the stage / check / commit / revert lifecycle.

    It mirrors the host details the review service must handle: idempotent
    ``commit`` and ``revert`` per key, ``BUSY`` from a busy worker pool,
    ``PREPARED`` and ``ABORTED`` publication states, and the front-matter rule
    that only the body and ``description`` may change.
    """

    def __init__(self, *, skills: dict[str, str] | None = None, check_decision: str = "allow", owner_id: str = OWNER) -> None:
        self.main = dict(skills) if skills is not None else {SKILL: BASE_MAIN}
        self.owner_id = owner_id
        self.check_decision = check_decision
        self.enabled = dict.fromkeys(self.main, True)
        self.seq = dict.fromkeys(self.main, 0)
        self.proposals: dict[str, Proposal] = {}
        self.contents: dict[str, tuple[str, str]] = {}
        self.operations: dict[str, _OpRow] = {}
        self.stage_keys: dict[str, str] = {}
        self.read_calls: list[str] = []
        self.commit_calls = 0
        self.revert_calls = 0
        #: ``get_proposal`` raises ``BUSY`` this many times before it answers.
        self.busy_reads = 0
        #: Publication of the next ``revert`` operations (default ``APPLIED``).
        self.revert_publications: list[str] = []
        #: Publication of the next ``commit`` operations (default ``APPLIED``).
        self.commit_publications: list[str] = []
        #: ``commit`` records the operation, then the caller is cancelled.
        self.cancel_after_commit = False

    @property
    def capabilities(self) -> MutationCapabilities:
        return MutationCapabilities(operations=("stage", "check", "commit", "revert"), max_main_bytes=4096)

    def revision(self, name: str) -> AssetRevision:
        return AssetRevision(incarnation_id=f"inc-{name}", mutation_seq=self.seq[name], content_digest=_digest(self.main[name].encode()))

    async def read_skill(self, *, source_ref: str, name: str) -> SkillRevisionView:
        self.read_calls.append(name)
        if name not in self.main:
            raise HostCapabilityError("NOT_FOUND_OR_FORBIDDEN", name)
        return SkillRevisionView(target_ref=f"asset:{name}", owner_id=self.owner_id, name=name, revision=self.revision(name), content=self.main[name], enabled=self.enabled[name])

    async def stage(self, *, source_refs: tuple[str, ...], target_ref: str, expected_revision: AssetRevision, content: str, idempotency_key: str) -> Proposal:
        if idempotency_key in self.stage_keys:
            return self.proposals[self.stage_keys[idempotency_key]]
        name = target_ref.removeprefix("asset:")
        if expected_revision != self.revision(name):
            raise HostCapabilityError("REVISION_CONFLICT")
        before, after = _metadata(self.main[name]), _metadata(content)
        if {k: v for k, v in before.items() if k != "description"} != {k: v for k, v in after.items() if k != "description"}:
            raise HostCapabilityError("FRONTMATTER_CHANGED")
        pid = f"prop-{len(self.proposals) + 1}"
        proposal = Proposal(
            proposal_id=pid,
            owner_id=self.owner_id,
            target_ref=target_ref,
            name=name,
            base_revision=self.revision(name),
            candidate_hash=_digest(content.encode()),
            state="PENDING",
            expires_at="2999-01-01T00:00:00Z",
            source_refs=tuple(source_refs),
        )
        self.proposals[pid] = proposal
        self.contents[pid] = (self.main[name], content)
        self.stage_keys[idempotency_key] = pid
        return proposal

    async def get_proposal(self, *, proposal_id: str) -> Proposal:
        if self.busy_reads:
            self.busy_reads -= 1
            raise HostCapabilityError("BUSY", retry_after=1)
        if proposal_id not in self.proposals:
            raise HostCapabilityError("NOT_FOUND_OR_FORBIDDEN", proposal_id)
        return self.proposals[proposal_id]

    def expire(self, proposal_id: str) -> None:
        self.proposals[proposal_id] = replace(self.proposals[proposal_id], state="EXPIRED")

    async def read_proposal_bundle(self, *, proposal_id: str, max_bytes: int = 33554432) -> ProposalBundle:
        proposal = await self.get_proposal(proposal_id=proposal_id)
        before, after = self.contents[proposal_id]

        def files(main: str) -> tuple[BundleFile, ...]:
            return (BundleFile(path="SKILL.md", content=main.encode(), sha256=_digest(main.encode()), executable=False),)

        return ProposalBundle(proposal_id=proposal_id, baseline=files(before), candidate=files(after), base_revision=proposal.base_revision, candidate_hash=proposal.candidate_hash)

    async def check(self, *, proposal_id: str) -> HostCheckResult:
        proposal = await self.get_proposal(proposal_id=proposal_id)
        if proposal.state != "PENDING":
            raise HostCapabilityError("PROPOSAL_UNAVAILABLE")
        return HostCheckResult(proposal_id, self.check_decision, proposal.candidate_hash, proposal.base_revision, "policy-1", "2999-01-01T00:00:00Z", "CHECK_PASSED" if self.check_decision == "allow" else "CHECK_BLOCKED")

    def _existing(self, key: str) -> Operation | None:
        return next((row.operation for row in self.operations.values() if row.key == key), None)

    def _record(self, name: str, publication: str, key: str, *, after: str | None, proposal_id: str | None = None, reverts: str | None = None, assessment: AssessmentRef | None = None, publishes: str | None = None) -> Operation:
        before = self.revision(name)
        if after is not None:
            self.main[name] = after
            self.seq[name] += 1
        number = len(self.operations) + 1
        after_revision = self.revision(name) if after is not None else before
        operation = Operation(f"op-{number}", self.owner_id, name, publication, "READY", before, after_revision, number, proposal_id=proposal_id, reverts_operation_id=reverts)
        self.operations[operation.operation_id] = _OpRow(operation, assessment, key, publishes)
        return operation

    async def commit(self, *, proposal_id: str, idempotency_key: str, assessment_ref: AssessmentRef | None = None) -> Operation:
        existing = self._existing(idempotency_key)
        if existing is not None:
            return existing
        proposal = await self.get_proposal(proposal_id=proposal_id)
        if proposal.operation_id:
            raise HostCapabilityError("PROPOSAL_ALREADY_COMMITTED")
        if proposal.state != "PENDING":
            raise HostCapabilityError("PROPOSAL_UNAVAILABLE")
        if assessment_ref is not None and (assessment_ref.candidate_hash != proposal.candidate_hash or assessment_ref.base_revision != proposal.base_revision):
            raise HostCapabilityError("INVALID_ASSESSMENT")
        if proposal.base_revision != self.revision(proposal.name):
            raise HostCapabilityError("REVISION_CONFLICT")
        self.commit_calls += 1
        publication = self.commit_publications.pop(0) if self.commit_publications else "APPLIED"
        candidate = self.contents[proposal_id][1]
        # PREPARED leaves the disk on the base revision until recovery finishes it.
        after = candidate if publication == "APPLIED" else None
        operation = self._record(proposal.name, publication, idempotency_key, after=after, proposal_id=proposal_id, assessment=assessment_ref, publishes=candidate)
        self.proposals[proposal_id] = replace(proposal, state="PUBLISHED", operation_id=operation.operation_id)
        if self.cancel_after_commit:
            self.cancel_after_commit = False
            raise asyncio.CancelledError()  # durable admission happened; the response is lost
        return operation

    async def discard(self, *, proposal_id: str) -> Proposal:
        proposal = await self.get_proposal(proposal_id=proposal_id)
        if proposal.operation_id:
            raise HostCapabilityError("ALREADY_PUBLISHED")
        self.proposals[proposal_id] = replace(proposal, state="DISCARDED")
        return self.proposals[proposal_id]

    async def get_operation(self, *, operation_id: str) -> Operation:
        if operation_id not in self.operations:
            raise HostCapabilityError("NOT_FOUND_OR_FORBIDDEN", operation_id)
        return self.operations[operation_id].operation

    async def revert(self, *, operation_id: str, expected_current_revision: AssetRevision, idempotency_key: str) -> Operation:
        existing = self._existing(idempotency_key)
        if existing is not None:
            return existing
        target = await self.get_operation(operation_id=operation_id)
        if target.publication != "APPLIED":
            raise HostCapabilityError("ROLLBACK_UNAVAILABLE")
        name = target.name
        if expected_current_revision != self.revision(name):
            raise HostCapabilityError("REVISION_CONFLICT")
        self.revert_calls += 1
        publication = self.revert_publications.pop(0) if self.revert_publications else "APPLIED"
        restored = self.contents[target.proposal_id][0]
        # ABORTED and PREPARED leave the disk on the applied revision for now.
        after = restored if publication == "APPLIED" else None
        return self._record(name, publication, idempotency_key, after=after, reverts=operation_id, publishes=restored)

    def finish_publication(self, operation_id: str) -> None:
        """Recovery classifies a PREPARED operation as APPLIED and writes its bytes."""
        row = self.operations[operation_id]
        name = row.operation.name
        before = self.revision(name)
        self.main[name] = row.publishes
        self.seq[name] += 1
        row.operation = replace(row.operation, publication="APPLIED", before_revision=before, after_revision=self.revision(name))

    async def find_operation(self, *, idempotency_key: str, method: str = "commit") -> Operation | None:
        return self._existing(idempotency_key)


def deps(evidence: FakeEvidence | None = None, model: FakeModel | None = None, mutations: FakeMutations | None = None) -> ExtensionRuntimeDeps:
    return ExtensionRuntimeDeps(completed_run_evidence=evidence, model_invoker=model, skill_mutations=mutations)
