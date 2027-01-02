import importlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from deerflow_extension_api.agent_runs import AGENT_RUNS_CONTEXT_KEY
from fastapi import FastAPI
from langchain.agents import create_agent
from langchain.agents.middleware import wrap_tool_call
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy.schema import DropSchema

from app.gateway.auth_disabled import AUTH_SOURCE_PAT, AUTH_SOURCE_SESSION
from app.gateway.authz import AuthContext
from app.gateway.extension_agent_runs import GatewayAgentRunsHost
from deerflow.agents.factory import create_deerflow_agent
from deerflow.agents.features import RuntimeFeatures
from deerflow.config.app_config import AppConfig
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.mcp_scope import (
    THREAD_INCARNATION_CONTEXT_KEY,
    THREAD_INCARNATION_METADATA_GUARD_KEY,
)
from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.thread_meta import ThreadMetaRepository
from deerflow.runtime.user_context import bind_authenticated_user
from deerflow.subagents.batch_runtime import BatchSubmitRequest
from deerflow.subagents.batch_service import SubagentBatchService
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.report_contract import MAX_ACCEPTANCE_CRITERIA, MAX_CRITERION_CHARS
from deerflow.subagents.runtime import SubagentRuntime
from deerflow.tools.builtins.batch_task_tool import BatchTaskItem

tool_module = importlib.import_module("deerflow.tools.builtins.batch_task_tool")
_MISSING = object()


def _runtime(thread_incarnation=_MISSING, *, call_id="call-1"):
    context = {
        "thread_id": "thread-1",
        "run_id": "run-1",
        "user_id": "user-1",
        "user_role": "member",
        "__knowledge_scope_execution": {
            "version": 1,
            "mode": "selected",
            "dataset_ids": ["dataset-1"],
        },
    }
    if thread_incarnation is not _MISSING:
        context[THREAD_INCARNATION_CONTEXT_KEY] = thread_incarnation
    return SimpleNamespace(
        state={"messages": [_dispatch(1, call_id=call_id)]},
        context=context,
        config={
            "metadata": {
                "model_name": "model-a",
                "allowed_subagents": ["general-purpose"],
                "tool_groups": ["web"],
                "mcp_plugins": ["stable-plugin"],
            },
            "configurable": {"thread_id": "thread-1"},
        },
    )


def _message(command: Command) -> ToolMessage:
    messages = command.update["messages"]
    assert len(messages) == 1 and isinstance(messages[0], ToolMessage)
    return messages[0]


class _ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _dispatch(job: int, *, call_id: str = "call_0") -> AIMessage:
    return AIMessage(
        content="",
        id=f"ai-{job}",
        tool_calls=[{"name": "batch_task", "id": call_id, "args": {"title": f"Job {job}", "items": [{"key": f"job-{job}", "prompt": f"Do job {job}"}], "subagent_type": "general-purpose"}}],
    )


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def batch_service(monkeypatch, tmp_path, request):
    _mock_subagent_catalog(monkeypatch)
    config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    if request.param == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        config = DatabaseConfig(backend="postgres", postgres_url=uri, postgres_schema="batch_submission_" + uuid4().hex)
    await init_engine_from_config(config)
    try:
        repository = SubagentBatchRepository(get_session_factory())
        service = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig())
        yield service, repository
    finally:
        if config.backend == "postgres":
            async with get_engine().begin() as connection:
                await connection.execute(DropSchema(config.postgres_schema, cascade=True))
        await close_engine()


