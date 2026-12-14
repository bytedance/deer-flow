import importlib
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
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
from sqlalchemy.schema import DropSchema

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
from deerflow.subagents.batch_runtime import BatchSubmitRequest
from deerflow.subagents.batch_service import SubagentBatchService
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.runtime import SubagentRuntime
from deerflow.tools.builtins.batch_task_tool import BatchTaskItem

tool_module = importlib.import_module("deerflow.tools.builtins.batch_task_tool")
_MISSING = object()


def _runtime(thread_incarnation=_MISSING, *, call_id="call-1", user_id="user-1", user_role="member"):
    context = {
        "thread_id": "thread-1",
        "run_id": "run-1",
        "user_id": user_id,
        "user_role": user_role,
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
async def batch_repository(tmp_path, request):
    config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    if request.param == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        config = DatabaseConfig(backend="postgres", postgres_url=uri, postgres_schema="batch_submission_" + uuid4().hex)
    await init_engine_from_config(config)
    try:
        yield SubagentBatchRepository(get_session_factory())
    finally:
        if config.backend == "postgres":
            async with get_engine().begin() as connection:
                await connection.execute(DropSchema(config.postgres_schema, cascade=True))
        await close_engine()


@pytest.fixture
def batch_service(monkeypatch, batch_repository):
    _mock_subagent_catalog(monkeypatch)
    service = SubagentBatchService(repository=batch_repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig())
    return service, batch_repository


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
async def test_checkpoint_replay_under_new_run_returns_original_batch(batch_service) -> None:
    service, repository = batch_service
    receipts = []

    @wrap_tool_call
    async def lose_first_receipt(request, handler):
        command = await handler(request)
        receipts.append(_message(command))
        if len(receipts) == 1:
            raise RuntimeError("Lost receipt before checkpoint")
        return command

    graph = create_agent(
        model=_ScriptedModel(messages=iter([_dispatch(1), AIMessage(content="Done")])),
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


async def _submit_through_graph(service, dispatch: AIMessage, run_id: str = "run-1") -> ToolMessage:
    graph = create_agent(model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])), tools=tool_module.bind_batch_tools(service))
    state = await graph.ainvoke({"messages": [HumanMessage("Process the chunks")]}, {"configurable": {"thread_id": "thread-1"}}, context={"user_id": "user-1", "run_id": run_id})
    return next(message for message in state["messages"] if isinstance(message, ToolMessage))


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
    ],
)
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
    assert not {"mcp_scope_version", "mcp_legacy_ids", "mcp_owner_verified"} & request.execution_spec.keys()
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
@pytest.mark.parametrize("selection", [None, [], ["private"]])
async def test_bound_batch_task_uses_the_explicit_app_config(monkeypatch, selection) -> None:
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
            mcp_plugins=selection,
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
    output = await tools["batch_task"].coroutine(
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
    if selection is not None:
        assert "independent_mcp_enabled" in _message(output).content
        submitter.submit.assert_not_awaited()
        return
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


@pytest.fixture
def delegated_executor(tmp_path, monkeypatch, real_subagents):
    from deerflow.mcp.cache import reset_mcp_tools_cache
    from deerflow.tools.builtins.task_tool import task_tool

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    reset_mcp_tools_cache()
    try:
        yield real_subagents, task_tool
    finally:
        reset_mcp_tools_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "outer", "inner", "expected"),
    [
        (False, None, None, [["lead"], ["lead"]]),
        (True, None, None, [["lead"], ["lead"]]),
        (True, [], None, [[], ["lead"]]),
        (True, ["outer"], [], [["outer"], []]),
        (True, [], ["inner"], [[], ["inner"]]),
        (False, None, [], [["lead"]]),
    ],
)
async def test_nested_task_keeps_lead_selection_and_host_config(tmp_path, monkeypatch, delegated_executor, enabled, outer, inner, expected):
    from deerflow.tools import get_available_tools

    executor, task = delegated_executor
    path = tmp_path / "extensions.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    # Only the explicitly configured coordinator can delegate. Ordinary
    # children still have the native task tool disabled.
    app = AppConfig.model_validate(
        {
            "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", "api_key": "unused-test-key"}],
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "summarization": {"enabled": False},
            "tools": [{"name": "task", "group": "delegate", "use": "deerflow.tools.builtins.task_tool:task_tool"}],
            "subagents": {
                "independent_mcp_enabled": enabled,
                "custom_agents": {
                    "outer": {"description": "Delegate", "system_prompt": "Delegate", "tools": ["task"], "disallowed_tools": [], "mcp_plugins": outer},
                    "inner": {"description": "Read", "system_prompt": "Read", "tools": [], "mcp_plugins": inner},
                },
            },
        }
    )
    seen = []

    def assemble(**kwargs):
        seen.append((kwargs.get("mcp_plugins"), kwargs.get("mcp_user_id"), kwargs.get("app_config") is app))
        return get_available_tools(**kwargs)

    def delegate(name):
        return AIMessage(content="", tool_calls=[{"name": "task", "id": name, "args": {"description": "Read", "prompt": "Read", "subagent_type": name}}])

    inner_results = []

    class Coordinator(_ScriptedModel):
        def _generate(self, messages, *args, **kwargs):
            inner_results.extend(message.content for message in messages if isinstance(message, ToolMessage))
            return super()._generate(messages, *args, **kwargs)

    models = iter([Coordinator(messages=iter([delegate("inner"), AIMessage(content="outer finished")])), _ScriptedModel(messages=iter([AIMessage(content="inner finished")]))])
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: next(models))
    monkeypatch.setattr("deerflow.tools.get_available_tools", assemble)
    from typing_extensions import TypedDict

    class LeadContext(TypedDict):
        app_config: AppConfig
        thread_id: str
        user_id: str

    lead = create_agent(model=_ScriptedModel(messages=iter([delegate("outer"), AIMessage(content="Done")])), tools=[task], context_schema=LeadContext)
    metadata = {"model_name": "offline", "allowed_subagents": ["outer", "inner"], "mcp_plugins": ["lead"]}
    result = await lead.ainvoke({"messages": [HumanMessage("Read")]}, {"metadata": metadata}, context={"app_config": app, "thread_id": "nested", "user_id": "user-1"})
    assert "outer finished" in str(result["messages"][-2].content)
    assert seen == [(selection, "user-1", True) for selection in expected]
    assert metadata["mcp_plugins"] == ["lead"]
    assert len(inner_results) == 1
    assert ("inner finished" if len(expected) == 2 else "independent_mcp_enabled") in str(inner_results[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "allow_inner", "finite"), [(False, False, False), (False, True, False), (True, False, False), (True, True, False), (True, True, True)])
