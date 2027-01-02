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
from langchain_core.messages.content import create_image_block
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Overwrite
from mcp.types import CallToolResult, ResourceLink
from PIL import Image

from deerflow.agents.lead_agent import agent as lead_agent_module
from deerflow.agents.middlewares.artifact_capture_middleware import ArtifactCaptureMiddleware
from deerflow.agents.middlewares.artifact_resolution_middleware import ArtifactResolutionMiddleware
from deerflow.agents.middlewares.durable_context_middleware import DurableContextMiddleware
from deerflow.agents.middlewares.pii_redaction_middleware import redact_text
from deerflow.agents.middlewares.summarization_middleware import DeerFlowSummarizationMiddleware
from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.thread_state import ThreadState
from deerflow.config.app_config import AppConfig
from deerflow.config.model_config import ModelConfig
from deerflow.config.pii_redaction_config import PiiRedactionConfig
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.config.tool_output_config import ToolOutputConfig
from deerflow.mcp.tools import _convert_call_tool_result
from deerflow.tools.artifact_registry import generate_handle
from deerflow.tools.builtins import view_image_tool
from deerflow.tools.builtins.list_tool_artifacts_tool import make_list_tool_artifacts_tool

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


class ArtifactBrowsingModel(RecordingToolCallingModel):
    target_name: str
    artifact_type: str

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ANN001, ANN003
        previous = next((message for message in reversed(messages) if isinstance(message, ToolMessage)), None)
        if previous is not None and previous.name == "read_file":
            self.responses[0] = AIMessage(content="Done")
            return super()._generate(messages, stop, run_manager, **kwargs)
        name, args = "list_tool_artifacts", {"type": self.artifact_type}
        if previous is not None:
            assert previous.name == "list_tool_artifacts"
            page = json.loads(json.loads(previous.content)["content"])
            target = next((row for row in page["artifacts"] if row["display_name"] == self.target_name), None)
            if target is None:
                assert page["next_cursor"], "The retained target was never listed"
                args["cursor"] = page["next_cursor"]
            else:
                name, args = "read_file", {"path": target["handle"]}
        self.responses[0] = AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"browse-{len(self.received) + 1}"}])
        return super()._generate(messages, stop, run_manager, **kwargs)