@pytest.mark.asyncio
@pytest.mark.parametrize("sdk", [False, True], ids=["one-run", "sdk-invocations"])
async def test_reused_call_id_submits_both_model_responses(batch_service, sdk) -> None:
    service, repository = batch_service
    final = AIMessage(content="Done", id="ai-final")
    responses = [_dispatch(1), AIMessage(content="First done", id="ai-first-done"), _dispatch(2), final] if sdk else [_dispatch(1), _dispatch(2), final]
    model = _ScriptedModel(messages=iter(responses))
    checkpointer = InMemorySaver()
    if sdk:
        runtime = SubagentRuntime(
            SubagentRuntimeConfig(),
            batch_submitter=service,
            app_config=AppConfig(sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"}),
        )
        graph = create_deerflow_agent(model, features=RuntimeFeatures(subagent=True, sandbox=False, loop_detection=False), subagent_runtime=runtime, checkpointer=checkpointer)
    else:
        graph = create_agent(model=model, tools=tool_module.bind_batch_tools(service), checkpointer=checkpointer)
    config = {"configurable": {"thread_id": "thread-1"}}
    context = {"user_id": "user-1"} if sdk else {"user_id": "user-1", "run_id": "run-1"}
    state = await graph.ainvoke({"messages": [HumanMessage("Submit jobs")]}, config, context=context)
    if sdk:
        state = await graph.ainvoke({"messages": [HumanMessage("Submit another job")]}, config, context=context)

    receipts = [message for message in state["messages"] if isinstance(message, ToolMessage)]
    assert [(receipt.tool_call_id, receipt.status) for receipt in receipts] == [("call_0", "success"), ("call_0", "success")]
    batch_ids = [receipt.additional_kwargs["subagent_batch_id"] for receipt in receipts]
    batches = await repository.list_by_thread("thread-1", user_id="user-1")
    assert len(batches) == 2, f"Received two successful receipts for {batch_ids}, but stored {len(batches)} batch(es)"
    assert {batch["id"] for batch in batches} == set(batch_ids)
    for job, batch_id in enumerate(batch_ids, start=1):
        items = await repository.list_items(batch_id, user_id="user-1", include_prompt=True)
        assert [(item["batch_id"], item["item_key"], item["prompt"]) for item in items] == [(batch_id, f"job-{job}", f"Do job {job}")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "criteria",
    [
        pytest.param(["c"] * (MAX_ACCEPTANCE_CRITERIA + 1), id="too-many-criteria"),
        pytest.param(["x" * (MAX_CRITERION_CHARS + 1)], id="criterion-too-long"),
    ],
)
async def test_checkpoint_replay_under_new_run_returns_original_batch(batch_service, monkeypatch, criteria) -> None:
    """A replay of a batch an earlier version accepted still returns its batch.

    The criteria bounds are enforced for a new batch only. A replay carries
    the checklist the earlier version accepted, so it has to reach the
    submission lookup and be matched to its original batch instead of being
    refused by the item schema.
    """
    service, repository = batch_service
    receipts = []

    @wrap_tool_call
    async def lose_first_receipt(request, handler):
        command = await handler(request)
        receipts.append(_message(command))
        if len(receipts) == 1:
            raise RuntimeError("Lost receipt before checkpoint")
        return command

    # The first submission predates the bounds: the earlier version accepted
    # the checklist, so the check does not run for it. Every later call uses
    # the current rule.
    enforce = tool_module._acceptance_criteria_bounds_error
    checked = []

    def version_aware_check(item):
        checked.append(item)
        return None if len(checked) == 1 else enforce(item)

    monkeypatch.setattr(tool_module, "_acceptance_criteria_bounds_error", version_aware_check)

    dispatch = AIMessage(
        content="",
        id="ai-1",
        tool_calls=[
            {
                "name": "batch_task",
                "id": "call_0",
                "args": {
                    "title": "Job 1",
                    "items": [{"key": "job-1", "prompt": "Do job 1", "acceptance_criteria": criteria}],
                    "subagent_type": "general-purpose",
                },
            }
        ],
    )
    graph = create_agent(
        model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])),
        tools=tool_module.bind_batch_tools(service),
        checkpointer=InMemorySaver(),
        middleware=[lose_first_receipt],
    )
    config = {"configurable": {"thread_id": "thread-1"}}
    with pytest.raises(RuntimeError, match="Lost receipt before checkpoint"):
        await graph.ainvoke({"messages": [HumanMessage("Submit job")]}, config, context={"user_id": "user-1", "run_id": "run-1"})
    state = await graph.ainvoke(None, config, context={"user_id": "user-1", "run_id": "resumed-run"})

    assert [receipt.status for receipt in receipts] == ["success", "success"]
    batch_id = receipts[0].additional_kwargs["subagent_batch_id"]
    assert [message.additional_kwargs["subagent_batch_id"] for message in state["messages"] if isinstance(message, ToolMessage)] == [batch_id]
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    assert [item["item_key"] for item in await repository.list_items(batch_id, user_id="user-1")] == ["job-1"]


@pytest.mark.asyncio
async def test_checkpoint_replay_with_changed_work_still_conflicts(batch_service, monkeypatch) -> None:
    """A replay whose work changed must conflict, not reuse the original batch.

    The bounds are not enforced once the submission exists, so the submission
    is matched by its digest: different work is a conflict, and no second batch
    is created.
    """
    service, repository = batch_service

    # The first submission predates the bounds: the earlier version accepted
    # the checklist, so the check does not run for it.
    enforce = tool_module._acceptance_criteria_bounds_error
    checked = []

    def version_aware_check(item):
        checked.append(item)
        return None if len(checked) == 1 else enforce(item)

    monkeypatch.setattr(tool_module, "_acceptance_criteria_bounds_error", version_aware_check)

    def dispatch(prompt: str) -> AIMessage:
        return AIMessage(
            content="",
            id="ai-1",
            tool_calls=[
                {
                    "name": "batch_task",
                    "id": "call_0",
                    "args": {
                        "title": "Job 1",
                        "items": [
                            {
                                "key": "job-1",
                                "prompt": prompt,
                                "acceptance_criteria": ["c"] * (MAX_ACCEPTANCE_CRITERIA + 1),
                            }
                        ],
                        "subagent_type": "general-purpose",
                    },
                }
            ],
        )

    config = {"configurable": {"thread_id": "thread-1"}}

    async def submit(prompt: str):
        graph = create_agent(model=_ScriptedModel(messages=iter([dispatch(prompt), AIMessage(content="Done")])), tools=tool_module.bind_batch_tools(service))
        state = await graph.ainvoke(
            {"messages": [HumanMessage("Submit job")]},
            config,
            context={"user_id": "user-1", "run_id": "run-1"},
        )
        return next(message for message in state["messages"] if isinstance(message, ToolMessage))

    first = await submit("Do job 1")
    assert first.status == "success", first.content
    batch_id = first.additional_kwargs["subagent_batch_id"]

    # The replay carries different work under the same submission key.
    conflict = await submit("Do different work")

    assert conflict.status == "error"
    assert "submission conflict" in conflict.content.lower()
    batches = await repository.list_by_thread("thread-1", user_id="user-1")
    assert [batch["id"] for batch in batches] == [batch_id]
    items = await repository.list_items(batch_id, user_id="user-1", include_prompt=True)
    assert [(item["item_key"], item["prompt"]) for item in items] == [("job-1", "Do job 1")]