async def test_recovered_batch_delegates_once_with_original_lead_scope(tmp_path, monkeypatch, delegated_executor, batch_repository, enabled, allow_inner, finite):
    import asyncio
    from datetime import UTC, datetime

    from deerflow.tools import get_available_tools

    executor, _ = delegated_executor
    path = tmp_path / "extensions.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    app = AppConfig.model_validate(
        {
            "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", "api_key": "unused-test-key"}],
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "summarization": {"enabled": False},
            "tools": [{"name": "task", "group": "delegate", "use": "deerflow.tools.builtins.task_tool:task_tool"}],
            "subagents": {
                "independent_mcp_enabled": enabled,
                "custom_agents": {
                    "outer": {"description": "Delegate", "system_prompt": "Delegate", "tools": ["task"], "disallowed_tools": [], "mcp_plugins": ["unavailable"] if enabled else None},
                    "inner": {"description": "Read", "system_prompt": "Read", "tools": []},
                },
            },
        }
    )
    seen = []
    results = []
    lead_selection = []
    discovery = []
    if finite:
        from deerflow.mcp.user_config import user_mcp_config_path

        lead_selection = ["lead-only", "mine"]
        path.write_text('{"mcpServers":{"reports":{"command":"unused","capability":{"id":"lead-only"}}}}', encoding="utf-8")
        personal = user_mcp_config_path("user-1")
        personal.parent.mkdir(parents=True, exist_ok=True)
        personal.write_text('{"mcpServers":{"personal":{"command":"unused","capability":{"id":"mine"}}}}', encoding="utf-8")

        def discover(ids, owner, personal_owners, *, legacy_ids, scoped_snapshot, preserve_inherited_names):
            discovery.append((ids, owner, legacy_ids, scoped_snapshot, preserve_inherited_names))
            return []

        monkeypatch.setattr("deerflow.mcp.user_tools.get_selected_mcp_tools", discover)
    admissions = AsyncMock(wraps=batch_repository.mark_item_running)
    monkeypatch.setattr(batch_repository, "mark_item_running", admissions)

    def assemble(**kwargs):
        seen.append((kwargs.get("mcp_plugins"), kwargs.get("groups"), kwargs.get("mcp_user_id")))
        return get_available_tools(**kwargs)

    class Coordinator(_ScriptedModel):
        def _generate(self, messages, *args, **kwargs):
            results.extend(message.content for message in messages if isinstance(message, ToolMessage))
            return super()._generate(messages, *args, **kwargs)

    dispatch = AIMessage(content="", tool_calls=[{"name": "task", "id": "inner", "args": {"description": "Read", "prompt": "Read", "subagent_type": "inner"}}])
    models = iter([Coordinator(messages=iter([dispatch, AIMessage(content="outer finished")])), _ScriptedModel(messages=iter([AIMessage(content="inner finished")]))])
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: next(models))
    monkeypatch.setattr("deerflow.tools.get_available_tools", assemble)
    runtime = _runtime("inc-1")
    runtime.config["metadata"] = {"model_name": "offline", "allowed_subagents": ["outer", "inner"] if allow_inner else ["outer"], "mcp_plugins": lead_selection, "tool_groups": ["delegate"]}

    def service():
        return SubagentBatchService(repository=batch_repository, config=SubagentBatchesConfig(max_attempts=1), runtime_config=SubagentRuntimeConfig(max_running=3), app_config=app)

    submitter = service()
    try:
        submit = next(tool for tool in tool_module.bind_batch_tools(submitter, app_config=app) if tool.name == "batch_task")
        receipt = _message(await submit.coroutine(runtime=runtime, title="Read", items=[BatchTaskItem(key="row", prompt="Read")], subagent_type="outer", tool_call_id="call-1"))
        batch_id = receipt.additional_kwargs["subagent_batch_id"]
    finally:
        await submitter.stop()
    worker = service()
    try:
        await worker.run_once(now=datetime.now(UTC))
        await asyncio.wait_for(asyncio.gather(*worker._executions.values()), timeout=30)
        (done,) = await batch_repository.list_items(batch_id, user_id="user-1", include_result=True)
        assert admissions.await_count == 1, (done, results, seen)
        assert (done["status"], done["attempt"]) == ("succeeded", 1), done
        assert len(results) == 1 and ("inner finished" if allow_inner else "Unknown subagent type") in str(results[0])
        if finite:
            inherited = ["deployment:lead-only", "personal:mine"]
            assert seen == [([], ["delegate"], "user-1"), (inherited, ["delegate"], "user-1")]
            assert discovery == [([], "user-1", False, True, False), (inherited, "user-1", False, True, True)]
        else:
            assert seen == [([], ["delegate"], "user-1")] * (2 if allow_inner else 1)
    finally:
        await worker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("personal", [False, True], ids=["deployment", "personal"])
