"""Result changes distinguish useful repeated calls from stalled tool loops."""

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.content import create_text_block
from langchain_core.tools import tool
from pydantic import PrivateAttr
from support.str_replace import TEST_PATH, edit_agent
from support.str_replace import batch_file as batch_file

from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
from deerflow.agents.middlewares.read_before_write_middleware import READ_MARK_KEY, ReadBeforeWriteMiddleware
from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.agents.middlewares.tool_output_budget_middleware import ToolOutputBudgetMiddleware
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.thread_state import ThreadState
from deerflow.sandbox import tools as sandbox_tools
from deerflow.sandbox.local.local_sandbox import LocalSandbox, PathMapping


class _ScriptedModel(FakeMessagesListChatModel):
    _requests: list[list[Any]] = PrivateAttr(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self._requests.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _call(name, args, call_id="call_0"):
    # Providers may reuse the same ID in every response.
    return {"name": name, "args": args, "id": call_id}


async def _invoke(graph, async_mode, context, **extra_state):
    state = {"messages": [("user", "Continue until the requested work is complete.")], **extra_state}
    if async_mode:
        return await graph.ainvoke(state, context=context, config={"recursion_limit": 100})
    return graph.invoke(state, context=context, config={"recursion_limit": 100})


def _warnings(model):
    return [message for messages in model._requests for message in messages if isinstance(message, HumanMessage) and message.name == "loop_warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("has_matches", [True, False], ids=["next-match", "missing-anchor"])
async def test_repeated_first_match_edits(batch_file, async_mode, has_matches):
    target, _, writes, state = batch_file
    target.write_bytes(b"status\n" + (b"pending\n" if has_matches else b"done\n") * 6)
    # Re-read an unchanged header before each successful edit. A failed
    # lookup leaves the original read valid for the next attempt.
    responses = []
    for index in range(6):
        if has_matches or index == 0:
            responses.append(AIMessage(content="", tool_calls=[_call("read_file", {"path": TEST_PATH, "end_line": 1})]))
        args = {"path": TEST_PATH, "old_str": "pending", "new_str": "done"}
        if not has_matches:
            args["description"] = f"Update status (attempt {index})"
        responses.append(AIMessage(content="", tool_calls=[_call("str_replace", args)]))
    model = _ScriptedModel(responses=[*responses, AIMessage(content="Done.")])
    graph = edit_agent(model, ReadBeforeWriteMiddleware(), ToolErrorHandlingMiddleware(), LoopDetectionMiddleware())
    context = {"thread_id": "batch-test", "run_id": "status"}

    result = await _invoke(graph, async_mode, context, **state)

    edits = [m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "str_replace"]
    if has_matches:
        assert writes.call_count == len(edits) == 6
        assert all(edit.status == "success" for edit in edits)
        assert context.get("stop_reason") is None
        assert not _warnings(model)
    else:
        assert len(edits) == 4
        assert not writes.called
        assert context["stop_reason"] == "loop_capped"
        assert len(_warnings(model)) == 1
    assert target.read_bytes() == b"status\n" + b"done\n" * 6


@pytest.mark.asyncio
async def test_corrected_description_can_run_after_validation_errors(batch_file):
    target, _, writes, state = batch_file
    target.write_bytes(b"pending")
    args = {"path": TEST_PATH, "old_str": "pending", "new_str": "done"}
    calls = [_call("read_file", {"path": TEST_PATH})]
    calls.extend(_call("str_replace", {**args, "description": None}) for _ in range(4))
    calls.append(_call("str_replace", {**args, "description": "Update status"}))
    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=[call]) for call in calls] + [AIMessage(content="Done.")])
    graph = edit_agent(model, ReadBeforeWriteMiddleware(), ToolErrorHandlingMiddleware(), LoopDetectionMiddleware())
    context = {"thread_id": "batch-test", "run_id": "corrected-description"}

    result = await _invoke(graph, True, context, **state)

    edits = [m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "str_replace"]
    assert [m.status for m in edits] == ["error"] * 4 + ["success"]
    assert context.get("stop_reason") is None
    assert writes.call_count == 1
    assert target.read_bytes() == b"done"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["target", "other", "noop"])
