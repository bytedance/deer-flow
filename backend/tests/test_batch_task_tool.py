import asyncio
import importlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import pytest_asyncio
from langchain.agents import create_agent
from langchain.agents.middleware import wrap_tool_call
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy import func, select
from sqlalchemy.schema import DropSchema
from support.symlinks import symlink_or_skip

from deerflow.agents.factory import create_deerflow_agent
from deerflow.agents.features import RuntimeFeatures
from deerflow.authz.provider import AuthzDecision
from deerflow.client import DeerFlowClient
from deerflow.config.app_config import AppConfig
from deerflow.config.authorization_config import AuthorizationConfig
from deerflow.config.database_config import DatabaseConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.paths import Paths
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.mcp_scope import (
    THREAD_INCARNATION_CONTEXT_KEY,
    THREAD_INCARNATION_METADATA_GUARD_KEY,
)
from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.persistence.subagent_batches.model import SubagentBatchItemRow
from deerflow.sandbox import sandbox_provider
from deerflow.subagents import batch_runtime
from deerflow.subagents.batch_runtime import BatchSubmitRequest
from deerflow.subagents.batch_service import SubagentBatchService
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.report_contract import MAX_ACCEPTANCE_CRITERIA, MAX_CRITERION_CHARS
from deerflow.subagents.runtime import SubagentRuntime
from deerflow.tools.builtins.batch_task_tool import BatchTaskItem
from deerflow.tools.tools import get_available_tools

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
    batch_tool_schema: dict | None = None

    def bind_tools(self, tools, **kwargs):
        batch = next((tool for tool in tools if getattr(tool, "name", None) == "batch_task"), None)
        if batch is not None:
            self.batch_tool_schema = convert_to_openai_tool(batch)["function"]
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


async def _submit_through_graph(service, dispatch: AIMessage, run_id: str = "run-1", *, owner: str | None = "user-1") -> ToolMessage:
    graph = create_agent(model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])), tools=tool_module.bind_batch_tools(service, sandbox_enabled=True))
    state = await graph.ainvoke({"messages": [HumanMessage("Process the chunks")]}, {"configurable": {"thread_id": "thread-1"}}, context={"user_id": owner, "run_id": run_id})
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

_MANIFEST = {
    "source": "/mnt/user-data/uploads/papers.jsonl",
    "key_field": "paper_id",
    "instruction": "Extract the method and limitations.",
}


async def _assert_no_manifest_rows(repository):
    assert await repository.list_by_thread("thread-1", user_id="user-1") == []
    async with get_session_factory()() as session:
        assert await session.scalar(select(func.count()).select_from(SubagentBatchItemRow)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_manifest_preserves_record_ids_and_order(batch_service, local_batch_sandbox):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes('{"paper_id":" 论文-B ","method":"first"}\r\n{"paper_id":"paper-a","method":"second"}'.encode())

    receipt = await _submit_through_graph(service, _template_dispatch({"items": [], "manifest": _MANIFEST}))

    assert receipt.status == "success", receipt.content
    batch_id = receipt.additional_kwargs["subagent_batch_id"]
    items = await repository.list_items(batch_id, user_id="user-1", include_prompt=True)
    assert [(item["position"], item["item_key"]) for item in items] == [(0, " 论文-B "), (1, "paper-a")]
    assert all(_MANIFEST["instruction"] in item["prompt"] for item in items)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_manifest_rejects_duplicate_ids_atomically(batch_service, local_batch_sandbox):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"a"}\n{"paper_id":"b"}\n{"paper_id":"a"}\n')

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": _MANIFEST}))

    assert receipt.status == "error"
    assert "line 3" in receipt.content.lower() and "line 1" in receipt.content.lower()
    await _assert_no_manifest_rows(repository)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replace", "delete"])