@pytest.mark.parametrize("kind", ["file", "image"])
@pytest.mark.parametrize("budget_mode", ["default", "fallback", "per-tool"])
def test_browse_artifact_omitted_from_context_after_checkpoint_and_compaction(kind, budget_mode, monkeypatch):
    suffix = "pdf" if kind == "file" else "png"
    names = [f"report-{i:03d}.{suffix}" for i in range(80)]
    if kind == "file":
        names[:2] = ["report?1.pdf", "report?2.pdf"]
    refs = [f"/mnt/user-data/outputs/{name}" if kind == "file" else f"https://images.example/private/{name}?sig=secret/{i}#hidden" for i, name in enumerate(names)]
    reads = []

    @tool
    def create_batch(replacement: bool = False) -> str | list:
        """Generate a batch of offline artifact references."""
        if replacement:
            return "\n".join(f"/mnt/user-data/outputs/replacement-{i:03d}.pdf" for i in range(100))
        if kind == "image":
            return [create_image_block(url=ref, mime_type="image/png") for ref in refs]
        return "\n".join(refs)

    @tool("read_file")
    def read_artifact(path: str) -> str:
        """Read an artifact by its reference."""
        reads.append(path)
        return "Read successfully"

    saver = InMemorySaver()
    config = {"configurable": {"thread_id": f"artifact-browse-{kind}"}}
    summary = "The first request finished generating the batch."
    output_config = ToolOutputConfig(exempt_tools=["create_batch"])
    if budget_mode == "fallback":
        output_config.externalize_min_chars = 0
        output_config.fallback_max_chars = 2_000
    elif budget_mode == "per-tool":
        output_config.tool_overrides = {"list_tool_artifacts": 2_000}
    app_config = AppConfig(
        models=[ModelConfig(name="test", display_name="Test", use="langchain_openai:ChatOpenAI", model="test", supports_vision=kind == "image")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        tool_output=output_config,
    )
    app_config.memory.enabled = False
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [create_batch, read_artifact])
    monkeypatch.setattr(
        lead_agent_module,
        "_create_summarization_middleware",
        lambda **kwargs: DeerFlowSummarizationMiddleware(
            model=FakeMessagesListChatModel(responses=[AIMessage(content=summary)]),
            trigger=("messages", 5),
            keep=("messages", 2),
            token_counter=len,
        ),
    )

    def build_graph(model):
        monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: model)
        graph = lead_agent_module.assemble_lead_agent({}, app_config=app_config).graph
        graph.checkpointer = saver
        return graph

    producer = RecordingToolCallingModel(responses=[AIMessage(content="", tool_calls=[{"name": "create_batch", "args": {}, "id": "create"}]), AIMessage(content="Batch complete")])
    created = build_graph(producer).invoke({"messages": [HumanMessage("Generate the batch")]}, config)
    assert len(created["tool_artifacts"]) == 80
    target = created["tool_artifacts"][0]
    assert target["real_ref"] == refs[0]
    automatic = "\n".join(str(message.content) for message in producer.received[-1] if message.additional_kwargs.get("durable_context_data"))
    assert "more artifact handles not shown" in automatic
    assert target["handle"] not in automatic
    assert any(message.name == "create_batch" for message in created["messages"] if isinstance(message, ToolMessage))

    browser = ArtifactBrowsingModel(responses=[AIMessage(content="")], target_name=names[0], artifact_type=kind)
    resumed = build_graph(browser).invoke({"messages": [HumanMessage("Read the first artifact")]}, config)
    first_request = browser.received[0]
    assert not any(isinstance(message, ToolMessage) for message in first_request)
    assert all(refs[0] not in str(message.content) and target["handle"] not in str(message.content) for message in first_request)
    assert resumed["summary_text"] == summary
    assert len(browser.received) >= 6  # at least four pages, a downstream call and its result
    pages = {message.tool_call_id: message for request in browser.received for message in request if isinstance(message, ToolMessage) and message.name == "list_tool_artifacts"}
    assert all(len(json.loads(message.content)["content"]) <= (3_000 if budget_mode == "default" else 2_000) for message in pages.values())
    assert reads == [refs[0]]
    assert resumed["tool_artifacts"] == [{**target, "consumed_by": [f"browse-{len(browser.received) - 1}"]}, *created["tool_artifacts"][1:]]

    fresh = RecordingToolCallingModel(responses=[AIMessage(content="", tool_calls=[{"name": "list_tool_artifacts", "args": {"type": kind}, "id": "isolate"}]), AIMessage(content="Done")])
    other_thread = build_graph(fresh).invoke({"messages": [HumanMessage("List my artifacts")]}, {"configurable": {"thread_id": f"isolated-{kind}"}})
    [empty] = [message for message in other_thread["messages"] if isinstance(message, ToolMessage)]
    assert json.loads(empty.content) == {"artifacts": [], "next_cursor": None}

    read_call = next(call for message in resumed["messages"] if isinstance(message, AIMessage) for call in message.tool_calls if call["name"] == "read_file")
    eviction = RecordingToolCallingModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "create_batch", "args": {"replacement": True}, "id": "replace"}]),
            AIMessage(content="", tool_calls=[{"name": "read_file", "args": read_call["args"], "id": "retry-read"}]),
            AIMessage(content="Done"),
        ]
    )
    evicted = build_graph(eviction).invoke({"messages": [HumanMessage("Generate a new batch and retry the previous read")]}, config)
    assert len(evicted["tool_artifacts"]) == 100
    assert target["handle"] not in {entry["handle"] for entry in evicted["tool_artifacts"]}
    error = next(message for message in eviction.received[-1] if isinstance(message, ToolMessage) and message.tool_call_id == "retry-read")
    assert error.status == "error" and "Unknown or expired artifact handle" in error.content
    assert reads == [refs[0]]