@pytest.mark.asyncio
async def test_a_new_oversized_batch_is_rejected_and_creates_no_batch(batch_service) -> None:
    """A new batch past the criteria bounds is refused before it is stored.

    The bounds are enforced for a new batch, so an oversized checklist gets an
    actionable error and leaves no batch behind.
    """
    service, repository = batch_service

    receipt = await _submit_through_graph(
        service,
        AIMessage(
            content="",
            id="ai-1",
            tool_calls=[
                {
                    "name": "batch_task",
                    "id": "call_0",
                    "args": {
                        "title": "Job 1",
                        "items": [
                            {
                                "key": "job-1",
                                "prompt": "Do job 1",
                                "acceptance_criteria": ["c"] * (MAX_ACCEPTANCE_CRITERIA + 1),
                            }
                        ],
                        "subagent_type": "general-purpose",
                    },
                }
            ],
        ),
    )

    assert receipt.status == "error"
    assert f"at most {MAX_ACCEPTANCE_CRITERIA} are allowed" in receipt.content
    assert await repository.list_by_thread("thread-1", user_id="user-1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["changed-request", "legacy-key"])
async def test_batch_task_conflicts_without_creating_another_batch(batch_service, legacy) -> None:
    service, repository = batch_service
    config = {"configurable": {"thread_id": "thread-1"}}
    tools = tool_module.bind_batch_tools(service)

    async def submit(dispatch, run_id):
        graph = create_agent(model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])), tools=tools)
        state = await graph.ainvoke(
            {"messages": [HumanMessage("Submit a batch")]},
            config,
            context={"user_id": "user-1", "run_id": run_id, THREAD_INCARNATION_CONTEXT_KEY: "incarnation-1"},
        )
        return next(message for message in state["messages"] if isinstance(message, ToolMessage))

    if legacy:
        original = await service.submit(
            BatchSubmitRequest(
                user_id="user-1",
                thread_id="thread-1",
                run_id="run-1",
                tool_call_id="call_0",
                submission_key="run-1:call_0",
                title="Job 1",
                subagent_type="general-purpose",
                items=[{"key": "job-1", "prompt": "Do job 1"}],
                max_live_items=None,
                max_running_items=None,
                execution_spec={},
            )
        )
        batch_id = original["id"]
    else:
        receipt = await submit(_dispatch(1), "run-1")
        assert receipt.status == "success"
        batch_id = receipt.additional_kwargs["subagent_batch_id"]

    retry = _dispatch(1)
    if not legacy:
        retry.tool_calls[0]["args"]["items"][0]["prompt"] = "Do different work"
    conflict = await submit(retry, "resumed-run")

    assert conflict.status == "error"
    assert "submission conflict" in conflict.content.lower()
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    items = await repository.list_items(batch_id, user_id="user-1", include_prompt=True)
    assert [(item["item_key"], item["prompt"]) for item in items] == [("job-1", "Do job 1")]


def _template_dispatch(args: dict, *, message_id: str = "ai-template") -> AIMessage:
    return AIMessage(content="", id=message_id, tool_calls=[{"name": "batch_task", "id": "call_0", "args": {"title": "Chunks", "subagent_type": "general-purpose", **args}}])


async def _submit_through_graph(service, dispatch: AIMessage, run_id: str = "run-1", *, owner: str | None = "user-1", context: dict | None = None) -> ToolMessage:
    graph = create_agent(model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])), tools=tool_module.bind_batch_tools(service))
    state = await graph.ainvoke({"messages": [HumanMessage("Process the chunks")]}, {"configurable": {"thread_id": "thread-1"}}, context={"user_id": owner, "run_id": run_id, **(context or {})})
    return next(message for message in state["messages"] if isinstance(message, ToolMessage))


@pytest.mark.asyncio
@pytest.mark.parametrize("owner, other", [(None, "default"), ("default", None)])
async def test_batch_replay_checks_caller_within_default_storage(batch_service, owner, other):
    service, repository = batch_service
    first = await _submit_through_graph(service, _dispatch(1), owner=owner)
    replay = await _submit_through_graph(service, _dispatch(1), "resumed", owner=owner)
    batch_id = first.additional_kwargs["subagent_batch_id"]
    assert replay.additional_kwargs["subagent_batch_id"] == batch_id
    conflict = await _submit_through_graph(service, _dispatch(1), "other", owner=other)
    assert conflict.status == "error" and "submission conflict" in conflict.content.lower()
    assert [row["id"] for row in await repository.list_by_thread("thread-1", user_id="default")] == [batch_id]