async def test_edit_retries_after_an_intervening_write(batch_file, change):
    target, _, writes, state = batch_file
    target.write_bytes(b"draft")
    target.with_name("other.txt").write_bytes(b"draft")
    path = TEST_PATH.replace("test.txt", "other.txt") if change == "other" else TEST_PATH
    read = _call("read_file", {"path": TEST_PATH})
    edit = _call("str_replace", {"path": TEST_PATH, "old_str": "pending", "new_str": "done"})
    prepare = _call("str_replace", {"path": path, "old_str": "draft", "new_str": "draft" if change == "noop" else "pending"})
    # A real change can make the fifth attempt succeed. A no-op or a write
    # to another file between failures must preserve the original count.
    if change == "target":
        calls = [read, edit, edit, edit, edit, prepare, read, edit]
    elif change == "noop":
        calls = [read, edit, edit, prepare, read, edit, edit, edit]
    else:
        calls = [read, edit, edit, _call("read_file", {"path": path}), prepare, edit, edit, edit]
    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=[call]) for call in calls] + [AIMessage(content="Done.")])
    graph = edit_agent(model, ReadBeforeWriteMiddleware(), ToolErrorHandlingMiddleware(), LoopDetectionMiddleware())
    context = {"thread_id": "batch-test", "run_id": "intervening-write"}

    await _invoke(graph, True, context, **state)

    resumed = change == "target"
    assert context.get("stop_reason") == (None if resumed else "loop_capped")
    assert len(_warnings(model)) == 1
    assert writes.call_count == (2 if resumed else 1)
    assert target.read_bytes() == (b"done" if resumed else b"draft")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["bash", "update_status"])
@pytest.mark.parametrize("recover", [False, True])
async def test_failing_edit_cannot_renew_its_budget_on_every_reread(batch_file, tool_name, recover):
    from deerflow.sandbox.tools import read_file_tool, str_replace_tool

    target, _, writes, state = batch_file
    target.write_bytes(b"header\nv0\n")

    @tool(tool_name)
    def update(command: str) -> str:
        """Simulate another writer updating the second line."""
        target.write_bytes(f"header\n{command}\n".encode())
        return command

    calls = []
    for index in range(8):
        if index:
            calls.append(_call(tool_name, {"command": "pending" if recover and index == 4 else f"v{index}"}))
        calls.append(_call("read_file", {"path": TEST_PATH, "end_line": 1}))
        calls.append(_call("str_replace", {"path": TEST_PATH, "old_str": "pending", "new_str": "done"}))
        if recover and index == 4:
            break
    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=[call]) for call in calls] + [AIMessage(content="Done.")])
    graph = create_agent(model, tools=[read_file_tool, str_replace_tool, update], middleware=[ReadBeforeWriteMiddleware(), ToolErrorHandlingMiddleware(), LoopDetectionMiddleware()], state_schema=ThreadState)
    context = {"thread_id": "batch-test", "run_id": "retry"}

    result = await _invoke(graph, True, context, **state)

    messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    versions = [m.additional_kwargs[READ_MARK_KEY]["hash"] for m in messages if m.name == "read_file"]
    edits = [m.additional_kwargs[TOOL_META_KEY]["status"] for m in messages if m.name == "str_replace"]
    assert len(set(versions)) == (5 if recover else 6)
    assert edits == ["error"] * 4 + ["success" if recover else "error"]
    assert context.get("stop_reason") == (None if recover else "loop_capped")
    assert len(_warnings(model)) == 1
    assert writes.call_count == int(recover)
    assert target.read_bytes() == (b"header\ndone\n" if recover else b"header\nv5\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "args", "expected"),
    [
        ("write_file", {"append": True, "content": "!"}, b"pending\r\n!!!!"),
        ("str_replace", {"old_str": "pending", "new_str": "pending!"}, b"pending!!!!\r\n"),
        ("str_replace", {"old_str": "pending\r\n", "new_str": "pending\n!"}, b"pending\r\n!!!!"),
    ],
)
async def test_growing_the_same_match_is_still_a_loop(batch_file, name, args, expected):
    from deerflow.sandbox.tools import str_replace_tool, write_file_tool

    target, _, writes, state = batch_file
    target.write_bytes(b"pending\r\n")
    responses = []
    for index in range(6):
        responses.append(AIMessage(content="", tool_calls=[_call("read_file", {"path": TEST_PATH})]))
        responses.append(AIMessage(content="", tool_calls=[_call(name, {"path": TEST_PATH, **args, "description": f"Save {index}"})]))
    model = _ScriptedModel(responses=[*responses, AIMessage(content="Done.")])
    writer = write_file_tool if name == "write_file" else str_replace_tool
    graph = edit_agent(model, ReadBeforeWriteMiddleware(), ToolErrorHandlingMiddleware(), LoopDetectionMiddleware(), replacement=writer)
    context = {"thread_id": "batch-test", "run_id": "growing"}

    await _invoke(graph, True, context, **state)

    assert context.get("stop_reason") == "loop_capped"
    assert len(_warnings(model)) == 1
    assert writes.call_count == 4
    assert target.read_bytes() == expected


