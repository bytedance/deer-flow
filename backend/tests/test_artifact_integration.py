"""Integration coverage for the artifact handle registry cycle (issue #4676).

Covers spec §14.4: capture from a tool result -> handle injected into model
context -> model references the handle in a later tool call -> resolution
rewrites it to the real reference at the tool-call boundary.
"""

import errno
import importlib
import json
import os
import re
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from _agent_e2e_helpers import FakeToolCallingModel
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.prebuilt.tool_node import ToolCallRequest
from PIL import Image

from deerflow.agents.middlewares.artifact_capture_middleware import ArtifactCaptureMiddleware
from deerflow.agents.middlewares.artifact_resolution_middleware import ArtifactResolutionMiddleware
from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.thread_state import ThreadState
from deerflow.tools.artifact_registry import generate_handle
from deerflow.tools.builtins import view_image_tool

THREAD_ID = "artifact-cycle-thread"
REAL_REF = "/mnt/user-data/outputs/report.md"
FRESH_HANDLE = generate_handle(THREAD_ID, "call_make", 0)

seen_read_args: list[dict] = []


class RecordingToolCallingModel(FakeToolCallingModel):
    """FakeToolCallingModel that records the messages sent to each model call."""

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        object.__setattr__(self, "received", [])

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003
        self.received.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


class ArtifactCycleModel(RecordingToolCallingModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003
        if self.i == 1:
            data = next(m.content for m in messages if m.additional_kwargs.get("durable_context_data"))
            handle = re.search(r"art_[0-9a-f]{8}", data).group()
            self.responses[1].tool_calls[0]["args"]["path"] = handle
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@tool("make_file", parse_docstring=True)
def make_file(name: str) -> str:
    """Create a report file.

    Args:
        name: file name to create.
    """
    return f"Saved {REAL_REF} successfully"


@tool("read_file", parse_docstring=True)
def spy_read_file(path: str) -> str:
    """Read a file.

    Args:
        path: path of the file to read.
    """
    seen_read_args.append({"path": path})
    return f"contents of {path}"


def _cycle_model() -> RecordingToolCallingModel:
    return ArtifactCycleModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "make_file", "args": {"name": "report.md"}, "id": "call_make", "type": "tool_call"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "read_file", "args": {"path": FRESH_HANDLE}, "id": "call_read", "type": "tool_call"}],
            ),
            AIMessage(content="done"),
        ]
    )


def _build_agent(model: FakeToolCallingModel):
    return create_agent(
        model=model,
        tools=[make_file, spy_read_file],
        middleware=[
            DurableContextMiddleware(),
            ArtifactCaptureMiddleware(),
            ArtifactResolutionMiddleware(),
        ],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )


def test_full_capture_inject_resolve_cycle():
    seen_read_args.clear()
    agent = _build_agent(_cycle_model())
    config = {"configurable": {"thread_id": THREAD_ID}}

    result = agent.invoke({"messages": [HumanMessage(content="make then read")]}, config, context={"thread_id": THREAD_ID})

    assert seen_read_args == [{"path": REAL_REF}], f"handle was not resolved at the tool boundary: {seen_read_args}"

    entries = {entry["handle"]: entry for entry in result["tool_artifacts"]}
    made = next(e for e in entries.values() if e["tool_call_id"] == "call_make")
    assert made["real_ref"] == REAL_REF
    assert made["consumed_by"] == ["call_read"]


def test_handle_projected_into_model_context():
    seen_read_args.clear()
    model = _cycle_model()
    agent = _build_agent(model)
    config = {"configurable": {"thread_id": THREAD_ID}}

    result = agent.invoke({"messages": [HumanMessage(content="make then read")]}, config, context={"thread_id": THREAD_ID})

    # Round 3 is the request after both capture and consumption happened.
    round3 = model.received[-1]
    durable_blocks = [message.content for message in round3 if getattr(message, "additional_kwargs", {}).get("durable_context_data")]
    handle = next(e["handle"] for e in result["tool_artifacts"] if e["tool_call_id"] == "call_make")
    assert any(handle in content for content in durable_blocks), "captured handle never reached the model-facing durable context block"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["initially-missing", "removed-before-stat", "removed-before-open", "stat-eio"])