_CHUNK_TEMPLATE = {
    "key": "chunk-{n}",
    "prompt": "Process chunk-{n}.csv; keep {placeholders} as written",
    "acceptance_criteria": ["file:/mnt/user-data/outputs/result-{n}.csv non-empty"],
    "count": 3,
    "first": 2,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (
            {"item_template": _CHUNK_TEMPLATE},
            [(f"chunk-{n}", f"Process chunk-{n}.csv; keep {{placeholders}} as written", [f"file:/mnt/user-data/outputs/result-{n}.csv non-empty"]) for n in (2, 3, 4)],
        ),
        ({"items": [], "item_template": {"prompt": "Do {n}", "count": 2}}, [("item-1", "Do 1", None), ("item-2", "Do 2", None)]),
        ({"item_template": {"key": "only", "prompt": "Do it", "count": 1}}, [("only", "Do it", None)]),
    ],
    ids=["chunks", "empty-items-list", "single-item-without-placeholder"],
)
async def test_item_template_submits_the_built_items(batch_service, args, expected) -> None:
    service, repository = batch_service

    receipt = await _submit_through_graph(service, _template_dispatch(args))

    assert receipt.status == "success", receipt.content
    items = await repository.list_items(receipt.additional_kwargs["subagent_batch_id"], user_id="user-1", include_prompt=True)
    assert [(item["item_key"], item["prompt"], item["acceptance_criteria"]) for item in items] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({}, "at least one item"),
        ({"items": [{"key": "a", "prompt": "one"}], "item_template": {"prompt": "Do {n}", "count": 2}}, "not both"),
        ({"item_template": {"key": "same", "prompt": "Do {n}", "count": 2}}, "{n} in key"),
        ({"item_template": {"prompt": "Same work", "count": 2}}, "{n} in prompt"),
        ({"item_template": {"key": "k" * 125 + "{n}", "prompt": "Do {n}", "count": 2, "first": 999}}, "Item 1000 of the template is invalid: key"),
        ({"item_template": {"prompt": "Do {n}", "count": SubagentBatchesConfig().max_items_per_batch + 1}}, "at most 5000 items per batch"),
        ({"item_template": {"prompt": "x" * 3_000 + "{n}", "count": 5_000}}, "would expand to more than"),
        ({"item_template": {"key": "{n}", "prompt": "{n}", "count": 1_001, "first": 999_000_000, "acceptance_criteria": ["{n}" + "x" * 490] * 20}}, "would expand to more than"),
        ({"item_template": {"prompt": "Do {n}", "count": 2, "first": 1_000_000_001}}, "first"),
        ({"item_template": {"prompt": "Do {n}", "count": 2, "first": 999_999_000, "acceptance_criteria": ["{n}" * 166]}}, "longer than 500 characters once {n} is replaced"),
        ({"item_template": {"prompt": "Do {n}", "count": 2, "acceptance_criteria": ["file:a-{n} exists"] * 21}}, "acceptance_criteria"),
        ({"item_template": {"prompt": "Do {n}", "count": 0}}, "count"),
        ({"item_template": {"prompt": "Do {n}", "count": "3"}}, "count"),
        ({"item_template": {"prompt": "Do {n}", "count": 2, "first": -1}}, "first"),
        ({"item_template": {"prompt": "Do {n}", "count": 2, "depends_on": ["item-1"]}}, "depends_on"),
        ({"item_template": _CHUNK_TEMPLATE, "preview_count": 0}, "at least 1"),
        ({"item_template": _CHUNK_TEMPLATE, "preview_count": -1}, "at least 1"),
        ({"item_template": _CHUNK_TEMPLATE, "preview_count": 3}, "less than the item count"),
        ({"item_template": _CHUNK_TEMPLATE, "preview_count": 4}, "less than the item count"),
        ({"item_template": _CHUNK_TEMPLATE, "preview_count": "1"}, "preview_count"),
        ({"item_template": _CHUNK_TEMPLATE, "preview_count": True}, "preview_count"),
        ({"items": [{"key": "a", "prompt": "one"}], "preview_count": 1}, "requires item_template"),
        ({"item_template": _CHUNK_TEMPLATE, "items": [], "preview_count": 1}, "cannot be combined"),
        ({"item_template": _CHUNK_TEMPLATE, "continuation": "Summarize", "preview_count": 1}, "cannot be combined"),
    ],
    ids=[
        "neither",
        "both",
        "constant-key",
        "constant-prompt",
        "key-too-long",
        "over-configured-limit",
        "too-large",
        "too-large-by-numbers-and-criteria",
        "first-too-large",
        "criterion-too-long-once-built",
        "too-many-criteria",
        "zero-count",
        "string-count",
        "negative-first",
        "depends-on",
        "zero-preview",
        "negative-preview",
        "preview-is-whole-batch",
        "preview-larger-than-batch",
        "string-preview",
        "bool-preview",
        "preview-with-explicit-items",
        "preview-with-empty-items",
        "preview-with-followup",
    ],
)
# Rejected before any database write; the over-limit lookup also runs on PostgreSQL below.
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_batch_task_rejects_unusable_item_input_without_submitting(batch_service, args, error) -> None:
    service, repository = batch_service
    service._authorize_preview = AsyncMock()

    receipt = await _submit_through_graph(service, _template_dispatch(args))

    assert receipt.status == "error"
    assert error in receipt.content
    assert await repository.list_by_thread("thread-1", user_id="user-1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_preview", "replay_preview", "changed_count"),
    [(None, None, False), (None, None, True), (1, 1, False), (1, 2, False), (None, 1, False), (1, None, False)],
    ids=["same-template", "changed-count", "same-preview", "changed-preview", "added-preview", "removed-preview"],
)
async def test_item_template_replay_returns_the_batch_or_conflicts(batch_service, first_preview, replay_preview, changed_count) -> None:
    service, repository = batch_service
    service._authorize_preview = AsyncMock()
    tools = tool_module.bind_batch_tools(service)
    config = {"configurable": {"thread_id": "thread-1"}}

    async def submit(dispatch, run_id):
        graph = create_agent(model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])), tools=tools)
        state = await graph.ainvoke(
            {"messages": [HumanMessage("Process the chunks")]},
            config,
            context={"user_id": "user-1", "run_id": run_id, THREAD_INCARNATION_CONTEXT_KEY: "incarnation-1"},
        )
        return next(message for message in state["messages"] if isinstance(message, ToolMessage))

    def dispatch(preview, count):
        args = {"item_template": {**_CHUNK_TEMPLATE, "count": count}}
        if preview is not None:
            args["preview_count"] = preview
        return _template_dispatch(args)

    first = await submit(dispatch(first_preview, 3), "run-1")
    replay = await submit(dispatch(replay_preview, 4 if changed_count else 3), "resumed-run")

    assert first.status == "success", first.content
    batch_id = first.additional_kwargs["subagent_batch_id"]
    if changed_count or first_preview != replay_preview:
        assert replay.status == "error" and "submission conflict" in replay.content.lower()
    else:
        assert replay.status == "success" and replay.additional_kwargs["subagent_batch_id"] == batch_id
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    items = await repository.list_items(batch_id, user_id="user-1")
    assert [item["item_key"] for item in items] == ["chunk-2", "chunk-3", "chunk-4"]
    assert [item["status"] for item in items] == (["pending"] * 3 if first_preview is None else ["pending", "held", "held"])
    if first_preview is not None:
        assert "remaining 2 require the batch owner's approval" in first.content


