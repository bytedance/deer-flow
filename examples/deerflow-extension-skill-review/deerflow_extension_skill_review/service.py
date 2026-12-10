"""The background reviewer and the owner's approval surface.

The service depends only on the public ``deerflow-extension-api`` contract. The
host owns evidence, model access, skill storage, security checks and revision
history. This package owns one policy: after a tool-heavy run, draft at most one
grounded revision of a custom skill that the run used, and leave it for the
owner to approve.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from deerflow_extension_api import (
    AssessmentRef,
    CompletedRunEvent,
    CompletedRunEvidenceReader,
    CompletedRunSnapshot,
    EvidenceLimits,
    ExtensionPrincipal,
    ExtensionRuntimeDeps,
    HostCapabilityError,
    ModelInvocationError,
    ModelInvocationRequest,
    ModelInvoker,
    SkillMutationService,
    resolve_principal,
)
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from deerflow_extension_skill_review.reviewer import (
    RESPONSE_SCHEMA,
    DraftRejected,
    build_messages,
    parse_draft,
    review_record_id,
    transcript,
    used_skills,
)
from deerflow_extension_skill_review.trigger import ThreadRoundCounter

logger = logging.getLogger(__name__)

EVALUATOR_NAME = "deerflow-extension-skill-review"
EVALUATOR_VERSION = "1"
_PROPOSAL_PENDING = "PENDING"
#: Publication states of a host operation, grouped by what they mean for the candidate.
_FINISHED = frozenset({"APPLIED", "NO_CHANGE"})
_IN_FLIGHT = frozenset({"PREPARED", "NEEDS_REPAIR"})
_ABORTED = "ABORTED"
#: Host answers that prove a proposal is gone. Anything else (BUSY, UNAVAILABLE) proves nothing.
_PROPOSAL_GONE = frozenset({"NOT_FOUND", "NOT_FOUND_OR_FORBIDDEN", "PROPOSAL_UNAVAILABLE"})
#: ``stage`` refusals about the draft content rather than about the host.
_DRAFT_REJECTED_BY_HOST = frozenset({"FRONTMATTER_CHANGED", "INVALID_FRONTMATTER", "QUOTA_EXCEEDED"})
_MAX_CANDIDATES = 500
_MAX_SEEN_RUNS = 1024


def _expired(expires_at: str) -> bool:
    """True when the host expiry time has passed. An unreadable time counts as not expired."""
    try:
        moment = datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment <= datetime.now(UTC)


@dataclass(frozen=True)
class ReviewSettings:
    """Operator configuration, validated by ``install``."""

    threshold: int = 10
    cooldown_runs: int = 3
    model_role: str | None = None
    max_events: int = 400
    max_transcript_chars: int = 60_000
    max_queue: int = 8
    timeout_seconds: float | None = None
    seal_retry_delays: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)


@dataclass(frozen=True)
class ReviewJob:
    thread_id: str
    run_id: str
    rounds: int


@dataclass(frozen=True)
class ReviewResult:
    """What one review did. ``status`` is ``staged``, ``skipped`` or ``failed``."""

    thread_id: str
    run_id: str
    status: str
    code: str
    skill_name: str | None = None
    candidate_id: str | None = None


@dataclass
class Candidate:
    """A staged revision and what the owner did with it. The id is the host proposal id.

    ``state`` follows the host, not the request that changed it:

    - ``pending``: staged, waiting for the owner.
    - ``publishing`` / ``reverting``: the host accepted the commit or revert
      (``PREPARED`` or ``NEEDS_REPAIR``) and has not finished it. The accepted
      operation id is kept, so a retry reads the outcome instead of acting twice.
    - ``applied``, ``reverted``: the host finished the operation.
    - ``aborted``: the host aborted the commit; the proposal cannot commit again.
    - ``discarded``, ``expired``: the proposal is gone at the host.
    """

    candidate_id: str
    owner_id: str
    skill_name: str
    thread_id: str
    run_id: str
    rounds: int
    rationale: str
    evidence_seqs: tuple[int, ...]
    review_id: str
    state: str = "pending"
    operation_id: str | None = None
    revert_operation_id: str | None = None
    #: Bumped after an ABORTED revert, so the next default idempotency key is a new host request.
    revert_attempt: int = 0


class SkillReviewError(RuntimeError):
    """A named, caller-facing failure distinct from host capability errors."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