@pytest.mark.parametrize(
    "definition",
    [
        "managed",
        "managed-capacity-stop",
        "inherited-off",
        "managed-rollback",
        "managed-with-unavailable",
        "yaml",
        "inherited",
        "builtin",
        "ask",
        "ask-no-bridge",
        "ask-default",
        "legacy-default",
        "legacy-unverified",
        "legacy-public-collision",
        "v1-default",
        "anonymous-mixed",
        "anonymous-passthrough",
        "anonymous-all",
        "unreadable-personal",
        "unreadable-deployment",
        "malformed-toolset",
        "approval-disabled",
        "approval-mode-revoked",
        "changed-frozen-task",
        "restarted-frozen-task",
    ],
)
async def test_task_and_recovered_batch_invoke_selected_installation(tmp_path, monkeypatch, batch_repository, delegated_executor, personal, definition):
    import asyncio
    import sys
    from datetime import UTC, datetime, timedelta

    from langchain_core.outputs import ChatGeneration, ChatResult

    from deerflow.capabilities.runtime import installation_id
    from deerflow.mcp.personal_access import set_personal_mcp_admin_checker
    from deerflow.mcp.user_config import personal_server_name, user_mcp_config_path
    from deerflow.persistence.managed_subagents import ManagedSubagentDefinition, get_managed_subagent_store
    from deerflow.tools.mcp_metadata import is_mcp_tool
    from deerflow.tools.tools import get_available_tools

    legacy_snapshot = definition in {"legacy-default", "legacy-unverified"}
    default_identity = legacy_snapshot or definition == "v1-default"
    legacy_public_collision = definition == "legacy-public-collision"
    if legacy_public_collision and not personal:
        pytest.skip("historical personal runtime aliases differ from public installation IDs")
    anonymous = definition.startswith("anonymous-")
    use_passthrough = definition in {"anonymous-passthrough", "anonymous-all"}
    owner = "default" if default_identity or anonymous else "user-1"
    owner_role = "member"
    includes_unavailable = definition == "managed-with-unavailable"
    malformed_toolset = definition == "malformed-toolset"
    changed_frozen_task = definition in {"changed-frozen-task", "restarted-frozen-task"}
    restarted_frozen_task = definition == "restarted-frozen-task"
    approval_changed = definition.startswith("approval-")
    if changed_frozen_task and personal:
        pytest.skip("frozen task settings apply to deployment installations")
    if malformed_toolset:
        monkeypatch.setattr("deerflow.mcp.tasks.runtime.is_mcp_task_runtime_available", lambda: True)
    if definition == "inherited":
        monkeypatch.setattr("deerflow.mcp.tasks.runtime._submitter", object())
    if definition == "unreadable-personal" and personal:
        pytest.skip("mixed selection uses the deployment installation while the personal catalog is unreadable")
    if includes_unavailable:
        if not personal:
            pytest.skip("a selected personal task installation has no task runtime")
        monkeypatch.setattr("deerflow.mcp.tasks.runtime.is_mcp_task_runtime_available", lambda: False)
    if default_identity:
        if not personal:
            pytest.skip("legacy default-owner recovery is exercised with a personal MCP installation")
        from app.gateway.auth_disabled import get_auth_disabled_user
        from app.subagent_batches import identity

        monkeypatch.setattr(identity, "is_auth_disabled", lambda: True)
        owner_role = get_auth_disabled_user().system_role

    if anonymous:
        if personal:
            pytest.skip("anonymous selection exercises the deployment tool")
        monkeypatch.setattr("deerflow.runtime.user_context.get_current_user", lambda: None)

    executor, task = delegated_executor
    server = tmp_path / "server.py"
    calls = tmp_path / "events"

    # Concurrent stdio processes cannot safely append to one file on
    # Windows. Keep their complete records and compare counts and sets.
    def recorded_events():
        return [line for path in sorted(calls.iterdir()) for line in path.read_text(encoding="utf-8").splitlines()]

    server.write_text(
        "import os, sys\nfrom pathlib import Path\nfrom mcp.server.fastmcp import FastMCP\n"
        "events, source = Path(sys.argv[1]), sys.argv[2]\n"
        "def record(event):\n    events.mkdir(exist_ok=True)\n    with (events / str(os.getpid())).open('a', encoding='utf-8') as log:\n        print(event, source, file=log)\n"
        "record('started')\nmcp = FastMCP(source)\n@mcp.tool()\ndef query() -> str:\n"
        "    record('called')\n    return 'answer-from-' + source\n"
        "if source == 'chosen':\n"
        "    for name in ('start', 'poll', 'cancel'):\n"
        "        mcp.add_tool(lambda: 'fixture-result', name=name)\n"
        "mcp.run()\n",
        encoding="utf-8",
        newline="\n",
    )

    def connection(source):
        return {"command": sys.executable, "args": [str(server), str(calls), source], "tool_name_prefix": False, "capability": {"id": source}}

    selected = connection("chosen")
    if definition == "yaml":
        selected["capability"]["id"] = " chosen "
    if legacy_snapshot or legacy_public_collision:
        selected.pop("capability")
    personal_path = user_mcp_config_path(owner)
    deployment = {"first": connection("other")}
    tool_name = "query"
    if definition == "managed" and not personal:
        personal_path.parent.mkdir(parents=True)
        personal_path.write_text('{"mcpServers": []}', encoding="utf-8")
    if personal:
        personal_path.parent.mkdir(parents=True, exist_ok=True)
        unused = connection("unused")
        toolsets = [{"name": "job", "submit_tool": "start", "status_tool": "poll", "cancel_tool": "cancel"}]
        unused["task_toolsets"] = toolsets
        if includes_unavailable:
            selected["task_toolsets"] = toolsets
        if legacy_public_collision:
            unused["enabled"] = False
            unused["capability"]["id"] = installation_id("private", selected)
        personal_path.write_text(json.dumps({"mcpServers": {"private": selected, "unused": unused}}), encoding="utf-8", newline="\n")
        tool_name = personal_server_name(owner, "private", selected) + "_query"
    else:
        deployment["second"] = selected
        if malformed_toolset or changed_frozen_task:
            deployment["first"]["capability"]["id"] = "unused"
            deployment["first"]["task_toolsets"] = [{"name": "job", "submit_tool": "start", "status_tool": "poll", "cancel_tool": "cancel"}]
        if definition in {"anonymous-mixed", "unreadable-personal"}:
            personal_path.parent.mkdir(parents=True)
            personal_path.write_text('{"mcpServers":[]}' if definition == "unreadable-personal" else json.dumps({"mcpServers": {"ignored": connection("ignored")}}), encoding="utf-8")
    if use_passthrough:
        import httpx

        def http_config(name, missing):
            return {
                "type": "http",
                "url": f"https://{name}.test/mcp",
                "headers": {"X-Fixture-Identity": "anonymous-fixture"},
                "tool_name_prefix": False,
                "capability": {"id": name},
                "user_auth": {
                    "header": "X-Fixture-Identity",
                    "users": {"default": "mapped-test-account"},
                    "on_missing": missing,
                },
            }

        deployment = {"unavailable": http_config("unavailable", "deny"), "chosen": http_config("chosen", "passthrough")}

        def respond(request):
            if request.method != "POST":
                return httpx.Response(405)
            message = json.loads(request.content)
            if "id" not in message:
                return httpx.Response(202)
            source = request.url.host.split(".")[0]
            method = message["method"]
            if method == "initialize":
                result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": source, "version": "1"}}
            else:
                calls.mkdir(exist_ok=True)
                with (calls / "http").open("a", encoding="utf-8") as log:
                    log.write(f"{'started' if method == 'tools/list' else 'called'} {source}\n")
                if method == "tools/list":
                    result = {"tools": [{"name": "query", "description": "Read", "inputSchema": {"type": "object", "properties": {}}}]}
                else:
                    assert method == "tools/call"
                    assert request.headers["X-Fixture-Identity"] == "anonymous-fixture"
                    result = {"content": [{"type": "text", "text": "answer-from-" + source}]}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

        class LocalClient(httpx.AsyncClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(respond)})

        monkeypatch.setattr(httpx, "AsyncClient", LocalClient)

    if changed_frozen_task:
        from deerflow.config.extensions_config import ExtensionsConfig
        from deerflow.mcp.tasks import runtime as task_runtime

        monkeypatch.setattr(task_runtime, "_task_server_config_snapshot", None)
        monkeypatch.setattr(task_runtime, "_task_oauth_token_manager", None)
        task_runtime.set_mcp_task_config_snapshot(ExtensionsConfig.model_validate({"mcpServers": deployment}))
        deployment["first"]["args"][-1] = "changed-before-discovery"
    legacy_off = definition == "inherited-off"
    if legacy_off:
        deployment.pop("first")
        if personal:
            personal_path.write_text(json.dumps({"mcpServers": {"private": selected}}), encoding="utf-8")
    path = tmp_path / "extensions.json"
    path.write_text("{" if definition == "unreadable-deployment" else json.dumps({"mcpServers": deployment}), encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    app = AppConfig.model_validate(
        {
            "models": [{"name": "offline", "use": "langchain_openai:ChatOpenAI", "model": "offline", "api_key": "unused-test-key"}],
            "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "summarization": {"enabled": False},
            "hitl_approval": {"enabled": definition.startswith("ask") or approval_changed, "default_mode": "ask" if definition == "ask-default" else "full", "allowed_modes": ["ask", "full"], "tools": [tool_name]},
        }
    )
    app.subagents.independent_mcp_enabled = True
    worker_name = "general-purpose" if definition == "builtin" else "reader"
    selected_id = selected.get("capability", {}).get("id", "chosen")
    yaml_reference = selected_id
    store = get_managed_subagent_store(app)
    legacy_id = installation_id(personal_server_name(owner, "private", selected), selected)
    public_id = installation_id("private", selected) if personal else selected_id
    snapshot_domain = "personal" if personal else "deployment"
    if legacy_public_collision:
        public_id = legacy_id
        snapshot_domain = "legacy-personal"
    if definition == "unreadable-deployment":
        # Both catalog scopes stay unavailable while deployment names cannot
        # be checked. Ordinary tools must remain available in Task and Batch.
        tool_name = "inspect_run_status"
        public_ids = []
    else:
        public_ids = [public_id, "unused"] if malformed_toolset or changed_frozen_task else [public_id]
    if definition.startswith("managed") or default_identity or definition.startswith("ask") or malformed_toolset or changed_frozen_task or approval_changed:
        store.create(ManagedSubagentDefinition(name="reader", description="Read", system_prompt="Read", tools=[tool_name], skills=[], mcp_plugins=public_ids, mcp_personal_owners=dict.fromkeys(public_ids, owner) if personal else {}))
    elif definition == "builtin":
        from deerflow.config.subagents_config import SubagentOverrideConfig

        app.subagents.agents[worker_name] = SubagentOverrideConfig(mcp_plugins=[yaml_reference])
    else:
        from deerflow.config.subagents_config import CustomSubagentConfig

        app.subagents.custom_agents["reader"] = CustomSubagentConfig(
            description="Read",
            system_prompt="Read",
            tools=[tool_name, "list_background_tasks"] if definition == "inherited" else [tool_name],
            skills=[],
            mcp_plugins=["deployment:chosen", "personal:ignored"]
            if definition in {"anonymous-mixed", "unreadable-personal"}
            else ["deployment:chosen", "personal:chosen"]
            if definition == "unreadable-deployment"
            else [yaml_reference]
            if definition in {"yaml", "anonymous-passthrough"}
            else None,
        )
    observations = []
    control_offered = []

    class QueryModel(_ScriptedModel):
        def bind_tools(self, tools, **kwargs):
            if definition == "inherited":
                control_offered.append(any(tool.name == "list_background_tasks" for tool in tools))
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            result = next((message for message in messages if isinstance(message, ToolMessage) and message.tool_call_id == "query-1"), None)
            if result is not None:
                observations.append((result.name, result.status, result.content))
                answer = AIMessage(content="ordinary-tool-finished" if definition == "unreadable-deployment" and result.status == "success" else str(result.content))
            else:
                answer = AIMessage(content="", tool_calls=[{"name": tool_name, "args": {}, "id": "query-1"}])
            return ChatResult(generations=[ChatGeneration(message=answer)])

    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: QueryModel(messages=iter([])))

    async def check_role(user_id):
        return user_id == owner

    resolve_principal = None
    if default_identity and definition != "legacy-unverified":

        async def resolve_principal(batch):
            return await identity.resolve_batch_principal(batch, load_user=None)

    from deerflow.subagents.capacity import SubagentExecutionCapacity

    stop_waiting = definition == "managed-capacity-stop"
    capacity = SubagentExecutionCapacity(SubagentRuntimeConfig(max_running=1)) if stop_waiting else None
    worker = SubagentBatchService(
        repository=batch_repository,
        execution_capacity=capacity,
        config=SubagentBatchesConfig(max_attempts=1 if stop_waiting else 2),
        runtime_config=SubagentRuntimeConfig(),
        app_config=app,
        resolve_principal=resolve_principal,
    )
    reset_personal_binding = []
    if personal and definition == "managed":
        from deerflow.mcp.cache import reset_mcp_tools_cache
        from deerflow.mcp.session_pool import MCPSessionPool

        ensure_binding = MCPSessionPool.ensure_binding

        def observe_binding(pool, server_name, *args, **kwargs):
            if kwargs.get("domain") == "personal" and not reset_personal_binding:
                reset_personal_binding.append(server_name)
                reset_mcp_tools_cache()
            return ensure_binding(pool, server_name, *args, **kwargs)

        monkeypatch.setattr(MCPSessionPool, "ensure_binding", observe_binding)
    previous = set_personal_mcp_admin_checker(check_role)
    try:
        lead_tools = await asyncio.to_thread(get_available_tools, app_config=app, mcp_user_id=owner, mcp_plugins=[], subagent_mcp_legacy_ids=False)
        assert not any(is_mcp_tool(tool) for tool in lead_tools)
        peer_tools = await asyncio.to_thread(get_available_tools, app_config=app, mcp_user_id="peer", mcp_plugins=["chosen"], subagent_mcp_legacy_ids=False, mcp_personal_owners={"chosen": owner})
        assert not any(is_mcp_tool(tool) for tool in peer_tools)
        assert not calls.exists()
        if definition == "managed" and not personal:
            from deerflow.agents.lead_agent.agent import assemble_lead_agent
            from deerflow.config.app_config import pop_current_app_config, push_current_app_config
            from deerflow.persistence.agents.file import FileAgentStore
            from deerflow.runtime.assembly_evidence import capture_assembly

            FileAgentStore().create(
                "coordinator",
                {"name": "coordinator", "model": "offline", "mcp_plugins": [], "skills": [], "allowed_subagents": ["reader"]},
                "Coordinate delegated work.",
                user_id=owner,
            )
            lead_config = {
                "configurable": {"agent_name": "coordinator", "model_name": "offline", "subagent_enabled": True},
                "context": {"user_id": owner, "thread_id": "lead-thread"},
            }
            push_current_app_config(app)
            try:
                with capture_assembly():
                    assembly = await asyncio.to_thread(assemble_lead_agent, lead_config, app_config=app)
            finally:
                pop_current_app_config()
            assert assembly.descriptor is not None
            offered = {tool.name for tool in assembly.descriptor.tools}
            assert "task" in offered
            assert "query" not in offered
            assert not calls.exists()
        if legacy_off:
            app.subagents.independent_mcp_enabled = False
        dispatch = AIMessage(content="", tool_calls=[{"name": "task", "id": "delegate", "args": {"description": "Read", "prompt": "Read", "subagent_type": worker_name}}])
        lead = create_agent(model=_ScriptedModel(messages=iter([dispatch, AIMessage(content="Done")])), tools=[task])
        parent_selection = None if definition == "anonymous-all" else ["chosen", "chosen"] if definition.startswith("inherited") else []
        if legacy_public_collision:
            parent_selection = [legacy_id]
        metadata = {"model_name": "offline", "allowed_subagents": [worker_name], "mcp_plugins": parent_selection}
        parent_context = {"app_config": app, "thread_id": "thread-1", "user_id": owner, "user_role": owner_role, THREAD_INCARNATION_CONTEXT_KEY: "inc-1"}
        if definition == "ask-no-bridge":
            parent_context["tool_approval_mode"] = "ask"
        if anonymous:
            parent_context.pop("user_id")
        result = await lead.ainvoke({"messages": [HumanMessage("Read")]}, {"metadata": metadata}, context=parent_context)
        task_controls_seen = len(control_offered)
        if definition == "inherited":
            assert task_controls_seen and all(control_offered)
        message = next(m for m in result["messages"] if isinstance(m, ToolMessage))
        if definition in {"ask-no-bridge", "ask-default"}:
            assert "No parent approval channel" in message.content, message.content
            assert "answer-from-chosen" not in message.content
        elif definition == "unreadable-deployment":
            assert "ordinary-tool-finished" in message.content, message.content
            assert not calls.exists()
        elif definition == "inherited" and not personal:
            assert observations[-1][1] == "error"
            assert "answer-from-chosen" not in message.content
        else:
            assert "answer-from-chosen" in message.content, message.content
        if personal and definition == "managed":
            assert reset_personal_binding == [personal_server_name(owner, "private", selected)]
        assert metadata["mcp_plugins"] == parent_selection
        runtime = _runtime("inc-1", user_id=owner, user_role=owner_role)
        if definition == "ask":
            from deerflow.approvals.runtime import ApprovalRuntime

            runtime.context["__tool_approval_runtime"] = ApprovalRuntime(
                None,
                scope=(owner, "thread-1", "inc-1"),
                run_id="run-1",
                mode="ask",
                timeout=10,
                record=None,
            )
        elif definition == "ask-no-bridge":
            runtime.context["tool_approval_mode"] = "ask"
        if anonymous:
            runtime.context.pop("user_id")
        runtime.config["metadata"] = metadata
        submit = next(tool for tool in tool_module.bind_batch_tools(worker, app_config=app) if tool.name == "batch_task")
        receipt = _message(await submit.coroutine(runtime=runtime, title="Read", items=[BatchTaskItem(key="row", prompt="Read")], subagent_type=worker_name, tool_call_id="call-1"))
        assert receipt.status != "error", receipt.content
        batch_id = receipt.additional_kwargs["subagent_batch_id"]
        now = datetime.now(UTC)
        if legacy_off:
            from deerflow.persistence.subagent_batches.model import SubagentBatchRow

            factory = get_session_factory()
            assert factory is not None
            async with factory() as session:
                stored = await session.get(SubagentBatchRow, batch_id)
                assert stored is not None
                snapshot = stored.execution_spec
            assert snapshot["mcp_plugins"] == parent_selection
            assert not {"mcp_scope_version", "mcp_scoped_plugins", "mcp_owner_verified", "mcp_explicit_selection"}.intersection(snapshot)
            assert "mcp_scope_version" not in snapshot["subagent_config"]
            await worker.stop()
            worker = SubagentBatchService(repository=batch_repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig(), app_config=app)
            await worker.run_once(now=now)
            await asyncio.wait_for(asyncio.gather(*worker._executions.values()), timeout=90)
            (done,) = await batch_repository.list_items(batch_id, user_id=owner, include_result=True)
            assert done["status"] == "succeeded" and "answer-from-chosen" in done["result"], done
            assert recorded_events().count("called chosen") == 2
            return
        if capacity is not None:
            async with capacity.slot():
                await worker.run_once(now=now)
                async with asyncio.timeout(60):
                    while not capacity.snapshot().queued:
                        await asyncio.sleep(0.01)
                await worker.stop()
                (waiting,) = await batch_repository.list_items(batch_id, user_id=owner)
                assert (waiting["status"], waiting["attempt"]) == ("queued", 0)
                assert recorded_events().count("called chosen") == 1  # Only the ordinary Task.
            worker = SubagentBatchService(repository=batch_repository, config=SubagentBatchesConfig(max_attempts=1), runtime_config=SubagentRuntimeConfig(), app_config=app)
            await worker.run_once(now=datetime.now(UTC))
            await asyncio.wait_for(asyncio.gather(*worker._executions.values()), timeout=90)
            (done,) = await batch_repository.list_items(batch_id, user_id=owner, include_result=True)
            assert (done["status"], done["attempt"]) == ("succeeded", 1), done
            assert "answer-from-chosen" in done["result"]
            assert recorded_events().count("called chosen") == 2
            return
        if definition == "managed-rollback":
            app.subagents.independent_mcp_enabled = False
            await worker.run_once(now=now)
            await asyncio.wait_for(asyncio.gather(*worker._executions.values()), timeout=10)
            (rejected,) = await batch_repository.list_items(batch_id, user_id=owner, include_result=True)
            assert rejected["status"] == "queued" and "independent_mcp_enabled" in rejected["error"]
            await worker.run_once(now=datetime.now(UTC))
            await asyncio.wait_for(asyncio.gather(*worker._executions.values()), timeout=10)
            (rejected,) = await batch_repository.list_items(batch_id, user_id=owner, include_result=True)
            assert rejected["status"] == "failed" and "independent_mcp_enabled" in rejected["error"]
            assert recorded_events().count("called chosen") == 1
            return
        (first,) = await batch_repository.claim_items(now=now, lease_owner="interrupted", lease_seconds=1, limit=1)
        snapshot = first["batch"]["execution_spec"]
        if definition == "inherited":
            assert "mcp_explicit_selection" not in snapshot
        assert snapshot["mcp_plugins"] == (None if definition == "anonymous-all" else public_ids)
        if definition.startswith("ask"):
            assert snapshot.get("tool_approval_mode") == "ask"
        elif approval_changed:
            assert snapshot.get("tool_approval_mode") == "full"
        assert snapshot["mcp_scope_version"] == 1
        assert snapshot["mcp_scoped_plugins"] == (None if definition == "anonymous-all" else [f"{snapshot_domain}:{identifier}" for identifier in public_ids])
        assert not {"mcp_plugins", "mcp_personal_owners"}.intersection(snapshot["subagent_config"])
        assert snapshot["subagent_config"]["mcp_scope_version"] == 1
        assert "server.py" not in json.dumps(snapshot)
        assert await batch_repository.mark_item_running(first["id"], lease_owner="interrupted", now=now)
        if default_identity:
            from deerflow.persistence.subagent_batches.model import SubagentBatchRow

            async with get_session_factory()() as session, session.begin():
                stored_batch = await session.get(SubagentBatchRow, batch_id)
                legacy_spec = dict(stored_batch.execution_spec)
                assert legacy_spec["mcp_owner_verified"] is True
                legacy_spec.pop("mcp_owner_verified")
                if legacy_snapshot:
                    legacy_spec["subagent_config"] = {key: value for key, value in legacy_spec["subagent_config"].items() if key != "mcp_scope_version"}
                    legacy_spec.pop("mcp_scope_version")
                    legacy_spec.pop("mcp_scoped_plugins")
                    legacy_spec.pop("mcp_explicit_selection")
                    runtime_name = personal_server_name(owner, "private", selected)
                    legacy_spec["mcp_plugins"] = [installation_id(runtime_name, selected)]
                    assert legacy_spec["mcp_plugins"] != [public_id]
                stored_batch.execution_spec = legacy_spec
        # The first worker disappears with a running lease. Change the live
        # definition to prove that the replacement uses the submitted selection.
        if definition.startswith("managed") or default_identity or definition.startswith("ask") or malformed_toolset or changed_frozen_task or approval_changed:
            store.delete("reader")
        elif definition == "unreadable-deployment":
            current = {**deployment}
            if personal:
                current[personal_server_name(owner, "private", selected)] = connection("deployment-shadow")
            path.write_text(json.dumps({"mcpServers": current}), encoding="utf-8")
        elif definition == "unreadable-personal":
            # Repair the missing part before recovery. It was not admitted
            # to the snapshot and must not be discovered on recovery.
            personal_path.write_text(json.dumps({"mcpServers": {"ignored": connection("ignored")}}), encoding="utf-8")
        elif definition != "builtin" and not anonymous and not legacy_public_collision:
            # The same installation ID reappears in the other catalog. Recovery
            # must not discover that replacement after the original disappears.
            replacement = {**connection("replacement"), "capability": {"id": "chosen"}}
            if personal:
                personal_path.write_text("{}", encoding="utf-8")
                path.write_text(json.dumps({"mcpServers": {"replacement": replacement}}), encoding="utf-8")
            else:
                path.write_text("{}", encoding="utf-8")
                personal_path.parent.mkdir(parents=True, exist_ok=True)
                personal_path.write_text(json.dumps({"mcpServers": {"replacement": replacement}}), encoding="utf-8")
        if definition == "ask-default":
            app.hitl_approval.default_mode = "full"
        elif approval_changed:
            from deerflow.config.hitl_approval_config import HitlApprovalConfig

            app.hitl_approval = HitlApprovalConfig(enabled=definition == "approval-mode-revoked")
        if definition == "legacy-unverified":
            task_events = recorded_events()
        if restarted_frozen_task:
            assert "started changed-before-discovery" not in recorded_events()
            # Recreate the process-local state that the replacement worker
            # obtains when it starts with the edited operator configuration.
            from deerflow.mcp.cache import reset_mcp_tools_cache

            reset_mcp_tools_cache()
            task_runtime.set_mcp_task_config_snapshot(ExtensionsConfig.from_file())
        await worker.run_once(now=now + timedelta(seconds=2))
        await asyncio.wait_for(asyncio.gather(*worker._executions.values()), timeout=90)
        if definition == "inherited":
            assert len(control_offered) > task_controls_seen and all(control_offered)
        (saved,) = await batch_repository.list_items(batch_id, user_id=owner, include_result=True)
        assert saved["attempt"] == 2
        if definition == "approval-mode-revoked":
            assert saved["status"] == "failed", saved
            assert "Tool approval mode is not allowed" in saved["error"]
            assert len(observations) == 1
            assert recorded_events().count("called chosen") == 1
            return
        assert saved["status"] == "succeeded", saved
        if definition == "unreadable-deployment":
            assert "ordinary-tool-finished" in saved["result"]
            assert [(name, status) for name, status, _ in observations] == [("inspect_run_status", "success")] * 2
            assert not calls.exists()
            return
        if definition == "inherited" and not personal:
            assert [(name, status) for name, status, _ in observations] == [("query", "error")] * 2
            assert set(recorded_events()) == {"started other", "started chosen"}
            return
        if definition == "legacy-unverified":
            assert len(observations) == 2
            assert observations[-1][1] == "error"
            assert "answer-from-chosen" not in saved["result"]
            assert recorded_events() == task_events
            return
        retained_selection = (
            definition
            in {
                "managed",
                "managed-with-unavailable",
                "builtin",
                "legacy-default",
                "v1-default",
                "unreadable-personal",
                "malformed-toolset",
                "approval-disabled",
                "changed-frozen-task",
                "restarted-frozen-task",
            }
            or anonymous
            or legacy_public_collision
        )
        if retained_selection:
            assert "answer-from-chosen" in saved["result"]
            assert len(observations) == 2
        elif definition in {"ask-no-bridge", "ask-default"}:
            assert "answer-from-chosen" not in saved["result"]
            assert len(observations) == 2
            assert all(status == "error" and "No parent approval channel" in str(value) for _, status, value in observations)
        else:
            assert "answer-from-chosen" not in saved["result"]
            assert len(observations) == 2
            _, status, error = observations.pop()
            assert status == "error"
            if definition.startswith("ask"):
                assert "No parent approval channel" in str(error)
        if definition not in {"ask-no-bridge", "ask-default"}:
            assert all(name == tool_name and status == "success" and "answer-from-chosen" in str(value) for name, status, value in observations)
        events = recorded_events()
        expected_calls = 2 if retained_selection else 0 if definition in {"ask-no-bridge", "ask-default"} else 1
        assert events.count("called chosen") == expected_calls
        expected_events = {"started chosen"} if definition in {"ask-no-bridge", "ask-default"} else {"started chosen", "called chosen"}
        if malformed_toolset:
            expected_events.add("started unused" if personal else "started other")
        if restarted_frozen_task:
            expected_events.add("started changed-before-discovery")
        assert set(events) == expected_events
    finally:
        set_personal_mcp_admin_checker(previous)
        await worker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        {"mcp_plugins": "A"},
        {"mcp_plugins": ["A", 1]},
        {"mcp_plugins": ["A"], "mcp_scope_version": 1, "mcp_scoped_plugins": True},
        {"mcp_plugins": ["A"], "mcp_scope_version": 1, "mcp_scoped_plugins": ["personal:B"]},
        {"mcp_plugins": ["A"], "mcp_scope_version": 1},
        {"mcp_plugins": ["A"], "mcp_scope_version": 1, "mcp_scoped_plugins": ["personal:A"], "mcp_owner_verified": False},
        {"mcp_plugins": ["A"], "mcp_scope_version": True, "mcp_scoped_plugins": ["deployment:A"]},
        {"mcp_plugins": ["A"], "mcp_owner_verified": True},
        {"mcp_owner_verified": True},
        {"mcp_plugins": None, "mcp_scope_version": 1, "mcp_owner_verified": True},
        {"mcp_plugins": ["A"], "mcp_scoped_plugins": ["deployment:A"]},
        {"mcp_plugins": ["A"], "mcp_scope_version": 1, "mcp_scoped_plugins": ["unrecognized:A"]},
        {"mcp_explicit_selection": True, "mcp_plugins": None, "mcp_scope_version": 1, "mcp_scoped_plugins": None},
        {"mcp_explicit_selection": True, "mcp_plugins": []},
    ],
)
async def test_worker_rejects_invalid_mcp_snapshot_before_assembly(batch_repository, invalid):
    import asyncio
    from datetime import UTC, datetime

    service = SubagentBatchService(repository=batch_repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig())
    spec = {"subagent_config": {"name": "reader", "description": "Read"}, **invalid}
    try:
        batch = await batch_repository.create_batch(
            batch_id="bad-spec",
            user_id="user-1",
            thread_id="thread",
            run_id="run",
            tool_call_id="call",
            submission_key="invalid",
            title="Read",
            subagent_type="reader",
            items=[{"key": "one", "prompt": "Read"}],
            max_live_items=1,
            max_running_items=1,
            max_attempts=3,
            execution_spec=spec,
        )
        await service.run_once(now=datetime.now(UTC))
        await asyncio.wait_for(asyncio.gather(*service._executions.values()), timeout=10)
        (item,) = await batch_repository.list_items(batch["id"], user_id="user-1", include_result=True)
        assert "MCP" in item["error"]
        assert item["result"] is None
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_batch_snapshot_preserves_two_explicit_catalogs_for_one_id(tmp_path, monkeypatch, batch_repository):
    from datetime import UTC, datetime

    from deerflow.mcp.user_config import user_mcp_config_path
    from deerflow.subagents.batch_service import _restore_batch_mcp_scope

    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    deployment = tmp_path / "extensions.json"
    deployment.write_text('{"mcpServers":{"reports":{"command":"unused","capability":{"id":"shared"}},"lead":{"command":"unused","capability":{"id":"lead-only"}}}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(deployment))
    personal = user_mcp_config_path("user-1")
    personal.parent.mkdir(parents=True)
    personal.write_text('{"mcpServers":{"mine":{"command":"unused","capability":{"id":"shared"}}}}', encoding="utf-8")
    app = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "subagents": {"independent_mcp_enabled": True}})
    service = SubagentBatchService(repository=batch_repository, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig(), app_config=app)
    selection = ["deployment:shared", "personal:shared"]
    request = BatchSubmitRequest(
        user_id="user-1",
        thread_id="thread",
        run_id="run",
        tool_call_id="call",
        submission_key="both-catalogs",
        title="Read",
        subagent_type="reader",
        items=[{"key": "row", "prompt": "Read"}],
        max_live_items=1,
        max_running_items=1,
        execution_spec={"mcp_plugins": selection, "mcp_explicit_selection": True},
    )
    try:
        await service.submit(request)
        (first,) = await batch_repository.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=60, limit=1)
        spec = first["batch"]["execution_spec"]
        assert spec["mcp_plugins"] == ["shared"]
        assert spec["mcp_scoped_plugins"] == selection
        assert _restore_batch_mcp_scope(spec) == (selection, False)

        # The same strings from an old or disabled submitter are literal IDs,
        # not two qualified references. The enabled receiver must not reinterpret them.
        from dataclasses import replace

        from deerflow.capabilities.runtime import resolve_batch_mcp_selection
        from deerflow.subagents.batch_service import _batch_delegation_scope, _freeze_batch_mcp_scope

        await service.submit(replace(request, submission_key="plain", execution_spec={"mcp_plugins": selection}))
        (plain,) = await batch_repository.claim_items(now=datetime.now(UTC), lease_owner="worker", lease_seconds=60, limit=1)
        restored, legacy = _restore_batch_mcp_scope(plain["batch"]["execution_spec"])
        assert restored is not None and restored == selection and legacy
        assert resolve_batch_mcp_selection(restored, "user-1", None, legacy_ids=legacy) == []

        coordinator = _freeze_batch_mcp_scope({"mcp_plugins": [], "mcp_explicit_selection": True, "allowed_subagents": ["inner"], "lead_mcp_plugins": ["lead-only"]}, "user-1")
        scope = _batch_delegation_scope(coordinator, *_restore_batch_mcp_scope(coordinator))
        assert scope.scoped and scope.mcp_plugins == ["deployment:lead-only"]
        assert _restore_batch_mcp_scope(coordinator) == ([], False)
        coordinator.pop("lead_mcp_scope")
        with pytest.raises(ValueError, match="Missing batch Lead"):
            _batch_delegation_scope(coordinator, [], False)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_legacy_default_batch_uses_its_verified_gateway_owner(monkeypatch):
    from app.gateway.auth_disabled import get_auth_disabled_user
    from app.subagent_batches import identity
    from deerflow.subagents.batch_service import _batch_mcp_owner

    monkeypatch.setattr(identity, "is_auth_disabled", lambda: True)
    spec = {"user_role": get_auth_disabled_user().system_role}
    batch = {"id": "legacy", "user_id": "default", "execution_spec": spec}
    principal = await identity.resolve_batch_principal(batch, load_user=None)
    assert _batch_mcp_owner(spec, "default", principal=principal) == "default"
    assert _batch_mcp_owner(spec, "default") is None
    assert _batch_mcp_owner({**spec, "mcp_owner_verified": False}, "default", principal=principal) is None
    versioned = {**spec, "mcp_scope_version": 1}
    assert _batch_mcp_owner(versioned, "default", principal=principal) == "default"
    assert _batch_mcp_owner(versioned, "alice") is None
    assert _batch_mcp_owner(spec, "alice") == "alice"