@pytest.mark.asyncio
async def test_revisiting_an_edit_version_keeps_its_repetition_count(batch_file):
    target, _, writes, state = batch_file
    target.write_bytes(b"red")
    responses = []
    for old, new in [("red", "blue"), ("blue", "red")] * 5:
        responses.append(AIMessage(content="", tool_calls=[_call("read_file", {"path": TEST_PATH})]))
        responses.append(AIMessage(content="", tool_calls=[_call("str_replace", {"path": TEST_PATH, "old_str": old, "new_str": new})]))
    model = _ScriptedModel(responses=[*responses, AIMessage(content="Done.")])
    graph = edit_agent(model, ReadBeforeWriteMiddleware(), LoopDetectionMiddleware())
    context = {"thread_id": "batch-test", "run_id": "oscillating"}

    await _invoke(graph, True, context, **state)

    assert context.get("stop_reason") == "loop_capped"
    assert writes.call_count == 8
    assert target.read_bytes() == b"red"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("ranged_read", [False, True])
async def test_read_modify_reread_keeps_making_progress(tmp_path, monkeypatch, async_mode, ranged_read):
    path = "/mnt/user-data/outputs/report.md"
    report = tmp_path / "report.md"
    report.write_text("Report\nv1\n", encoding="utf-8", newline="\n")
    sandbox = LocalSandbox("editing", path_mappings=[PathMapping("/mnt/user-data/outputs", str(tmp_path))])

    async def initialize_async(runtime):
        return sandbox

    monkeypatch.setattr(sandbox_tools, "ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr(sandbox_tools, "ensure_sandbox_initialized_async", initialize_async)
    monkeypatch.setattr(sandbox_tools, "get_app_config", lambda: SimpleNamespace(sandbox=SimpleNamespace(read_file_output_max_chars=50000)))

    responses = []
    for version in range(1, 7):
        read_args = {"path": path, **({"start_line": 1, "end_line": 1} if ranged_read else {})}
        responses.append(AIMessage(content="", tool_calls=[_call("read_file", read_args)]))
        responses.append(AIMessage(content="", tool_calls=[_call("str_replace", {"path": path, "old_str": f"v{version}", "new_str": f"v{version + 1}"})]))
    responses.append(AIMessage(content="Done."))
    model = _ScriptedModel(responses=responses)
    graph = create_agent(
        model=model,
        tools=[sandbox_tools.read_file_tool, sandbox_tools.str_replace_tool],
        middleware=[ReadBeforeWriteMiddleware(), LoopDetectionMiddleware()],
    )
    context = {"thread_id": "editing", "run_id": "editing"}

    result = await _invoke(graph, async_mode, context)

    assert report.read_text(encoding="utf-8") == "Report\nv7\n"
    tool_results = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert [message.content for message in tool_results if message.name == "str_replace"] == ["OK"] * 6
    reads = [message for message in tool_results if message.name == "read_file"]
    expected_marks = [{"path": path, "hash": hashlib.sha256(f"Report\nv{version}\n".encode()).hexdigest()} for version in range(1, 7)]
    assert [message.additional_kwargs[READ_MARK_KEY] for message in reads] == expected_marks
    if ranged_read:
        # The visible first line stays identical while the underlying file changes.
        assert {message.content for message in reads} == {"Report"}
    assert all(message.status == "success" for message in tool_results)
    assert result["messages"][-1].content == "Done."
    assert not _warnings(model)
    assert context.get("stop_reason") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("edit_result", ["same_file", "other_file", "failed"])
async def test_reread_near_limit_after_file_edit(tmp_path, async_mode, edit_result):
    report = tmp_path / "report.md"
    other = tmp_path / "other.md"
    report.write_text("v1", encoding="utf-8")
    reads = []

    @tool
    def read_file(path: str) -> str:
        """Read the report."""
        content = Path(path).read_text(encoding="utf-8")
        reads.append(content)
        return content

    @tool
    def str_replace(path: str) -> ToolMessage:
        """Apply a test edit."""
        if edit_result == "failed":
            return ToolMessage(content="Edit failed", status="error", tool_call_id="call_0")
        Path(path).write_text("v2", encoding="utf-8")
        return ToolMessage(content="Edited", tool_call_id="call_0")

    read = _call("read_file", {"path": str(report)})
    edit = _call("str_replace", {"path": str(other if edit_result == "other_file" else report)})
    responses = [AIMessage(content="", tool_calls=[call]) for call in [read, read, read, read, edit, read]]
    model = _ScriptedModel(responses=[*responses, AIMessage(content="Done.")])
    graph = create_agent(model=model, tools=[read_file, str_replace], middleware=[LoopDetectionMiddleware()])
    context = {"thread_id": "edit-at-limit", "run_id": "edit-at-limit"}
    result = await _invoke(graph, async_mode, context)

    if edit_result == "same_file":
        assert reads == ["v1"] * 4 + ["v2"]
        assert result["messages"][-1].content == "Done."
        assert context.get("stop_reason") is None
    else:
        assert reads == ["v1"] * 4
        assert context["stop_reason"] == "loop_capped"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_trimmed_delegations_preserve_progress_in_admitted_batch(async_mode):
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    observed = []
    delegated = []

    @tool
    def inspect_job() -> str:
        """Return the next observed job state."""
        observed.append(len(observed) + 1)
        return str(observed[-1])

    @tool
    def task(description: str) -> str:
        """Record the admitted delegation."""
        delegated.append(description)
        return "Done."

    config = {"configurable": {"subagent_enabled": True, "max_concurrent_subagents": 1}}
    app_config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"))
    chain = build_middlewares(config, model_name=None, app_config=app_config, memory_enabled=False, available_skills=set())
    middlewares = [mw for mw in chain if isinstance(mw, (LoopDetectionMiddleware, SubagentLimitMiddleware))]
    calls = [
        _call("inspect_job", {}),
        _call("task", {"description": "admitted"}, "task-1"),
        _call("task", {"description": "trimmed"}, "task-2"),
    ]
    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=calls) for _ in range(6)] + [AIMessage(content="Done.")])
    graph = create_agent(model=model, tools=[inspect_job, task], middleware=middlewares)
    context = {"thread_id": "admitted-batch", "run_id": "admitted-batch"}
    result = await _invoke(graph, async_mode, context)

    assert observed == list(range(1, 7))
    assert delegated == ["admitted"] * 6
    assert result["messages"][-1].content == "Done."
    assert context.get("stop_reason") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("batched", [False, True])