class ReviewService:
    """Queues finished runs, drafts revisions in the background, serves the owner.

    ``start`` binds the three host capabilities and starts one worker on the
    service's event loop. Reviews run one at a time, so a burst of finished runs
    never holds more than one model call. ``stop`` cancels the worker and waits
    for it before it drops the capabilities.
    """

    def __init__(self, settings: ReviewSettings | None = None) -> None:
        self.settings = settings or ReviewSettings()
        self.counter = ThreadRoundCounter()
        self._evidence: CompletedRunEvidenceReader | None = None
        self._invoker: ModelInvoker | None = None
        self._mutations: SkillMutationService | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[ReviewJob] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._accepting = False
        self._seen_runs: OrderedDict[str, None] = OrderedDict()
        self._candidates: OrderedDict[str, Candidate] = OrderedDict()
        self._pending: dict[tuple[str, str], str] = {}
        self._cooldown: dict[tuple[str, str], int] = {}
        self.results: deque[ReviewResult] = deque(maxlen=100)

    # -- ExtensionService protocol -----------------------------------------

    async def start(self, deps: ExtensionRuntimeDeps) -> None:
        missing = [
            name
            for name, value in (
                ("completed_run_evidence", deps.completed_run_evidence),
                ("model_invoker", deps.model_invoker),
                ("skill_mutations", deps.skill_mutations),
            )
            if value is None
        ]
        if missing:
            raise SkillReviewError("NOT_GRANTED", f"missing host capabilities: {', '.join(missing)}; grant them under host_access in config.yaml plugins")
        self._evidence = deps.completed_run_evidence
        self._invoker = deps.model_invoker
        self._mutations = deps.skill_mutations
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=self.settings.max_queue)
        self._accepting = True
        self._worker = self._loop.create_task(self._drain(), name="skill-review-worker")

    async def stop(self) -> None:
        self._accepting = False
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        self._queue = None
        self._loop = None
        self._evidence = None
        self._invoker = None
        self._mutations = None

    @property
    def ready(self) -> bool:
        return self._accepting

    # -- trigger --------------------------------------------------------------

    def on_run_completed(self, *, thread_id: str, run_id: str) -> None:
        """Queue a review when the thread reached the threshold. Never blocks the run."""
        rounds = self.counter.take_if_due(thread_id, self.settings.threshold)
        if not rounds:
            return
        loop = self._loop
        if loop is None or loop.is_closed() or not self._accepting:
            logger.info("skill-review: service not running; dropped review of run %s", run_id)
            return
        job = ReviewJob(thread_id=thread_id, run_id=run_id, rounds=rounds)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._offer(job)
        else:
            loop.call_soon_threadsafe(self._offer, job)

    def _offer(self, job: ReviewJob) -> None:
        queue = self._queue
        if queue is None or not self._accepting:
            return
        if job.run_id in self._seen_runs:
            return
        self._seen_runs[job.run_id] = None
        while len(self._seen_runs) > _MAX_SEEN_RUNS:
            self._seen_runs.popitem(last=False)
        try:
            queue.put_nowait(job)
        except asyncio.QueueFull:
            self.results.append(ReviewResult(job.thread_id, job.run_id, "failed", "QUEUE_FULL"))
            logger.warning("skill-review: queue full; dropped review of run %s", job.run_id)

    async def idle(self) -> None:
        """Wait until every queued review finished (tests and graceful drains)."""
        if self._queue is not None:
            await self._queue.join()

    async def _drain(self) -> None:
        queue = self._queue
        assert queue is not None
        while True:
            job = await queue.get()
            try:
                result = await self.review(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("skill-review: review of run %s failed", job.run_id)
                result = ReviewResult(job.thread_id, job.run_id, "failed", "INTERNAL_ERROR")
            finally:
                queue.task_done()
            self.results.append(result)

    # -- review ---------------------------------------------------------------

    async def review(self, job: ReviewJob) -> ReviewResult:
        """Draft at most one revision for the run. Every exit names its reason."""
        evidence, invoker, mutations = self._require()

        def done(status: str, code: str, skill: str | None = None, candidate: str | None = None) -> ReviewResult:
            return ReviewResult(job.thread_id, job.run_id, status, code, skill, candidate)

        limits = EvidenceLimits(max_events=self.settings.max_events)
        snapshot = await self._sealed_snapshot(evidence, job, limits)
        if snapshot is None:
            return done("skipped", "SOURCE_UNSEALED")
        events = await self._read_events(evidence, snapshot, limits)
        names = used_skills(events, snapshot.skill_observations)
        if not names:
            return done("skipped", "NO_SKILL_USED")

        view = None
        reasons: dict[str, str] = {}
        for name in names:
            key = (snapshot.owner_id, name)
            # Reconcile first: a commit that the host finished since the last
            # review starts the cooldown, and this run is the first to use it.
            pending = await self._pending_reason(mutations, key)
            if pending is not None:
                reasons[name] = pending
                continue
            remaining = self._cooldown.get(key, 0)
            if remaining > 0:
                # The skill changed through this reviewer recently. Runs right
                # after that change mostly show the effect of the reviewer's own
                # edit, so they are not evidence for another edit yet.
                self._cooldown[key] = remaining - 1
                reasons[name] = "COOLDOWN"
                continue
            try:
                candidate_view = await mutations.read_skill(source_ref=snapshot.snapshot_ref, name=name)
            except HostCapabilityError as exc:
                reasons[name] = exc.code
                continue
            if not candidate_view.enabled or candidate_view.owner_id != snapshot.owner_id:
                reasons[name] = "NOT_ELIGIBLE"
                continue
            view = candidate_view
            break
        if view is None:
            code = next(iter(reasons.values()), "NO_ELIGIBLE_SKILL") if len(set(reasons.values())) == 1 else "NO_ELIGIBLE_SKILL"
            return done("skipped", code)

        lines = transcript(events, max_chars=self.settings.max_transcript_chars)
        request = ModelInvocationRequest(
            messages=build_messages(skill_name=view.name, skill_content=view.content, lines=lines),
            model_role=self.settings.model_role,
            purpose="skill-review",
            response_schema=RESPONSE_SCHEMA,
            timeout_seconds=self.settings.timeout_seconds,
        )
        try:
            result = await invoker.invoke(request)
        except ModelInvocationError as exc:
            logger.warning("skill-review: model call for run %s failed: %s", job.run_id, type(exc).__name__)
            return done("failed", "MODEL_FAILED", view.name)

        try:
            draft = parse_draft(
                result.structured_output,
                current_content=view.content,
                cited=(line.seq for line in lines),
                max_bytes=mutations.capabilities.max_main_bytes,
            )
        except DraftRejected as exc:
            return done("skipped", exc.code, view.name)

        record = {
            "evaluator": EVALUATOR_NAME,
            "evaluator_version": EVALUATOR_VERSION,
            "thread_id": job.thread_id,
            "run_id": job.run_id,
            "source_ref": snapshot.snapshot_ref,
            "evidence_revision": snapshot.evidence_revision,
            "skill": view.name,
            "base_revision": view.revision.content_digest,
            "rounds": job.rounds,
            "evidence_seqs": list(draft.evidence_seqs),
            "rationale": draft.rationale,
        }
        try:
            proposal = await mutations.stage(
                source_refs=(snapshot.snapshot_ref,),
                target_ref=view.target_ref,
                expected_revision=view.revision,
                content=draft.content,
                # One run drafts at most one candidate per skill, even if it is queued twice.
                idempotency_key=f"skill-review:{job.run_id}:{view.name}",
            )
        except HostCapabilityError as exc:
            # The host judged the draft itself (front matter, size): a rejected
            # draft, like the local checks. Anything else is a failed review.
            status = "skipped" if exc.code in _DRAFT_REJECTED_BY_HOST else "failed"
            return done(status, f"STAGE_{exc.code}", view.name)

        candidate = Candidate(
            candidate_id=proposal.proposal_id,
            owner_id=proposal.owner_id,
            skill_name=view.name,
            thread_id=job.thread_id,
            run_id=job.run_id,
            rounds=job.rounds,
            rationale=draft.rationale,
            evidence_seqs=draft.evidence_seqs,
            review_id=review_record_id(record),
        )
        self._remember(candidate)
        self._pending[(candidate.owner_id, candidate.skill_name)] = candidate.candidate_id
        return done("staged", "STAGED", view.name, candidate.candidate_id)

    async def _sealed_snapshot(self, evidence: CompletedRunEvidenceReader, job: ReviewJob, limits: EvidenceLimits) -> CompletedRunSnapshot | None:
        """The run's snapshot once sealed; ``None`` if it stays unsealed or partial."""
        delays = (*self.settings.seal_retry_delays, None)
        for delay in delays:
            try:
                snapshot = await evidence.get_snapshot(thread_id=job.thread_id, run_id=job.run_id, limits=limits)
            except HostCapabilityError as exc:
                logger.info("skill-review: no evidence for run %s: %s", job.run_id, exc.code)
                return None
            if snapshot.seal_state == "sealed":
                return snapshot
            if snapshot.seal_state != "pending" or delay is None:
                return None
            await asyncio.sleep(delay)
        return None

    @staticmethod
    async def _read_events(evidence: CompletedRunEvidenceReader, snapshot: CompletedRunSnapshot, limits: EvidenceLimits) -> list[CompletedRunEvent]:
        events: list[CompletedRunEvent] = []
        cursor: str | None = None
        seen: set[str] = set()
        while len(events) < limits.max_events:
            page = await evidence.read_events(snapshot_ref=snapshot.snapshot_ref, cursor=cursor, limits=limits)
            events.extend(page.items)
            if not page.has_more or page.next_cursor is None or page.next_cursor in seen:
                break
            seen.add(page.next_cursor)
            cursor = page.next_cursor
        return events[: limits.max_events]

    async def _pending_reason(self, mutations: SkillMutationService, key: tuple[str, str]) -> str | None:
        """Why the skill cannot get a new draft yet, or ``None`` when its slot is free.

        The slot holds the skill's latest candidate until the host shows how it
        ended. A pending proposal keeps it (``PENDING_CANDIDATE``). An accepted
        commit keeps it until the host finishes or aborts the operation
        (``PUBLISHING``); a finished commit starts the cooldown. A proposal that
        is gone, terminal without a commit, or expired frees it. A transient
        answer such as ``BUSY`` proves nothing, so the skill is skipped this
        time and the slot stays held (``PENDING_UNCONFIRMED``).
        """
        candidate_id = self._pending.get(key)
        if candidate_id is None:
            return None
        candidate = self._candidates.get(candidate_id)
        try:
            if candidate is None or candidate.operation_id is None:
                proposal = await mutations.get_proposal(proposal_id=candidate_id)
                if proposal.state == _PROPOSAL_PENDING and not _expired(proposal.expires_at):
                    return "PENDING_CANDIDATE"
                if not proposal.operation_id or candidate is None:
                    self._release(key, candidate, "discarded" if proposal.state == "DISCARDED" else "expired")
                    return None
                # Committed through a request whose response this cache never saw.
                candidate.operation_id = proposal.operation_id
            operation = await mutations.get_operation(operation_id=candidate.operation_id)
        except HostCapabilityError as exc:
            if exc.code not in _PROPOSAL_GONE:
                return "PENDING_UNCONFIRMED"
            self._release(key, candidate, "expired")
            return None
        self._absorb_commit(candidate, operation)
        return "PUBLISHING" if candidate.state == "publishing" else None

    def _release(self, key: tuple[str, str], candidate: Candidate | None, state: str) -> None:
        self._pending.pop(key, None)
        if candidate is not None and candidate.state == "pending":
            candidate.state = state

    def _remember(self, candidate: Candidate) -> None:
        self._candidates[candidate.candidate_id] = candidate
        if len(self._candidates) <= _MAX_CANDIDATES:
            return
        for candidate_id, old in list(self._candidates.items()):
            if len(self._candidates) <= _MAX_CANDIDATES:
                break
            if old.state != "pending":
                del self._candidates[candidate_id]

    # -- owner decisions ------------------------------------------------------

    def candidates_for(self, owner_id: str) -> list[Candidate]:
        return [candidate for candidate in self._candidates.values() if candidate.owner_id == owner_id]

    def get_candidate(self, candidate_id: str, *, owner_id: str | None = None) -> Candidate:
        candidate = self._candidates.get(candidate_id)
        # Another owner's candidate reads as missing, without disclosing that it exists.
        if candidate is None or (owner_id is not None and candidate.owner_id != owner_id):
            raise SkillReviewError("NO_SUCH_CANDIDATE", candidate_id)
        return candidate

    async def diff(self, candidate_id: str, *, owner_id: str | None = None) -> str:
        """Unified diff of SKILL.md between the frozen baseline and the candidate."""
        self.get_candidate(candidate_id, owner_id=owner_id)
        _, _, mutations = self._require()
        bundle = await mutations.read_proposal_bundle(proposal_id=candidate_id)
        before = next((item.content for item in bundle.baseline if item.path == "SKILL.md"), b"").decode("utf-8", "replace")
        after = next((item.content for item in bundle.candidate if item.path == "SKILL.md"), b"").decode("utf-8", "replace")
        return "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), "a/SKILL.md", "b/SKILL.md"))

    async def apply(self, candidate_id: str, *, owner_id: str | None = None, idempotency_key: str | None = None) -> Any:
        """Publish a candidate: host ``check`` first, then ``commit`` with the review attached.

        The host may be ahead of this cache: a client can lose the response, or
        the caller can be cancelled after the host admitted the commit. So the
        owner-bound proposal is read first. When it already carries an
        operation, a retry returns that operation and never commits twice.
        """
        candidate = self.get_candidate(candidate_id, owner_id=owner_id)
        _, _, mutations = self._require()
        if candidate.state == "pending":
            proposal = await mutations.get_proposal(proposal_id=candidate_id)
            if proposal.operation_id:
                candidate.operation_id = proposal.operation_id
        if candidate.operation_id is not None and candidate.state in {"pending", "publishing", "applied"}:
            operation = await mutations.get_operation(operation_id=candidate.operation_id)
            self._absorb_commit(candidate, operation)
            return operation
        if candidate.state != "pending":
            raise SkillReviewError("NOT_PENDING", f"candidate is {candidate.state}")
        check = await mutations.check(proposal_id=candidate_id)
        if check.decision != "allow":
            raise SkillReviewError("HOST_CHECK_DENIED", f"{check.reason_code} (decision={check.decision})")
        operation = await mutations.commit(
            proposal_id=candidate_id,
            idempotency_key=idempotency_key or f"skill-review-apply:{candidate_id}",
            assessment_ref=AssessmentRef(
                candidate_hash=proposal.candidate_hash,
                base_revision=proposal.base_revision,
                evaluator=EVALUATOR_NAME,
                evaluator_version=EVALUATOR_VERSION,
                report_id=candidate.review_id,
            ),
        )
        self._absorb_commit(candidate, operation)
        return operation

    def _absorb_commit(self, candidate: Candidate, operation: Any) -> None:
        """Move the candidate to the state of its host commit operation."""
        key = (candidate.owner_id, candidate.skill_name)
        candidate.operation_id = operation.operation_id
        holds_slot = self._pending.get(key) == candidate.candidate_id
        if operation.publication in _IN_FLIGHT:
            # Accepted but not finished: keep the skill out of review until the
            # host settles it, so the cooldown can start when it is APPLIED.
            candidate.state = "publishing"
            self._pending.setdefault(key, candidate.candidate_id)
            return
        if holds_slot:
            del self._pending[key]
        if operation.publication in _FINISHED:
            if candidate.state != "applied" and self.settings.cooldown_runs:
                self._cooldown[key] = self.settings.cooldown_runs
            candidate.state = "applied"
        elif operation.publication == _ABORTED:
            candidate.state = "aborted"

    async def discard(self, candidate_id: str, *, owner_id: str | None = None) -> None:
        candidate = self.get_candidate(candidate_id, owner_id=owner_id)
        if candidate.state != "pending":
            raise SkillReviewError("NOT_PENDING", f"candidate is {candidate.state}")
        _, _, mutations = self._require()
        await mutations.discard(proposal_id=candidate_id)
        candidate.state = "discarded"
        self._pending.pop((candidate.owner_id, candidate.skill_name), None)

    async def revert(self, candidate_id: str, *, owner_id: str | None = None, idempotency_key: str | None = None) -> Any:
        """Roll back an applied candidate. The host appends a new operation.

        The candidate follows the publication state of the revert operation:
        ``ABORTED`` leaves the applied revision on disk, so the candidate stays
        ``applied`` and a later call starts a new revert. ``PREPARED`` keeps
        the accepted operation id, and a later call reads its outcome.
        """
        candidate = self.get_candidate(candidate_id, owner_id=owner_id)
        _, _, mutations = self._require()
        if candidate.state == "publishing" and candidate.operation_id is not None:
            self._absorb_commit(candidate, await mutations.get_operation(operation_id=candidate.operation_id))
        if candidate.state in {"reverting", "reverted"} and candidate.revert_operation_id is not None:
            operation = await mutations.get_operation(operation_id=candidate.revert_operation_id)
            self._absorb_revert(candidate, operation)
            if candidate.state != "applied":
                return operation
        if candidate.state != "applied" or candidate.operation_id is None:
            raise SkillReviewError("NOT_APPLIED", f"candidate is {candidate.state}")
        applied = await mutations.get_operation(operation_id=candidate.operation_id)
        operation = await mutations.revert(
            operation_id=candidate.operation_id,
            expected_current_revision=applied.after_revision,
            idempotency_key=idempotency_key or f"skill-review-revert:{candidate_id}:{candidate.revert_attempt}",
        )
        self._absorb_revert(candidate, operation)
        return operation

    @staticmethod
    def _absorb_revert(candidate: Candidate, operation: Any) -> None:
        """Move the candidate to the state of its host revert operation."""
        if operation.publication in _FINISHED:
            candidate.state = "reverted"
            candidate.revert_operation_id = operation.operation_id
        elif operation.publication in _IN_FLIGHT:
            candidate.state = "reverting"
            candidate.revert_operation_id = operation.operation_id
        elif operation.publication == _ABORTED:
            # Nothing was rolled back. A new attempt needs a new host request,
            # because the host returns this ABORTED record for the same key.
            candidate.state = "applied"
            candidate.revert_operation_id = None
            candidate.revert_attempt += 1

    def _require(self) -> tuple[CompletedRunEvidenceReader, ModelInvoker, SkillMutationService]:
        if self._evidence is None or self._invoker is None or self._mutations is None:
            raise SkillReviewError("NOT_STARTED", "service.start(deps) has not bound the host capabilities")
        return self._evidence, self._invoker, self._mutations


def _candidate_view(candidate: Candidate) -> dict[str, Any]:
    return {
        "candidate_id": candidate.candidate_id,
        "skill_name": candidate.skill_name,
        "state": candidate.state,
        "thread_id": candidate.thread_id,
        "run_id": candidate.run_id,
        "rounds": candidate.rounds,
        "rationale": candidate.rationale,
        "evidence_seqs": list(candidate.evidence_seqs),
        "review_id": candidate.review_id,
        "operation_id": candidate.operation_id,
    }


class DecisionRequest(BaseModel):
    model_config = {"extra": "forbid"}
    idempotency_key: str | None = None


_STATUS_BY_CODE = {
    "NO_SUCH_CANDIDATE": 404,
    "NOT_PENDING": 409,
    "NOT_APPLIED": 409,
    "HOST_CHECK_DENIED": 409,
    "NOT_STARTED": 503,
}


def build_router(service: ReviewService) -> APIRouter:
    """The owner's surface: list, inspect, apply, discard and revert candidates.

    The host capabilities are scoped to the extension grant, not to the caller,
    so every route binds the request principal and acts only on that owner's
    candidates.
    """
    router = APIRouter(prefix="/api/extension-skill-review", tags=["skill-review"])

    def _principal(request: Request) -> ExtensionPrincipal:
        principal = resolve_principal(request)
        if principal is None:
            raise HTTPException(status_code=401, detail="authentication required")
        return principal

    async def _guard(coro):
        try:
            return await coro
        except SkillReviewError as exc:
            raise HTTPException(status_code=_STATUS_BY_CODE.get(exc.code, 400), detail=str(exc)) from exc
        except HostCapabilityError as exc:
            status = 404 if exc.code in {"NOT_FOUND", "NOT_FOUND_OR_FORBIDDEN"} else 409
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    @router.get("/health")
    async def health() -> dict[str, Any]:
        return {"ready": service.ready, "threshold": service.settings.threshold, "evaluator": EVALUATOR_NAME, "evaluator_version": EVALUATOR_VERSION}

    @router.get("/candidates")
    async def list_candidates(request: Request) -> dict[str, Any]:
        principal = _principal(request)
        return {"candidates": [_candidate_view(candidate) for candidate in service.candidates_for(principal.user_id)]}

    @router.get("/candidates/{candidate_id}")
    async def read_candidate(candidate_id: str, request: Request) -> dict[str, Any]:
        principal = _principal(request)

        async def work():
            candidate = service.get_candidate(candidate_id, owner_id=principal.user_id)
            view = _candidate_view(candidate)
            if candidate.state == "pending":
                view["diff"] = await service.diff(candidate_id, owner_id=principal.user_id)
            return view

        return await _guard(work())

    @router.post("/candidates/{candidate_id}/apply")
    async def apply_candidate(candidate_id: str, body: DecisionRequest, request: Request) -> dict[str, Any]:
        principal = _principal(request)

        async def work():
            operation = await service.apply(candidate_id, owner_id=principal.user_id, idempotency_key=body.idempotency_key)
            return {"operation_id": operation.operation_id, "publication": operation.publication}

        return await _guard(work())

    @router.post("/candidates/{candidate_id}/discard")
    async def discard_candidate(candidate_id: str, request: Request) -> dict[str, Any]:
        principal = _principal(request)

        async def work():
            await service.discard(candidate_id, owner_id=principal.user_id)
            return {"candidate_id": candidate_id, "state": "discarded"}

        return await _guard(work())

    @router.post("/candidates/{candidate_id}/revert")
    async def revert_candidate(candidate_id: str, body: DecisionRequest, request: Request) -> dict[str, Any]:
        principal = _principal(request)

        async def work():
            operation = await service.revert(candidate_id, owner_id=principal.user_id, idempotency_key=body.idempotency_key)
            return {"operation_id": operation.operation_id, "publication": operation.publication, "reverts": operation.reverts_operation_id}

        return await _guard(work())

    return router
