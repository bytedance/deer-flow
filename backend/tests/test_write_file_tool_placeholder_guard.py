"""Placeholder-guard tests for the write tools (issues #7319, #8832).

The tool-output budget middleware elides a superseded ``write_file`` payload in
the model-bound request and replaces it with a deterministic placeholder. That
placeholder is visible in the model's own history, so the model can imitate it
and submit it as real content: #7319 reports a delivered file that was 194 bytes
of placeholder text, written 16 s after the previous step with a character count
that matched no earlier write.

The read-before-write gate keeps a second placeholder for the payload of a call
it just blocked. #8832 reports the same imitation with that one: the model
re-emitted ``[payload elided: 4272 chars; this write_file call was blocked …]``
as the retry content, the tool answered ``OK``, and the 278-line file became
that single line. ``str_replace`` elides ``old_str``/``new_str`` the same way
and had no guard at all.

These tests pin the guard that refuses those writes. Like the size-guard tests
they run against the tool's internal check with the sandbox stubbed out, so the
rejection path never touches a filesystem.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY, ReadBeforeWriteMiddleware
from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.sandbox import tools as tools_module
from deerflow.sandbox.exceptions import SandboxCapacityExceededError
from deerflow.sandbox.tools import str_replace_tool, write_file_tool
from deerflow.tools.types import Runtime

# Spelled out rather than imported so the rejection tests fail on base for the
# right reason (no guard) instead of erroring on a missing import. The last test
# below pins these literals to the framework constants that render them.
PLACEHOLDER = "[content elided: {chars} chars; this write_file call succeeded and the file was read or modified again afterwards, so the on-disk file is the current version; call read_file on its path to see it]"
GATE_PLACEHOLDER = "[payload elided: {chars} chars; this {tool_name} call was blocked by the read-before-write gate and nothing was written]"


def _call_write_file(*, content: str, append: bool = False) -> str:
    """Invoke write_file_tool with the sandbox initialisation chain stubbed out."""
    fn = getattr(write_file_tool, "func", write_file_tool)
    runtime = MagicMock()

    with (
        patch.object(tools_module, "ensure_sandbox_initialized") as mock_ensure,
        patch.object(tools_module, "ensure_thread_directories_exist"),
        patch.object(tools_module, "is_local_sandbox", return_value=False),
        patch.object(tools_module, "get_file_operation_lock") as mock_lock,
    ):
        sandbox = MagicMock()
        sandbox.write_file = MagicMock()
        mock_ensure.return_value = sandbox
        mock_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_lock.return_value.__exit__ = MagicMock(return_value=False)

        result = fn(
            runtime=runtime,
            description="test write",
            path="/tmp/report.md",
            content=content,
            append=append,
        )
        return result


def _call_str_replace(*, old_str: str, new_str: str) -> tuple[str, MagicMock]:
    """Invoke str_replace_tool with the sandbox stubbed out, returning its result and the stub."""
    fn = getattr(str_replace_tool, "func", str_replace_tool)
    runtime = MagicMock()

    with (
        patch.object(tools_module, "ensure_sandbox_initialized") as mock_ensure,
        patch.object(tools_module, "ensure_thread_directories_exist"),
        patch.object(tools_module, "is_local_sandbox", return_value=False),
        patch.object(tools_module, "get_file_operation_lock") as mock_lock,
    ):
        sandbox = MagicMock()
        sandbox.read_file = MagicMock(return_value="alpha\nbeta\n")
        mock_ensure.return_value = sandbox
        mock_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_lock.return_value.__exit__ = MagicMock(return_value=False)

        result = fn(
            runtime=runtime,
            description="test replacement",
            path="/tmp/report.md",
            old_str=old_str,
            new_str=new_str,
            replace_all=False,
        )
        return result, sandbox


@pytest.mark.parametrize("chars", [0, 194, 10686])
def test_exact_placeholder_is_rejected(chars):
    """The reported failure: the model writes back the placeholder verbatim."""
    placeholder = PLACEHOLDER.format(chars=chars)

    result = _call_write_file(content=placeholder)

    assert result.startswith("Error:")
    assert "placeholder" in result
    # The message has to tell the model how to recover, not just refuse.
    assert "read_file" in result


def test_placeholder_with_surrounding_whitespace_is_rejected():
    """Trailing newlines from a heredoc-style call must not slip past the guard."""
    result = _call_write_file(content="\n  " + PLACEHOLDER.format(chars=5000) + "\n\n")

    assert result.startswith("Error:")


def test_placeholder_inside_a_document_is_left_alone():
    """A document that merely quotes the placeholder is real work, not the failure.

    The reported bug is a deliverable that *is* the placeholder. A substring
    guard would also block editing this repo's own ``constants.py`` and
    persistence docs, which contain the template verbatim.
    """
    body = "# Report\n\n" + PLACEHOLDER.format(chars=5000) + "\n\ntail\n"

    assert _call_write_file(content=body) == "OK"


@pytest.mark.parametrize(
    "content",
    [
        "[content elided: example for a user guide]\nThis is real file content.\n",
        PLACEHOLDER.format(chars=5000) + "\nThis is real file content.\n",
        PLACEHOLDER.format(chars=5000) + " additional text",
        PLACEHOLDER,
        PLACEHOLDER.format(chars=""),
        PLACEHOLDER.format(chars="-1"),
        PLACEHOLDER.format(chars="1.5"),
        PLACEHOLDER.format(chars="example"),
        PLACEHOLDER.format(chars="１２３"),
        PLACEHOLDER.format(chars=5000)[:-1],
    ],
    ids=["prefix-only", "leading-quote", "trailing-text", "template", "empty-count", "negative-count", "decimal-count", "text-count", "unicode-count", "missing-suffix"],
)
def test_placeholder_prefix_in_real_content_is_allowed(content: str) -> None:
    assert _call_write_file(content=content) == "OK"


def test_rejection_does_not_reach_the_sandbox():
    """The guard runs before any filesystem work, so a rejected write leaves no trace."""
    fn = getattr(write_file_tool, "func", write_file_tool)
    runtime = MagicMock()

    with (
        patch.object(tools_module, "ensure_sandbox_initialized") as mock_ensure,
        patch.object(tools_module, "ensure_thread_directories_exist"),
        patch.object(tools_module, "is_local_sandbox", return_value=False),
        patch.object(tools_module, "get_file_operation_lock") as mock_lock,
    ):
        sandbox = MagicMock()
        mock_ensure.return_value = sandbox
        mock_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_lock.return_value.__exit__ = MagicMock(return_value=False)

        result = fn(
            runtime=runtime,
            description="test write",
            path="/tmp/report.md",
            content=PLACEHOLDER.format(chars=5000),
            append=False,
        )

    assert result.startswith("Error:")
    sandbox.write_file.assert_not_called()
    mock_lock.assert_not_called()


def test_append_mode_is_guarded_too():
    """``append=True`` bypasses the size cap, not the placeholder guard."""
    result = _call_write_file(content=PLACEHOLDER.format(chars=9000), append=True)

    assert result.startswith("Error:")


@pytest.mark.asyncio
@pytest.mark.parametrize("append", [False, True])
@pytest.mark.parametrize(
    "content",
    [PLACEHOLDER.format(chars=194), "\n  " + PLACEHOLDER.format(chars=5000) + "\n", PLACEHOLDER.format(chars=0)],
    ids=["exact", "whitespace", "zero-count"],
)
async def test_async_placeholder_rejection_needs_no_initialized_sandbox(tmp_path: Path, content: str, append: bool) -> None:
    target = tmp_path / "report.md"
    target.write_text("Existing report\n", encoding="utf-8")
    runtime = Runtime(
        state={"messages": []},
        context={},
        config={"configurable": {"thread_id": tmp_path.name}},
        stream_writer=print,
        tools=[write_file_tool],
        tool_call_id="write-placeholder",
        store=None,
    )

    result = await write_file_tool.coroutine(runtime=runtime, path=target.as_posix(), content=content, append=append)

    assert result.startswith("Error:")
    assert "placeholder" in result
    assert "read_file" in result
    assert target.read_text(encoding="utf-8") == "Existing report\n"
    assert runtime.state == {"messages": []}
    assert runtime.context == {}


@pytest.mark.parametrize(
    "content",
    [
        "content elided: 5000 chars",  # no leading bracket
        "[content elided 5000 chars]",  # no colon
        "[Content Elided: 5000 chars]",  # different case
        "# Report\n\nNormal prose that mentions elision.\n",
        "See constants.py for WRITE_ELISION_PLACEHOLDER_TEMPLATE.",
    ],
    ids=["no-bracket", "no-colon", "different-case", "ordinary-prose", "mentions-the-name"],
)
def test_near_miss_content_still_passes(content):
    """The guard matches the framework's exact sentinel, not a loose ``elided`` keyword."""
    assert _call_write_file(content=content) == "OK"