async def test_changing_results_work_for_arbitrary_tools(async_mode, batched):
    observations = []

    @tool
    def inspect_job(job: str) -> list[dict]:
        """Return the next observed job state."""
        observations.append(len(observations) + 1)
        return [{"type": "text", "text": f"Completed {observations[-1]} steps"}]

    @tool
    def lookup_owner(job: str) -> str:
        """Return the stable owner of the job."""
        return "owner"

    responses = []
    for index in range(6):
        calls = [_call("inspect_job", {"job": "demo"})]
        if batched:
            calls.append(_call("lookup_owner", {"job": "demo"}, "call_1"))
            if index % 2:
                calls.reverse()
        responses.append(AIMessage(content="", tool_calls=calls))
    responses.append(AIMessage(content="Done."))
    model = _ScriptedModel(responses=responses)
    loop = LoopDetectionMiddleware()
    graph = create_agent(model=model, tools=[inspect_job, lookup_owner], middleware=[loop])

    result = await _invoke(graph, async_mode, {"thread_id": "jobs", "run_id": "jobs"})

    assert observations == list(range(1, 7))
    assert result["messages"][-1].content == "Done."
    assert not _warnings(model)
    assert loop.consume_stop_reason("jobs") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("failure", [None, "native", "metadata"])
async def test_unchanged_results_and_changing_errors_still_stop(async_mode, failure):
    executions = []

    @tool
    def inspect_job(job: str) -> ToolMessage:
        """Inspect the same stalled job through the tool boundary."""
        executions.append(len(executions) + 1)
        metadata = {"receipt": {"id": len(executions)}}
        if failure == "metadata":
            metadata["deerflow_tool_meta"] = {"status": "error", "error_type": "transient"}
        return ToolMessage(
            content=f"Attempt {executions[-1]} failed" if failure else "No change",
            status="error" if failure == "native" else "success",
            additional_kwargs=metadata,
            tool_call_id="call_0",
        )

    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=[_call("inspect_job", {"job": "demo"})]) for _ in range(6)])
    loop = LoopDetectionMiddleware()
    graph = create_agent(model=model, tools=[inspect_job], middleware=[loop])
    context = {"thread_id": "stalled", "run_id": "stalled"}

    result = await _invoke(graph, async_mode, context)

    assert len(executions) == 4
    assert len(model._requests) == 5
    assert len(_warnings(model)) == 1
    assert not result["messages"][-1].tool_calls
    assert context["stop_reason"] == "loop_capped"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
