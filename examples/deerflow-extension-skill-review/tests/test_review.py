"""The background review against a fake host: one tool-heavy run → one candidate for its owner."""

from __future__ import annotations

import asyncio
import json

import pytest
from deerflow_extension_api import ExtensionData, TaskInfo, TaskOutcome, TaskStopDetail
from deerflow_extension_api.runtime_bridge import EXTENSION_TASK_STORE_KEY
from fakes import (
    BASE_MAIN,
    FIXED_MAIN,
    MODEL_DOWN,
    OWNER,
    SKILL,
    FakeEvidence,
    FakeModel,
    FakeMutations,
    deps,
    human,
    revise,
    tool_heavy_run,
    tool_round,
)
from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage

from deerflow_extension_skill_review.reviewer import SYSTEM_PROMPT, review_record_id, transcript
from deerflow_extension_skill_review.service import ReviewJob, ReviewService, ReviewSettings, SkillReviewError
from deerflow_extension_skill_review.trigger import ReviewMiddlewareContributor, ReviewTaskLifecycle, ToolRoundMiddleware

THREAD = "thread-1"
NO_WAIT = (0.0, 0.0, 0.0)


async def _started(*, evidence=None, model=None, mutations=None, **settings) -> tuple[ReviewService, FakeEvidence, FakeModel, FakeMutations]:
    evidence = evidence or FakeEvidence()
    model = model if model is not None else FakeModel(revise())
    mutations = mutations or FakeMutations()
    settings.setdefault("threshold", 1)
    settings.setdefault("seal_retry_delays", NO_WAIT)
    service = ReviewService(ReviewSettings(**settings))
    await service.start(deps(evidence, model, mutations))
    return service, evidence, model, mutations


async def _review(service: ReviewService, run_id: str = "run-1"):
    return await service.review(ReviewJob(thread_id=THREAD, run_id=run_id, rounds=10))


async def _foreground_run(service: ReviewService, rounds: int, run_id: str = "run-1") -> None:
    """Drive a lead run through the real middleware and lifecycle contributions."""
    lifecycle = ReviewTaskLifecycle(service)
    (placement,) = ReviewMiddlewareContributor(service.counter).contribute_middlewares(ExtensionData("app"), _lead_ctx())
    middleware: ToolRoundMiddleware = placement.middleware
    task_store = ExtensionData(run_id)
    info = TaskInfo(task_id=run_id, run_id=run_id, thread_id=THREAD, kind="lead")
    await lifecycle.on_task_start(ExtensionData("app"), task_store, info)
    request = type("Request", (), {"runtime": type("Runtime", (), {"context": {EXTENSION_TASK_STORE_KEY: task_store}})()})()
    for i in range(rounds):

        async def handler(_request, i=i):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "bash", "args": {}, "id": f"c{i}"}])])

        await middleware.awrap_model_call(request, handler)
    stopped = TaskInfo(task_id=run_id, run_id=run_id, thread_id=THREAD, kind="lead", stop=TaskStopDetail(status="success"))
    await lifecycle.on_task_stop(ExtensionData("app"), task_store, stopped, TaskOutcome.COMPLETED)


def _lead_ctx():
    from deerflow_extension_api import AgentBuildContext, AgentScope

    return AgentBuildContext(scope=AgentScope.LEAD)


async def test_a_tool_heavy_run_yields_one_candidate_that_the_owner_applies_and_reverts():
    service, _, model, mutations = await _started(threshold=10)
    try:
        await _foreground_run(service, rounds=10)
        await service.idle()
    finally:
        await service.stop()

    (result,) = service.results
    assert (result.status, result.code, result.skill_name) == ("staged", "STAGED", SKILL)
    assert len(model.requests) == 1
    assert mutations.main[SKILL] == BASE_MAIN, "staging must not touch the live skill"
    assert service.counter.get(THREAD) == 0

    (candidate,) = service.candidates_for(OWNER)
    assert candidate.evidence_seqs == (5, 7)
    assert candidate.rounds == 10

    await service.start(deps(FakeEvidence(), model, mutations))
    try:
        diff = await service.diff(candidate.candidate_id, owner_id=OWNER)
        assert "-Run `python scripts/report.py --fmt csv`." in diff
        assert "+Run `python scripts/report.py --format csv`." in diff

        operation = await service.apply(candidate.candidate_id, owner_id=OWNER)
        assert mutations.main[SKILL] == FIXED_MAIN
        assessment = mutations.operations[operation.operation_id].assessment
        assert assessment.report_id == candidate.review_id
        assert assessment.evaluator == "deerflow-extension-skill-review"

        await service.revert(candidate.candidate_id, owner_id=OWNER)
        assert mutations.main[SKILL] == BASE_MAIN
        assert candidate.state == "reverted"
    finally:
        await service.stop()