def test_literal_matches_the_constant_the_middleware_renders():
    """The guard is only useful if it matches what the middleware actually writes.

    ``PLACEHOLDER`` is a local copy so the rejection tests can fail on base for
    the right reason; this pins it to the shared constant the middleware uses to
    render the placeholder, so the two cannot drift.
    """
    from deerflow.agents.middlewares.tool_output_budget_middleware import _ELIDED_WRITE_CONTENT_TEMPLATE
    from deerflow.constants import WRITE_ELISION_PLACEHOLDER_TEMPLATE

    assert PLACEHOLDER == WRITE_ELISION_PLACEHOLDER_TEMPLATE
    assert _ELIDED_WRITE_CONTENT_TEMPLATE == WRITE_ELISION_PLACEHOLDER_TEMPLATE


def test_gate_placeholder_literal_matches_what_the_gate_renders():
    """``GATE_PLACEHOLDER`` must stay identical to the text the gate puts in history.

    Unlike the tool-output placeholder it is rendered by the middleware, not by
    the write tools, so nothing else would notice the two spellings drifting
    apart -- and a guard that matches a stale spelling refuses nothing.
    """
    from deerflow.agents.middlewares.read_before_write_middleware import _ELIDED_PAYLOAD_TEMPLATE
    from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE

    assert GATE_PLACEHOLDER == READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE
    assert _ELIDED_PAYLOAD_TEMPLATE == READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE


@pytest.mark.parametrize("tool_name", ["write_file", "str_replace"])
@pytest.mark.parametrize("chars", [0, 4272])
def test_gate_placeholder_is_rejected_as_write_content(chars: int, tool_name: str) -> None:
    """The #8832 failure: the retry content is the gate's own placeholder."""
    result = _call_write_file(content=GATE_PLACEHOLDER.format(chars=chars, tool_name=tool_name))

    assert result.startswith("Error:")
    assert "placeholder" in result
    assert "read_file" in result


def test_gate_placeholder_with_surrounding_whitespace_is_rejected() -> None:
    """Trailing newlines from a heredoc-style call must not slip past the guard."""
    result = _call_write_file(content="\n  " + GATE_PLACEHOLDER.format(chars=4272, tool_name="write_file") + "\n\n")

    assert result.startswith("Error:")


def test_gate_placeholder_inside_a_document_is_left_alone() -> None:
    """A document that quotes the gate's message is real work, not the failure."""
    body = "# Report\n\n" + GATE_PLACEHOLDER.format(chars=4272, tool_name="write_file") + "\n\ntail\n"

    assert _call_write_file(content=body) == "OK"


@pytest.mark.parametrize(
    "content",
    [
        GATE_PLACEHOLDER.format(chars="", tool_name="write_file"),
        GATE_PLACEHOLDER.format(chars="-1", tool_name="write_file"),
        GATE_PLACEHOLDER.format(chars=4272, tool_name="some_other_tool"),
        GATE_PLACEHOLDER.format(chars=4272, tool_name="write_file")[:-1],
        "[payload elided: 4272 chars]",
    ],
    ids=["empty-count", "negative-count", "unknown-tool", "missing-suffix", "abbreviated"],
)
def test_gate_placeholder_near_miss_content_still_passes(content: str) -> None:
    """Only a complete rendering is refused, so editing the template itself stays possible."""
    assert _call_write_file(content=content) == "OK"