async def test_unchanged_block_results_stop_despite_fresh_block_ids(async_mode):
    executions = []

    @tool
    def browser_snapshot() -> list[dict]:
        """Return the same page snapshot on every call."""
        executions.append(len(executions) + 1)
        # MCP result conversion builds blocks with create_text_block, which
        # stamps a fresh lc_<uuid> id on every block.
        return [create_text_block("- button 'Next' [ref=e12]")]

    responses = [AIMessage(content="", tool_calls=[_call("browser_snapshot", {}, f"call_{index}")]) for index in range(6)]
    model = _ScriptedModel(responses=responses)
    graph = create_agent(model=model, tools=[browser_snapshot], middleware=[LoopDetectionMiddleware()])
    context = {"thread_id": "snapshots", "run_id": "snapshots"}

    result = await _invoke(graph, async_mode, context)

    tool_results = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert len({message.content[0]["id"] for message in tool_results}) == len(tool_results)
    assert len(executions) == 4
    assert len(_warnings(model)) == 1
    assert not result["messages"][-1].tool_calls
    assert context["stop_reason"] == "loop_capped"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("page_changes", [False, True])
async def test_externalized_results_compare_the_output_not_the_preview(tmp_path, async_mode, page_changes):
    fetches = []

    @tool
    def web_fetch(url: str) -> str:
        """Fetch a page large enough to be externalized."""
        fetches.append(url)
        revision = len(fetches) if page_changes else 1
        return f"Revision {revision}\n" + "Lorem ipsum dolor sit amet.\n" * 1000

    responses = [AIMessage(content="", tool_calls=[_call("web_fetch", {"url": "https://example.com"}, f"call_{index}")]) for index in range(6)]
    model = _ScriptedModel(responses=[*responses, AIMessage(content="Done.")])
    graph = create_agent(model=model, tools=[web_fetch], middleware=[ToolOutputBudgetMiddleware(), LoopDetectionMiddleware()], state_schema=ThreadState)
    context = {"thread_id": "fetches", "run_id": "fetches"}

    result = await _invoke(graph, async_mode, context, thread_data={"outputs_path": str(tmp_path)})

    # Every preview names a per-call file, so the visible results always differ.
    previews = [message.content for message in result["messages"] if isinstance(message, ToolMessage)]
    assert all("output saved to" in preview for preview in previews)
    assert len(set(previews)) == len(previews)
    if page_changes:
        assert len(fetches) == 6
        assert result["messages"][-1].content == "Done."
        assert not _warnings(model)
        assert context.get("stop_reason") is None
    else:
        assert len(fetches) == 4
        assert len(_warnings(model)) == 1
        assert context["stop_reason"] == "loop_capped"