async def test_manifest_checkpoint_replay_ignores_source_changes_and_lowered_limit(batch_service, local_batch_sandbox, change):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"a"}\n{"paper_id":"b"}\n')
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
    model = _ScriptedModel(messages=iter([_template_dispatch({"manifest": _MANIFEST}), AIMessage(content="Done")]))

    def graph(submitter):
        return create_agent(model=model, tools=tool_module.bind_batch_tools(submitter, sandbox_enabled=True), checkpointer=checkpointer, middleware=[lose_first_receipt])

    with pytest.raises(RuntimeError, match="Lost receipt before checkpoint"):
        await graph(service).ainvoke({"messages": [HumanMessage("Process the records")]}, config, context={"user_id": "user-1", "run_id": "run-1"})
    if change == "delete":
        source.unlink()
    else:
        source.write_bytes(b'{"paper_id":"replacement"}\n')
    lowered = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(max_items_per_batch=1), runtime_config=SubagentRuntimeConfig())
    await graph(lowered).ainvoke(None, config, context={"user_id": "user-1", "run_id": "resumed-run"})

    assert [receipt.status for receipt in receipts] == ["success", "success"], [receipt.content for receipt in receipts]
    batch_id = receipts[0].additional_kwargs["subagent_batch_id"]
    assert receipts[1].additional_kwargs["subagent_batch_id"] == batch_id
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    assert [item["item_key"] for item in await repository.list_items(batch_id, user_id="user-1")] == ["a", "b"]
    if change == "replace":
        new = await _submit_through_graph(lowered, _template_dispatch({"manifest": _MANIFEST}, message_id="ai-new"), "new-run")
        assert new.status == "success", new.content
        assert [item["item_key"] for item in await repository.list_items(new.additional_kwargs["subagent_batch_id"], user_id="user-1")] == ["replacement"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"manifest": {**_MANIFEST, "source": "/mnt/user-data/workspace/new.jsonl"}},
        {"manifest": {**_MANIFEST, "key_field": "other"}},
        {"manifest": {**_MANIFEST, "instruction": "Other work"}},
        {"manifest": _MANIFEST, "max_live_items": 80},
        {"items": [{"key": "a", "prompt": "Other work"}]},
    ],
    ids=["source", "key-field", "instruction", "capacity", "input-form"],
)
async def test_manifest_replay_reports_conflicts_without_reading(batch_service, local_batch_sandbox, args):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"a"}')
    first = await _submit_through_graph(service, _template_dispatch({"manifest": _MANIFEST}))
    source.unlink()

    conflict = await _submit_through_graph(service, _template_dispatch(args), "resumed-run")

    assert first.status == "success", first.content
    assert conflict.status == "error" and "submission conflict" in conflict.content.lower()
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [first.additional_kwargs["subagent_batch_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"", "file is empty"),
        (b'{"paper_id":"first"}\n\n', "line 2: blank"),
        (b'{"paper_id":"\xff"}', "line 1: invalid utf-8"),
        (b'{"paper_id":', "line 1: invalid"),
        (b'["a"]', "line 1: expected a json object"),
        (b'{"paper_id":"a","paper_id":"b"}', "line 1: duplicate json object key"),
        (b'{"paper_id":"a","details":{"x":1,"x":2}}', "line 1: duplicate json object key"),
        (b'{"paper_id":"a","score":NaN}', "line 1: non-finite json constant"),
        (b'{"id":"a"}', "line 1: key_field"),
        (b'{"paper_id":42}', "line 1: key_field"),
        (b'{"paper_id":""}', "line 1: key_field"),
        (b'{"paper_id":"' + b"a" * 129 + b'"}', "line 1: key_field"),
        (rb'{"paper_id":"\ud800"}', "line 1: key_field"),
        (rb'{"paper_id":"\u0000"}', "line 1: key_field"),
    ],
)
async def test_manifest_rejects_invalid_jsonl_without_storing_rows(batch_service, local_batch_sandbox, data, error):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(data)

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": _MANIFEST}))

    assert receipt.status == "error" and error in receipt.content.lower()
    assert str(source) not in receipt.content
    await _assert_no_manifest_rows(repository)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize("kind", ["host-path", "traversal", "outputs", "other-thread", "symlink", "directory", "fifo"])