@pytest.mark.asyncio
@pytest.mark.parametrize(("supported", "owner"), [(False, "user-1"), (True, None)])
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_preview_requires_a_host_with_owner_approval(batch_service, supported, owner) -> None:
    service, repository = batch_service
    service._authorize_preview = AsyncMock() if supported else None

    receipt = await _submit_through_graph(service, _template_dispatch({"item_template": _CHUNK_TEMPLATE, "preview_count": 1}), owner=owner)

    assert receipt.status == "error"
    assert "requires a signed-in Gateway" in receipt.content
    assert await repository.list_by_thread("thread-1", user_id=owner or "default") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [AUTH_SOURCE_SESSION, AUTH_SOURCE_PAT])
@pytest.mark.parametrize("missing", ["threads:write", "threads:read", None])
async def test_preview_requires_permission_to_review_and_approve_before_submitting(batch_service, source, missing, monkeypatch) -> None:
    service, repository = batch_service
    app = FastAPI()
    app.state.thread_store = ThreadMetaRepository(repository._sf)
    thread = await app.state.thread_store.create("thread-1", user_id="user-1")
    user = SimpleNamespace(id="user-1", system_role="custom", token_version=0, needs_setup=False)
    permissions = [permission for permission in ("runs:create", "threads:read", "threads:write") if permission != missing]
    host = GatewayAgentRunsHost(app, load_user=AsyncMock(return_value=user))
    request_permissions = permissions if source == AUTH_SOURCE_SESSION else ["runs:create"]
    request = SimpleNamespace(state=SimpleNamespace(user=user, auth=AuthContext(user, request_permissions), auth_source=source))
    monkeypatch.setattr("app.gateway.extension_agent_runs.resolve_route_permissions", AsyncMock(return_value=permissions))
    service._authorize_preview = host.authorize_batch_preview
    context = {AGENT_RUNS_CONTEXT_KEY: host.bind(request), THREAD_INCARNATION_CONTEXT_KEY: thread["incarnation"]}
    if source == AUTH_SOURCE_PAT:
        assert context[AGENT_RUNS_CONTEXT_KEY] is None

    dispatch = _template_dispatch({"item_template": _CHUNK_TEMPLATE, "preview_count": 1})
    with bind_authenticated_user("user-1"):
        preview = await _submit_through_graph(service, dispatch, context=context)
    if missing is None:
        assert preview.status == "success", preview.content
        assert (await repository.list_by_thread("thread-1", user_id="user-1"))[0]["counts"]["held"] == 2
    else:
        assert preview.status == "error" and f"Permission denied: {missing}" in preview.content
        assert await repository.list_by_thread("thread-1", user_id="user-1") == []

    with bind_authenticated_user("user-1"):
        ordinary = await _submit_through_graph(service, _template_dispatch({"item_template": _CHUNK_TEMPLATE}, message_id="ai-ordinary"), context=context)
    assert ordinary.status == "success", ordinary.content
    batch = await repository.get_batch(ordinary.additional_kwargs["subagent_batch_id"], user_id="user-1")
    assert batch["counts"]["pending"] == 3

    if source == AUTH_SOURCE_PAT:
        with bind_authenticated_user("different-user"):
            unverified = await _submit_through_graph(service, dispatch, context=context)
        assert unverified.status == "error" and "signed-in Gateway account" in unverified.content


@pytest.mark.asyncio
async def test_item_template_checkpoint_replay_survives_a_lowered_limit(batch_service) -> None:
    service, repository = batch_service
    receipts = []

    @wrap_tool_call
    async def lose_first_receipt(request, handler):
        command = await handler(request)
        receipts.append(_message(command))
        if len(receipts) == 1:
            raise RuntimeError("Lost receipt before checkpoint")
        return command

    checkpointer = InMemorySaver()
    config = {"configurable": {"thread_id": "thread-1"}}
    model = _ScriptedModel(messages=iter([_template_dispatch({"item_template": _CHUNK_TEMPLATE}), AIMessage(content="Done")]))

    def graph(submitter):
        return create_agent(
            model=model,
            tools=tool_module.bind_batch_tools(submitter),
            checkpointer=checkpointer,
            middleware=[lose_first_receipt],
        )

    with pytest.raises(RuntimeError, match="Lost receipt before checkpoint"):
        await graph(service).ainvoke({"messages": [HumanMessage("Process the chunks")]}, config, context={"user_id": "user-1", "run_id": "run-1"})
    # The Gateway restarts with a limit below the accepted batch's three items.
    lowered = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(max_items_per_batch=2), runtime_config=SubagentRuntimeConfig())
    await graph(lowered).ainvoke(None, config, context={"user_id": "user-1", "run_id": "resumed-run"})

    batch_id = receipts[0].additional_kwargs["subagent_batch_id"]
    assert [receipt.status for receipt in receipts] == ["success", "success"], receipts[1].content
    assert receipts[1].additional_kwargs["subagent_batch_id"] == batch_id
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    assert [item["item_key"] for item in await repository.list_items(batch_id, user_id="user-1")] == ["chunk-2", "chunk-3", "chunk-4"]


@pytest.mark.asyncio
async def test_new_over_limit_template_is_rejected_before_building_items(batch_service, monkeypatch) -> None:
    service, repository = batch_service
    monkeypatch.setattr(tool_module, "expand_item_template", lambda template: pytest.fail("built items for a rejected template"))
    lowered = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(max_items_per_batch=2), runtime_config=SubagentRuntimeConfig())

    receipt = await _submit_through_graph(lowered, _template_dispatch({"item_template": _CHUNK_TEMPLATE}))

    assert receipt.status == "error" and "at most 2 items per batch" in receipt.content
    assert await repository.list_by_thread("thread-1", user_id="user-1") == []