async def test_a_run_below_the_threshold_is_not_reviewed():
    service, _, model, _ = await _started(threshold=10)
    try:
        await _foreground_run(service, rounds=9)
        await service.idle()
    finally:
        await service.stop()
    assert list(service.results) == []
    assert model.requests == []
    assert service.counter.get(THREAD) == 9, "the count carries over to the next run in the thread"


async def test_the_reviewer_call_is_host_direct_and_cannot_trigger_another_review():
    """The reviewer uses the host model invoker, which never enters the lead middleware."""
    service, _, model, _ = await _started(threshold=10)
    try:
        await _foreground_run(service, rounds=10)
        await service.idle()
        assert len(model.requests) == 1
        assert service.counter.get(THREAD) == 0
        # Another finished run with no new tool rounds does not review again.
        await _foreground_run(service, rounds=0, run_id="run-2")
        await service.idle()
    finally:
        await service.stop()
    assert len(model.requests) == 1
    assert len(service.results) == 1


async def test_the_prompt_keeps_run_and_skill_data_out_of_the_system_message():
    service, _, model, _ = await _started()
    try:
        await _review(service)
    finally:
        await service.stop()
    system, user = model.requests[0].messages
    assert (system.role, system.content) == ("system", SYSTEM_PROMPT)
    data = json.loads(user.content)
    assert data["skill_name"] == SKILL
    assert data["current_skill_md"] == BASE_MAIN
    assert [line["seq"] for line in data["transcript"]] == list(range(1, 11))
    assert model.requests[0].response_schema["required"] == ["decision", "rationale", "evidence_seqs"]


async def test_evidence_that_seals_late_is_awaited():
    service, evidence, _, _ = await _started(evidence=FakeEvidence(seal_states=("pending", "pending", "sealed")))
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert result.status == "staged"
    assert evidence.snapshot_calls == 3


@pytest.mark.parametrize(("states", "calls"), [(("pending",), 4), (("partial",), 1)])
async def test_unsealed_evidence_is_never_staged(states, calls):
    service, evidence, model, mutations = await _started(evidence=FakeEvidence(seal_states=states))
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert (result.status, result.code) == ("skipped", "SOURCE_UNSEALED")
    assert evidence.snapshot_calls == calls
    assert model.requests == [] and mutations.proposals == {}


async def test_a_run_that_used_no_custom_skill_is_skipped_without_a_model_call():
    events = [human(1, "hello"), tool_round(2, ("bash", {"command": "ls /mnt/skills/public/pdf"}))]
    service, _, model, _ = await _started(evidence=FakeEvidence(events))
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert result.code == "NO_SKILL_USED"
    assert model.requests == []


async def test_a_skill_outside_the_grant_is_refused_by_the_host():
    events = [tool_round(1, ("read_file", {"path": "/mnt/skills/custom/other-skill/SKILL.md"}))]
    service, _, model, mutations = await _started(evidence=FakeEvidence(events))
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert result.code == "NOT_FOUND_OR_FORBIDDEN"
    assert mutations.read_calls == ["other-skill"]
    assert model.requests == []


async def test_a_disabled_skill_is_not_reviewed():
    mutations = FakeMutations()
    mutations.enabled[SKILL] = False
    service, _, model, _ = await _started(mutations=mutations)
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert result.code == "NOT_ELIGIBLE"
    assert model.requests == []