@pytest.mark.asyncio
async def test_repeated_result_cycle_still_stops():
    executions = []

    @tool
    def inspect_job(job: str) -> str:
        """Observe a job oscillating between two states."""
        executions.append(len(executions) % 2)
        return str(executions[-1])

    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=[_call("inspect_job", {"job": "demo"})]) for _ in range(12)])
    graph = create_agent(model=model, tools=[inspect_job], middleware=[LoopDetectionMiddleware()])
    context = {"thread_id": "cycling", "run_id": "cycling"}

    await _invoke(graph, True, context)

    # Four observed zeroes plus the next predicted zero reach the hard limit.
    assert executions == [0, 1, 0, 1, 0, 1, 0]
    assert context["stop_reason"] == "loop_capped"


@pytest.mark.asyncio
async def test_changing_results_are_not_stopped_by_tool_frequency_metrics():
    executions = []

    @tool
    def inspect_job(job: str) -> str:
        """Observe a job that always returns a new state."""
        executions.append(len(executions))
        return str(executions[-1])

    model = _ScriptedModel(responses=[AIMessage(content="", tool_calls=[_call("inspect_job", {"job": "demo"})]) for _ in range(8)] + [AIMessage(content="Done.")])
    loop = LoopDetectionMiddleware(tool_freq_warn=4, tool_freq_hard_limit=6)
    graph = create_agent(model=model, tools=[inspect_job], middleware=[loop])
    context = {"thread_id": "budget", "run_id": "budget"}

    result = await _invoke(graph, True, context)

    assert len(executions) == 8
    assert result["messages"][-1].content == "Done."
    assert not _warnings(model)
    assert context.get("stop_reason") is None