def test_batch_item_schema_declares_the_acceptance_criteria_bounds():
    """The model-facing schema carries the bounds the checklist must respect.

    The bounds are declared rather than enforced by the item model, so a
    checkpoint replay of a batch an earlier version accepted is not refused
    before its submission can be matched. ``batch_task`` enforces them for a
    new batch.
    """
    schema = BatchTaskItem.model_json_schema()["properties"]["acceptance_criteria"]
    branch = next(part for part in schema["anyOf"] if part.get("type") == "array")

    assert branch["maxItems"] == MAX_ACCEPTANCE_CRITERIA
    assert branch["items"]["maxLength"] == MAX_CRITERION_CHARS


def test_batch_item_parses_a_checklist_past_the_bound():
    """Parsing must not refuse a replay's checklist.

    A batch an earlier version accepted can carry a longer checklist, so the
    item model parses it and the tool decides whether it is a new batch.
    """
    item = BatchTaskItem(key="k", prompt="p", acceptance_criteria=["c"] * (MAX_ACCEPTANCE_CRITERIA + 1))
    long_item = BatchTaskItem(key="k", prompt="p", acceptance_criteria=["x" * (MAX_CRITERION_CHARS + 1)])

    assert len(item.acceptance_criteria or ()) == MAX_ACCEPTANCE_CRITERIA + 1
    assert len(long_item.acceptance_criteria or ()) == 1


def test_batch_item_accepts_the_exact_acceptance_criteria_bound():
    item = BatchTaskItem(
        key="k",
        prompt="p",
        acceptance_criteria=["x" * MAX_CRITERION_CHARS] * MAX_ACCEPTANCE_CRITERIA,
    )

    assert len(item.acceptance_criteria or ()) == MAX_ACCEPTANCE_CRITERIA


def test_batch_schema_advertises_continuation_only_with_run_capability():
    tools = list(tool_module.bind_batch_tools(AsyncMock()))
    limited = tool_module.restrict_batch_continuation(tools, available=False)
    interactive = tool_module.restrict_batch_continuation(tools, available=True)

    def properties(bound_tools):
        batch = next(tool for tool in bound_tools if tool.name == "batch_task")
        return convert_to_openai_tool(batch)["function"]["parameters"]["properties"]

    assert "continuation" in properties(interactive)
    assert properties(limited) == {name: field for name, field in properties(interactive).items() if name != "continuation"}
    assert "continuation" in properties(tools)
    assert {"items", "item_template"} <= set(properties(limited))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_incarnation", "expected_present"),
    [
        ("incarnation-1", True),
        (None, True),
        (_MISSING, False),
    ],
)
async def test_batch_task_is_explicit_idempotent_submission(
    monkeypatch,
    thread_incarnation,
    expected_present,
) -> None:
    submitter = AsyncMock()
    submitter.submit.return_value = {
        "id": "subagent-batch-1",
        "status": "queued",
        "total_items": 2,
    }
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: submitter)
    monkeypatch.setattr(
        tool_module,
        "get_available_subagent_names",
        lambda **_kwargs: ["general-purpose"],
    )
    monkeypatch.setattr(
        tool_module,
        "get_subagent_config",
        lambda *_args, **_kwargs: SubagentConfig(
            name="general-purpose",
            description="General purpose",
        ),
    )

    runtime = _runtime(thread_incarnation)
    runtime.context["non_interactive"] = True
    command = await tool_module.batch_task.coroutine(
        runtime=runtime,
        title="Process records",
        items=[
            BatchTaskItem(key="record-1", prompt="Process one"),
            BatchTaskItem(key="record-2", prompt="Process two"),
        ],
        subagent_type="general-purpose",
        tool_call_id="call-1",
        max_live_items=20,
        max_running_items=5,
    )

    message = _message(command)
    request = submitter.submit.await_args.args[0]
    assert request.run_id == "run-1"
    assert request.execution_spec["mcp_plugins"] == ["stable-plugin"]
    assert "ask_clarification" in request.execution_spec["subagent_config"]["disallowed_tools"]
    assert request.user_id == "user-1"
    assert [item["key"] for item in request.items] == ["record-1", "record-2"]
    assert request.max_live_items == 20
    assert request.max_running_items == 5
    assert request.execution_spec["knowledge_scope"] == {
        "version": 1,
        "mode": "selected",
        "dataset_ids": ["dataset-1"],
    }
    assert (THREAD_INCARNATION_CONTEXT_KEY in request.execution_spec) is expected_present
    if expected_present:
        assert request.execution_spec[THREAD_INCARNATION_CONTEXT_KEY] is thread_incarnation
    assert message.additional_kwargs["subagent_batch_id"] == "subagent-batch-1"
    assert "running independently" in message.content


@pytest.mark.asyncio
async def test_batch_task_rejects_stale_standalone_thread_incarnation(
    monkeypatch,
) -> None:
    submitter = AsyncMock()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: submitter)
    runtime = _runtime("incarnation-1")
    runtime.context[THREAD_INCARNATION_METADATA_GUARD_KEY] = True
    runtime.config["metadata"][THREAD_INCARNATION_CONTEXT_KEY] = "incarnation-2"

    with pytest.raises(RuntimeError, match="stale thread incarnation"):
        await tool_module.batch_task.coroutine(
            runtime=runtime,
            title="Stale lifecycle",
            items=[BatchTaskItem(key="record-1", prompt="Process one")],
            subagent_type="general-purpose",
            tool_call_id="call-1",
        )

    submitter.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_task_rejects_duplicate_item_keys_without_submitting(monkeypatch) -> None:
    submitter = AsyncMock()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: submitter)

    command = await tool_module.batch_task.coroutine(
        runtime=_runtime(),
        title="Duplicates",
        items=[
            BatchTaskItem(key="same", prompt="one"),
            BatchTaskItem(key="same", prompt="two"),
        ],
        subagent_type="general-purpose",
        tool_call_id="call-1",
    )

    message = _message(command)
    assert message.status == "error"
    assert "unique" in message.content
    submitter.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_batch_keeps_the_existing_submitter_signature(monkeypatch) -> None:
    class ExistingSubmitter:
        async def cancel_batch(self, *, batch_id, user_id):
            return {"id": batch_id}

    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: ExistingSubmitter())
    result = await tool_module.cancel_batch.coroutine(runtime=_runtime(), batch_id="batch-1")
    assert result == "Batch batch-1 cancellation requested."


