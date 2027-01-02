"""Real AgentRuns admission and SQL fencing for native batch follow-ups."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.types import interrupt
from test_batch_dependencies import create, finish
from test_batch_dependencies import repo as _repo_fixture
from test_extension_agent_runs import host as _host_fixture
from test_extension_agent_runs import runtime as _runtime_fixture

host = _host_fixture
runtime = _runtime_fixture
repo = _repo_fixture
SELECTED_SCOPE = {"version": 1, "mode": "selected", "dataset_ids": ["approved"], "document_filters": [{"dataset_id": "approved", "document_ids": ["one"]}]}


def graph_factory(factory, answer, schema=MessagesState):
    def build(*, config):
        graph = StateGraph(schema)
        graph.add_node("answer", answer)
        graph.set_entry_point("answer")
        graph.set_finish_point("answer")
        return replace(factory(config=config), graph=graph.compile())

    return build


@pytest_asyncio.fixture
async def batch_host(runtime, repo, monkeypatch, request):
    from app.gateway import services
    from app.subagent_batches.continuation import BatchContinuations
    from deerflow.config.subagent_batches_config import SubagentBatchesConfig
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.persistence.engine import get_session_factory
    from deerflow.persistence.run.sql import RunRepository
    from deerflow.runtime import RunManager
    from deerflow.subagents.batch_runtime import BatchSubmitRequest
    from deerflow.subagents.batch_service import SubagentBatchService

    settings = dict(getattr(request, "param", {}))
    pause_source = settings.pop("pause_source", False)
    runs, state, request, _, _ = runtime
    sf = get_session_factory()
    state.run_store = RunRepository(sf)
    state.run_manager = RunManager(store=state.run_store)
    state.subagent_batch_repo = repo
    entered, release = asyncio.Event(), asyncio.Event()
    factory = services.resolve_agent_factory("lead_agent")

    async def answer(state):
        text = state["messages"][-1].content
        if text == "source":
            entered.set()
            await release.wait()
            if pause_source:
                interrupt("Approve write?")
        return {"messages": [AIMessage(content="finished:" + text)]}

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, answer))
    thread = await runs.create_thread(thread_id="native-batch-followup")
    source = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "source"}]})
    await asyncio.wait_for(entered.wait(), 5)
    controller = BatchContinuations(request.app)
    owner = str(request.state.user.id)
    thread_row = await state.thread_store.get(thread, user_id=owner)
    submission = BatchSubmitRequest(
        owner,
        thread,
        source.run_id,
        "call",
        "submission",
        "Process records",
        "general-purpose",
        [{"key": "a", "prompt": "Read A"}],
        1,
        1,
        {"thread_incarnation": thread_row["incarnation"]},
        continuation="Write the requested summary",
        continuation_authority=runs,
        continuation_context={"goal": None, "context": {"mode": "flash", "locale": "en-US", **settings}, "config": {"recursion_limit": 99}},
    )
    service = SubagentBatchService(
        repository=repo,
        config=SubagentBatchesConfig(enabled=True, max_attempts=1),
        runtime_config=SubagentRuntimeConfig(),
        prepare_continuation=controller.prepare,
        dispatch_continuation=controller.dispatch,
        cancel_continuation=controller.cancel,
    )
    state.subagent_batch_service = service
    await service.submit(submission)
    release.set()
    expected = "waiting_for_input" if pause_source else "success"
    assert (await runs.wait(thread_id=thread, run_id=source.run_id, timeout=5)).status == expected
    now = datetime.now(UTC)
    item = (await repo.claim_items(now=now, lease_owner="item-worker", lease_seconds=120, limit=1))[0]
    await repo.finalize_item(
        item["id"], lease_owner="item-worker", succeeded=True, result="Source read", result_preview="Source read", result_truncated=False, error=None, stop_reason=None, token_usage=None, model_name="fixture", completed_at=now
    )
    claimed = (await repo.claim_continuations(now=datetime.now(UTC), lease_owner="continuation-worker", lease_seconds=120))[0]
    try:
        yield controller, claimed, repo, runs, state, request
    finally:
        release.set()
        await state.run_manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_host", [{"pause_source": True}], indirect=True)
async def test_followup_survives_native_pause_until_source_resumes(batch_host):
    controller, batch, repo, runs, state, _ = batch_host
    thread, owner = batch["thread_id"], batch["user_id"]
    service = state.subagent_batch_service

    await service._continue_batch(batch, "continuation-worker")
    assert (await repo.get_batch(batch["id"], user_id=owner))["continuation_status"] == "dispatching"
    assert await repo.continuation_run_id(batch["id"], user_id=owner) is None

    resumed = await runs.resume(thread_id=thread, resume="yes")
    assert (await runs.wait(thread_id=thread, run_id=resumed.run_id, timeout=5)).status == "success"
    # Advance the claim clock beyond the original lease without sleeping.
    (retry,) = await repo.claim_continuations(now=datetime.now(UTC) + timedelta(seconds=121), lease_owner="retry", lease_seconds=120)
    await service._continue_batch(retry, "retry")
    current = await repo.get_batch(batch["id"], user_id=owner)
    assert current["continuation_status"] == "dispatched"
    run_id = current["continuation_run_id"]
    assert (await runs.wait(thread_id=thread, run_id=run_id, timeout=5)).status == "success"
    assert await controller.dispatch(retry) == {"status": "dispatched", "run_id": run_id}


@pytest.mark.asyncio
async def test_followup_waits_for_native_pause_in_later_goal_run(batch_host, monkeypatch):
    from app.gateway import services
    from deerflow.agents.thread_state import ThreadState
    from deerflow.runtime.goal import build_goal_state, write_thread_goal

    controller, batch, repo, runs, state, _ = batch_host
    thread = batch["thread_id"]
    goal = build_goal_state("Finish the requested work", max_continuations=2)
    goal["last_evaluation"] = {"blocker": "external_wait", "stand_down_reason": "blocked:external_wait"}
    await write_thread_goal(state.checkpointer, thread, goal)
    batch["continuation"]["goal"] = {key: goal[key] for key in ("created_at", "status", "objective")}

    async def answer(values):
        interrupt("Approve write?")
        return {"messages": [AIMessage(content="Saved")]}

    factory = services.resolve_agent_factory("lead_agent")
    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, answer, ThreadState))
    paused = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "Save progress"}]})
    assert (await runs.wait(thread_id=thread, run_id=paused.run_id, timeout=5)).status == "waiting_for_input"
    assert await controller.dispatch(batch) == {"status": "waiting"}
    assert await repo.continuation_run_id(batch["id"], user_id=batch["user_id"]) is None


@pytest.mark.asyncio
async def test_followup_runs_once_and_reconciles_an_unknown_admission(batch_host):
    controller, batch, repo, runs, state, _ = batch_host
    first = await controller.dispatch(batch)
    assert first["status"] == "dispatched"
    assert (await runs.wait(thread_id=batch["thread_id"], run_id=first["run_id"], timeout=5)).status == "success"
    # Simulate the batch worker losing the admission response before receipt persistence.
    second = await controller.dispatch(batch)
    assert second == first
    record = await state.run_manager.get(first["run_id"])
    assert record.kwargs["config"]["recursion_limit"] == 99
    assert record.metadata["deerflow_origin"]["kind"] == "subagent_batch"
    assert await repo.finish_continuation(batch["id"], lease_owner="continuation-worker", status="dispatched", run_id=first["run_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_host", [{"model_name": "parent", "model_selection_requested": "parent", "subagent_model_name": "child"}], indirect=True)
async def test_followup_preserves_explicit_model_controls(batch_host):
    context = batch_host[1]["continuation"]["context"]
    assert context["model_selection_requested"] == context["model_name"] == "parent"
    assert context["subagent_model_name"] == "child"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "supersede", "source_error"])
async def test_batch_followup_controls_fence_a_launch_already_in_flight(batch_host, monkeypatch, action):
    from types import SimpleNamespace

    from app.gateway import services

    controller, batch, repo, _, state, _ = batch_host
    reached, release = asyncio.Event(), asyncio.Event()
    start = services.start_run

    async def delayed(*args, **kwargs):
        reached.set()
        await release.wait()
        return await start(*args, **kwargs)

    monkeypatch.setattr(services, "start_run", delayed)
    launch = asyncio.create_task(controller.dispatch(batch))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        if action == "cancel":
            await repo.cancel_batch(batch["id"], user_id=batch["user_id"])
        elif action == "source_error":
            await controller.source_finished(SimpleNamespace(run_id=batch["run_id"], thread_id=batch["thread_id"], status="error", stop_reason=None))
        else:
            from app.gateway.routers.threads import ThreadGoalRequest, set_thread_goal
            from deerflow.runtime.user_context import reset_current_user, set_current_user

            request = batch_host[-1]
            token = set_current_user(request.state.user)
            try:
                await set_thread_goal(batch["thread_id"], ThreadGoalRequest(objective="The user's replacement goal"), request)
            finally:
                reset_current_user(token)
        release.set()
        assert await launch is None
        assert await repo.continuation_run_id(batch["id"], user_id=batch["user_id"]) is None
    finally:
        release.set()
        await asyncio.gather(launch, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["success", "error"])
async def test_followup_waits_for_committed_source_success(batch_host, monkeypatch, terminal_status):
    from app.gateway import services
    from deerflow.runtime.runs.schemas import RunStatus

    controller, previous, repo, runs, state, _ = batch_host
    thread_id, owner = previous["thread_id"], previous["user_id"]
    source = await state.run_manager.create_or_reject(thread_id, user_id=owner)
    await create(repo, [{"key": "b", "prompt": "Read B"}], user_id=owner, thread_id=thread_id, run_id=source.run_id, continuation=previous["continuation"])
    now = datetime.now(UTC)
    (item,) = await repo.claim_items(now=now, lease_owner="worker", lease_seconds=120, limit=1)
    assert await finish(repo, item)
    (batch,) = await repo.claim_continuations(now=now, lease_owner="continuation-worker", lease_seconds=120)
    # Mirror the worker's staged success while the durable row still owns the thread slot.
    await state.run_manager.set_status_if_not_cancelled(source.run_id, RunStatus.success, persist=False)
    assert (await state.run_store.get(source.run_id, user_id=owner))["status"] == "pending"
    outcome = RunStatus(terminal_status)
    start_run = services.start_run

    async def commit_before_admission(*args, **kwargs):
        # A worker that attempts admission from a staged success can see the slot released by an error.
        await state.run_manager.set_status_if_not_cancelled(source.run_id, outcome)
        return await start_run(*args, **kwargs)

    with monkeypatch.context() as staged:
        staged.setattr(services, "start_run", commit_before_admission)
        run_view = AsyncMock(wraps=state.run_manager.get)
        source_store = AsyncMock(wraps=state.run_store.get)
        staged.setattr(state.run_manager, "get", run_view)
        staged.setattr(state.run_store, "get", source_store)
        await state.subagent_batch_service._continue_batch(batch, "continuation-worker")
        run_view.assert_not_awaited()
        source_store.assert_awaited_once_with(source.run_id, user_id=owner)

    premature_run_id = await repo.continuation_run_id(batch["id"], user_id=owner)
    if premature_run_id is not None:
        premature_run = await state.run_manager.get(premature_run_id, user_id=owner)
        await asyncio.wait_for(asyncio.shield(premature_run.task), 5)
    assert premature_run_id is None
    assert (await repo.get_batch(batch["id"], user_id=owner))["continuation_status"] == "pending"
    assert (await state.run_store.get(source.run_id, user_id=owner))["status"] == "pending"

    await state.run_manager.set_status_if_not_cancelled(source.run_id, outcome)
    (retry,) = await repo.claim_continuations(now=datetime.now(UTC), lease_owner="retry", lease_seconds=120)
    await state.subagent_batch_service._continue_batch(retry, "retry")
    current = await repo.get_batch(batch["id"], user_id=owner)
    assert current["status"] == "completed"
    assert current["counts"]["succeeded"] == 1
    if terminal_status == "error":
        assert current["continuation_status"] == "suppressed"
        assert await repo.continuation_run_id(batch["id"], user_id=owner) is None
    else:
        assert current["continuation_status"] == "dispatched"
        run_id = await repo.continuation_run_id(batch["id"], user_id=owner)
        assert run_id == current["continuation_run_id"]
        assert (await runs.wait(thread_id=thread_id, run_id=run_id, timeout=5)).status == "success"


@pytest.mark.asyncio
async def test_source_error_stops_admitted_followup_with_lost_reply(batch_host, monkeypatch):
    from types import SimpleNamespace

    from app.gateway import services

    controller, batch, repo, runs, state, _ = batch_host
    running, finish_run = asyncio.Event(), asyncio.Event()
    start_run = services.start_run
    factory = services.resolve_agent_factory("lead_agent")

    async def hold_followup(_values):
        running.set()
        await finish_run.wait()
        return {"messages": [AIMessage(content="finished follow-up")]}

    async def start_without_reply(*args, **kwargs):
        await start_run(*args, **kwargs)
        raise OSError("admission reply lost")

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, hold_followup))
    monkeypatch.setattr(services, "start_run", start_without_reply)
    try:
        await state.subagent_batch_service._continue_batch(batch, "continuation-worker")
        await asyncio.wait_for(running.wait(), 5)
        run_id = await repo.continuation_run_id(batch["id"], user_id=batch["user_id"])
        assert run_id is not None
        assert (await repo.get_batch(batch["id"], user_id=batch["user_id"]))["continuation_status"] == "dispatching"

        # Model error cleanup with a follow-up that was already admitted by an earlier dispatcher.
        await controller.source_finished(SimpleNamespace(run_id=batch["run_id"], thread_id=batch["thread_id"], status="error", stop_reason=None))

        current = await repo.get_batch(batch["id"], user_id=batch["user_id"])
        assert current["continuation_status"] == "suppressed"
        assert current["status"] == "completed"
        assert current["counts"]["succeeded"] == 1
        assert (await state.run_manager.get(run_id, user_id=batch["user_id"])).abort_event.is_set()
        assert (await runs.wait(thread_id=batch["thread_id"], run_id=run_id, timeout=5)).status == "interrupted"
    finally:
        finish_run.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", ["session", "runs:read"])
async def test_revoked_original_authority_cannot_launch_followup(batch_host, monkeypatch, revoked):
    controller, batch, repo, _, state, request = batch_host
    if revoked == "session":
        state.agent_runs_host.load_user.return_value = request.state.user.model_copy(update={"token_version": request.state.user.token_version + 1})
    else:
        permissions = [permission for permission in request.state.auth.permissions if permission != revoked]
        monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=permissions))
    assert await controller.dispatch(batch) == {"status": "suppressed"}
    assert await repo.continuation_run_id(batch["id"], user_id=batch["user_id"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repo", "scope"),
    [
        ("sqlite", {"version": 1, "mode": "disabled"}),
        ("sqlite", SELECTED_SCOPE),
        # Both backends store the scope in the same JSON column, so the nested one is enough here.
        ("postgres", SELECTED_SCOPE),
    ],
    ids=["sqlite-scope0", "sqlite-scope1", "postgres-scope1"],
    indirect=["repo"],
)
async def test_resumed_native_batch_preserves_admitted_scope_in_followup(batch_host, monkeypatch, scope):
    from types import SimpleNamespace

    from langgraph.runtime import Runtime
    from test_batch_task_tool import tool_module

    from app.gateway import services
    from deerflow.config.app_config import AppConfig, set_app_config
    from deerflow.config.subagent_batches_config import SubagentBatchesConfig
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.knowledge_scope import KNOWLEDGE_SCOPE_KEY, KNOWLEDGE_SCOPE_RUNTIME_KEY
    from deerflow.subagents.batch_service import SubagentBatchService

    controller, _, repo, runs, state, request = batch_host
    set_app_config(
        AppConfig.model_validate(
            {
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                "knowledge_base": {"enabled": True},
                "tools": [{"name": "knowledge_search", "group": "knowledge", "use": "deerflow.community.ragflow.tools:knowledge_search_tool"}],
            }
        )
    )
    service = SubagentBatchService(repository=repo, config=SubagentBatchesConfig(enabled=True), runtime_config=SubagentRuntimeConfig(), prepare_continuation=controller.prepare, dispatch_continuation=controller.dispatch)
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: service)
    observed = []
    factory = services.resolve_agent_factory("lead_agent")

    async def answer(values, runtime: Runtime, config):
        if values["messages"][-1].content == "scoped work":
            interrupt("Continue?")
            record = await state.run_manager.get(runtime.context["run_id"])
            assert record.kwargs["input"] is None
            dispatch = AIMessage(content="", id="scoped-batch-dispatch", tool_calls=[{"name": "batch_task", "id": "scoped-call", "args": {}}])
            command = await tool_module.batch_task.coroutine(
                title="Scoped batch",
                items=[tool_module.BatchTaskItem(key="a", prompt="Read authorized records")],
                subagent_type="general-purpose",
                runtime=SimpleNamespace(context=runtime.context, state={**values, "messages": [*values["messages"], dispatch]}, config=config),
                tool_call_id="scoped-call",
                continuation="Present the result",
            )
            assert command.update["messages"][0].status != "error", command.update["messages"][0].content
        observed.append(runtime.context.get(KNOWLEDGE_SCOPE_RUNTIME_KEY))
        return {"messages": [AIMessage(content="Finished")]}

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, answer))
    thread = await runs.create_thread(thread_id="scoped-resume")
    # Hold the pause write until wait() has observed the still-active database row.
    paused, release = asyncio.Event(), asyncio.Event()
    update_status = state.run_store.update_status
    get_run = state.run_store.get

    async def hold_pause(run_id, status, **kwargs):
        if status == "waiting_for_input":
            paused.set()
            await release.wait()
        return await update_status(run_id, status, **kwargs)

    async def observe_poll(run_id, **kwargs):
        row = await get_run(run_id, **kwargs)
        if run_id == first.run_id and row["status"] == "running":
            release.set()
        return row

    with monkeypatch.context() as staged:
        staged.setattr(state.run_store, "update_status", hold_pause)
        try:
            first = await runs.start(thread_id=thread, input={"messages": [{"role": "user", "content": "scoped work", "additional_kwargs": {KNOWLEDGE_SCOPE_KEY: scope}}]})
            await asyncio.wait_for(paused.wait(), 5)
            assert (await runs.get(thread_id=thread, run_id=first.run_id)).status == "waiting_for_input"
            staged.setattr(state.run_store, "get", observe_poll)
            assert (await runs.wait(thread_id=thread, run_id=first.run_id, timeout=5)).status == "waiting_for_input"
            assert release.is_set()
            assert (await get_run(first.run_id, user_id=str(request.state.user.id)))["status"] == "waiting_for_input"
        finally:
            release.set()
    resumed = await runs.resume(thread_id=thread, resume="yes")
    assert (await runs.wait(thread_id=thread, run_id=resumed.run_id, timeout=5)).status == "success"
    assert observed == [scope]
    now = datetime.now(UTC)
    item = (await repo.claim_items(now=now, lease_owner="scoped-worker", lease_seconds=120, limit=1))[0]
    await repo.finalize_item(item["id"], lease_owner="scoped-worker", succeeded=True, result="Done", result_preview="Done", result_truncated=False, error=None, stop_reason=None, token_usage=None, model_name="fixture", completed_at=now)
    batch = (await repo.claim_continuations(now=datetime.now(UTC), lease_owner="scoped-followup", lease_seconds=120))[0]
    assert batch["continuation"]["knowledge_scope"] == scope
    launched = await controller.dispatch(batch)
    assert (await runs.wait(thread_id=thread, run_id=launched["run_id"], timeout=5)).status == "success"
    assert observed == [scope, scope]


@pytest.mark.asyncio
async def test_followup_waits_for_an_actual_answer_without_a_goal(batch_host, monkeypatch):
    from langchain_core.messages import ToolMessage

    from app.gateway import services
    from deerflow.agents.human_input import extract_unanswered_human_input_request

    controller, batch, repo, runs, state, _ = batch_host
    factory = services.resolve_agent_factory("lead_agent")
    question = {"kind": "human_input_request", "request_id": "recipient", "question": "Which recipient?", "source": "ask_clarification"}

    async def answer(values):
        if values["messages"][-1].content == "ask":
            return {
                "messages": [
                    AIMessage(content="", tool_calls=[{"name": "ask_clarification", "args": {}, "id": "ask"}]),
                    ToolMessage(content="Which recipient?", tool_call_id="ask", name="ask_clarification", artifact={"human_input": question}),
                ]
            }
        return {"messages": [AIMessage(content="Understood")]}

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, answer))

    async def ask():
        asked = await runs.start(thread_id=batch["thread_id"], input={"messages": [{"role": "user", "content": "ask"}]})
        assert (await runs.wait(thread_id=batch["thread_id"], run_id=asked.run_id, timeout=5)).status == "success"
        record = await state.run_manager.get(asked.run_id)
        # The worker attaches the question after it commits the status.
        await asyncio.wait_for(asyncio.shield(record.task), 5)
        assert record.human_input_request == question

    await ask()
    assert await controller.dispatch(batch) == {"status": "waiting"}
    # Waiting keeps the claim until its lease expires instead of every poll.
    await state.subagent_batch_service._continue_batch(batch, "continuation-worker")
    assert await repo.claim_continuations(now=datetime.now(UTC), lease_owner="poller", lease_seconds=120) == []
    assert await repo.continuation_run_id(batch["id"], user_id=batch["user_id"]) is None
    pending = await runs.get_state(thread_id=batch["thread_id"])
    assert extract_unanswered_human_input_request(pending["values"]["messages"]) == question
    answered = await runs.start(thread_id=batch["thread_id"], input={"messages": [{"role": "user", "content": "Use the team inbox"}]})
    assert (await runs.wait(thread_id=batch["thread_id"], run_id=answered.run_id, timeout=5)).status == "success"
    launched = await controller.dispatch(batch)
    assert (await runs.wait(thread_id=batch["thread_id"], run_id=launched["run_id"], timeout=5)).status == "success"
    assert await controller.dispatch(batch) == launched


@pytest.mark.asyncio
async def test_source_completion_preserves_existing_hard_stop_policy(batch_host):
    from types import SimpleNamespace

    from deerflow.config.subagent_batches_config import SubagentBatchesConfig
    from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
    from deerflow.subagents.batch_service import SubagentBatchService

    controller, batch, repo, _, state, _ = batch_host
    state.subagent_batch_service = SubagentBatchService(repository=repo, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig(), cancel_continuation=controller.cancel)
    for index, (status, reason, cancelled) in enumerate(
        [
            ("interrupted", None, True),
            ("success", "token_capped", True),
            ("error", "token_capped", True),
            ("success", "loop_capped", True),
            ("error", "loop_capped", True),
            ("success", "subagent_limit_capped", False),
        ]
    ):
        # Each outcome gets its own source run with a finished batch and a claimed follow-up.
        source = await create(
            repo,
            [{"key": "a", "prompt": "Read A"}],
            batch_id=f"batch-{index}",
            submission_key=f"run-{index}:call",
            user_id=batch["user_id"],
            thread_id=batch["thread_id"],
            run_id=f"run-{index}",
            continuation=batch["continuation"],
        )
        (item,) = await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=120, limit=1)
        assert await finish(repo, item)
        (claimed,) = await repo.claim_continuations(now=datetime.now(UTC), lease_owner="continuation-worker", lease_seconds=120)
        assert claimed["id"] == source["id"]

        await controller.source_finished(SimpleNamespace(run_id=claimed["run_id"], thread_id=batch["thread_id"], status=status, stop_reason=reason))
        current = await repo.get_batch(source["id"], user_id=batch["user_id"])
        assert (current["continuation_status"] == "cancelled") is cancelled, (status, reason)


@pytest.mark.asyncio
async def test_source_rollback_cancels_running_and_pending_batch_items(batch_host, monkeypatch):
    from app.gateway import services
    from deerflow.runtime.runs.manager import CancelOutcome

    controller, completed, repo, runs, state, _ = batch_host
    thread_id, owner = completed["thread_id"], completed["user_id"]
    started, release = asyncio.Event(), asyncio.Event()
    factory = services.resolve_agent_factory("lead_agent")

    async def hold_source(_values):
        started.set()
        await release.wait()
        return {"messages": [AIMessage(content="finished source")]}

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, hold_source))
    state.batch_continuations = controller
    source = await runs.start(thread_id=thread_id, input={"messages": [{"role": "user", "content": "start another batch"}]})
    try:
        await asyncio.wait_for(started.wait(), 5)
        batch = await create(
            repo,
            [{"key": "b", "prompt": "Read B"}, {"key": "c", "prompt": "Read C"}],
            user_id=owner,
            thread_id=thread_id,
            run_id=source.run_id,
            continuation=completed["continuation"],
            max_live_items=1,
            max_running_items=1,
        )
        now = datetime.now(UTC)
        (first,) = await repo.claim_items(now=now, lease_owner="worker", lease_seconds=120, limit=1)
        assert await repo.mark_item_running(first["id"], lease_owner="worker", now=now)
        record = await state.run_manager.get(source.run_id, user_id=owner)

        assert await state.run_manager.cancel(source.run_id, action="rollback") == CancelOutcome.cancelled
        await asyncio.wait_for(asyncio.shield(record.task), 5)

        stored = await state.run_store.get(source.run_id, user_id=owner)
        assert (stored["status"], stored["cancel_action"]) == ("error", "rollback")
        current = await repo.get_batch(batch["id"], user_id=owner)
        assert (current["status"], current["continuation_status"]) == ("cancelled", "cancelled")
        assert current["counts"]["cancelled"] == 2
        assert await repo.claim_items(now=datetime.now(UTC), lease_owner="next", lease_seconds=120, limit=1) == []
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", [None, "recursion_capped"])
async def test_source_error_preserves_accepted_items_and_suppresses_followups(batch_host, stop_reason):
    from types import SimpleNamespace

    from app.gateway.deps import _run_completion_hook

    controller, completed, repo, _, _, _ = batch_host
    owner = completed["user_id"]
    active = await create(
        repo,
        [{"key": "b", "prompt": "Read B"}, {"key": "c", "prompt": "Read C"}],
        user_id=owner,
        thread_id=completed["thread_id"],
        run_id=completed["run_id"],
        continuation=completed["continuation"],
        max_live_items=1,
        max_running_items=1,
    )
    now = datetime.now(UTC)
    (first,) = await repo.claim_items(now=now, lease_owner="worker", lease_seconds=120, limit=1)
    assert await repo.mark_item_running(first["id"], lease_owner="worker", now=now)

    hook = _run_completion_hook(scheduled_task_service=None, batch_continuations=controller)
    await hook(SimpleNamespace(run_id=completed["run_id"], thread_id=completed["thread_id"], status="error", stop_reason=stop_reason))

    current = await repo.get_batch(active["id"], user_id=owner)
    assert current["status"] == "running"
    assert current["continuation_status"] == "suppressed"
    items = await repo.list_items(active["id"], user_id=owner)
    assert [(item["status"], item["error"]) for item in items] == [("running", None), ("pending", None)]

    current = await repo.get_batch(completed["id"], user_id=owner)
    assert current["status"] == "completed"
    assert current["counts"]["succeeded"] == 1
    assert current["continuation_status"] == "suppressed"
    assert not await repo.finish_continuation(completed["id"], lease_owner="continuation-worker", status="dispatched", run_id="late")

    assert await finish(repo, first)
    (second,) = await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=120, limit=1)
    assert second["item_key"] == "c"
    assert await finish(repo, second)
    assert (await repo.get_batch(active["id"], user_id=owner))["status"] == "completed"
    assert await repo.claim_continuations(now=datetime.now(UTC), lease_owner="next", lease_seconds=120) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repo", "ending"),
    [
        *(("sqlite", ending) for ending in ("assistant-reply", "tool-only", "empty-reply", "thinking-only")),
        # The last three endings differ only in the reply the worker reads, not in any SQL.
        *(("postgres", ending) for ending in ("assistant-reply", "tool-only")),
    ],
    indirect=["repo"],
)
async def test_worker_wakes_the_same_waiting_goal_and_accounts_once(batch_host, monkeypatch, ending):
    from app.gateway import services
    from deerflow.agents.thread_state import ThreadState
    from deerflow.runtime.goal import build_goal_state, write_thread_goal
    from deerflow.subagents.batch_runtime import BatchSubmitRequest

    tool_only = ending != "assistant-reply"
    controller, batch, repo, runs, state, _ = batch_host
    goal = build_goal_state("Finish the requested work", max_continuations=2)
    goal["last_evaluation"] = {"blocker": "external_wait", "stand_down_reason": "blocked:external_wait"}
    await write_thread_goal(state.checkpointer, batch["thread_id"], goal)
    batch["continuation"]["goal"] = {key: goal[key] for key in ("created_at", "status", "objective")}
    observed = []
    evaluations = []
    factory = services.resolve_agent_factory("lead_agent")

    async def answer(values):
        observed.append(values["goal"]["continuation_count"])
        if tool_only and len(observed) == 1:
            (source,) = await state.run_manager.list_by_thread(batch["thread_id"], user_id=batch["user_id"], limit=1)
            await state.subagent_batch_service.submit(
                BatchSubmitRequest(
                    batch["user_id"],
                    batch["thread_id"],
                    source.run_id,
                    "second",
                    "second",
                    "Second batch",
                    "general-purpose",
                    [{"key": "b", "prompt": "Read B"}],
                    1,
                    1,
                    {"thread_incarnation": batch["continuation"]["thread_incarnation"]},
                    continuation="Combine results",
                    continuation_authority=runs,
                    continuation_context={"goal": batch["continuation"]["goal"]},
                )
            )
            call_id = f"batch-{len(observed)}"
            call = AIMessage(content="", tool_calls=[{"name": "batch_task", "args": {}, "id": call_id}])
            messages = [call, ToolMessage(content="Second batch submitted", name="batch_task", tool_call_id=call_id)]
            if ending == "empty-reply":
                messages.append(AIMessage(content=""))
            elif ending == "thinking-only":
                messages.append(AIMessage(content=[{"type": "thinking", "thinking": "Waiting for the second batch."}]))
            return {"messages": messages}
        return {"messages": [AIMessage(content="The requested work is finished.")]}

    async def evaluated(*args, **kwargs):
        evaluations.append(True)
        if tool_only and len(observed) == 1:
            return {"satisfied": False, "blocker": "goal_not_met_yet", "reason": "Summary missing"}
        return {"satisfied": True, "blocker": "none", "reason": "The controlled work finished"}

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, answer, ThreadState))
    monkeypatch.setattr("deerflow.runtime.runs.worker.create_goal_evaluator_model", lambda **_: None)
    monkeypatch.setattr("deerflow.runtime.runs.worker.evaluate_goal_completion", evaluated)
    launched = await controller.dispatch(batch)
    assert launched["status"] == "dispatched"
    assert (await runs.wait(thread_id=batch["thread_id"], run_id=launched["run_id"], timeout=5)).status == "success"
    # The worker can report success before it writes the goal outcome.
    record = await state.run_manager.get(launched["run_id"], user_id=batch["user_id"])
    assert record is not None and record.task is not None
    await asyncio.wait_for(asyncio.shield(record.task), timeout=5)
    result = await runs.get_state(thread_id=batch["thread_id"])
    if tool_only:
        assert not evaluations
        goal = result["values"]["goal"]
        assert goal["continuation_count"] == 1
        assert goal["last_evaluation"]["blocker"] == "external_wait"
        assert goal["last_evaluation"]["stand_down_reason"] == "blocked:external_wait"
        assert goal["last_evaluation"]["reason"] == "No durable assistant end-of-turn receipt was available."
    else:
        assert result["values"]["goal_outcome"]["status"] == "achieved"
        assert result["values"]["goal_outcome"]["continuation_count"] == 1
    assert observed == [1]
    assert await controller.dispatch(batch) == launched
    assert observed == [1]

    if tool_only:
        (item,) = await repo.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=120, limit=1)
        assert await finish(repo, item)
        (second,) = await repo.claim_continuations(now=datetime.now(UTC), lease_owner="second-worker", lease_seconds=120)
        followup = await controller.dispatch(second)
        assert followup["status"] == "dispatched"
        assert followup["run_id"] != launched["run_id"]
        record = await state.run_manager.get(followup["run_id"], user_id=batch["user_id"])
        await asyncio.wait_for(asyncio.shield(record.task), timeout=5)
        assert observed == [1, 2]
        assert evaluations == [True]
        result = await runs.get_state(thread_id=batch["thread_id"])
        assert result["values"]["goal_outcome"]["status"] == "achieved"
        assert result["values"]["goal_outcome"]["continuation_count"] == 2
        assert await controller.dispatch(second) == followup
        assert observed == [1, 2]


@pytest.mark.asyncio
async def test_cancel_batch_tool_requires_runs_cancel_for_followups(batch_host, monkeypatch):
    from types import SimpleNamespace

    from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY, AgentRunError
    from test_batch_task_tool import tool_module

    from app.gateway import services
    from deerflow.subagents.batch_runtime import BatchSubmitRequest

    controller, batch, repo, runs, state, request = batch_host
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: state.subagent_batch_service)
    request.state.auth.permissions = ["threads:write", "threads:read", "runs:create", "runs:read"]
    no_cancel_runs = state.agent_runs_host.bind(request)
    request.state.auth.permissions.append("runs:cancel")

    def tool_runtime(authority):
        context = {"user_id": batch["user_id"], "thread_id": batch["thread_id"]}
        if authority is not None:
            context[AGENT_RUNS_CONTEXT_KEY] = authority
        return SimpleNamespace(context=context)

    ordinary = await state.subagent_batch_service.submit(
        BatchSubmitRequest(
            batch["user_id"],
            batch["thread_id"],
            batch["run_id"],
            "ordinary-call",
            "ordinary-submission",
            "Ordinary batch",
            "general-purpose",
            [{"key": "a", "prompt": "Read A"}],
            1,
            1,
            {},
        )
    )
    assert await tool_module.cancel_batch.coroutine(runtime=tool_runtime(no_cancel_runs), batch_id=ordinary["id"]) == (f"Batch {ordinary['id']} cancellation requested.")

    for authority in (no_cancel_runs, None):
        with pytest.raises(AgentRunError) as exc_info:
            await tool_module.cancel_batch.coroutine(runtime=tool_runtime(authority), batch_id=batch["id"])
        assert exc_info.value.status_code == 403
    assert (await repo.get_batch(batch["id"], user_id=batch["user_id"]))["continuation_status"] == "dispatching"

    entered, release = asyncio.Event(), asyncio.Event()
    factory = services.resolve_agent_factory("lead_agent")

    async def hold(_values):
        entered.set()
        await release.wait()
        return {"messages": [AIMessage(content="finished followup")]}

    monkeypatch.setattr(services, "resolve_agent_factory", lambda _: graph_factory(factory, hold))
    try:
        launched = await controller.dispatch(batch)
        assert launched["status"] == "dispatched"
        assert await repo.finish_continuation(batch["id"], lease_owner="continuation-worker", status="dispatched", run_id=launched["run_id"])
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(AgentRunError) as exc_info:
            await tool_module.cancel_batch.coroutine(runtime=tool_runtime(no_cancel_runs), batch_id=batch["id"])
        assert exc_info.value.status_code == 403
        record = await state.run_manager.get(launched["run_id"])
        assert not record.abort_event.is_set()
        assert (await repo.get_batch(batch["id"], user_id=batch["user_id"]))["continuation_status"] == "dispatched"

        result = await tool_module.cancel_batch.coroutine(runtime=tool_runtime(runs), batch_id=batch["id"])
        assert result == f"Batch {batch['id']} cancellation requested."
        assert (await runs.wait(thread_id=batch["thread_id"], run_id=launched["run_id"], timeout=5)).status == "interrupted"
        assert (await repo.get_batch(batch["id"], user_id=batch["user_id"]))["continuation_status"] == "cancelled"
    finally:
        release.set()


@pytest.mark.asyncio
async def test_scheduler_failure_does_not_skip_batch_cancellation(batch_host, caplog):
    """A scheduled-task store failure must not skip batch_continuations cleanup.

    `_run_completion_hook` awaits the scheduler first; an exception there used to
    leave the claimed follow-up of a loop_capped source run in `dispatching`
    instead of being cancelled (issue #7969). The worker logs hook errors as
    non-fatal, so cancellation must still run.
    """
    from types import SimpleNamespace

    from app.gateway.deps import _run_completion_hook

    controller, batch, repo, _, _, _ = batch_host

    class FailingScheduler:
        async def handle_run_completion(self, record):
            raise OSError("schedule store unavailable")

    # The production hook, with a scheduler whose store is unavailable.
    hook = _run_completion_hook(
        scheduled_task_service=FailingScheduler(),
        batch_continuations=controller,
    )

    with caplog.at_level(logging.WARNING, logger="app.gateway.deps"):
        await hook(SimpleNamespace(run_id=batch["run_id"], thread_id=batch["thread_id"], status="success", stop_reason="loop_capped"))

    current = await repo.get_batch(batch["id"], user_id=batch["user_id"])
    assert current["continuation_status"] == "cancelled"
    warnings = [record for record in caplog.records if record.name == "app.gateway.deps" and record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == f"Scheduled task completion hook failed for run {batch['run_id']} (non-fatal)"
    assert warnings[0].exc_info and isinstance(warnings[0].exc_info[1], OSError)


@pytest.mark.asyncio
async def test_batch_cancellation_failure_does_not_skip_remaining_batches(batch_host, monkeypatch, caplog):
    from types import SimpleNamespace

    controller, batch, repo, _, _, _ = batch_host
    other = await create(
        repo,
        [{"key": "b", "prompt": "Read B"}],
        user_id=batch["user_id"],
        thread_id=batch["thread_id"],
        run_id=batch["run_id"],
        continuation=batch["continuation"],
    )
    cancel_batch = repo.cancel_batch
    failed_id = None

    async def fail_first_cancel(batch_id, *, user_id, linked_only):
        nonlocal failed_id
        if failed_id is None:
            failed_id = batch_id
            raise OSError("batch store unavailable")
        return await cancel_batch(batch_id, user_id=user_id, linked_only=linked_only)

    monkeypatch.setattr(repo, "cancel_batch", fail_first_cancel)
    with caplog.at_level(logging.WARNING, logger="app.subagent_batches.continuation"):
        await controller.source_finished(SimpleNamespace(run_id=batch["run_id"], thread_id=batch["thread_id"], status="success", stop_reason="loop_capped"))

    statuses = {batch_id: (await repo.get_batch(batch_id, user_id=batch["user_id"]))["continuation_status"] for batch_id in (batch["id"], other["id"])}
    assert statuses[failed_id] in ("pending", "dispatching")
    assert list(statuses.values()).count("cancelled") == 1
    assert [entry for entry in caplog.record_tuples if entry[0] == "app.subagent_batches.continuation"] == [
        ("app.subagent_batches.continuation", logging.WARNING, f"Batch {failed_id} cancellation failed for run {batch['run_id']} (non-fatal)")
    ]


@pytest.mark.asyncio
async def test_source_suppression_failure_does_not_skip_goal_cleanup(batch_host, monkeypatch):
    from types import SimpleNamespace

    from deerflow.runtime.goal import build_goal_state, write_thread_goal

    controller, batch, repo, _, state, _ = batch_host
    thread_id, owner = batch["thread_id"], batch["user_id"]
    goal = build_goal_state("Read and summarize sources")
    await write_thread_goal(state.checkpointer, thread_id, goal)
    earlier = await create(
        repo,
        [{"key": "b", "prompt": "Read B"}],
        user_id=owner,
        thread_id=thread_id,
        run_id="earlier-source",
        continuation={**batch["continuation"], "goal": goal},
    )

    fail_suppression = AsyncMock(side_effect=OSError("source suppression write failed"))
    monkeypatch.setattr(repo, "suppress_run_continuations", fail_suppression)
    await controller.source_finished(SimpleNamespace(run_id=batch["run_id"], thread_id=thread_id, status="error", stop_reason=None))
    fail_suppression.assert_awaited_once_with(batch["run_id"])

    current = await repo.get_batch(earlier["id"], user_id=owner)
    assert current["continuation_status"] == "suppressed"
    assert current["counts"]["pending"] == 1