@pytest.mark.asyncio
async def test_noop_writes_still_hit_the_loop_limit(tmp_path):
    report = tmp_path / "report.md"
    report.write_text("unchanged", encoding="utf-8", newline="\n")
    reads, writes = [], []

    @tool
    def read_file(path: str) -> str:
        """Read the temporary report."""
        reads.append(path)
        return Path(path).read_text(encoding="utf-8")

    @tool
    def write_file(path: str, content: str) -> str:
        """Write the same report contents."""
        writes.append(path)
        Path(path).write_text(content, encoding="utf-8", newline="\n")
        return "Saved."

    calls = [AIMessage(content="", tool_calls=[_call(name, args)]) for _ in range(6) for name, args in [("read_file", {"path": str(report)}), ("write_file", {"path": str(report), "content": "unchanged"})]]
    model = _ScriptedModel(responses=calls)
    loop = LoopDetectionMiddleware()
    gate = ReadBeforeWriteMiddleware(content_reader=lambda _runtime, path: Path(path).read_text(encoding="utf-8"))
    graph = create_agent(model=model, tools=[read_file, write_file], middleware=[gate, loop])
    context = {"thread_id": "noop", "run_id": "noop"}

    await _invoke(graph, True, context)

    # The last successful write warrants one more read. Its result settles to
    # the old version, and the unchanged write loop still reaches the cap.
    assert len(reads) == 5
    assert len(writes) == 4
    assert report.read_text(encoding="utf-8") == "unchanged"
    assert context["stop_reason"] == "loop_capped"


def _runtime():
    return SimpleNamespace(context={"thread_id": "history", "run_id": "history"})


@pytest.mark.parametrize("scenario", ["same", "alternating", "recovered", "other-recovered"])
def test_parallel_edits_must_repeat_the_same_failure_across_versions(scenario):
    loop = LoopDetectionMiddleware(warn_threshold=2, hard_limit=3)
    paths = ["/a", "/b"]
    reads = [_call("read_file", {"path": path}, path) for path in paths]
    edits = [_call("str_replace", {"path": path, "old_str": "x", "new_str": "y"}, path) for path in paths]
    messages = []
    for index in range(5):
        if scenario in {"recovered", "other-recovered"} and index == 2:
            # A successful retry outside the batch ends only its own streak.
            retry = edits[0 if scenario == "recovered" else 1]
            messages.append(AIMessage(id="retry", content="", tool_calls=[retry]))
            loop.after_model({"messages": messages}, _runtime())
            messages.append(ToolMessage(content="OK", tool_call_id=retry["id"]))
        messages.append(AIMessage(id=f"read-{index}", content="", tool_calls=reads))
        loop.after_model({"messages": messages}, _runtime())
        for path in paths:
            mark = {"path": path, "hash": str(index) * 64}
            messages.append(ToolMessage(content="header", tool_call_id=path, additional_kwargs={READ_MARK_KEY: mark}))
        messages.append(AIMessage(id=f"edit-{index}", content="", tool_calls=edits))
        if loop.after_model({"messages": messages}, _runtime()):
            break
        for position, path in enumerate(paths):
            failed = position == (index % 2 if scenario == "alternating" else 0)
            messages.append(ToolMessage(content="Not found" if failed else "OK", tool_call_id=path, status="error" if failed else "success"))

    capped = scenario in {"same", "other-recovered"}
    assert loop.consume_stop_reason("history") == ("loop_capped" if capped else None)
    assert index == (3 if capped else 4)


@pytest.mark.parametrize("change", ["target", "unchanged", "unrelated", "mismatched", "conflicting", "missing", "failed", "malformed", "same-batch-write"])
def test_only_a_confirmed_new_target_version_allows_an_edit_retry(change):
    loop = LoopDetectionMiddleware()
    messages = [AIMessage(id="initial", content="", tool_calls=[_call("read_file", {"path": "/report"})])]
    loop.after_model({"messages": messages}, _runtime())
    original = {"path": "/report", "hash": "a" * 64}
    messages.append(ToolMessage(content="header", tool_call_id="call_0", additional_kwargs={READ_MARK_KEY: original}))
    edit = _call("str_replace", {"path": "/report", "old_str": "pending", "new_str": "done"})
    for index in range(4):
        messages.append(AIMessage(id=f"attempt-{index}", content="", tool_calls=[edit]))
        loop.after_model({"messages": messages}, _runtime())
        messages.append(ToolMessage(content="Not found", status="error", tool_call_id="call_0"))

    path = "/other" if change in {"unrelated", "mismatched"} else "/report"
    calls = [_call("read_file", {"path": path})]
    if change in {"conflicting", "missing"}:
        calls.append(_call("read_file", {"path": path}, "call_1"))
    if change == "same-batch-write":
        calls.append(_call("write_file", {"path": path, "content": "draft"}, "call_1"))
    messages.append(AIMessage(id="read", content="", tool_calls=calls))
    loop.after_model({"messages": messages}, _runtime())
    for index, call in enumerate(calls):
        if index and change == "missing":
            continue
        if call["name"] == "write_file":
            messages.append(ToolMessage(content="OK", tool_call_id=call["id"]))
            continue
        mark = {"path": "/report" if change == "mismatched" else path, "hash": str(index) * 64}
        if change == "unchanged":
            mark = original
        if change == "malformed":
            mark["hash"] = "invalid"
        messages.append(ToolMessage(content="header", tool_call_id=call["id"], status="error" if change == "failed" else "success", additional_kwargs={READ_MARK_KEY: mark}))
    messages.append(AIMessage(id="retry", content="", tool_calls=[edit]))
    loop.after_model({"messages": messages}, _runtime())

    assert loop.consume_stop_reason("history") == (None if change == "target" else "loop_capped")