@pytest.mark.parametrize(
    ("output", "code"),
    [
        ({"decision": "no_change", "rationale": "the run went fine", "evidence_seqs": []}, "NO_CHANGE"),
        (revise(seqs=(5, 99)), "UNKNOWN_EVIDENCE"),
        (revise(seqs=()), "NO_EVIDENCE"),
        (revise(content=BASE_MAIN), "UNCHANGED"),
        (revise(content=FIXED_MAIN.replace(f"name: {SKILL}", "name: renamed")), "STAGE_FRONTMATTER_CHANGED"),
        (revise(content=FIXED_MAIN + "x" * 5000), "TOO_LARGE"),
        ({"decision": "revise", "rationale": "", "evidence_seqs": [5]}, "EMPTY_REVISION"),
    ],
)
async def test_an_ungrounded_or_invalid_draft_is_dropped(output, code):
    service, _, _, mutations = await _started(model=FakeModel(output))
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert (result.status, result.code) == ("skipped", code)
    assert mutations.proposals == {}


async def test_a_model_failure_is_contained():
    service, _, _, mutations = await _started(model=FakeModel(MODEL_DOWN))
    try:
        result = await _review(service)
    finally:
        await service.stop()
    assert (result.status, result.code) == ("failed", "MODEL_FAILED")
    assert mutations.proposals == {}


async def test_one_pending_candidate_per_skill_until_the_host_expires_it():
    service, _, model, mutations = await _started(model=FakeModel(revise(), revise()))
    try:
        first = await _review(service, "run-1")
        second = await _review(service, "run-2")
        assert (first.code, second.code) == ("STAGED", "PENDING_CANDIDATE")
        assert len(model.requests) == 1

        mutations.expire(first.candidate_id)
        third = await _review(service, "run-3")
    finally:
        await service.stop()
    assert third.code == "STAGED"
    assert service.get_candidate(first.candidate_id).state == "expired"


async def test_a_reviewer_edit_cools_down_before_the_skill_is_reviewed_again():
    service, _, model, mutations = await _started(model=FakeModel(revise(), revise(content=FIXED_MAIN + "\nCheck `--help` first.\n")), cooldown_runs=2)
    try:
        first = await _review(service, "run-1")
        await service.apply(first.candidate_id, owner_id=OWNER)
        codes = [(await _review(service, f"run-{i}")).code for i in (2, 3, 4)]
    finally:
        await service.stop()
    assert codes == ["COOLDOWN", "COOLDOWN", "STAGED"]
    assert len(model.requests) == 2


async def test_a_denied_host_check_keeps_the_candidate_pending():
    service, _, _, mutations = await _started(mutations=FakeMutations(check_decision="deny"))
    try:
        result = await _review(service)
        with pytest.raises(SkillReviewError, match="HOST_CHECK_DENIED"):
            await service.apply(result.candidate_id, owner_id=OWNER)
    finally:
        await service.stop()
    assert mutations.main[SKILL] == BASE_MAIN
    assert service.get_candidate(result.candidate_id).state == "pending"


async def test_discard_frees_the_slot_and_owner_checks_bind_every_decision():
    service, _, _, mutations = await _started(model=FakeModel(revise(), revise()))
    try:
        result = await _review(service)
        for action in (service.apply, service.discard, service.revert):
            with pytest.raises(SkillReviewError, match="NO_SUCH_CANDIDATE"):
                await action(result.candidate_id, owner_id="someone-else")
        await service.discard(result.candidate_id, owner_id=OWNER)
        assert mutations.proposals[result.candidate_id].state == "DISCARDED"
        with pytest.raises(SkillReviewError, match="NOT_PENDING"):
            await service.apply(result.candidate_id, owner_id=OWNER)
        assert (await _review(service, "run-2")).code == "STAGED"
    finally:
        await service.stop()


async def test_a_run_is_reviewed_once_and_a_full_queue_drops_extra_runs():
    gate = asyncio.Event()

    class SlowModel(FakeModel):
        async def invoke(self, request):
            await gate.wait()
            return await super().invoke(request)

    model = SlowModel(*(revise() for _ in range(3)))
    service, _, _, _ = await _started(model=model, max_queue=1)
    try:
        for run_id in ("run-1", "run-1", "run-2", "run-3"):
            service.counter.add(THREAD)
            service.on_run_completed(thread_id=THREAD, run_id=run_id)
            await asyncio.sleep(0)
        gate.set()
        await service.idle()
    finally:
        await service.stop()
    codes = sorted((result.run_id, result.code) for result in service.results)
    # run-1 runs, the duplicate run-1 is ignored, run-2 waits in the queue, run-3 finds it full.
    assert codes == [("run-1", "STAGED"), ("run-2", "PENDING_CANDIDATE"), ("run-3", "QUEUE_FULL")]