async def test_manifest_only_reads_regular_files_in_thread_mounts(batch_service, local_batch_sandbox, kind):
    service, repository = batch_service
    paths = local_batch_sandbox
    source = paths.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    paths.ensure_thread_dirs("other-thread", user_id="user-1")
    other = paths.sandbox_uploads_dir("other-thread", user_id="user-1") / source.name
    other.write_bytes(b'{"paper_id":"private"}')
    path = _MANIFEST["source"]
    if kind == "host-path":
        path = str(other)
    elif kind == "traversal":
        path = "/mnt/user-data/uploads/../workspace/papers.jsonl"
    elif kind == "outputs":
        path = "/mnt/user-data/outputs/papers.jsonl"
    elif kind == "symlink":
        symlink_or_skip(source, other)
    elif kind == "directory":
        source.mkdir()
    elif kind == "fifo":
        if os.name != "posix":
            pytest.skip("FIFOs require a POSIX host")
        os.mkfifo(source)

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": {**_MANIFEST, "source": path}}))

    assert receipt.status == "error" and "manifest source" in receipt.content.lower()
    assert str(other) not in receipt.content and str(source) not in receipt.content
    await _assert_no_manifest_rows(repository)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.usefixtures("local_batch_sandbox")
@pytest.mark.parametrize("batch_sandbox_skills_mount", ["/mnt/user-data/uploads/skills", "/mnt/user-data/workspace/skills"], ids=["uploads", "workspace"], indirect=True)
async def test_manifest_rejects_shadowing_skill_mount(batch_service, batch_sandbox_skills_mount):
    service, repository = batch_service
    source = f"{batch_sandbox_skills_mount}/public/example/papers.jsonl"
    provider = sandbox_provider.get_sandbox_provider()
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    sandbox = provider.get(sandbox_id)
    # The real provider selects the projection at this virtual path.
    assert sandbox.download_file(source) == b'{"paper_id":"projected"}'

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": {**_MANIFEST, "source": source}}))

    assert receipt.status == "error" and "manifest source" in receipt.content.lower(), receipt.content
    await _assert_no_manifest_rows(repository)


def _sandbox_policy(config: AppConfig, allow: bool) -> AppConfig:
    config = config.model_copy(deep=True)
    config.authorization = AuthorizationConfig(
        enabled=True,
        provider={"use": "deerflow.authz.rbac:RbacAuthorizationProvider", "config": {"roles": {"user": {"sandbox": {"allow": allow}}}}},
    )
    return config