@pytest.mark.parametrize("metadata", [None, [], {"deerflow_tool_meta": ["error"]}, {READ_MARK_KEY: {"path": [], "hash": {}}}, {READ_MARK_KEY: {"path": "/report", "hash": "not-a-digest"}}])
def test_malformed_persisted_metadata_cannot_disable_loop_protection(metadata):
    loop = LoopDetectionMiddleware()
    messages = []
    for index in range(5):
        messages.append(AIMessage(id=f"turn-{index}", content="", tool_calls=[_call("inspect_job", {})]))
        update = loop.after_model({"messages": messages}, _runtime())
        if index < 4:
            result = ToolMessage(content="unchanged", tool_call_id="call_0").model_copy(update={"additional_kwargs": metadata})
            messages.append(result)

    assert not update["messages"][0].tool_calls
    assert loop.consume_stop_reason("history") == "loop_capped"


@pytest.mark.parametrize("malformation", ["missing", "duplicate_id", "unserializable"])
def test_incomplete_batches_do_not_borrow_results_from_reused_call_ids(malformation):
    loop = LoopDetectionMiddleware()
    messages = []
    for index in range(5):
        calls = [_call("inspect_job", {}), _call("lookup_owner", {}, "call_0" if malformation == "duplicate_id" else "call_1")]
        messages.append(AIMessage(id=f"turn-{index}", content="", tool_calls=calls))
        update = loop.after_model({"messages": messages}, _runtime())
        if index < 4:
            messages.append(ToolMessage(content=f"state {index}", tool_call_id="call_0"))
            if malformation != "missing":
                result = ToolMessage(content="owner", tool_call_id=calls[1]["id"])
                if malformation == "unserializable":
                    cyclic = []
                    cyclic.append(cyclic)
                    result = result.model_copy(update={"content": cyclic})
                messages.append(result)

    assert not update["messages"][0].tool_calls
    assert loop.consume_stop_reason("history") == "loop_capped"


def test_compacted_history_cannot_settle_a_different_call_occurrence():
    loop = LoopDetectionMiddleware(hard_limit=3)
    call = _call("inspect_job", {})
    latest = AIMessage(id="current", content="", tool_calls=[call])
    loop.after_model({"messages": [latest]}, _runtime())
    for index in range(2):
        # A stale checkpoint retains the same call ID, but a different AIMessage.
        stale = AIMessage(id="old", content="", tool_calls=[call])
        result = ToolMessage(content=f"old state {index}", tool_call_id="call_0")
        latest = AIMessage(id=f"next-{index}", content="", tool_calls=[call])
        update = loop.after_model({"messages": [stale, result, latest]}, _runtime())

    assert not update["messages"][0].tool_calls
    assert loop.consume_stop_reason("history") == "loop_capped"