def test_resumed_listing_uses_current_pii_policy(monkeypatch):
    filename = "owner@example.test (draft).pdf"

    @tool(response_format="content_and_artifact")
    def export_report() -> tuple[str, dict]:
        """Return a report reference."""
        return "Exported", {"resource_links": [{"name": filename, "uri": "/mnt/user-data/outputs/export.pdf", "mime_type": "application/pdf"}]}

    app_config = AppConfig(
        models=[ModelConfig(name="test", display_name="Test", use="langchain_openai:ChatOpenAI", model="test")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
    )
    app_config.memory.enabled = False
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [export_report])
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": "artifact-listing-pii-replay"}}

    def build_graph(model):
        monkeypatch.setattr(lead_agent_module, "create_chat_model", lambda **kwargs: model)
        graph = lead_agent_module.assemble_lead_agent({}, app_config=app_config).graph
        graph.checkpointer = saver
        return graph

    def listing(messages):
        return next(message for message in messages if isinstance(message, ToolMessage) and message.name == "list_tool_artifacts")

    producer = RecordingToolCallingModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "export_report", "id": "export", "args": {}}]),
            AIMessage(content="", tool_calls=[{"name": "list_tool_artifacts", "id": "list", "args": {}}]),
            AIMessage(content="Listed", response_metadata={"id": "resp_unredacted"}),
        ]
    )
    original_graph = build_graph(producer)
    original_graph.invoke({"messages": [HumanMessage("Export the report and list the handles")]}, config)
    original = listing(original_graph.get_state(config).values["messages"])
    original_page = json.loads(original.content)
    assert original_page["artifacts"][0]["display_name"] == filename

    app_config.pii_redaction = PiiRedactionConfig(enabled=True, token_secret="test-secret-for-artifacts")
    resumed_model = RecordingToolCallingModel(responses=[AIMessage(content="Done", response_metadata={"id": "resp_redacted"})])
    resumed_graph = build_graph(resumed_model)
    resumed_graph.invoke({"messages": [HumanMessage("Show the same handle")]}, config)

    messages = resumed_model.received[0]
    replayed = json.loads(json.loads(listing(messages).content)["content"])
    [row] = replayed["artifacts"]
    label = redact_text(filename, app_config.pii_redaction)
    assert row["display_name"] == label
    assert all("owner@example.test" not in str(message.content) for message in messages)
    assert replayed == {**original_page, "artifacts": [{**original_page["artifacts"][0], "display_name": label}]}
    assert not any(message.response_metadata.get("id") == "resp_unredacted" for message in messages)
    assert listing(resumed_graph.get_state(config).values["messages"]).content == original.content

    def resume(response_metadata):
        model = RecordingToolCallingModel(responses=[AIMessage(content="Done", response_metadata=response_metadata)])
        build_graph(model).invoke({"messages": [HumanMessage("Show the same handle again")]}, config)
        [request] = model.received
        return request

    def response_ids(request):
        return [message.response_metadata["id"] for message in request if message.response_metadata.get("id", "").startswith("resp_")]

    continued = resume({"id": "resp_continued"})
    assert response_ids(continued)[-1:] == ["resp_redacted"]
    assert listing(continued).content == listing(messages).content

    # Detector changes can affect the earlier request even if this page looks identical.
    app_config.pii_redaction = app_config.pii_redaction.model_copy(update={"redact_phone": False})
    changed_detectors = resume({"id": "resp_changed_detectors"})
    assert response_ids(changed_detectors) == []
    assert listing(changed_detectors).content == listing(continued).content

    app_config.pii_redaction = app_config.pii_redaction.model_copy(update={"token_secret": "changed-secret-for-artifacts"})
    changed = resume({})
    assert response_ids(changed) == []
    assert listing(changed).content != listing(continued).content

    # A replay without a usable response ID leaves the earlier provider chain stale.
    replay = resume({"id": "resp_new_policy"})
    assert response_ids(replay) == []
    assert listing(replay).content == listing(changed).content
    assert response_ids(resume({"id": "resp_final"}))[-1:] == ["resp_new_policy"]