def test_gate_placeholder_rejection_does_not_reach_the_sandbox() -> None:
    """A refused retry must leave the file exactly as it was."""
    fn = getattr(write_file_tool, "func", write_file_tool)
    runtime = MagicMock()

    with (
        patch.object(tools_module, "ensure_sandbox_initialized") as mock_ensure,
        patch.object(tools_module, "ensure_thread_directories_exist"),
        patch.object(tools_module, "is_local_sandbox", return_value=False),
        patch.object(tools_module, "get_file_operation_lock") as mock_lock,
    ):
        sandbox = MagicMock()
        mock_ensure.return_value = sandbox
        mock_lock.return_value.__enter__ = MagicMock(return_value=None)
        mock_lock.return_value.__exit__ = MagicMock(return_value=False)

        result = fn(
            runtime=runtime,
            description="test write",
            path="/tmp/report.md",
            content=GATE_PLACEHOLDER.format(chars=4272, tool_name="write_file"),
            append=False,
        )

    assert result.startswith("Error:")
    sandbox.write_file.assert_not_called()
    mock_lock.assert_not_called()


def test_str_replace_rejects_gate_placeholder_new_str() -> None:
    """#8832 predicts this one: ``new_str`` is elided too and had no guard."""
    result, sandbox = _call_str_replace(old_str="alpha", new_str=GATE_PLACEHOLDER.format(chars=512, tool_name="str_replace"))

    assert result.startswith("Error:")
    assert "placeholder" in result
    assert "read_file" in result
    sandbox.read_file.assert_not_called()
    sandbox.write_file.assert_not_called()


def test_str_replace_explains_unmatched_gate_placeholder_old_str() -> None:
    result, sandbox = _call_str_replace(old_str=GATE_PLACEHOLDER.format(chars=512, tool_name="str_replace"), new_str="alpha")

    assert result.startswith("Error:")
    assert "placeholder" in result
    assert "read_file" in result
    sandbox.read_file.assert_called_once_with("/tmp/report.md")
    sandbox.write_file.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("use_gate", [False, True], ids=["tool-only", "gate-enabled"])
@pytest.mark.parametrize(
    "new_str",
    [GATE_PLACEHOLDER.format(chars=512, tool_name="str_replace"), PLACEHOLDER.format(chars=512)],
    ids=["read-before-write", "tool-output-budget"],
)
async def test_str_replace_rejects_placeholder_before_acquisition(monkeypatch, new_str: str, use_gate: bool, asynchronous: bool, batch: bool) -> None:
    provider = MagicMock()
    provider.acquire.side_effect = SandboxCapacityExceededError()
    provider.acquire_async = AsyncMock(side_effect=SandboxCapacityExceededError())
    monkeypatch.setattr(tools_module, "get_sandbox_provider", lambda: provider)
    gate = ReadBeforeWriteMiddleware() if use_gate else None
    node = ToolNode(
        [str_replace_tool],
        wrap_tool_call=gate.wrap_tool_call if gate else None,
        awrap_tool_call=gate.awrap_tool_call if gate else None,
    )
    graph = StateGraph(MessagesState).add_node("tools", node).add_edge(START, "tools").compile()
    call_id = "str-replace-placeholder"
    path = "/mnt/user-data/workspace/report.md"
    args = {"path": path, "edits": [{"old_str": "alpha", "new_str": new_str}]} if batch else {"path": path, "old_str": "alpha", "new_str": new_str}
    inputs = {"messages": [AIMessage(content="", tool_calls=[{"name": "str_replace", "args": args, "id": call_id}])]}
    config = {"configurable": {"thread_id": "str-replace-placeholder"}}

    result = await graph.ainvoke(inputs, config) if asynchronous else await asyncio.to_thread(graph.invoke, inputs, config)

    provider.acquire.assert_not_called()
    provider.acquire_async.assert_not_called()
    message = result["messages"][-1]
    assert (message.name, message.tool_call_id) == ("str_replace", call_id)
    assert ("str_replace edit 1 new_str" if batch else "str_replace new_str") in message.content
    assert "placeholder" in message.content
    if use_gate:
        assert message.additional_kwargs[WRITE_BLOCK_KEY] == {"path": path, "tool": "str_replace"}
        assert message.additional_kwargs[TOOL_META_KEY]["recoverable_by_model"] is True
    else:
        assert WRITE_BLOCK_KEY not in message.additional_kwargs


def test_str_replace_still_applies_a_real_edit() -> None:
    """The guard sits in front of a normal replacement without changing it."""
    result, sandbox = _call_str_replace(old_str="alpha", new_str="gamma")

    assert result == "OK"
    sandbox.write_file.assert_called_once_with("/tmp/report.md", "gamma\nbeta\n")