async def test_image_lookup_failure_creates_no_artifact_before_or_after_compaction(tmp_path, monkeypatch, failure):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    image_path = "/mnt/user-data/uploads/chart.png"
    local_path = uploads / "chart.png"
    error_text = f"Error: Image file not found: {image_path}"
    if failure != "initially-missing":
        view_image_module = importlib.import_module("deerflow.tools.builtins.view_image_tool")
        Image.new("RGB", (1, 1)).save(local_path)
        # Keep the OS diagnostic path maskable on Windows as well as POSIX.
        if failure in ("removed-before-stat", "stat-eio"):
            if failure == "stat-eio":
                error_text = f"Error reading image metadata: OSError: [Errno {errno.EIO}] Input/output error: '{image_path}'"

            def stat_with_failure():
                if failure == "stat-eio":
                    raise OSError(errno.EIO, "Input/output error", local_path.as_posix())
                local_path.unlink()
                return os.stat(local_path.as_posix())

            tool_path = Mock(wraps=local_path)
            tool_path.stat.side_effect = stat_with_failure
            monkeypatch.setattr(view_image_module, "Path", lambda path: tool_path if Path(path) == local_path else Path(path))
        else:

            def open_after_removal(path, mode):
                local_path.unlink()
                return open(Path(path).as_posix(), mode)

            monkeypatch.setattr(view_image_module, "open", open_after_removal, raising=False)
    summary = "The first request finished."
    model = RecordingToolCallingModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "view_image", "args": {"image_path": image_path}, "id": "call_view"}]),
            AIMessage(content="The image was unavailable."),
            AIMessage(content="Ready to continue."),
        ],
    )
    agent = create_agent(
        model=model,
        tools=[view_image_tool],
        middleware=[
            ToolErrorHandlingMiddleware(),
            ArtifactCaptureMiddleware(),
            DurableContextMiddleware(),
            DeerFlowSummarizationMiddleware(
                model=FakeMessagesListChatModel(responses=[AIMessage(content=summary)]),
                trigger=("messages", 5),
                keep=("messages", 2),
                token_counter=len,
            ),
        ],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": THREAD_ID}}
    context = {"thread_id": THREAD_ID}
    await agent.ainvoke(
        {"messages": [HumanMessage(content="Open the uploaded image.")], "thread_data": {"uploads_path": str(uploads)}},
        config,
        context=context,
    )
    before = (await agent.aget_state(config)).values
    assert local_path.exists() == (failure == "stat-eio")

    await agent.ainvoke({"messages": [HumanMessage(content="Continue with the next request.")]}, config, context=context)
    after = (await agent.aget_state(config)).values
    compacted_request = model.received[-1]
    assert after["summary_text"] == summary
    assert not any(isinstance(message, ToolMessage) for message in [*after["messages"], *compacted_request])
    assert not any("chart.png [available]" in message.content for message in compacted_request)
    assert not before.get("tool_artifacts")
    assert not after.get("tool_artifacts")

    stored_result = next(message for message in before["messages"] if isinstance(message, ToolMessage))
    model_result = next(message for message in model.received[1] if isinstance(message, ToolMessage))
    assert stored_result.status == "error"
    assert stored_result.content == error_text
    assert json.loads(model_result.content) == {TOOL_META_KEY: {"status": "error", "source": "tool_return"}, "content": error_text}


@pytest.mark.parametrize(
    ("url", "closing_punctuation"),
    [
        ("https://files.example/report.pdf?token=part.csvX", "]"),
        ("https://files.example/report.pdf?token=abc&download=copy.csvX#page=2", "]"),
        ("https://files.example/report.pdf?token=abc", "]"),
        pytest.param("https://files.example/report.pdf?token=part.csvX#page=2", "\u3002\u201d\uff09", id="cjk-punctuation"),
        pytest.param("https://files.example/report.PdF?token=part.csvX#page=2", "]", id="mixed-case-extension"),
        pytest.param("https://files.example/report.pdf?label=(old)", "]", id="ascii-query-parentheses"),
        pytest.param("https://files.example/report.pdf#section[1]", "]", id="ascii-fragment-brackets"),
        pytest.param("https://gateway.example/api/threads/source-thread/artifacts/mnt/user-data/outputs/report.pdf", "]", id="sandbox-path-in-url"),
        pytest.param("https://files.example/report.pdf?source=/mnt/user-data/outputs/report.csv", "]", id="sandbox-path-in-query"),
        pytest.param("https://files.example/report.pdf#/mnt/user-data/outputs/report.csv", "]", id="sandbox-path-in-fragment"),
    ],
)
def test_remote_url_survives_capture_checkpoint_and_resolved_download(url, closing_punctuation):
    """Exercise the real agent graph with a fake model and offline HTTP transport."""
    downloaded = []

    @tool("make_file")
    def remote_report(name: str) -> str:
        """Create a remotely hosted report."""
        return f"Download [{url}{closing_punctuation}"

    def serve_report(request: httpx.Request) -> httpx.Response:
        downloaded.append(request.url)
        return httpx.Response(200 if request.url.query == httpx.URL(url).query else 403, content=b"report")

    @tool("read_file")
    def download_report(path: str) -> str:
        """Download a report by its URL or artifact handle."""
        assert path == url
        with httpx.Client(transport=httpx.MockTransport(serve_report)) as client:
            response = client.get(path)
            response.raise_for_status()
        return response.text

    agent = create_agent(
        model=_cycle_model(),
        tools=[remote_report, download_report],
        middleware=[DurableContextMiddleware(), ArtifactCaptureMiddleware(), ArtifactResolutionMiddleware()],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": THREAD_ID}}

    result = agent.invoke({"messages": [HumanMessage(content="make then download")]}, config, context={"thread_id": THREAD_ID})

    assert downloaded == [httpx.URL(url)]
    [made] = [entry for entry in result["tool_artifacts"] if entry["tool_call_id"] == "call_make"]
    assert made["real_ref"] == url
    assert made["consumed_by"] == ["call_read"]
    registry = json.loads(json.dumps(agent.get_state(config).values["tool_artifacts"]))
    [persisted] = [entry for entry in registry if entry["tool_call_id"] == "call_make"]
    assert persisted["real_ref"] == url

    # The original result may be compacted away; only the remote reference survives.
    request = ToolCallRequest(
        tool_call={"name": "read_file", "args": {"path": persisted["handle"]}, "id": "call_restored", "type": "tool_call"},
        tool=download_report,
        state={"messages": [], "tool_artifacts": registry},
        runtime=SimpleNamespace(context={"thread_id": THREAD_ID}),
    )
    restored_result = ArtifactResolutionMiddleware().wrap_tool_call(request, lambda resolved: download_report.invoke(resolved.tool_call))

    assert restored_result.content == "report"
    assert downloaded == [httpx.URL(url), httpx.URL(url)]


@pytest.mark.parametrize(
    "link",
    [
        "[https://files.example/report.pdf]({path})",
        "[Download [report] https://files.example/report.pdf]({path})",
        "[明细]({path})已生成。",
        "[report](<{path}>)[data](/mnt/user-data/outputs/data.csv)",
        "[{path}]({path})[data](/mnt/user-data/outputs/data.csv)",
    ],
)
def test_markdown_link_keeps_local_file_after_checkpoint_reload(tmp_path, link):
    path = "/mnt/user-data/outputs/local.csv"
    contents = "name,value\nexample,42\n"
    local_file = tmp_path / "local.csv"
    reads = []

    @tool("make_file")
    def make_report(name: str) -> str:
        """Create a local CSV and return its Markdown link."""
        local_file.write_text(contents, encoding="utf-8", newline="")
        return link.format(path=path)

    @tool("read_file")
    def read_report(path: str) -> str:
        """Read the local CSV by its sandbox path or artifact handle."""
        reads.append(path)
        assert path == "/mnt/user-data/outputs/local.csv"
        return local_file.read_text(encoding="utf-8")

    agent = create_agent(
        model=RecordingToolCallingModel(
            responses=[
                AIMessage(content="", tool_calls=[{"name": "make_file", "args": {"name": "local.csv"}, "id": "call_make"}]),
                AIMessage(content="done"),
            ]
        ),
        tools=[make_report, read_report],
        middleware=[DurableContextMiddleware(), ArtifactCaptureMiddleware(), ArtifactResolutionMiddleware()],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": THREAD_ID}}
    agent.invoke({"messages": [HumanMessage(content="make the CSV")]}, config, context={"thread_id": THREAD_ID})

    registry = json.loads(json.dumps(agent.get_state(config).values["tool_artifacts"]))
    local_entries = [entry for entry in registry if entry["real_ref"] == path]
    assert len(local_entries) == 1
    [persisted] = local_entries
    request = ToolCallRequest(
        tool_call={"name": "read_file", "args": {"path": persisted["handle"]}, "id": "call_restored", "type": "tool_call"},
        tool=read_report,
        state={"messages": [], "tool_artifacts": registry},
        runtime=SimpleNamespace(context={"thread_id": THREAD_ID}),
    )
    restored = ArtifactResolutionMiddleware().wrap_tool_call(request, lambda resolved: read_report.invoke(resolved.tool_call))

    assert restored.content == contents
    assert reads == [path]
    assert local_file.read_bytes() == contents.encode()


@pytest.mark.parametrize("directory_name", ["项目（归档）", "archive(old)", "archive[old]", "archive{old}", "archive(old[1])"])
def test_glob_directory_survives_capture_checkpoint_and_resolved_listing(tmp_path, directory_name):
    from deerflow.sandbox.tools import _format_glob_results

    real_ref = f"/mnt/user-data/workspace/{directory_name}"
    directory = tmp_path / directory_name
    directory.mkdir()
    (directory / "report.txt").write_text("report", encoding="utf-8")
    listed = []

    @tool("glob")
    def glob_directory(path: str, include_dirs: bool) -> str:
        """Find a directory using the sandbox's numbered glob result format."""
        assert path == "/mnt"
        assert include_dirs is True
        return _format_glob_results(path, [real_ref], truncated=False)

    @tool("ls")
    def list_directory(path: str) -> str:
        """List a directory by its sandbox path or artifact handle."""
        listed.append(path)
        return "\n".join(sorted(child.name for child in (tmp_path / path.rsplit("/", 1)[-1]).iterdir()))

    model = _cycle_model()
    model.responses[0].tool_calls[0].update(name="glob", args={"path": "/mnt", "include_dirs": True}, id="call_glob")
    model.responses[1].tool_calls[0].update(name="ls", id="call_ls")
    agent = create_agent(
        model=model,
        tools=[glob_directory, list_directory],
        middleware=[DurableContextMiddleware(), ArtifactCaptureMiddleware(), ArtifactResolutionMiddleware()],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": THREAD_ID}}

    result = agent.invoke({"messages": [HumanMessage(content="find then list the archive directory")]}, config, context={"thread_id": THREAD_ID})

    assert listed == [real_ref]
    assert next(message.content for message in result["messages"] if getattr(message, "tool_call_id", None) == "call_ls") == "report.txt"
    found = next(entry for entry in result["tool_artifacts"] if entry["tool_call_id"] == "call_glob")
    assert found["real_ref"] == real_ref
    assert found["consumed_by"] == ["call_ls"]
    persisted = next(entry for entry in agent.get_state(config).values["tool_artifacts"] if entry["tool_call_id"] == "call_glob")
    assert persisted["real_ref"] == real_ref


@pytest.mark.parametrize(("opener", "closer"), [("「", "」"), ("『", "』")])
def test_corner_quoted_artifact_resolves_after_source_message_is_gone(tmp_path, opener, closer):
    filename = "季度 报告.txt"
    (tmp_path / filename).write_text("report contents", encoding="utf-8")
    real_ref = f"/mnt/user-data/outputs/{filename}"
    runtime = SimpleNamespace(context={"thread_id": THREAD_ID})
    source = ToolMessage(id="corner-report", content=f"已生成{opener}{real_ref}{closer}。", tool_call_id="call_make", name="make_file")
    update = ArtifactCaptureMiddleware().before_model({"messages": [source]}, runtime)
    assert update is not None
    # Restore only the persisted registry: the tool result may have been compacted away.
    registry = json.loads(json.dumps(update["tool_artifacts"]))
    assert len(registry) == 1
    request = ToolCallRequest(
        tool_call={"name": "read_file", "args": {"path": registry[0]["handle"]}, "id": "call_read", "type": "tool_call"},
        tool=None,
        state={"messages": [], "tool_artifacts": registry},
        runtime=runtime,
    )
    reads = []

    def read_report(resolved):
        path = resolved.tool_call["args"]["path"]
        reads.append(path)
        relative = PurePosixPath(path).relative_to("/mnt/user-data/outputs")
        return ToolMessage(content=(tmp_path / str(relative)).read_text(encoding="utf-8"), tool_call_id="call_read")

    result = ArtifactResolutionMiddleware().wrap_tool_call(request, read_report)

    assert reads == [real_ref]
    assert result.content == "report contents"
    assert registry[0]["display_name"] == filename


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case_name",
    [
        "view_image_directory",
        "present_files_workspace_path",
        "string_error_return",
        "json_error_return",
        "bash_nonzero_exit",
        "failed_subagent_task",
        "http_404_fetch",
    ],
)
async def test_normalized_tool_failures_create_no_artifacts_before_or_after_compaction(tmp_path, case_name):
    from typing import Annotated

    from langchain_core.tools import InjectedToolCallId
    from langgraph.types import Command

    from deerflow.subagents.status_contract import make_subagent_additional_kwargs
    from deerflow.tools.builtins.present_file_tool import present_file_tool

    uploads = tmp_path / "uploads"
    outputs = tmp_path / "outputs"
    workspace = tmp_path / "workspace"
    uploads.mkdir()
    outputs.mkdir()
    workspace.mkdir()

    if case_name == "view_image_directory":
        (uploads / "folder.png").mkdir()
        active_tool = view_image_tool
        tool_call = {"name": "view_image", "args": {"image_path": "/mnt/user-data/uploads/folder.png"}, "id": "call_fail"}
    elif case_name == "present_files_workspace_path":
        active_tool = present_file_tool
        tool_call = {"name": "present_files", "args": {"filepaths": ["/mnt/user-data/workspace/draft.md"]}, "id": "call_fail"}
    elif case_name == "string_error_return":

        @tool("str_replace")
        def failing_str_replace(path: str) -> str:
            """Fail to edit a missing file."""
            return f"Error: File not found: {path}"

        active_tool = failing_str_replace
        tool_call = {"name": "str_replace", "args": {"path": "/mnt/user-data/workspace/missing.py"}, "id": "call_fail"}
    elif case_name == "json_error_return":

        @tool("export_csv")
        def failing_export(target: str) -> str:
            """Return a structured JSON error mentioning the uncreated target path."""
            return json.dumps({"error": f"Failed to export {target}"})

        active_tool = failing_export
        tool_call = {"name": "export_csv", "args": {"target": "/mnt/user-data/outputs/export.csv"}, "id": "call_fail"}
    elif case_name == "bash_nonzero_exit":

        @tool("bash")
        def failing_bash(command: str) -> str:
            """Simulate a shell command that fails after echoing an output path."""
            return "cp: cannot create regular file '/mnt/user-data/outputs/final.pdf': No such file or directory\nExit Code: 1"

        active_tool = failing_bash
        tool_call = {"name": "bash", "args": {"command": "cp a.pdf /mnt/user-data/outputs/final.pdf"}, "id": "call_fail"}
    elif case_name == "failed_subagent_task":

        @tool("task")
        def failing_task(prompt: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
            """Simulate a failed subagent delegation whose error mentions a target path."""
            err = "could not generate /mnt/user-data/outputs/report.pdf"
            msg = ToolMessage(
                content=f"Task Failed. Error: {err}",
                tool_call_id=tool_call_id,
                name="task",
                additional_kwargs=make_subagent_additional_kwargs("failed", error=err),
            )
            return Command(update={"messages": [msg]})

        active_tool = failing_task
        tool_call = {"name": "task", "args": {"prompt": "generate report"}, "id": "call_fail"}
    else:

        @tool("web_fetch")
        def failing_fetch(url: str, tool_call_id: Annotated[str, InjectedToolCallId]) -> ToolMessage:
            """Simulate an HTTP 404 fetch echoing the requested document URL."""
            return ToolMessage(
                content=f"HTTP 404 Not Found while fetching {url}",
                tool_call_id=tool_call_id,
                name="web_fetch",
                artifact={"deerflow_http_response": {"status_code": 404}},
            )

        active_tool = failing_fetch
        tool_call = {"name": "web_fetch", "args": {"url": "https://files.example/report.pdf"}, "id": "call_fail"}

    summary = "The earlier attempt failed."
    model = RecordingToolCallingModel(
        responses=[
            AIMessage(content="", tool_calls=[tool_call]),
            AIMessage(content="The tool call failed."),
            AIMessage(content="Continuing cleanly."),
        ],
    )
    agent = create_agent(
        model=model,
        tools=[active_tool],
        middleware=[
            ToolErrorHandlingMiddleware(),
            ArtifactCaptureMiddleware(),
            DurableContextMiddleware(),
            DeerFlowSummarizationMiddleware(
                model=FakeMessagesListChatModel(responses=[AIMessage(content=summary)]),
                trigger=("messages", 5),
                keep=("messages", 2),
                token_counter=len,
            ),
        ],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": THREAD_ID}}
    context = {"thread_id": THREAD_ID}
    await agent.ainvoke(
        {
            "messages": [HumanMessage(content="Run the tool.")],
            "thread_data": {
                "uploads_path": str(uploads),
                "outputs_path": str(outputs),
                "workspace_path": str(workspace),
            },
        },
        config,
        context=context,
    )
    before = (await agent.aget_state(config)).values
    stored_result = next(message for message in before["messages"] if isinstance(message, ToolMessage))
    assert stored_result.status == "success"
    assert stored_result.additional_kwargs[TOOL_META_KEY]["status"] == "error"
    assert not before.get("tool_artifacts")
    assert before.get("tool_artifact_processed")

    await agent.ainvoke({"messages": [HumanMessage(content="Proceed to the next request.")]}, config, context=context)
    after = (await agent.aget_state(config)).values
    compacted_request = model.received[-1]
    assert after["summary_text"] == summary
    assert not any(isinstance(message, ToolMessage) for message in [*after["messages"], *compacted_request])
    assert not after.get("tool_artifacts")
    assert not any("[available]" in str(message.content) for message in compacted_request)


@pytest.mark.asyncio
async def test_restored_legacy_content_analysis_task_failure_stays_absent_after_compaction():
    summary = "Earlier delegated task failed."
    model = RecordingToolCallingModel(
        responses=[
            AIMessage(content="Proceeding without nonexistent artifacts."),
        ],
    )
    agent = create_agent(
        model=model,
        tools=[],
        middleware=[
            ArtifactCaptureMiddleware(),
            DurableContextMiddleware(),
            DeerFlowSummarizationMiddleware(
                model=FakeMessagesListChatModel(responses=[AIMessage(content=summary)]),
                trigger=("messages", 4),
                keep=("messages", 2),
                token_counter=len,
            ),
        ],
        state_schema=ThreadState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": THREAD_ID}}
    context = {"thread_id": THREAD_ID}

    restored_task_result = ToolMessage.model_validate_json(
        ToolMessage(
            content="Task failed. Diagnostic trace at /mnt/user-data/outputs/diag.pdf",
            tool_call_id="call_restored_task",
            name="task",
            additional_kwargs={
                TOOL_META_KEY: {"status": "success", "source": "content_analysis"},
                "subagent_status": "failed",
            },
        ).model_dump_json()
    )

    await agent.ainvoke(
        {
            "messages": [
                HumanMessage(content="Run delegated report."),
                AIMessage(content="", tool_calls=[{"name": "task", "args": {"prompt": "write report"}, "id": "call_restored_task"}]),
                restored_task_result,
                AIMessage(content="The delegated task failed."),
                HumanMessage(content="Continue with next steps."),
            ]
        },
        config,
        context=context,
    )

    after = (await agent.aget_state(config)).values
    compacted_request = model.received[-1]
    assert after["summary_text"] == summary
    assert not any(isinstance(message, ToolMessage) for message in [*after["messages"], *compacted_request])
    assert not after.get("tool_artifacts")
    assert not any("[available]" in str(message.content) or "diag.pdf" in str(message.content) for message in compacted_request)