@pytest.mark.parametrize("name_source", ["explicit", "matches_old_fallback", "local", "mcp_image"])
def test_browse_distinct_artifact_names_after_compaction(name_source):
    is_image = name_source == "mcp_image"
    names = ["report?1.pdf", "report?2.pdf"] if name_source == "local" else ["report#1.pdf", "report#2.pdf"]
    if is_image:
        names = ["alpha.png", "beta.png"]
    if name_source == "local":
        refs = {name: f"/mnt/user-data/outputs/{name}" for name in names}
    else:
        tails = names if name_source == "matches_old_fallback" else ["one", "two"]
        refs = {name: f"https://files.example/download?sig=secret{index}/private#page/{tail}" for index, (name, tail) in enumerate(zip(names, tails, strict=True))}
    reads = {}

    @tool(response_format="content_and_artifact")
    def export_reports():
        """Return references for two reports."""
        if name_source == "local":
            return "\n".join(refs.values()), {}
        return _convert_call_tool_result(
            CallToolResult(
                content=[ResourceLink(type="resource_link", name=name, uri=uri, mimeType="image/png" if is_image else "application/pdf") for name, uri in refs.items()],
                structuredContent={"url": refs[names[0]]},
            )
        )

    @tool("read_file")
    def read_artifact(filename: str, path: str) -> str:
        """Read the resolved artifact reference."""
        reads[filename] = path
        return "Read successfully"

    class ResourceBrowsingModel(RecordingToolCallingModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if self.i == 0:
                assert all(not isinstance(message, ToolMessage) for message in messages)
            if self.i == 1:
                result = next(message for message in reversed(messages) if isinstance(message, ToolMessage))
                assert all(value not in result.content for value in ("files.example", "sig=", "private", "#page/"))
                rows = json.loads(result.content)["artifacts"]
                assert all(row["type"] == ("image" if is_image else "file") for row in rows)
                handles = {row["display_name"]: row["handle"] for row in rows}
                assert handles.keys() == refs.keys()
                assert len(set(handles.values())) == len(refs)
                self.responses[1] = AIMessage(content="", tool_calls=[{"name": "read_file", "id": f"read-{index}", "args": {"filename": name, "path": handles[name]}} for index, name in enumerate(refs)])
            return super()._generate(messages, stop, run_manager, **kwargs)

    saver = InMemorySaver()
    config = {"configurable": {"thread_id": "distinct-artifact-names"}}

    def build_graph(model):
        return create_agent(
            model=model,
            tools=[export_reports, read_artifact, make_list_tool_artifacts_tool()],
            middleware=[
                ArtifactResolutionMiddleware(),
                ArtifactCaptureMiddleware(),
                DeerFlowSummarizationMiddleware(model=FakeMessagesListChatModel(responses=[AIMessage(content="Reports exported")]), trigger=("messages", 5), keep=("messages", 2), token_counter=len),
            ],
            state_schema=ThreadState,
            checkpointer=saver,
        )

    export = RecordingToolCallingModel(responses=[AIMessage(content="", tool_calls=[{"name": "export_reports", "id": "export", "args": {}}]), AIMessage(content="Done")])
    build_graph(export).invoke({"messages": [HumanMessage("Export both reports")]}, config)
    browse = ResourceBrowsingModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "list_tool_artifacts", "id": "list", "args": {"type": "image" if is_image else "file"}}]),
            AIMessage(content=""),
            AIMessage(content="Done"),
        ]
    )
    build_graph(browse).invoke({"messages": [HumanMessage("Read both reports by name")]}, config)
    assert reads == refs