@pytest.mark.asyncio
async def test_bound_batch_tools_use_the_explicit_submitter(monkeypatch) -> None:
    explicit = AsyncMock()
    explicit.get_batch.return_value = {
        "id": "subagent-batch-explicit",
        "status": "running",
        "total_items": 2,
        "counts": {"running": 1, "succeeded": 1},
    }
    fallback = AsyncMock()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: fallback)

    tools = {tool.name: tool for tool in tool_module.bind_batch_tools(explicit)}
    result = await tools["batch_status"].coroutine(
        runtime=_runtime(),
        batch_id="subagent-batch-explicit",
    )

    assert "subagent-batch-explicit" in result
    explicit.get_batch.assert_awaited_once_with(
        batch_id="subagent-batch-explicit",
        user_id="user-1",
    )
    fallback.get_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_bound_batch_task_uses_the_explicit_app_config(monkeypatch) -> None:
    app_config = object()
    captured = {}
    submitter = AsyncMock()
    submitter.submit.return_value = {
        "id": "subagent-batch-explicit",
        "status": "queued",
        "total_items": 1,
    }

    def available_names(*, app_config, allowed_subagents):
        captured["names"] = (app_config, allowed_subagents)
        return ["general-purpose"]

    def subagent_config(name, *, app_config):
        captured["config"] = (name, app_config)
        return SubagentConfig(
            name="general-purpose",
            description="General purpose",
        )

    monkeypatch.setattr(tool_module, "get_available_subagent_names", available_names)
    monkeypatch.setattr(tool_module, "get_subagent_config", subagent_config)

    tools = {
        tool.name: tool
        for tool in tool_module.bind_batch_tools(
            submitter,
            app_config=app_config,
        )
    }
    await tools["batch_task"].coroutine(
        runtime=_runtime(call_id="call-explicit"),
        title="Explicit config",
        items=[BatchTaskItem(key="record-1", prompt="Process one")],
        subagent_type="general-purpose",
        tool_call_id="call-explicit",
        max_live_items=None,
        max_running_items=None,
    )

    assert captured["names"] == (app_config, ["general-purpose"])
    assert captured["config"] == ("general-purpose", app_config)
    submitter.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_bound_batch_tools_do_not_fall_back_after_runtime_stops(monkeypatch) -> None:
    fallback = AsyncMock()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: fallback)

    tools = {
        tool.name: tool
        for tool in tool_module.bind_batch_tools(
            submitter_provider=lambda: None,
        )
    }
    result = await tools["batch_status"].coroutine(
        runtime=_runtime(),
        batch_id="subagent-batch-stopped",
    )

    assert result == "Durable subagent batches are unavailable."
    fallback.get_batch.assert_not_awaited()


def _mock_subagent_catalog(monkeypatch) -> None:
    monkeypatch.setattr(
        tool_module,
        "get_available_subagent_names",
        lambda **_kwargs: ["general-purpose"],
    )
    monkeypatch.setattr(
        tool_module,
        "get_subagent_config",
        lambda *_args, **_kwargs: SubagentConfig(
            name="general-purpose",
            description="General purpose",
        ),
    )


def _explicit_submitter() -> AsyncMock:
    explicit = AsyncMock()
    explicit.submit.return_value = {
        "id": "subagent-batch-explicit",
        "status": "queued",
        "total_items": 1,
    }
    return explicit


@pytest.mark.asyncio
async def test_followup_captures_configurable_settings_with_context_precedence(monkeypatch):
    _mock_subagent_catalog(monkeypatch)
    submitter = _explicit_submitter()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: submitter)
    runtime = _runtime(call_id="batch-call")
    runtime.config["configurable"].update(thinking_enabled=False, reasoning_effort="high", max_concurrent_subagents=2, max_total_subagents=4)
    runtime.context["reasoning_effort"] = "low"
    await tool_module.batch_task.coroutine(
        title="Meeting records",
        items=[BatchTaskItem(key="a", prompt="Read")],
        subagent_type="general-purpose",
        continuation="Summarize",
        runtime=runtime,
        tool_call_id="batch-call",
    )
    captured = submitter.submit.call_args.args[0].continuation_context["context"]
    assert {key: captured[key] for key in ("thinking_enabled", "reasoning_effort", "max_concurrent_subagents", "max_total_subagents")} == {
        "thinking_enabled": False,
        "reasoning_effort": "low",
        "max_concurrent_subagents": 2,
        "max_total_subagents": 4,
    }