async def test_stop_cancels_an_in_flight_review():
    started = asyncio.Event()

    class HangingModel(FakeModel):
        async def invoke(self, request):
            started.set()
            await asyncio.Event().wait()

    service, _, _, mutations = await _started(model=HangingModel())
    service.counter.add(THREAD)
    service.on_run_completed(thread_id=THREAD, run_id="run-1")
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(service.stop(), 1)
    assert not service.ready
    assert mutations.proposals == {}
    service.counter.add(THREAD)
    service.on_run_completed(thread_id=THREAD, run_id="run-2")  # after stop: dropped, no error


async def test_start_requires_all_three_host_grants():
    service = ReviewService()
    with pytest.raises(SkillReviewError, match="NOT_GRANTED: missing host capabilities: model_invoker, skill_mutations"):
        await service.start(deps(FakeEvidence()))
    assert not service.ready


def test_the_transcript_stays_within_its_budget():
    lines = transcript(tool_heavy_run(), max_chars=200)
    assert lines and lines[0].seq == 1
    assert sum(len(line.text) + 16 for line in lines) <= 200
    assert len(lines) < 10


def test_review_ids_are_content_addressed():
    assert review_record_id({"a": 1, "b": [2]}) == review_record_id({"b": [2], "a": 1})
    assert review_record_id({"a": 1}) != review_record_id({"a": 2})


# -- review feedback on #8948: host states the service must follow --------------


@pytest.mark.parametrize("publication", ["ABORTED", "PREPARED"])
async def test_revert_follows_the_host_publication_state(publication):
    """ABORTED keeps the rollback available; PREPARED keeps the accepted operation for recovery."""
    mutations = FakeMutations()
    mutations.revert_publications = [publication]
    service, _, _, _ = await _started(mutations=mutations)
    try:
        candidate_id = (await _review(service)).candidate_id
        await service.apply(candidate_id, owner_id=OWNER)
        first = await service.revert(candidate_id, owner_id=OWNER)
        candidate = service.get_candidate(candidate_id)
        assert first.publication == publication
        assert mutations.main[SKILL] == FIXED_MAIN, "the revised bytes are still in place"

        if publication == "ABORTED":
            assert candidate.state == "applied"
            second = await service.revert(candidate_id, owner_id=OWNER)
            assert second.operation_id != first.operation_id, "a retry after ABORTED needs a fresh host request"
        else:
            assert (candidate.state, candidate.revert_operation_id) == ("reverting", first.operation_id)
            mutations.finish_publication(first.operation_id)
            second = await service.revert(candidate_id, owner_id=OWNER)
            assert second.operation_id == first.operation_id, "recovery reads the accepted operation, it does not revert twice"
    finally:
        await service.stop()
    assert second.publication == "APPLIED"
    assert mutations.main[SKILL] == BASE_MAIN
    assert service.get_candidate(candidate_id).state == "reverted"
    assert mutations.revert_calls == (2 if publication == "ABORTED" else 1)


async def test_a_busy_host_keeps_the_pending_slot():
    service, _, model, mutations = await _started(model=FakeModel(revise(), revise()))
    try:
        first = await _review(service, "run-1")
        mutations.busy_reads = 1
        busy = await _review(service, "run-2")
        after = await _review(service, "run-3")
    finally:
        await service.stop()
    assert (busy.status, busy.code) == ("skipped", "PENDING_UNCONFIRMED")
    assert after.code == "PENDING_CANDIDATE"
    assert list(mutations.proposals) == [first.candidate_id], "no second draft while the first is PENDING"
    assert len(model.requests) == 1