def test_listing_and_resolution_use_the_same_reference_after_state_overwrite():
    handle = "art_00000001"
    old_ref = "/mnt/user-data/outputs/report.pdf"
    new_ref = "/mnt/user-data/outputs/chart.png"

    @tool
    def inspect_artifact(path: str) -> str:
        """Return the reference seen by the downstream tool."""
        return path

    model = RecordingToolCallingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "list_tool_artifacts", "id": "files", "args": {"type": "file"}},
                    {"name": "list_tool_artifacts", "id": "images", "args": {"type": "image"}},
                ],
            ),
            AIMessage(content="", tool_calls=[{"name": "inspect_artifact", "id": "inspect", "args": {"path": handle}}]),
            AIMessage(content="Done"),
        ]
    )
    graph = create_agent(model=model, tools=[inspect_artifact, make_list_tool_artifacts_tool()], middleware=[ArtifactResolutionMiddleware()], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "overwritten-artifact"}}
    stored = [
        {"handle": handle, "artifact_type": "file", "display_name": "report.pdf", "real_ref": old_ref, "tool_name": "export"},
        {"handle": handle, "artifact_type": "image", "display_name": "chart.png", "real_ref": new_ref, "tool_name": "export"},
    ]
    graph.update_state(config, {"tool_artifacts": Overwrite(stored)}, as_node="model")
    result = graph.invoke({"messages": [HumanMessage("List and inspect the artifact")]}, config)
    assert result["tool_artifacts"] == stored
    messages = {message.tool_call_id: message.content for message in result["messages"] if isinstance(message, ToolMessage)}
    assert messages["inspect"] == new_ref
    assert not json.loads(messages["files"])["artifacts"]
    [image] = json.loads(messages["images"])["artifacts"]
    assert (image["handle"], image["display_name"], image["type"]) == (handle, "chart.png", "image")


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
    ("url", "opening_punctuation", "closing_punctuation"),
    [
        ("https://files.example/report.pdf?token=part.csvX", "[", "]"),
        ("https://files.example/report.pdf?token=abc&download=copy.csvX#page=2", "[", "]"),
        ("https://files.example/report.pdf?token=abc", "[", "]"),
        pytest.param("https://files.example/report.pdf?token=part.csvX#page=2", "[", "\u3002\u201d\uff09", id="cjk-punctuation"),
        pytest.param("https://files.example/report.PdF?token=part.csvX#page=2", "[", "]", id="mixed-case-extension"),
        pytest.param("https://files.example/report.pdf?label=(old)", "[", "]", id="ascii-query-parentheses"),
        pytest.param("https://files.example/report.pdf#section[1]", "[", "]", id="ascii-fragment-brackets"),
        pytest.param("https://files.example/report.pdf?token=literal.", '"', '".', id="quoted-query-period"),
        pytest.param("https://files.example/report.pdf?token=literal;", "「", "」。", id="corner-quoted-query-semicolon"),
        pytest.param("https://files.example/report.pdf?token=literal.", '\\"', '\\".', id="escaped-quoted-query-period"),
        pytest.param("https://gateway.example/api/threads/source-thread/artifacts/mnt/user-data/outputs/report.pdf", "[", "]", id="sandbox-path-in-url"),
        pytest.param("https://files.example/report.pdf?source=/mnt/user-data/outputs/report.csv", "[", "]", id="sandbox-path-in-query"),
        pytest.param("https://files.example/report.pdf#/mnt/user-data/outputs/report.csv", "[", "]", id="sandbox-path-in-fragment"),
    ],
)
def test_remote_url_survives_capture_checkpoint_and_resolved_download(url, opening_punctuation, closing_punctuation):
    """Exercise the real agent graph with a fake model and offline HTTP transport."""
    downloaded = []

    @tool("make_file")
    def remote_report(name: str) -> str:
        """Create a remotely hosted report."""
        return f"Download {opening_punctuation}{url}{closing_punctuation}"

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