def _lead_manifest_config(sandbox_config: AppConfig) -> AppConfig:
    return AppConfig(
        sandbox=sandbox_config.sandbox,
        skills=sandbox_config.skills,
        models=[ModelConfig(name="test-model", model="test-model", use="langchain_openai:ChatOpenAI")],
        title={"enabled": False},
        memory={"enabled": False},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize("policy_change", ["revoked", "unreadable"])
async def test_gateway_manifest_uses_current_sandbox_policy(batch_service, local_batch_sandbox, monkeypatch, policy_change):
    from app.gateway.services import resolve_agent_factory
    from deerflow.agents.lead_agent import agent as lead_agent
    from deerflow.config import get_app_config

    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"frozen"}')
    allowed = _sandbox_policy(_lead_manifest_config(get_app_config()), True)
    denied = _sandbox_policy(allowed, False)
    current = allowed

    def load_config():
        if current is None:
            raise OSError("Configuration unavailable")
        return current

    monkeypatch.setattr("deerflow.config.get_app_config", load_config)
    lookup = Mock(wraps=sandbox_provider._get_sandbox_provider_internal)
    monkeypatch.setattr(sandbox_provider, "_get_sandbox_provider_internal", lookup)
    original = _template_dispatch({"manifest": _MANIFEST})
    new = _template_dispatch({"manifest": _MANIFEST}, message_id="ai-new")
    model = _ScriptedModel(messages=iter([original, AIMessage(content="Done"), new, AIMessage(content="Done"), original, AIMessage(content="Done")]))
    monkeypatch.setattr(batch_runtime, "_submitter", service)
    monkeypatch.setattr(lead_agent, "create_chat_model", lambda **_: model)
    run_config = {"configurable": {"thread_id": "thread-1", "subagent_enabled": True}}
    graph = resolve_agent_factory(None)(run_config, app_config=allowed).graph

    async def invoke(run_id):
        state = await graph.ainvoke({"messages": [HumanMessage("Process the records")]}, run_config, context={"user_id": "user-1", "run_id": run_id})
        return next(message for message in state["messages"] if isinstance(message, ToolMessage))

    first = await invoke("first")
    assert first.status == "success", first.content
    lookup.assert_called_once()
    lookup.reset_mock()
    current = denied if policy_change == "revoked" else None

    rejected = await invoke("new")
    assert rejected.status == "error" and "access is not permitted" in rejected.content.lower(), rejected.content
    source.unlink()
    replay = await invoke("replay")
    batch_id = first.additional_kwargs["subagent_batch_id"]
    assert replay.status == "success" and replay.additional_kwargs["subagent_batch_id"] == batch_id, replay.content
    lookup.assert_not_called()
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    async with get_session_factory()() as session:
        assert await session.scalar(select(func.count()).select_from(SubagentBatchItemRow)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize("entry_point", ["sdk-factory", "embedded-client", "tool-catalog", "embedded-lead", "embedded-bootstrap"])
@pytest.mark.parametrize("host_allows", [False, True], ids=["host-denies-process-allows", "host-allows-without-process-config"])
async def test_sdk_manifest_uses_host_sandbox_policy(batch_service, local_batch_sandbox, monkeypatch, tmp_path, entry_point, host_allows):
    from deerflow.config import get_app_config

    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"sdk-record"}')
    process_config = get_app_config()
    assert process_config.authorization.enabled is False
    embedded_lead = entry_point in {"embedded-lead", "embedded-bootstrap"}
    host_config = _sandbox_policy(_lead_manifest_config(process_config) if embedded_lead else process_config, host_allows)
    if host_allows:
        missing_config = str(tmp_path / "missing-config.yaml")
        monkeypatch.setattr("deerflow.config.get_app_config", lambda: AppConfig.from_file(missing_config))
    lookup = Mock(wraps=sandbox_provider._get_sandbox_provider_internal)
    monkeypatch.setattr(sandbox_provider, "_get_sandbox_provider_internal", lookup)
    model = _ScriptedModel(messages=iter([_template_dispatch({"manifest": _MANIFEST}), AIMessage(content="Done")]))
    run_config = {"configurable": {"thread_id": "thread-1"}}
    if entry_point == "sdk-factory":
        runtime = SubagentRuntime(SubagentRuntimeConfig(), batch_submitter=service, app_config=host_config)
        graph = create_deerflow_agent(model, features=RuntimeFeatures(subagent=True, loop_detection=False), subagent_runtime=runtime)
    else:
        monkeypatch.setattr(batch_runtime, "_submitter", service)
        if embedded_lead:
            from deerflow.agents.lead_agent import agent as lead_agent

            monkeypatch.setattr(lead_agent, "create_chat_model", lambda **_: model)
            run_config["configurable"].update(subagent_enabled=True, is_bootstrap=entry_point == "embedded-bootstrap")
            graph = lead_agent.assemble_lead_agent(run_config, app_config=host_config).graph
        elif entry_point == "embedded-client":
            client = DeerFlowClient.__new__(DeerFlowClient)
            client._app_config = host_config
            tools = client._get_tools(model_name=None, subagent_enabled=True, chat_model=model, mcp_user_id="user-1")
            graph = create_agent(model=model, tools=tools)
        else:
            tools = get_available_tools(app_config=host_config, subagent_enabled=True, include_mcp=False)
            graph = create_agent(model=model, tools=tools)

    state = await graph.ainvoke({"messages": [HumanMessage("Submit the manifest")]}, run_config, context={"user_id": "user-1", "run_id": "run-1"})
    receipt = next(message for message in state["messages"] if isinstance(message, ToolMessage))
    if host_allows:
        assert receipt.status == "success", receipt.content
        items = await repository.list_items(receipt.additional_kwargs["subagent_batch_id"], user_id="user-1")
        assert [item["item_key"] for item in items] == ["sdk-record"]
    else:
        assert receipt.status == "error" and "access is not permitted" in receipt.content.lower(), receipt.content
        lookup.assert_not_called()
        await _assert_no_manifest_rows(repository)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_sdk_manifest_initializes_local_provider_from_host_snapshot(batch_service, monkeypatch, tmp_path):
    from deerflow.config import get_app_config

    _, repository = batch_service
    paths = Paths(tmp_path / "sandbox-home")
    paths.ensure_thread_dirs("thread-1", user_id="user-1")
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(tmp_path / "missing-config.yaml"))
    with pytest.raises(FileNotFoundError):
        get_app_config()
    assert sandbox_provider.get_initialized_sandbox_provider() is None
    assert sandbox_provider.get_active_sandbox_binding() is None

    (paths.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl").write_bytes(b'{"paper_id":"cold-start"}')
    host_config = AppConfig(sandbox={"use": "local"}, skills={"path": str(tmp_path / "skills")}, subagent_batches={"enabled": True})
    runtime = SubagentRuntime.from_app_config(host_config, batch_repository=repository)
    # The worker has its own execution tests. This graph exercises admission only.
    monkeypatch.setattr(SubagentBatchService, "_run", AsyncMock())
    model = _ScriptedModel(messages=iter([_template_dispatch({"manifest": _MANIFEST}), AIMessage(content="Done")]))
    async with runtime:
        graph = create_deerflow_agent(model, features=RuntimeFeatures(subagent=True, loop_detection=False), subagent_runtime=runtime)
        state = await graph.ainvoke({"messages": [HumanMessage("Submit the manifest")]}, {"configurable": {"thread_id": "thread-1"}}, context={"user_id": "user-1", "run_id": "run-1"})

    receipt = next(message for message in state["messages"] if isinstance(message, ToolMessage))
    assert receipt.status == "success", receipt.content
    items = await repository.list_items(receipt.additional_kwargs["subagent_batch_id"], user_id="user-1")
    assert [item["item_key"] for item in items] == ["cold-start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_sdk_manifest_rejects_fresh_nonlocal_submission_with_cached_local_provider(batch_service, local_batch_sandbox, monkeypatch, tmp_path):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"original"}')
    features = RuntimeFeatures(subagent=True, loop_detection=False)
    run_config = {"configurable": {"thread_id": "thread-1"}}

    async def submit(sandbox_use, run_id, *responses):
        host_config = AppConfig(sandbox={"use": sandbox_use}, skills={"path": str(tmp_path / "skills")})
        runtime = SubagentRuntime(SubagentRuntimeConfig(), batch_submitter=service, app_config=host_config)
        model = _ScriptedModel(messages=iter([*responses, AIMessage(content="Done")]))
        graph = create_deerflow_agent(model, features=features, subagent_runtime=runtime)
        state = await graph.ainvoke({"messages": [HumanMessage("Submit the manifest")]}, run_config, context={"user_id": "user-1", "run_id": run_id})
        assert ("manifest" in model.batch_tool_schema["parameters"]["properties"]) is (sandbox_use == "local")
        return [message for message in state["messages"] if isinstance(message, ToolMessage)]

    args = {"manifest": _MANIFEST}
    [first] = await submit("local", "run-1", _template_dispatch(args))
    assert first.status == "success", first.content
    batch_id = first.additional_kwargs["subagent_batch_id"]

    source.write_bytes(b'{"paper_id":"updated"}')
    lookup = Mock(wraps=sandbox_provider._get_sandbox_provider_internal)
    monkeypatch.setattr(sandbox_provider, "_get_sandbox_provider_internal", lookup)
    replay, fresh = await submit("aio", "run-2", _template_dispatch(args), _template_dispatch(args, message_id="ai-new"))

    assert replay.status == "success" and replay.additional_kwargs["subagent_batch_id"] == batch_id, replay.content
    assert fresh.status == "error" and "LocalSandboxProvider" in fresh.content, fresh.content
    lookup.assert_not_called()
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    items = await repository.list_items(batch_id, user_id="user-1")
    assert [item["item_key"] for item in items] == ["original"]


@pytest.mark.parametrize(("sandbox_use", "supports_manifest", "advertised"), [("local", True, True), ("aio", True, False), ("local", False, False)])
@pytest.mark.parametrize("is_bootstrap", [False, True], ids=["lead", "bootstrap"])
def test_lead_advertises_manifest_only_when_supported(monkeypatch, sandbox_use, supports_manifest, advertised, is_bootstrap):
    from deerflow.agents.lead_agent import agent as lead_agent

    config = _lead_manifest_config(AppConfig(sandbox={"use": sandbox_use}))
    submitter = AsyncMock()
    if supports_manifest:
        submitter.accepts_manifest = True
    monkeypatch.setattr(batch_runtime, "_submitter", submitter)
    model = _ScriptedModel(messages=iter(()))
    monkeypatch.setattr(lead_agent, "create_chat_model", lambda **_: model)

    create = Mock(wraps=lead_agent.create_agent)
    monkeypatch.setattr(lead_agent, "create_agent", create)
    lead_agent.assemble_lead_agent({"configurable": {"subagent_enabled": True, "is_bootstrap": is_bootstrap}}, app_config=config)
    tool = next(tool for tool in create.call_args.kwargs["tools"] if tool.name == "batch_task")
    schema = convert_to_openai_tool(tool)["function"]

    assert ("manifest" in schema["parameters"]["properties"]) is advertised
    assert ("``manifest``" in schema["description"]) is advertised
    assert ("`manifest`" in create.call_args.kwargs["system_prompt"]) is advertised
    assert "continuation" not in schema["parameters"]["properties"]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize("owned_runtime", [True, False], ids=["owned-runtime", "process-runtime"])
async def test_sdk_without_sandbox_preserves_inline_batch_submissions(batch_service, local_batch_sandbox, monkeypatch, owned_runtime):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"local"}')
    lookup = Mock(wraps=sandbox_provider._get_sandbox_provider_internal)
    monkeypatch.setattr(sandbox_provider, "_get_sandbox_provider_internal", lookup)
    if owned_runtime:
        runtime = SubagentRuntime(SubagentRuntimeConfig(), batch_submitter=service)
    else:
        monkeypatch.setattr(batch_runtime, "_submitter", service)
        runtime = None
    model = _ScriptedModel(
        messages=iter([_template_dispatch({"manifest": _MANIFEST}), _dispatch(1), _template_dispatch({"item_template": _CHUNK_TEMPLATE}, message_id="ai-chunks"), AIMessage(content="Done")]),
    )
    graph = create_deerflow_agent(model, features=RuntimeFeatures(subagent=True, sandbox=False, loop_detection=False), subagent_runtime=runtime)

    state = await graph.ainvoke({"messages": [HumanMessage("Submit batches")]}, {"configurable": {"thread_id": "thread-1"}}, context={"user_id": "user-1", "run_id": "run-1"})
    receipts = [message for message in state["messages"] if isinstance(message, ToolMessage)]
    assert [receipt.status for receipt in receipts] == ["error", "success", "success"], [receipt.content for receipt in receipts]
    assert "sandbox" in receipts[0].content.lower()
    assert "manifest" not in model.batch_tool_schema["parameters"]["properties"]
    assert "``manifest``" not in model.batch_tool_schema["description"]
    lookup.assert_not_called()
    batches = await repository.list_by_thread("thread-1", user_id="user-1")
    assert {batch["id"] for batch in batches} == {receipt.additional_kwargs["subagent_batch_id"] for receipt in receipts[1:]}
    for receipt, expected in zip(receipts[1:], [["job-1"], ["chunk-2", "chunk-3", "chunk-4"]], strict=True):
        items = await repository.list_items(receipt.additional_kwargs["subagent_batch_id"], user_id="user-1")
        assert [item["item_key"] for item in items] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_manifest_authorizes_runtime_owner_before_sandbox_lookup(batch_service, monkeypatch):
    service, repository = batch_service
    decision = AsyncMock(return_value=AuthzDecision(allow=False))
    app_config = AppConfig(sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"}, authorization={"enabled": True})
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.authz.sandbox_authz.resolve_authorization_provider", lambda _: SimpleNamespace(aauthorize=decision))
    lookup = Mock(side_effect=AssertionError("sandbox accessed before authorization"))
    monkeypatch.setattr(sandbox_provider, "_get_sandbox_provider_internal", lookup)

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": _MANIFEST}))

    assert receipt.status == "error" and "access is not permitted" in receipt.content.lower()
    lookup.assert_not_called()
    decision.assert_awaited_once()
    request = decision.await_args.args[0]
    assert (request.principal.user_id, request.resource, request.action) == ("user-1", "sandbox", "execute")
    await _assert_no_manifest_rows(repository)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize(
    ("limit", "count", "instruction", "error"),
    [(2, 3, "Extract.", "line 3: at most 2"), (5_001, 5_001, "Extract.", "line 5001: at most 5,000"), (5_000, 120, "x" * 90_000, "expand to more than 10,000,000")],
    ids=["deployment-cap", "manifest-cap", "expansion-cap"],
)
async def test_manifest_record_and_expansion_limits_are_checked_before_insert(batch_service, local_batch_sandbox, limit, count, instruction, error):
    _, repository = batch_service
    service = SubagentBatchService(repository=repository, config=SubagentBatchesConfig(max_items_per_batch=limit), runtime_config=SubagentRuntimeConfig())
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes("".join(json.dumps({"paper_id": str(i)}) + "\n" for i in range(count)).encode())

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": {**_MANIFEST, "instruction": instruction}}))

    assert receipt.status == "error" and error in receipt.content.lower()
    await _assert_no_manifest_rows(repository)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
@pytest.mark.parametrize("over", ["file", "line", None])
async def test_manifest_byte_limits_at_the_boundary(batch_service, local_batch_sandbox, over):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_work_dir("thread-1", user_id="user-1") / "papers.jsonl"
    line_limit = 16 * 1024
    if over == "line":
        line = b'{"paper_id":"a","text":"\xe8\xae\xba"}'
        source.write_bytes(line.ljust(line_limit + 1) + b"\r\n")
    else:
        exact_line = b'{"paper_id":"' + b"a" * 128 + b'"}'
        rows = [exact_line.ljust(line_limit) + b"\r\n"]
        for index in range(510):
            line = json.dumps({"paper_id": f"paper-{index}"}).encode()
            rows.append(line.ljust(line_limit - 1) + b"\n")
        rows.append(b'{"paper_id":"final"}'.ljust(line_limit - 2))
        data = b"".join(rows)
        assert len(data) == 8 * 1024 * 1024
        source.write_bytes(data + (b" " if over == "file" else b""))

    receipt = await _submit_through_graph(service, _template_dispatch({"manifest": {**_MANIFEST, "source": "/mnt/user-data/workspace/papers.jsonl"}}))

    if over:
        error = "manifest file exceeds 8,388,608" if over == "file" else "line 1: line exceeds 16,384"
        assert receipt.status == "error" and error in receipt.content.lower(), receipt.content
        await _assert_no_manifest_rows(repository)
    else:
        assert receipt.status == "success", receipt.content
        batch = await repository.get_batch(receipt.additional_kwargs["subagent_batch_id"], user_id="user-1")
        assert batch["total_items"] == 512


@pytest.mark.asyncio
async def test_concurrent_manifest_submissions_use_the_committed_snapshot(batch_service, local_batch_sandbox, monkeypatch):
    service, repository = batch_service
    source = local_batch_sandbox.sandbox_uploads_dir("thread-1", user_id="user-1") / "papers.jsonl"
    source.write_bytes(b'{"paper_id":"first"}')
    first_ready, second_ready, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    insert = repository.create_batch

    async def concurrent_insert(**kwargs):
        if kwargs["items"][0]["key"] == "first":
            first_ready.set()
            await second_ready.wait()
            batch = await insert(**kwargs)
            committed.set()
            return batch
        second_ready.set()
        await committed.wait()
        return await insert(**kwargs)

    monkeypatch.setattr(repository, "create_batch", concurrent_insert)
    args = {"manifest": _MANIFEST}
    tasks = [asyncio.create_task(_submit_through_graph(service, _template_dispatch(args)))]
    try:
        await asyncio.wait_for(first_ready.wait(), timeout=10)
        source.write_bytes(b'{"paper_id":"second"}')
        tasks.append(asyncio.create_task(_submit_through_graph(service, _template_dispatch(args), "resumed-run")))
        first, second = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert first.status == second.status == "success", (first.content, second.content)
    batch_id = first.additional_kwargs["subagent_batch_id"]
    assert second.additional_kwargs["subagent_batch_id"] == batch_id
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    assert [item["item_key"] for item in await repository.list_items(batch_id, user_id="user-1")] == ["first"]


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
        ({"items": [{"key": "a", "prompt": "one"}], "item_template": {"prompt": "Do {n}", "count": 2}}, "exactly one"),
        ({"items": [{"key": "a", "prompt": "one"}], "manifest": _MANIFEST}, "exactly one"),
        ({"item_template": _CHUNK_TEMPLATE, "manifest": _MANIFEST}, "exactly one"),
        ({"manifest": {**_MANIFEST, "key_field": ""}}, "key_field"),
        ({"manifest": {**_MANIFEST, "extra": 1}}, "extra"),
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
    ],
    ids=[
        "neither",
        "both",
        "items-with-manifest",
        "template-with-manifest",
        "empty-key-field",
        "unknown-manifest-field",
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
    ],
)
# Rejected before any database write; the over-limit lookup also runs on PostgreSQL below.
@pytest.mark.parametrize("batch_service", ["sqlite"], indirect=True)
async def test_batch_task_rejects_unusable_item_input_without_submitting(batch_service, args, error) -> None:
    service, repository = batch_service

    receipt = await _submit_through_graph(service, _template_dispatch(args))

    assert receipt.status == "error"
    assert error in receipt.content
    assert await repository.list_by_thread("thread-1", user_id="user-1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True], ids=["same-template", "changed-count"])
async def test_item_template_replay_returns_the_batch_or_conflicts(batch_service, changed) -> None:
    service, repository = batch_service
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

    first = await submit(_template_dispatch({"item_template": _CHUNK_TEMPLATE}), "run-1")
    replay = await submit(_template_dispatch({"item_template": {**_CHUNK_TEMPLATE, "count": 4} if changed else _CHUNK_TEMPLATE}), "resumed-run")

    batch_id = first.additional_kwargs["subagent_batch_id"]
    if changed:
        assert replay.status == "error" and "submission conflict" in replay.content.lower()
    else:
        assert replay.status == "success" and replay.additional_kwargs["subagent_batch_id"] == batch_id
    assert [batch["id"] for batch in await repository.list_by_thread("thread-1", user_id="user-1")] == [batch_id]
    assert [item["item_key"] for item in await repository.list_items(batch_id, user_id="user-1")] == ["chunk-2", "chunk-3", "chunk-4"]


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