async def test_an_apply_retry_returns_the_original_operation():
    service, _, _, mutations = await _started()
    try:
        candidate_id = (await _review(service)).candidate_id
        first = await service.apply(candidate_id, owner_id=OWNER)
        retry = await service.apply(candidate_id, owner_id=OWNER)
    finally:
        await service.stop()
    assert retry.operation_id == first.operation_id
    assert mutations.commit_calls == 1


async def test_an_apply_cancelled_after_host_admission_reconciles_on_retry():
    mutations = FakeMutations()
    service, _, _, _ = await _started(mutations=mutations)
    try:
        candidate_id = (await _review(service)).candidate_id
        mutations.cancel_after_commit = True
        with pytest.raises(asyncio.CancelledError):
            await service.apply(candidate_id, owner_id=OWNER)
        assert service.get_candidate(candidate_id).state == "pending", "the cache did not see the commit"
        retry = await service.apply(candidate_id, owner_id=OWNER)
    finally:
        await service.stop()
    assert retry.publication == "APPLIED"
    assert mutations.commit_calls == 1
    assert service.get_candidate(candidate_id).state == "applied"


COMMENTED_MAIN = BASE_MAIN.replace(f"name: {SKILL}\n", f"name: {SKILL}  # owned by the data team\n")


async def test_front_matter_is_judged_by_the_host_like_any_yaml():
    """A body-only revision of a skill whose name line carries a YAML comment is valid."""
    mutations = FakeMutations(skills={SKILL: COMMENTED_MAIN})
    body_only = COMMENTED_MAIN.replace("--fmt csv", "--format csv")
    renamed = body_only.replace(f"name: {SKILL}  #", "name: renamed  #")
    service, _, _, _ = await _started(mutations=mutations, model=FakeModel(revise(content=renamed), revise(content=body_only)))
    try:
        rejected = await _review(service, "run-1")
        staged = await _review(service, "run-2")
    finally:
        await service.stop()
    assert (rejected.status, rejected.code) == ("skipped", "STAGE_FRONTMATTER_CHANGED")
    assert (staged.status, staged.code) == ("staged", "STAGED")


# -- review feedback on #8948, round 2: cooldown after a commit the host finishes later --


async def _reviews(service: ReviewService, *runs: str) -> list[str]:
    return [(await _review(service, run)).code for run in runs]


async def test_cooldown_starts_when_a_lost_apply_response_is_reconciled():
    """The host committed, the caller never saw it: the next runs still consume the cooldown."""
    mutations = FakeMutations()
    model = FakeModel(revise(), revise(content=FIXED_MAIN + "\nCheck `--help` first.\n"))
    service, _, _, _ = await _started(mutations=mutations, model=model, cooldown_runs=2)
    try:
        candidate_id = (await _review(service, "run-1")).candidate_id
        mutations.cancel_after_commit = True
        with pytest.raises(asyncio.CancelledError):
            await service.apply(candidate_id, owner_id=OWNER)
        codes = await _reviews(service, "run-2", "run-3", "run-4")
    finally:
        await service.stop()
    assert codes == ["COOLDOWN", "COOLDOWN", "STAGED"]
    assert service.get_candidate(candidate_id).state == "applied"


async def test_cooldown_starts_when_recovery_finishes_a_prepared_commit():
    """A PREPARED commit holds the skill; the runs after recovery marks it APPLIED consume the cooldown."""
    mutations = FakeMutations()
    mutations.commit_publications = ["PREPARED"]
    model = FakeModel(revise(), revise(content=FIXED_MAIN + "\nCheck `--help` first.\n"))
    service, _, _, _ = await _started(mutations=mutations, model=model, cooldown_runs=2)
    try:
        candidate_id = (await _review(service, "run-1")).candidate_id
        operation = await service.apply(candidate_id, owner_id=OWNER)
        assert (operation.publication, service.get_candidate(candidate_id).state) == ("PREPARED", "publishing")
        while_publishing = await _reviews(service, "run-2")
        mutations.finish_publication(operation.operation_id)
        after_recovery = await _reviews(service, "run-3", "run-4", "run-5")
    finally:
        await service.stop()
    assert while_publishing == ["PUBLISHING"]
    assert after_recovery == ["COOLDOWN", "COOLDOWN", "STAGED"]
    assert service.get_candidate(candidate_id).state == "applied"
    assert len(model.requests) == 2