def test_bound_batch_tools_sync_path_uses_the_explicit_submitter(monkeypatch) -> None:
    """Sync invocation of a bound copy must not bypass the explicit submitter.

    ``get_available_tools`` wraps the process-wide batch tool singletons in
    place with a sync ``func``; a bound copy that only rebinds ``coroutine``
    would keep that wrapper around the unbound coroutine and fall through to
    the process-global submitter.
    """
    from deerflow.tools.tools import _ensure_sync_invocable_tool

    fallback = AsyncMock()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: fallback)
    _mock_subagent_catalog(monkeypatch)

    # Snapshot func so monkeypatch undoes the in-place wrap after this test.
    monkeypatch.setattr(tool_module.batch_task, "func", tool_module.batch_task.func)
    _ensure_sync_invocable_tool(tool_module.batch_task)

    explicit = _explicit_submitter()
    tools = {tool.name: tool for tool in tool_module.bind_batch_tools(explicit)}
    command = tools["batch_task"].func(
        runtime=_runtime(call_id="call-sync"),
        title="Sync path",
        items=[BatchTaskItem(key="record-1", prompt="Process one")],
        subagent_type="general-purpose",
        tool_call_id="call-sync",
    )

    message = _message(command)
    assert message.status == "success"
    assert message.additional_kwargs["subagent_batch_id"] == "subagent-batch-explicit"
    explicit.submit.assert_awaited_once()
    fallback.submit.assert_not_awaited()


def test_bound_batch_tools_expose_a_sync_invocation_path(monkeypatch) -> None:
    """A copy made before any sync wrap must still carry a usable sync func."""
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: None)
    _mock_subagent_catalog(monkeypatch)

    for singleton in (tool_module.batch_task, tool_module.batch_status, tool_module.cancel_batch):
        monkeypatch.setattr(singleton, "func", None)

    explicit = _explicit_submitter()
    tools = {tool.name: tool for tool in tool_module.bind_batch_tools(explicit)}
    assert all(tool.func is not None for tool in tools.values())

    command = tools["batch_task"].func(
        runtime=_runtime(call_id="call-sync-fresh"),
        title="Sync path",
        items=[BatchTaskItem(key="record-1", prompt="Process one")],
        subagent_type="general-purpose",
        tool_call_id="call-sync-fresh",
    )

    message = _message(command)
    assert message.status == "success"
    assert message.additional_kwargs["subagent_batch_id"] == "subagent-batch-explicit"
    explicit.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("parent_skills", "subagent_skills", "expected_skills"),
    [
        (["safe-skill"], None, ["safe-skill"]),
        (None, None, None),
        (["safe-skill"], [], []),
        (["safe-skill"], ["safe-skill", "other-skill"], ["safe-skill", "other-skill"]),
        ([], ["specialist-skill"], ["specialist-skill"]),
    ],
    ids=[
        "unset-inherits-restricted-parent",
        "unset-inherits-unrestricted-parent",
        "explicit-empty-disables",
        "explicit-widens-beyond-parent",
        "empty-parent-specialist-subagent",
    ],
)
async def test_batch_task_resolves_subagent_skills_tri_state(
    monkeypatch,
    parent_skills,
    subagent_skills,
    expected_skills,
) -> None:
    submitter = _explicit_submitter()
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: submitter)
    monkeypatch.setattr(
        tool_module,
        "get_available_subagent_names",
        lambda **_kwargs: ["general-purpose"],
    )
    monkeypatch.setattr(
        tool_module,
        "get_subagent_config",
        lambda *_args, **_kwargs: SubagentConfig(
            name="general-purpose",
            description="General purpose",
            skills=subagent_skills,
        ),
    )

    tool_call_id = "call-skills"
    runtime = _runtime(call_id=tool_call_id)
    if parent_skills is not None:
        runtime.config["metadata"]["available_skills"] = parent_skills
    else:
        runtime.config["metadata"].pop("available_skills", None)

    command = await tool_module.batch_task.coroutine(
        runtime=runtime,
        title="Tri-state skills",
        items=[BatchTaskItem(key="record-1", prompt="Process one")],
        subagent_type="general-purpose",
        tool_call_id=tool_call_id,
    )

    assert _message(command).status == "success"
    request = submitter.submit.await_args.args[0]
    assert request.execution_spec["subagent_config"]["skills"] == expected_skills


def _revision():
    from deerflow.skills.projection import ThreadSkillViewRevision

    return ThreadSkillViewRevision(policy=("my-skill",), source_signature="src", view_signature="view")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shared_view", "with_revision", "expected_skills"),
    [
        (("my-skill",), True, ["my-skill"]),
        ((), True, []),
        (("my-skill",), False, _MISSING),
        (None, True, _MISSING),
        (["my-skill"], True, _MISSING),
    ],
)
async def test_batch_task_records_the_lead_shared_skill_view(monkeypatch, shared_view, with_revision, expected_skills) -> None:
    from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_KEY, SHARED_THREAD_SKILL_VIEW_REVISION_KEY

    submitter = AsyncMock()
    submitter.submit.return_value = {"id": "subagent-batch-1", "status": "queued", "total_items": 1}
    monkeypatch.setattr(tool_module, "get_subagent_batch_submitter", lambda: submitter)
    monkeypatch.setattr(tool_module, "get_available_subagent_names", lambda **_kwargs: ["general-purpose"])
    monkeypatch.setattr(
        tool_module,
        "get_subagent_config",
        lambda *_args, **_kwargs: SubagentConfig(name="general-purpose", description="General purpose"),
    )

    runtime = _runtime(call_id="call-view")
    if shared_view is not None:
        runtime.context[SHARED_THREAD_SKILL_VIEW_KEY] = shared_view
    if with_revision:
        runtime.context[SHARED_THREAD_SKILL_VIEW_REVISION_KEY] = _revision()

    command = await tool_module.batch_task.coroutine(
        runtime=runtime,
        title="Shared view",
        items=[BatchTaskItem(key="record-1", prompt="Process one")],
        subagent_type="general-purpose",
        tool_call_id="call-view",
    )

    assert _message(command).status == "success"
    spec = submitter.submit.await_args.args[0].execution_spec
    recorded = spec.get("parent_sandbox_skill_view", _MISSING)
    if expected_skills is _MISSING:
        assert recorded is _MISSING
    else:
        assert recorded == {"skills": expected_skills, "revision": _revision().to_json()}
    json.dumps(spec)
