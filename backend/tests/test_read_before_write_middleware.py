"""Tests for the read-before-write gate (issue #3857, output layer)."""

import asyncio
import errno
import hashlib
import logging
import posixpath
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from support.str_replace import TEST_PATH, edit_agent
from support.str_replace import batch_file as batch_file


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_request(name, args, messages=(), tool_call_id="call-1"):
    runtime = MagicMock()
    runtime.context = {"thread_id": "t-test"}
    return ToolCallRequest(
        tool_call={"name": name, "args": args, "id": tool_call_id},
        tool=None,
        state={"messages": list(messages)},
        runtime=runtime,
    )


def _read_marked_message(path, content, tool_call_id="r1"):
    msg = ToolMessage(content=content[:20], tool_call_id=tool_call_id, name="read_file")
    msg.additional_kwargs["deerflow_read_mark"] = {"path": path, "hash": _sha(content)}
    return msg


def _middleware(files: dict[str, str]):
    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

    def reader(_runtime, path):
        normalized = posixpath.normpath(path)
        if normalized not in files:
            raise FileNotFoundError(path)
        value = files[normalized]
        if isinstance(value, Exception):
            raise value
        return value

    return ReadBeforeWriteMiddleware(content_reader=reader)


def _batch_test_graph(*turns, gate=True, replacement_tool=None):
    from _agent_e2e_helpers import FakeToolCallingModel

    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

    responses = []
    for index, turn in enumerate(turns):
        calls = [{"name": name, "args": {"path": TEST_PATH, **args}, "id": f"{index}-{position}"} for position, (name, args) in enumerate(turn)]
        responses.append(AIMessage(content="", tool_calls=calls))
    model = FakeToolCallingModel(responses=[*responses, AIMessage(content="done")])
    middleware = [ReadBeforeWriteMiddleware()] if gate else []
    return edit_agent(model, *middleware, replacement=replacement_tool)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [3, 5, 10])
@pytest.mark.parametrize("missing_last", [False, True], ids=["all-anchors", "missing-last"])
@pytest.mark.parametrize("batch", [False, True], ids=["serial", "batch"])
async def test_serial_and_batch_tool_counts_and_file_bytes(batch_file, size, missing_last, batch):
    target, reads, writes, state = batch_file
    source = "".join(f"key_{index:02d} = 'before'\r\n" for index in range(size)).encode()
    target.write_bytes(source)
    edits = [{"old_str": line, "new_str": line.replace("before", "after")} for line in source.decode().splitlines()]
    if missing_last:
        edits[-1]["old_str"] = "absent anchor"
    replacements = [{"edits": edits}] if batch else edits
    turns = [turn for args in replacements for turn in ([("read_file", {})], [("str_replace", args)])]

    result = await _batch_test_graph(*turns).ainvoke(state, {"recursion_limit": 50}, context={"thread_id": "batch-test"})
    calls = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    committed = 0 if batch and missing_last else size - int(missing_last)
    expected = source.replace(b"'before'", b"'after'", committed)
    assert len(calls) == (2 if batch else 2 * size)
    if batch:
        # read_file returns content and its mark together. The edit takes one locked read.
        assert reads.call_count == 2
        assert calls[0].additional_kwargs["deerflow_read_mark"] == {"path": TEST_PATH, "hash": _sha(source.decode())}
    assert writes.call_count == (int(not missing_last) if batch else committed)
    assert target.read_bytes() == expected
    if missing_last:
        assert "not found" in calls[-1].content
    else:
        assert calls[-1].content == "OK"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_run", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("source", "args", "expected"),
    [
        (b"anchor\ntail\nanchor\ntail\n", {"old_str": "anchor\ntail", "new_str": "new\nend"}, b"new\nend\nanchor\ntail\n"),
        (b"anchor\r\ntail\r\nanchor\ntail\n", {"old_str": "anchor\ntail", "new_str": "new\nend", "replace_all": True}, b"new\r\nend\r\nnew\nend\n"),
        (b"anchor\r\ntail\r\n", {"old_str": "anchor\n", "new_str": ""}, b"tail\r\n"),
        (b"anchor\r\ntail\n", {"old_str": "", "new_str": "new"}, b"anchor\r\ntail\n"),
    ],
    ids=["first", "all-mixed", "delete-crlf", "empty-anchor"],
)
async def test_single_edit_reads_once_after_read_mark(batch_file, async_run, source, args, expected):
    target, reads, writes, state = batch_file
    target.write_bytes(source)
    context = {"thread_id": "batch-test"}
    reader = _batch_test_graph([("read_file", {})])
    read_state = await reader.ainvoke(state, context=context) if async_run else reader.invoke(state, context=context)
    reads.reset_mock()

    editor = _batch_test_graph([("str_replace", args)])
    result = await editor.ainvoke(read_state, context=context) if async_run else editor.invoke(read_state, context=context)
    message = [m for m in result["messages"] if isinstance(m, ToolMessage)][-1]
    assert message.content == "OK"
    assert target.read_bytes() == expected
    assert writes.call_count == int(expected != source)
    reads.assert_called_once()


@pytest.mark.asyncio
async def test_single_edit_rejects_version_changed_by_lock_holder(batch_file, monkeypatch):
    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY
    from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
    from deerflow.sandbox import tools
    from deerflow.sandbox.local.local_sandbox import LocalSandbox

    target, reads, writes, state = batch_file
    target.write_bytes(b"anchor\noriginal\n")
    context = {"thread_id": "batch-test"}
    read_state = await _batch_test_graph([("read_file", {})]).ainvoke(state, context=context)
    reads.reset_mock()

    lock = tools.get_file_operation_lock(LocalSandbox(state["sandbox"]["sandbox_id"]), str(target))
    editor_at_lock = threading.Event()
    get_lock = tools.get_file_operation_lock

    def observe_editor(sandbox, path):
        actual_lock = get_lock(sandbox, path)
        assert actual_lock is lock
        editor_at_lock.set()
        return actual_lock

    monkeypatch.setattr(tools, "get_file_operation_lock", observe_editor)
    editor = _batch_test_graph([("str_replace", {"old_str": "anchor", "new_str": "edited"})])
    changed = b"anchor\nchanged\n"
    edit = asyncio.create_task(editor.ainvoke(read_state, context=context))
    try:
        with lock:
            assert await asyncio.to_thread(editor_at_lock.wait, 5)
            target.write_bytes(changed)
    finally:
        result = await edit

    message = [m for m in result["messages"] if isinstance(m, ToolMessage)][-1]
    assert message.status == "error"
    assert message.additional_kwargs[WRITE_BLOCK_KEY] == {"path": TEST_PATH, "tool": "str_replace"}
    assert message.additional_kwargs[TOOL_META_KEY]["recommended_next_action"] == "try_alternative"
    writes.assert_not_called()
    reads.assert_called_once()
    assert target.read_bytes() == changed


def test_single_edit_keeps_an_injected_reader_for_preflight(batch_file):
    from _agent_e2e_helpers import build_single_tool_call_model

    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY, ReadBeforeWriteMiddleware

    target, reads, writes, state = batch_file
    target.write_bytes(b"anchor\n")
    context = {"thread_id": "batch-test"}
    read_state = _batch_test_graph([("read_file", {})]).invoke(state, context=context)
    reads.reset_mock()

    reader = MagicMock(return_value="anchor\nversion from injected reader\n")
    model = build_single_tool_call_model(tool_name="str_replace", tool_args={"path": TEST_PATH, "old_str": "anchor", "new_str": "edited"})
    result = edit_agent(model, ReadBeforeWriteMiddleware(content_reader=reader)).invoke(read_state, context=context)

    message = [m for m in result["messages"] if isinstance(m, ToolMessage)][-1]
    assert message.additional_kwargs[WRITE_BLOCK_KEY] == {"path": TEST_PATH, "tool": "str_replace"}
    reader.assert_called_once()
    reads.assert_not_called()
    writes.assert_not_called()
    assert target.read_bytes() == b"anchor\n"


@pytest.mark.parametrize("rejection", ["invalid-args", "placeholder", "read-only"])
def test_single_edit_rejects_input_before_reading(batch_file, rejection):
    from _agent_e2e_helpers import build_single_tool_call_model

    from deerflow.agents.middlewares.harness_guard_middleware import HarnessGuardMiddleware
    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
    from deerflow.config.harness_guard_config import HarnessGuardConfig
    from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE

    target, reads, writes, state = batch_file
    target = target.with_suffix(".py")
    source = b"value = 1\n"
    target.write_bytes(source)
    args = {"path": TEST_PATH.removesuffix(".txt") + ".py", "old_str": "1", "new_str": "2"}
    if rejection == "invalid-args":
        args["replace_all"] = "true"
    elif rejection == "placeholder":
        args["new_str"] = READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=900, tool_name="str_replace")
    else:
        args["path"] = "/mnt/skills/test.py"
    model = build_single_tool_call_model(tool_name="str_replace", tool_args=args)
    guard = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
    result = edit_agent(model, ReadBeforeWriteMiddleware(), guard, ToolErrorHandlingMiddleware()).invoke(state, context={"thread_id": "batch-test"})
    message = [m for m in result["messages"] if isinstance(m, ToolMessage)][-1]
    assert message.additional_kwargs[TOOL_META_KEY]["status"] == "error"
    reads.assert_not_called()
    writes.assert_not_called()
    assert target.read_bytes() == source


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [True, False])
async def test_batch_without_read_mark_and_model_side_elision(batch_file, gate):
    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY, elide_blocked_write_payloads

    target, _, writes, state = batch_file
    original = b"current anchor"
    target.write_bytes(original)
    edits = [{"old_str": "current", "new_str": "replacement"}, {"old_str": "anchor", "new_str": ""}]
    graph = _batch_test_graph([("str_replace", {"edits": edits})], gate=gate)
    result = await graph.ainvoke(state, context={"thread_id": "batch-test"})
    messages = result["messages"]
    tool_message = next(m for m in messages if isinstance(m, ToolMessage))
    if not gate:
        assert tool_message.content == "OK"
        assert writes.call_count == 1
        assert target.read_bytes() == b"replacement "
        return
    assert tool_message.status == "error"
    assert WRITE_BLOCK_KEY in tool_message.additional_kwargs
    assert "read its current version" in tool_message.content
    writes.assert_not_called()
    assert target.read_bytes() == original
    projected = elide_blocked_write_payloads(messages, min_chars=7)
    assert projected is not None

    def call_edits(history):
        return next(m for m in history if isinstance(m, AIMessage) and m.tool_calls).tool_calls[0]["args"]["edits"]

    assert call_edits(messages) == edits
    projected_edits = call_edits(projected)
    assert projected_edits[0]["old_str"] != edits[0]["old_str"]
    assert projected_edits[0]["new_str"] != edits[0]["new_str"]
    assert projected_edits[1] == edits[1]


@pytest.mark.parametrize("check", ["read-before-write", "syntax"])
@pytest.mark.parametrize("mismatch", ["call_id", "path"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_str_replace_with_mismatched_guard_stops_before_reading(batch_file, caplog, check, mismatch, batch):
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain.agents.middleware import AgentMiddleware

    from deerflow.agents.middlewares.harness_guard_middleware import HarnessGuardMiddleware
    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
    from deerflow.config.harness_guard_config import HarnessGuardConfig

    class ChangeToolRequest(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            if mismatch == "call_id":
                return handler(replace(request, runtime=replace(request.runtime, tool_call_id=None)))
            call = request.tool_call
            args = {**call["args"], "path": call["args"]["path"].replace("/test.py", "/./test.py")}
            return handler(request.override(tool_call={**call, "args": args}))

    target, reads, writes, state = batch_file
    target = target.with_suffix(".py")
    source = b"value = 1\n"
    target.write_bytes(source)
    # A syntax error could block the edit even if the guard identity check were missing.
    edit = {"old_str": "1", "new_str": "2"}
    args = {"path": "/mnt/user-data/workspace/test.py", **({"edits": [edit]} if batch else edit)}
    model = build_single_tool_call_model(tool_name="str_replace", tool_args=args)
    if check == "syntax":
        guard = HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True))
    else:
        guard = ReadBeforeWriteMiddleware()
    graph = edit_agent(model, guard, ToolErrorHandlingMiddleware(), ChangeToolRequest())
    result = graph.invoke(state, context={"thread_id": "batch-test"})
    message = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    reads.assert_not_called()
    writes.assert_not_called()
    assert target.read_bytes() == source
    assert message.additional_kwargs[TOOL_META_KEY]["status"] == "error"
    assert any(record.levelno >= logging.WARNING and check in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_errno", [None, errno.EACCES, errno.EPERM, errno.EIO, errno.EFBIG], ids=["utf8", "eacces", "eperm", "eio", "efbig"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_str_replace_classifies_unreadable_locked_snapshot(batch_file, read_errno, batch):
    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY
    from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY

    target, reads, writes, state = batch_file
    source = b"\xff" if read_errno is None else b"anchor"
    target.write_bytes(source)
    if read_errno is not None:
        reads.side_effect = OSError(read_errno, "provider refused read")
    edit = {"old_str": "anchor", "new_str": "edited"}
    graph = _batch_test_graph([("str_replace", {"edits": [edit]} if batch else edit)])
    result = await graph.ainvoke(state, context={"thread_id": "batch-test"})
    message = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    reads.assert_called_once()
    writes.assert_not_called()
    assert target.read_bytes() == source
    assert message.status == "error"
    assert message.additional_kwargs[WRITE_BLOCK_KEY] == {"path": TEST_PATH, "tool": "str_replace"}
    assert message.additional_kwargs[TOOL_META_KEY]["recommended_next_action"] == "try_alternative"


@pytest.mark.asyncio
async def test_two_same_turn_batches_cannot_both_use_the_same_read_mark(batch_file):
    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

    target, _, writes, state = batch_file
    target.write_bytes(b"a b")
    calls = [("str_replace", {"edits": [{"old_str": letter, "new_str": letter.upper()}]}) for letter in ("a", "b")]
    graph = _batch_test_graph([("read_file", {})], calls)
    result = await graph.ainvoke(state, context={"thread_id": "batch-test"})
    replacements = [m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "str_replace"]
    assert len(replacements) == 2
    assert sum(WRITE_BLOCK_KEY in m.additional_kwargs for m in replacements) == 1
    assert sum(m.content == "OK" for m in replacements) == 1
    assert target.read_bytes() in {b"A b", b"a B"}
    assert writes.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("async_run", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
async def test_configured_str_replace_checks_the_read_mark(batch_file, monkeypatch, async_run, batch):
    from langchain.tools import tool

    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY
    from deerflow.config.app_config import AppConfig
    from deerflow.sandbox import tools
    from deerflow.tools import get_available_tools

    target, _, _, state = batch_file
    target.write_bytes(b"anchor\r\noriginal\n")

    @tool("str_replace")
    def custom_replace(path: str, edits: list[dict[str, str]] | None = None, old_str: str = "", new_str: str = "") -> str:
        """Apply replacements without an internal read-version check."""
        content = target.read_bytes()
        for edit in edits if edits is not None else [{"old_str": old_str, "new_str": new_str}]:
            content = content.replace(edit["old_str"].encode(), edit["new_str"].encode(), 1)
        target.write_bytes(content)
        return "OK"

    monkeypatch.setattr(tools, "custom_replace_for_test", custom_replace, raising=False)
    config = AppConfig(
        sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        tools=[{"name": "str_replace", "use": "deerflow.sandbox.tools:custom_replace_for_test", "group": "file:write"}],
    )
    replacement_tool = next(t for t in get_available_tools(include_mcp=False, app_config=config) if t.name == "str_replace")
    context = {"thread_id": "batch-test"}
    reader = _batch_test_graph([("read_file", {})])
    read_state = await reader.ainvoke(state, context=context) if async_run else reader.invoke(state, context=context)
    externally_changed = b"anchor\r\nchanged\n"
    target.write_bytes(externally_changed)

    edit = {"old_str": "anchor", "new_str": "edited"}
    args = {"edits": [edit]} if batch else edit
    editor = _batch_test_graph([("str_replace", args)], replacement_tool=replacement_tool)
    result = await editor.ainvoke(read_state, context=context) if async_run else editor.invoke(read_state, context=context)
    message = next(m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "str_replace")
    assert message.status == "error"
    assert WRITE_BLOCK_KEY in message.additional_kwargs
    assert target.read_bytes() == externally_changed


class TestReadCurrentFileContent:
    def test_reads_via_sandbox_with_resolution(self):
        from deerflow.sandbox import tools as sandbox_tools

        sandbox = MagicMock()
        sandbox.read_file.return_value = "hello"
        runtime = MagicMock()
        with (
            patch.object(sandbox_tools, "ensure_sandbox_initialized", return_value=sandbox),
            patch.object(sandbox_tools, "ensure_thread_directories_exist"),
            patch.object(sandbox_tools, "is_local_sandbox", return_value=False),
        ):
            assert sandbox_tools.read_current_file_content(runtime, "/mnt/user-data/outputs/report.md") == "hello"
        sandbox.read_file.assert_called_once_with("/mnt/user-data/outputs/report.md")

    def test_propagates_file_not_found(self):
        from deerflow.sandbox import tools as sandbox_tools

        sandbox = MagicMock()
        sandbox.read_file.side_effect = FileNotFoundError()
        with (
            patch.object(sandbox_tools, "ensure_sandbox_initialized", return_value=sandbox),
            patch.object(sandbox_tools, "ensure_thread_directories_exist"),
            patch.object(sandbox_tools, "is_local_sandbox", return_value=False),
        ):
            with pytest.raises(FileNotFoundError):
                sandbox_tools.read_current_file_content(MagicMock(), "/mnt/user-data/outputs/missing.md")


class TestReadMarkStamping:
    def test_read_file_success_stamps_mark(self):
        mw = _middleware({"/mnt/user-data/outputs/report.md": "v1"})
        request = _make_request("read_file", {"description": "d", "path": "/mnt/user-data/outputs/report.md"})
        handler = MagicMock(return_value=ToolMessage(content="v1", tool_call_id="call-1", name="read_file"))
        result = mw.wrap_tool_call(request, handler)
        mark = result.additional_kwargs["deerflow_read_mark"]
        assert mark == {"path": "/mnt/user-data/outputs/report.md", "hash": _sha("v1")}

    def test_custom_ranged_read_without_source_snapshot_does_not_stamp_full_hash(self):
        mw = _middleware({"/mnt/user-data/outputs/report.md": "line1\nline2\nline3"})
        request = _make_request(
            "read_file",
            {"description": "d", "path": "/mnt/user-data/outputs/report.md", "start_line": 3, "end_line": 3},
        )
        handler = MagicMock(return_value=ToolMessage(content="line3", tool_call_id="call-1", name="read_file"))
        result = mw.wrap_tool_call(request, handler)
        assert "deerflow_read_mark" not in result.additional_kwargs

    def test_error_tool_message_gets_no_mark(self):
        mw = _middleware({"/mnt/user-data/outputs/report.md": "v1"})
        request = _make_request("read_file", {"description": "d", "path": "/mnt/user-data/outputs/report.md"})
        handler = MagicMock(return_value=ToolMessage(content="boom", tool_call_id="call-1", name="read_file", status="error"))
        result = mw.wrap_tool_call(request, handler)
        assert "deerflow_read_mark" not in result.additional_kwargs

    def test_reader_failure_means_no_mark(self):
        mw = _middleware({"/mnt/user-data/outputs/report.md": RuntimeError("sandbox down")})
        request = _make_request("read_file", {"description": "d", "path": "/mnt/user-data/outputs/report.md"})
        handler = MagicMock(return_value=ToolMessage(content="v1", tool_call_id="call-1", name="read_file"))
        result = mw.wrap_tool_call(request, handler)
        assert "deerflow_read_mark" not in result.additional_kwargs

    def test_non_file_tools_untouched(self):
        mw = _middleware({})
        request = _make_request("bash", {"description": "d", "command": "ls"})
        sentinel = ToolMessage(content="ok", tool_call_id="call-1", name="bash")
        handler = MagicMock(return_value=sentinel)
        assert mw.wrap_tool_call(request, handler) is sentinel


class TestWriteGate:
    PATH = "/mnt/user-data/outputs/report.md"

    def test_new_file_write_allowed(self):
        mw = _middleware({})  # file does not exist
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v1"})
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_overwrite_existing_without_read_blocked(self):
        mw = _middleware({self.PATH: "v1"})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert isinstance(result, ToolMessage)
        assert result.status == "error"
        assert result.tool_call_id == "call-1"
        assert "read" in result.content.lower()

    def test_append_without_read_blocked(self):
        mw = _middleware({self.PATH: "v1"})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "more", "append": True})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"

    def test_str_replace_without_read_blocked(self):
        mw = _middleware({self.PATH: "v1"})
        request = _make_request("str_replace", {"description": "d", "path": self.PATH, "old_str": "v1", "new_str": "v2"})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"

    def test_str_replace_missing_file_passes_through(self):
        mw = _middleware({})
        request = _make_request("str_replace", {"description": "d", "path": self.PATH, "old_str": "a", "new_str": "b"})
        native_error = ToolMessage(content="Error: File not found", tool_call_id="call-1", name="str_replace", status="error")
        handler = MagicMock(return_value=native_error)
        assert mw.wrap_tool_call(request, handler) is native_error

    def test_fresh_mark_allows_write(self):
        mw = _middleware({self.PATH: "v1"})
        messages = [HumanMessage("hi"), AIMessage(""), _read_marked_message(self.PATH, "v1")]
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, messages)
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_stale_mark_after_modification_blocked(self):
        mw = _middleware({self.PATH: "v2"})  # file changed since the read of v1
        messages = [_read_marked_message(self.PATH, "v1")]
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v3", "append": True}, messages)
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"

    def test_newest_mark_wins(self):
        mw = _middleware({self.PATH: "v2"})
        messages = [_read_marked_message(self.PATH, "v1", "r1"), _read_marked_message(self.PATH, "v2", "r2")]
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v3"}, messages)
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_mark_removed_by_summarization_blocks(self):
        mw = _middleware({self.PATH: "v1"})
        messages = [HumanMessage("Here is a summary of the conversation to date: ...", name="summary")]
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, messages)
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"

    def test_gate_read_failure_fails_open(self):
        mw = _middleware({self.PATH: RuntimeError("sandbox hiccup")})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_existing_file_with_read_permission_error_blocks(self):
        import errno

        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        mw = _middleware({self.PATH: PermissionError(errno.EACCES, "Permission denied", self.PATH)})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert result.additional_kwargs[WRITE_BLOCK_KEY] == {"path": self.PATH, "tool": "write_file"}
        assert "cannot be read" in result.content

    def test_existing_file_with_read_io_error_blocks(self):
        import errno

        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        mw = _middleware({self.PATH: OSError(errno.EIO, "cannot read", self.PATH)})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert result.additional_kwargs[WRITE_BLOCK_KEY] == {"path": self.PATH, "tool": "write_file"}
        assert "cannot read" in result.content

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            pytest.param("write_file", {"content": "v2"}, id="write_file"),
            pytest.param("write_file", {"content": "v2", "append": True}, id="append"),
            pytest.param("str_replace", {"old_str": "a", "new_str": "b"}, id="str_replace"),
        ],
    )
    def test_file_too_large_to_read_blocks_instead_of_failing_open(self, name, args):
        # read_file can never mark such a file, so failing open would let any
        # write replace it unread.
        import errno

        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        mw = _middleware({self.PATH: OSError(errno.EFBIG, "File is larger than 100 MB", self.PATH)})
        request = _make_request(name, {"description": "d", "path": self.PATH, **args})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert result.additional_kwargs[WRITE_BLOCK_KEY] == {"path": self.PATH, "tool": name}
        assert "File is larger than 100 MB" in result.content

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            pytest.param("write_file", {"content": "v2"}, id="write_file"),
            pytest.param("write_file", {"content": "v2", "append": True}, id="append"),
            pytest.param("str_replace", {"old_str": "a", "new_str": "b"}, id="str_replace"),
        ],
    )
    def test_file_unreadable_as_text_blocks_instead_of_failing_open(self, name, args):
        # A non-UTF-8 file has no text form, so read_file can never stamp a
        # mark for it: failing open would let any write replace it unread.
        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        decode_error = UnicodeDecodeError("utf-8", b"\xb7", 0, 1, "invalid start byte")
        mw = _middleware({self.PATH: decode_error})
        request = _make_request(name, {"description": "d", "path": self.PATH, **args})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert result.additional_kwargs[WRITE_BLOCK_KEY] == {"path": self.PATH, "tool": name}
        assert "not valid UTF-8" in result.content

    def test_real_local_sandbox_non_utf8_blocks_and_preserves_bytes(self, tmp_path, monkeypatch):
        # Drive the default reader over a real GBK file: the gate must block
        # before the handler and leave the original bytes untouched.
        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY
        from deerflow.sandbox.local.local_sandbox import LocalSandbox

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        target = workspace / "gbk.csv"
        original = "省份,城市\n".encode("gbk")
        target.write_bytes(original)
        thread_data = {
            "workspace_path": str(workspace),
            "uploads_path": str(tmp_path / "uploads"),
            "outputs_path": str(tmp_path / "outputs"),
        }
        monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _runtime: LocalSandbox("t1"))
        monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda _runtime: None)
        monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda _runtime: True)
        monkeypatch.setattr("deerflow.sandbox.tools.get_thread_data", lambda _runtime: thread_data)

        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        mw = ReadBeforeWriteMiddleware()
        path = "/mnt/user-data/workspace/gbk.csv"
        request = _make_request("write_file", {"description": "d", "path": path, "content": "v2"})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert result.additional_kwargs[WRITE_BLOCK_KEY] == {"path": path, "tool": "write_file"}
        assert "not valid UTF-8" in result.content
        assert target.read_bytes() == original

    def test_boxlite_without_base64_blocks_write_of_non_utf8_file(self, monkeypatch):
        # Leeminjing's minimal image: no base64. The cat fallback must still
        # reject the GBK file and the gate must keep the write from truncating it.
        import types

        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY
        from deerflow.community.boxlite.box import BoxliteBox

        path = "/mnt/user-data/workspace/gbk.csv"
        original = "省份,城市\n".encode("gbk")
        lossy = original.decode("utf-8", errors="replace")
        box = BoxliteBox("box-id", box=object(), run=lambda _coro, timeout=None: None)

        def _fake_exec(*argv: str):
            if argv[0] == "base64":
                return types.SimpleNamespace(exit_code=127, stdout="", stderr="base64: not found")
            assert argv == ("cat", "--", path)
            return types.SimpleNamespace(exit_code=0, stdout=lossy, stderr="")

        monkeypatch.setattr(box, "_exec", _fake_exec)
        monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _runtime: box)
        monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda _runtime: None)
        monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda _runtime: False)

        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        mw = ReadBeforeWriteMiddleware()
        request = _make_request("write_file", {"description": "d", "path": path, "content": ""})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"
        assert result.additional_kwargs[WRITE_BLOCK_KEY] == {"path": path, "tool": "write_file"}
        assert "not valid UTF-8" in result.content

    def test_boxlite_missing_path_containing_permission_denied_allows_create(self, monkeypatch):
        # A filename can contain "Permission denied"; a missing file must still
        # be created rather than blocked as EACCES.
        import types

        from deerflow.community.boxlite.box import BoxliteBox

        path = "/mnt/user-data/workspace/Permission denied.log"
        box = BoxliteBox("box-id", box=object(), run=lambda _coro, timeout=None: None)

        def _fake_exec(*argv: str, **_kwargs):
            if argv[0] == "base64":
                return types.SimpleNamespace(exit_code=1, stdout="", stderr=f"base64: {path}: No such file or directory")
            if argv[0] == "cat":
                return types.SimpleNamespace(exit_code=1, stdout="", stderr=f"cat: '{path}': No such file or directory")
            assert argv[0] == "sh" and "test -e" in argv[2]
            return types.SimpleNamespace(exit_code=1, stdout="", stderr="")

        monkeypatch.setattr(box, "_exec", _fake_exec)
        monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _runtime: box)
        monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda _runtime: None)
        monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda _runtime: False)

        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        mw = ReadBeforeWriteMiddleware()
        request = _make_request("write_file", {"description": "d", "path": path, "content": "v2"})
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_other_os_errors_still_fail_open(self):
        mw = _middleware({self.PATH: OSError("connection reset")})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_normalized_path_matching(self):
        mw = _middleware({self.PATH: "v1"})
        messages = [_read_marked_message(self.PATH, "v1")]
        request = _make_request("write_file", {"description": "d", "path": "/mnt/user-data/outputs/../outputs/report.md", "content": "v2"}, messages)
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_blocked_write_has_deerflow_tool_meta(self):
        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY

        mw = _middleware({self.PATH: "v1"})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        result = mw.wrap_tool_call(request, MagicMock())
        meta = (result.additional_kwargs or {}).get(TOOL_META_KEY)
        assert meta is not None, "blocked write must carry deerflow_tool_meta"
        assert meta["recoverable_by_model"] is True


class TestAsyncPaths:
    PATH = "/mnt/user-data/outputs/report.md"

    def test_async_block(self):
        import asyncio

        mw = _middleware({self.PATH: "v1"})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})

        async def handler(_request):
            raise AssertionError("handler must not run when blocked")

        result = asyncio.run(mw.awrap_tool_call(request, handler))
        assert result.status == "error"

    def test_async_file_too_large_to_read_blocks(self):
        import asyncio
        import errno

        mw = _middleware({self.PATH: OSError(errno.EFBIG, "File is larger than 100 MB", self.PATH)})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})

        async def handler(_request):
            raise AssertionError("handler must not run when blocked")

        result = asyncio.run(mw.awrap_tool_call(request, handler))
        assert result.status == "error"
        assert "too large to read" in result.content

    def test_async_unreadable_file_blocks(self):
        import asyncio

        decode_error = UnicodeDecodeError("utf-8", b"\xb7", 0, 1, "invalid start byte")
        mw = _middleware({self.PATH: decode_error})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})

        async def handler(_request):
            raise AssertionError("handler must not run when blocked")

        result = asyncio.run(mw.awrap_tool_call(request, handler))
        assert result.status == "error"
        assert "not valid UTF-8" in result.content

    def test_async_blocked_write_has_deerflow_tool_meta(self):
        import asyncio

        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY

        mw = _middleware({self.PATH: "v1"})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})

        async def handler(_request):
            raise AssertionError("handler must not run when blocked")

        result = asyncio.run(mw.awrap_tool_call(request, handler))
        meta = (result.additional_kwargs or {}).get(TOOL_META_KEY)
        assert meta is not None, "async blocked write must carry deerflow_tool_meta"
        assert meta["recoverable_by_model"] is True

    def test_async_read_stamps_mark(self):
        import asyncio

        mw = _middleware({self.PATH: "v1"})
        request = _make_request("read_file", {"description": "d", "path": self.PATH})

        async def handler(_request):
            return ToolMessage(content="v1", tool_call_id="call-1", name="read_file")

        result = asyncio.run(mw.awrap_tool_call(request, handler))
        assert result.additional_kwargs["deerflow_read_mark"]["hash"] == _sha("v1")

    def test_async_allowed_write_calls_handler(self):
        import asyncio

        mw = _middleware({self.PATH: "v1"})
        messages = [_read_marked_message(self.PATH, "v1")]
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, messages)

        async def handler(_request):
            return ToolMessage(content="OK", tool_call_id="call-1", name="write_file")

        result = asyncio.run(mw.awrap_tool_call(request, handler))
        assert result.status != "error"


def _wiring_app_config(**overrides):
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig

    return AppConfig(sandbox=SandboxConfig(use="test"), **overrides)


class TestChainWiring:
    def test_enabled_by_default_in_runtime_chain(self):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
        from deerflow.agents.middlewares.sandbox_audit_middleware import SandboxAuditMiddleware
        from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware, build_lead_runtime_middlewares

        middlewares = build_lead_runtime_middlewares(app_config=_wiring_app_config())
        types = [type(m) for m in middlewares]
        assert ReadBeforeWriteMiddleware in types
        assert types.index(SandboxAuditMiddleware) < types.index(ReadBeforeWriteMiddleware) < types.index(ToolErrorHandlingMiddleware)

    def test_disabled_removes_middleware(self):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
        from deerflow.agents.middlewares.tool_error_handling_middleware import build_lead_runtime_middlewares
        from deerflow.config.read_before_write_config import ReadBeforeWriteConfig

        app_config = _wiring_app_config(read_before_write=ReadBeforeWriteConfig(enabled=False))
        middlewares = build_lead_runtime_middlewares(app_config=app_config)
        assert ReadBeforeWriteMiddleware not in [type(m) for m in middlewares]

    def test_subagents_get_the_gate_too(self):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
        from deerflow.agents.middlewares.tool_error_handling_middleware import build_subagent_runtime_middlewares

        middlewares = build_subagent_runtime_middlewares(app_config=_wiring_app_config())
        assert ReadBeforeWriteMiddleware in [type(m) for m in middlewares]


class TestErrorStringSandboxes:
    """AIO/E2B sandboxes report read failures as "Error: ..." strings, not exceptions."""

    PATH = "/mnt/user-data/outputs/report.md"

    def _error_string_middleware(self, files):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        def reader(_runtime, path):
            normalized = posixpath.normpath(path)
            if normalized not in files:
                return f"Error: can't read file {path}: file not found"
            return files[normalized]

        return ReadBeforeWriteMiddleware(content_reader=reader)

    def test_new_file_creation_not_blocked(self):
        mw = self._error_string_middleware({})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v1"})
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        handler.assert_called_once()
        assert result.status != "error"

    def test_no_mark_when_reread_returns_error_string(self):
        mw = self._error_string_middleware({})
        request = _make_request("read_file", {"description": "d", "path": self.PATH})
        handler = MagicMock(return_value=ToolMessage(content="v1", tool_call_id="call-1", name="read_file"))
        result = mw.wrap_tool_call(request, handler)
        assert "deerflow_read_mark" not in result.additional_kwargs

    def test_existing_file_still_gated(self):
        mw = self._error_string_middleware({self.PATH: "v1"})
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        handler = MagicMock()
        result = mw.wrap_tool_call(request, handler)
        handler.assert_not_called()
        assert result.status == "error"

    def test_existing_file_read_still_marked_and_write_allowed(self):
        mw = self._error_string_middleware({self.PATH: "v1"})
        read_request = _make_request("read_file", {"description": "d", "path": self.PATH}, tool_call_id="r1")
        read_handler = MagicMock(return_value=ToolMessage(content="v1", tool_call_id="r1", name="read_file"))
        read_result = mw.wrap_tool_call(read_request, read_handler)
        assert read_result.additional_kwargs["deerflow_read_mark"]["hash"] == _sha("v1")

        write_request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, [read_result])
        write_handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(write_request, write_handler)
        write_handler.assert_called_once()
        assert result.status != "error"


class TestMarkedErrorContent:
    """A genuine file may start with ``Error:``.

    A provider that declares ``marks_read_failures`` returns real content as a
    plain string and marks only failed reads, so this content is inspectable:
    the gate must require a read instead of failing open on the prefix.
    """

    PATH = "/mnt/user-data/outputs/log.txt"
    CONTENT = "Error: disk full\nretry after 30s\n"

    def _middleware(self):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        files = {self.PATH: self.CONTENT}

        def reader(_runtime, path):
            normalized = posixpath.normpath(path)
            if normalized not in files:
                raise FileNotFoundError(path)
            return files[normalized]

        return ReadBeforeWriteMiddleware(content_reader=reader)

    @staticmethod
    def _runtime():
        return SimpleNamespace(state={"sandbox": {"sandbox_id": "sb-1"}}, context={"thread_id": "t-test"})

    @staticmethod
    def _request(name, args, runtime, messages=(), tool_call_id="call-1"):
        return ToolCallRequest(
            tool_call={"name": name, "args": args, "id": tool_call_id},
            tool=None,
            state={"messages": list(messages)},
            runtime=runtime,
        )

    @staticmethod
    def _provider(*, marks_read_failures):
        sandbox = SimpleNamespace(marks_read_failures=marks_read_failures)
        return SimpleNamespace(get=lambda sandbox_id: sandbox)

    def test_genuine_error_prefixed_content_is_gated(self):
        mw = self._middleware()
        request = self._request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, self._runtime())
        handler = MagicMock()

        with patch("deerflow.sandbox.tools.get_sandbox_provider", return_value=self._provider(marks_read_failures=True)):
            result = mw.wrap_tool_call(request, handler)

        handler.assert_not_called()
        assert result.status == "error"

    def test_reading_genuine_error_prefixed_content_marks_it(self):
        mw = self._middleware()
        runtime = self._runtime()
        read_request = self._request("read_file", {"description": "d", "path": self.PATH}, runtime, tool_call_id="r1")
        read_handler = MagicMock(return_value=ToolMessage(content=self.CONTENT, tool_call_id="r1", name="read_file"))

        with patch("deerflow.sandbox.tools.get_sandbox_provider", return_value=self._provider(marks_read_failures=True)):
            read_result = mw.wrap_tool_call(read_request, read_handler)
        assert read_result.additional_kwargs["deerflow_read_mark"]["hash"] == _sha(self.CONTENT)

        write_request = self._request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, runtime, [read_result])
        write_handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        with patch("deerflow.sandbox.tools.get_sandbox_provider", return_value=self._provider(marks_read_failures=True)):
            result = mw.wrap_tool_call(write_request, write_handler)

        write_handler.assert_called_once()
        assert result.status != "error"

    def test_a_failed_read_does_not_stamp_a_mark(self):
        """A recovered follow-up read must not stamp a version the model
        never saw: the tool reports the marked failure as an error result, so
        the middleware skips the mark before re-reading the file."""
        from deerflow.sandbox import tools as sandbox_tools
        from deerflow.sandbox.read_failure import ReadFailureText

        mw = self._middleware()
        runtime = self._runtime()
        runtime.tool_call_id = "r1"
        read_request = self._request("read_file", {"description": "d", "path": self.PATH}, runtime, tool_call_id="r1")

        with (
            patch("deerflow.sandbox.tools.get_sandbox_provider", return_value=self._provider(marks_read_failures=True)),
            patch("deerflow.sandbox.tools.read_current_file_content", return_value=ReadFailureText("Error: No such file")),
        ):
            tool_result = sandbox_tools.read_file_tool.func(runtime=runtime, path=self.PATH)
            read_result = mw.wrap_tool_call(read_request, MagicMock(return_value=tool_result))

        assert tool_result.status == "error"
        assert "deerflow_read_mark" not in read_result.additional_kwargs

    def test_unmarked_provider_error_string_still_fails_open(self):
        mw = self._middleware()
        request = self._request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, self._runtime())
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))

        with patch("deerflow.sandbox.tools.get_sandbox_provider", return_value=self._provider(marks_read_failures=False)):
            result = mw.wrap_tool_call(request, handler)

        handler.assert_called_once()
        assert result.status != "error"


class TestSamePathSerialization:
    """LangGraph runs one AIMessage's tool calls concurrently; the gate must not
    let two same-turn writes pass on one stale mark (issue #3912 review)."""

    PATH = "/mnt/user-data/outputs/report.md"

    def test_parallel_appends_exactly_one_lands(self):
        import asyncio

        files = {self.PATH: "v1"}
        mw = _middleware(files)
        messages = [_read_marked_message(self.PATH, "v1")]

        def make_handler(suffix):
            async def handler(_request):
                await asyncio.sleep(0.02)
                files[self.PATH] = files[self.PATH] + suffix
                return ToolMessage(content="OK", tool_call_id="call-1", name="write_file")

            return handler

        async def run():
            return await asyncio.gather(
                mw.awrap_tool_call(
                    _make_request("write_file", {"description": "d", "path": self.PATH, "content": "A", "append": True}, messages),
                    make_handler("A"),
                ),
                mw.awrap_tool_call(
                    _make_request("write_file", {"description": "d", "path": self.PATH, "content": "B", "append": True}, messages),
                    make_handler("B"),
                ),
            )

        results = asyncio.run(run())
        assert sorted(r.status for r in results) == ["error", "success"]
        assert files[self.PATH] in ("v1A", "v1B")

    def test_read_mark_matches_content_shown_to_model(self):
        import asyncio

        files = {self.PATH: "v1"}
        mw = _middleware(files)
        write_messages = [_read_marked_message(self.PATH, "v1")]

        async def read_handler(_request):
            snapshot = files[self.PATH]
            await asyncio.sleep(0.03)
            return ToolMessage(content=snapshot, tool_call_id="r-call", name="read_file")

        async def write_handler(_request):
            files[self.PATH] = "v2"
            return ToolMessage(content="OK", tool_call_id="w-call", name="write_file")

        async def run():
            read_task = asyncio.create_task(mw.awrap_tool_call(_make_request("read_file", {"description": "d", "path": self.PATH}, tool_call_id="r-call"), read_handler))
            await asyncio.sleep(0.01)
            write_task = asyncio.create_task(
                mw.awrap_tool_call(
                    _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, write_messages),
                    write_handler,
                )
            )
            return await asyncio.gather(read_task, write_task)

        read_result, _write_result = asyncio.run(run())
        mark = read_result.additional_kwargs.get("deerflow_read_mark")
        assert mark is not None
        assert mark["hash"] == _sha(read_result.content)


class TestBlockedPayloadElision:
    """Model-bound requests drop the dead payload of gate-blocked writes; state stays intact."""

    PATH = "/mnt/user-data/outputs/report.md"

    @staticmethod
    def _config(**overrides):
        from deerflow.config.read_before_write_config import ReadBeforeWriteConfig

        return ReadBeforeWriteConfig(**overrides)

    def _middleware(self, files=None, **config_overrides):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

        files = {self.PATH: "v1"} if files is None else files

        def reader(_runtime, path):
            normalized = posixpath.normpath(path)
            if normalized not in files:
                raise FileNotFoundError(path)
            return files[normalized]

        return ReadBeforeWriteMiddleware(content_reader=reader, config=self._config(**config_overrides))

    @staticmethod
    def _model_request(messages):
        from langchain.agents.middleware.types import ModelRequest

        return ModelRequest(model=None, messages=list(messages), tools=[], state={"messages": list(messages)}, runtime=MagicMock())

    def _blocked_turn(self, mw, name, args, tool_call_id="call-1"):
        """Run a gated call against an unread file; return ``(AIMessage, blocked ToolMessage)``."""
        ai = AIMessage(content="", tool_calls=[{"name": name, "id": tool_call_id, "args": dict(args)}])
        request = _make_request(name, dict(args), [HumanMessage(content="go"), ai], tool_call_id=tool_call_id)
        blocked = mw.wrap_tool_call(request, MagicMock(side_effect=AssertionError("handler must not run when blocked")))
        assert blocked.status == "error"
        return ai, blocked

    @staticmethod
    def _captured(handler):
        return handler.call_args[0][0]

    def test_blocked_result_carries_write_block_marker(self):
        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        mw = self._middleware()
        _ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        assert blocked.additional_kwargs[WRITE_BLOCK_KEY] == {"path": self.PATH, "tool": "write_file"}

    def test_allowed_write_result_has_no_marker(self):
        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        mw = self._middleware()
        messages = [_read_marked_message(self.PATH, "v1")]
        request = _make_request("write_file", {"description": "d", "path": self.PATH, "content": "v2"}, messages)
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(request, handler)
        assert WRITE_BLOCK_KEY not in result.additional_kwargs

    def test_elides_blocked_write_file_content_in_model_request(self):
        mw = self._middleware()
        payload = "x" * 5000
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": payload})
        human = HumanMessage(content="go")
        request = self._model_request([human, ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        captured = self._captured(handler)
        assert captured is not request
        rewritten = captured.messages[1]
        assert rewritten is not ai
        args = rewritten.tool_calls[0]["args"]
        assert args["path"] == self.PATH
        assert args["description"] == "d"
        assert args["content"].startswith("[payload elided: 5000 chars")
        assert "read-before-write" in args["content"]
        assert payload not in args["content"]
        # Untouched neighbours are passed through by identity; the stored history is never rewritten.
        assert captured.messages[0] is human
        assert captured.messages[2] is blocked
        assert request.messages[1] is ai
        assert request.state["messages"][1] is ai
        assert ai.tool_calls[0]["args"]["content"] == payload

    def test_successful_write_payload_is_left_alone(self):
        mw = self._middleware()
        payload = "x" * 5000
        ai = AIMessage(content="", tool_calls=[{"name": "write_file", "id": "call-1", "args": {"description": "d", "path": self.PATH, "content": payload}}])
        ok = ToolMessage(content="OK", tool_call_id="call-1", name="write_file")
        request = self._model_request([HumanMessage(content="go"), ai, ok])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        assert self._captured(handler) is request
        assert ai.tool_calls[0]["args"]["content"] == payload

    def test_only_the_blocked_call_is_elided_when_ids_differ(self):
        mw = self._middleware()
        payload = "x" * 5000
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": payload}, tool_call_id="call-blocked")
        other = AIMessage(content="", tool_calls=[{"name": "write_file", "id": "call-ok", "args": {"description": "d", "path": "/mnt/user-data/outputs/new.md", "content": payload}}])
        ok = ToolMessage(content="OK", tool_call_id="call-ok", name="write_file")
        request = self._model_request([HumanMessage(content="go"), other, ok, ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        captured = self._captured(handler)
        assert captured.messages[1] is other
        assert captured.messages[3].tool_calls[0]["args"]["content"].startswith("[payload elided")

    def test_rewrites_raw_tool_calls_and_tool_use_blocks_consistently(self):
        import json

        mw = self._middleware()
        payload = "y" * 5000
        args = {"description": "d", "path": self.PATH, "content": payload}
        ai = AIMessage(
            content=[
                {"type": "text", "text": "writing"},
                {"type": "tool_use", "id": "call-1", "name": "write_file", "input": dict(args), "partial_json": json.dumps(args)},
            ],
            tool_calls=[{"name": "write_file", "id": "call-1", "args": dict(args)}],
            additional_kwargs={"tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps(args)}}]},
        )
        request = _make_request("write_file", dict(args), [HumanMessage(content="go"), ai])
        blocked = mw.wrap_tool_call(request, MagicMock())
        model_request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(model_request, handler)

        rewritten = self._captured(handler).messages[1]
        structured = rewritten.tool_calls[0]["args"]
        assert structured["content"].startswith("[payload elided")
        raw = json.loads(rewritten.additional_kwargs["tool_calls"][0]["function"]["arguments"])
        assert raw == structured
        assert rewritten.additional_kwargs["tool_calls"][0]["function"]["name"] == "write_file"
        block = rewritten.content[1]
        assert block["input"] == structured
        assert "partial_json" not in block
        assert rewritten.content[0] == {"type": "text", "text": "writing"}
        # Serialized payload must be gone from every surface the provider adapters read.
        assert payload not in json.dumps(rewritten.model_dump(), ensure_ascii=False)
        # Original objects are untouched.
        assert ai.content[1]["input"]["content"] == payload
        assert payload in ai.additional_kwargs["tool_calls"][0]["function"]["arguments"]

    def test_str_replace_elides_old_and_new_str(self):
        mw = self._middleware()
        old_str, new_str = "a" * 3000, "b" * 4000
        ai, blocked = self._blocked_turn(mw, "str_replace", {"description": "d", "path": self.PATH, "old_str": old_str, "new_str": new_str})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        args = self._captured(handler).messages[1].tool_calls[0]["args"]
        assert args["old_str"].startswith("[payload elided: 3000 chars")
        assert args["new_str"].startswith("[payload elided: 4000 chars")
        assert "str_replace" in args["new_str"]
        assert args["path"] == self.PATH

    @pytest.mark.parametrize(
        "placeholder_kind",
        ["read-before-write", "tool-output-budget"],
    )
    def test_placeholder_refused_str_replace_marks_block_without_reading_file(self, placeholder_kind):
        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY, ReadBeforeWriteMiddleware
        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
        from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE, WRITE_ELISION_PLACEHOLDER_TEMPLATE

        placeholder = READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=512, tool_name="str_replace") if placeholder_kind == "read-before-write" else WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=512)
        reader = MagicMock(side_effect=AssertionError("file must not be read"))
        mw = ReadBeforeWriteMiddleware(content_reader=reader, config=self._config())

        _ai, blocked = self._blocked_turn(mw, "str_replace", {"description": "d", "path": self.PATH, "old_str": "alpha", "new_str": placeholder})

        reader.assert_not_called()
        assert "str_replace new_str" in blocked.content
        assert "placeholder" in blocked.content
        assert blocked.additional_kwargs[WRITE_BLOCK_KEY] == {"path": self.PATH, "tool": "str_replace"}
        assert blocked.additional_kwargs[TOOL_META_KEY] == {
            "status": "error",
            "error_type": None,
            "recoverable_by_model": True,
            "recommended_next_action": "try_alternative",
            "source": "tool_return",
        }

    def test_placeholder_refused_str_replace_elides_oversized_old_str(self):
        from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware
        from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE

        reader = MagicMock(side_effect=AssertionError("file must not be read"))
        mw = ReadBeforeWriteMiddleware(content_reader=reader, config=self._config())
        old_str = "a" * 32000
        placeholder = READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=32000, tool_name="str_replace")
        ai, blocked = self._blocked_turn(mw, "str_replace", {"description": "d", "path": self.PATH, "old_str": old_str, "new_str": placeholder})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        reader.assert_not_called()
        args = self._captured(handler).messages[1].tool_calls[0]["args"]
        assert args["old_str"].startswith("[payload elided: 32000 chars")
        assert old_str not in args["old_str"]
        assert args["new_str"] == placeholder
        assert args["path"] == self.PATH
        # Stored history stays intact while the model-bound request carries the placeholder.
        assert request.messages[1] is ai
        assert request.state["messages"][1] is ai
        assert ai.tool_calls[0]["args"]["old_str"] == old_str

    @pytest.mark.asyncio
    @pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
    @pytest.mark.parametrize("placeholder_kind", ["read-before-write", "tool-output-budget"])
    @pytest.mark.parametrize("placeholder_edit_index", [1, 2], ids=["edit-1", "edit-2"])
    async def test_batched_placeholder_refused_str_replace_elides_oversized_old_str_in_graph(
        self,
        monkeypatch,
        asynchronous: bool,
        placeholder_kind: str,
        placeholder_edit_index: int,
    ):
        import asyncio
        from unittest.mock import AsyncMock

        from _agent_e2e_helpers import FakeToolCallingModel
        from pydantic import Field

        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY, ReadBeforeWriteMiddleware
        from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
        from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE, WRITE_ELISION_PLACEHOLDER_TEMPLATE
        from deerflow.sandbox import tools as tools_module
        from deerflow.sandbox.exceptions import SandboxCapacityExceededError

        class _RecordingToolCallingModel(FakeToolCallingModel):
            seen_messages: list[list[object]] = Field(default_factory=list)

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.seen_messages.append(list(messages))
                return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

        provider = MagicMock()
        provider.acquire.side_effect = SandboxCapacityExceededError()
        provider.acquire_async = AsyncMock(side_effect=SandboxCapacityExceededError())
        monkeypatch.setattr(tools_module, "get_sandbox_provider", lambda: provider)

        old_str = "a" * 32000
        placeholder = READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=32000, tool_name="str_replace") if placeholder_kind == "read-before-write" else WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=32000)
        if placeholder_edit_index == 1:
            edits = [{"old_str": old_str, "new_str": placeholder}]
        else:
            edits = [{"old_str": old_str, "new_str": "replacement"}, {"old_str": "beta", "new_str": placeholder}]

        model = _RecordingToolCallingModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "str_replace", "args": {"path": TEST_PATH, "edits": edits}, "id": "batch-placeholder"}],
                ),
                AIMessage(content="done"),
            ]
        )
        graph = edit_agent(model, ReadBeforeWriteMiddleware(config=self._config()))
        inputs = {"messages": [HumanMessage(content="Edit the file")]}
        context = {"thread_id": "batch-placeholder-test"}

        result = await graph.ainvoke(inputs, context=context) if asynchronous else await asyncio.to_thread(graph.invoke, inputs, context=context)

        provider.acquire.assert_not_called()
        provider.acquire_async.assert_not_called()

        blocked = next(m for m in result["messages"] if isinstance(m, ToolMessage))
        assert blocked.status == "error"
        assert f"str_replace edit {placeholder_edit_index} new_str" in blocked.content
        assert "placeholder" in blocked.content
        assert blocked.additional_kwargs[WRITE_BLOCK_KEY] == {"path": TEST_PATH, "tool": "str_replace"}
        assert blocked.additional_kwargs[TOOL_META_KEY] == {
            "status": "error",
            "error_type": None,
            "recoverable_by_model": True,
            "recommended_next_action": "try_alternative",
            "source": "tool_return",
        }

        assert len(model.seen_messages) == 2
        sent_ai = next(m for m in model.seen_messages[1] if isinstance(m, AIMessage) and m.tool_calls)
        sent_edits = sent_ai.tool_calls[0]["args"]["edits"]
        expected_elided = READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=32000, tool_name="str_replace")
        assert sent_edits[0]["old_str"] == expected_elided
        assert old_str not in sent_edits[0]["old_str"]
        assert sent_edits[placeholder_edit_index - 1]["new_str"] == placeholder

        # Stored history stays intact while the model-bound request carries the shortened placeholder.
        stored_ai = next(m for m in result["messages"] if isinstance(m, AIMessage) and m.tool_calls)
        stored_edits = stored_ai.tool_calls[0]["args"]["edits"]
        assert stored_edits[0]["old_str"] == old_str
        assert stored_edits[placeholder_edit_index - 1]["new_str"] == placeholder

    def test_payload_below_min_chars_stays_visible(self):
        mw = self._middleware()
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "short " * 20})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        assert self._captured(handler) is request

    def test_mixed_fields_only_elide_those_over_threshold(self):
        mw = self._middleware(elide_min_chars=1000)
        ai, blocked = self._blocked_turn(mw, "str_replace", {"description": "d", "path": self.PATH, "old_str": "tiny", "new_str": "n" * 1000})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        args = self._captured(handler).messages[1].tool_calls[0]["args"]
        assert args["old_str"] == "tiny"
        assert args["new_str"].startswith("[payload elided: 1000 chars")

    def test_min_chars_zero_elides_any_non_empty_payload(self):
        mw = self._middleware(elide_min_chars=0)
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "v2"})
        empty_ai, empty_blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": ""}, tool_call_id="call-2")
        request = self._model_request([HumanMessage(content="go"), ai, blocked, empty_ai, empty_blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        captured = self._captured(handler)
        assert captured.messages[1].tool_calls[0]["args"]["content"].startswith("[payload elided: 2 chars")
        assert captured.messages[3] is empty_ai

    def test_disabled_by_config_passes_request_through(self):
        mw = self._middleware(elide_blocked_payloads=False)
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "x" * 5000})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        assert self._captured(handler) is request

    def test_elision_is_deterministic_across_model_calls(self):
        mw = self._middleware()
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "x" * 5000})
        first, second = MagicMock(return_value=AIMessage(content="ok")), MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(self._model_request([HumanMessage(content="go"), ai, blocked]), first)
        mw.wrap_model_call(self._model_request([HumanMessage(content="go"), ai, blocked]), second)

        assert self._captured(first).messages[1].tool_calls == self._captured(second).messages[1].tool_calls

    def test_async_model_call_elides(self):
        import asyncio

        mw = self._middleware()
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "x" * 5000})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        seen = {}

        async def handler(model_request):
            seen["request"] = model_request
            return AIMessage(content="ok")

        asyncio.run(mw.awrap_model_call(request, handler))

        assert seen["request"] is not request
        assert seen["request"].messages[1].tool_calls[0]["args"]["content"].startswith("[payload elided")

    def test_release_policy_declares_config(self):
        mw = self._middleware(elide_min_chars=123)
        params = mw.release_policy_parameters()
        assert params["config"]["enabled"] is True
        assert params["config"]["elide_blocked_payloads"] is True
        assert params["config"]["elide_min_chars"] == 123
        assert params["unreadable_file_policy"] == "block"

    def test_malformed_unhashable_ids_do_not_break_elision(self):
        import json

        mw = self._middleware()
        payload = "z" * 5000
        args = {"description": "d", "path": self.PATH, "content": payload}
        ai, blocked = self._blocked_turn(mw, "write_file", args)
        # A provider payload with a list-typed id must be skipped, not raise from a membership probe.
        weird = AIMessage(
            content=[{"type": "tool_use", "id": ["not", "a", "string"], "name": "write_file", "input": dict(args)}],
            tool_calls=[{"name": "write_file", "id": "call-1", "args": dict(args)}],
            additional_kwargs={"tool_calls": [{"id": ["not", "a", "string"], "type": "function", "function": {"name": "write_file", "arguments": json.dumps(args)}}]},
        )
        request = self._model_request([HumanMessage(content="go"), weird, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        rewritten = self._captured(handler).messages[1]
        assert rewritten.tool_calls[0]["args"]["content"].startswith("[payload elided")
        assert rewritten.content[0]["input"]["content"] == payload
        assert payload in rewritten.additional_kwargs["tool_calls"][0]["function"]["arguments"]

    def test_responses_api_request_input_never_carries_the_blocked_payload(self):
        """End to end against the real OpenAI Responses input builder (reviewer probe on #5329)."""
        import json

        from langchain_openai.chat_models.base import _construct_responses_api_input

        mw = self._middleware()
        payload = "r" * 5000
        args = {"description": "d", "path": self.PATH, "content": payload}
        ai = AIMessage(
            content=[{"type": "function_call", "id": "fc_1", "call_id": "call-1", "name": "write_file", "arguments": json.dumps(args), "status": "completed"}],
            tool_calls=[{"name": "write_file", "id": "call-1", "args": dict(args)}],
            response_metadata={"output_version": "responses/v1"},
        )
        blocked = mw.wrap_tool_call(_make_request("write_file", dict(args), [HumanMessage(content="go"), ai]), MagicMock())
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        items = _construct_responses_api_input(self._captured(handler).messages[1:2])
        calls = [item for item in items if item.get("type") == "function_call"]
        assert len(calls) == 1
        assert calls[0]["id"] == "fc_1"
        assert json.loads(calls[0]["arguments"])["content"].startswith("[payload elided: 5000 chars")
        assert payload not in json.dumps(items, ensure_ascii=False)

    def _successful_write(self, tool_call_id, path="/mnt/user-data/outputs/other.md", payload="s" * 5000):
        ai = AIMessage(content="", tool_calls=[{"name": "write_file", "id": tool_call_id, "args": {"description": "d", "path": path, "content": payload}}])
        return ai, ToolMessage(content="OK", tool_call_id=tool_call_id, name="write_file")

    @pytest.mark.parametrize("success_first", [True, False], ids=["success-before-block", "block-before-success"])
    def test_reused_call_id_only_elides_the_blocked_occurrence(self, success_first):
        """Tool-call ids repeat across turns; pairing is per occurrence, not per id (review on #5329)."""
        import json

        from langchain_openai.chat_models.base import _convert_message_to_dict

        mw = self._middleware()
        ok_ai, ok_tool = self._successful_write("call-1")
        blocked_ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "b" * 5000}, tool_call_id="call-1")
        turns = [ok_ai, ok_tool, blocked_ai, blocked] if success_first else [blocked_ai, blocked, ok_ai, ok_tool]
        request = self._model_request([HumanMessage(content="go"), *turns])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        captured = self._captured(handler).messages
        ok_index, blocked_index = (1, 3) if success_first else (3, 1)
        assert captured[ok_index] is ok_ai
        assert captured[blocked_index].tool_calls[0]["args"]["content"].startswith("[payload elided: 5000 chars")
        ok_wire = json.loads(_convert_message_to_dict(captured[ok_index])["tool_calls"][0]["function"]["arguments"])
        blocked_wire = json.loads(_convert_message_to_dict(captured[blocked_index])["tool_calls"][0]["function"]["arguments"])
        assert ok_wire["content"] == "s" * 5000
        assert blocked_wire["content"].startswith("[payload elided")

    def test_chained_responses_request_replays_the_rewritten_history(self):
        """With use_previous_response_id the adapter must not chain past the elided call (review on #5329)."""
        import json

        from langchain_openai import ChatOpenAI

        mw = self._middleware()
        payload = "c" * 5000
        args = {"description": "d", "path": self.PATH, "content": payload}
        ai = AIMessage(
            content=[{"type": "function_call", "id": "fc_1", "call_id": "call-1", "name": "write_file", "arguments": json.dumps(args), "status": "completed"}],
            tool_calls=[{"name": "write_file", "id": "call-1", "args": dict(args)}],
            response_metadata={"id": "resp_blocked", "output_version": "responses/v1"},
        )
        blocked = mw.wrap_tool_call(_make_request("write_file", dict(args), [HumanMessage(content="go"), ai]), MagicMock())
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))
        model = ChatOpenAI(model="gpt-4.1", api_key="test-key", use_responses_api=True, use_previous_response_id=True)

        mw.wrap_model_call(request, handler)

        leaked = model._get_request_payload(request.messages)
        assert leaked["previous_response_id"] == "resp_blocked"
        sent = model._get_request_payload(self._captured(handler).messages)
        assert "previous_response_id" not in sent
        calls = [item for item in sent["input"] if item.get("type") == "function_call"]
        assert len(calls) == 1
        assert json.loads(calls[0]["arguments"])["content"].startswith("[payload elided: 5000 chars")
        assert payload not in json.dumps(sent, ensure_ascii=False)

    def test_unanswered_write_with_a_reused_id_is_not_labeled_blocked(self):
        """Review on #5374: an interrupted write must not inherit the blocked result of a later call that reused its id."""
        mw = self._middleware()
        draft = "d" * 5000
        interrupted = AIMessage(content="", tool_calls=[{"name": "write_file", "id": "reused", "args": {"description": "d", "path": "/mnt/user-data/outputs/other.md", "content": draft}}])
        blocked_ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "b" * 5000}, tool_call_id="reused")
        request = self._model_request([HumanMessage(content="go"), interrupted, blocked_ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        captured = self._captured(handler).messages
        assert captured[1] is interrupted
        assert captured[2].tool_calls[0]["args"]["content"].startswith("[payload elided: 5000 chars")

    def test_duplicate_ids_in_one_turn_are_never_rewritten(self):
        """Review on #5374: a successful sibling sharing the id of a blocked write must not be rewritten into it."""
        from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY

        mw = self._middleware()
        turn = AIMessage(
            content="",
            tool_calls=[
                {"name": "write_file", "id": "dup", "args": {"description": "d", "path": self.PATH, "content": "a" * 5000}},
                {"name": "write_file", "id": "dup", "args": {"description": "d", "path": "/mnt/user-data/outputs/other.md", "content": "b" * 5000}},
            ],
        )
        blocked = ToolMessage(content="Error: blocked", tool_call_id="dup", name="write_file", status="error", additional_kwargs={WRITE_BLOCK_KEY: {"path": self.PATH, "tool": "write_file"}})
        ok = ToolMessage(content="OK", tool_call_id="dup", name="write_file")
        request = self._model_request([HumanMessage(content="go"), turn, blocked, ok])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        assert self._captured(handler) is request

    def test_unhashable_sibling_id_does_not_crash_the_model_call(self):
        """Review on #5374 (round 3): a malformed sibling id next to a blocked call must be skipped, not hashed."""
        mw = self._middleware()
        ai, blocked = self._blocked_turn(mw, "write_file", {"description": "d", "path": self.PATH, "content": "x" * 5000})
        ai.tool_calls.append({"name": "bash", "id": ["not", "a", "string"], "args": {"command": "ls"}})
        request = self._model_request([HumanMessage(content="go"), ai, blocked])
        handler = MagicMock(return_value=AIMessage(content="ok"))

        mw.wrap_model_call(request, handler)

        rewritten = self._captured(handler).messages[1]
        assert rewritten.tool_calls[0]["args"]["content"].startswith("[payload elided: 5000 chars")
        assert rewritten.tool_calls[1] == ai.tool_calls[1]


def test_lock_scope_resolves_overwrite_wrapped_sandbox():
    """Fork-restored state wraps sandbox in Overwrite; lock scope must still resolve it."""
    from langgraph.types import Overwrite

    from deerflow.agents.middlewares.read_before_write_middleware import ReadBeforeWriteMiddleware

    req = ToolCallRequest(
        tool_call={"name": "write_file", "args": {}, "id": "tc-1"},
        tool=None,
        state={"sandbox": Overwrite({"sandbox_id": "sb-fork-lock"})},
        runtime=MagicMock(context={}),
    )
    assert ReadBeforeWriteMiddleware._lock_scope(req) == "sb-fork-lock"


@pytest.mark.parametrize(
    "tool,content,expected_desc",
    [
        ("write_file", "line1\nline2\nline3", "3 lines"),
        ("write_file", "line1\n", "1 line"),
        ("write_file", "line1", "1 line"),
        ("write_file", "", "0 lines"),
        ("str_replace", "line1\nline2\n", "2 lines"),
        # Exotic separators: \f and \u2028 are NOT line boundaries in LocalSandbox
        # (it ends lines only at \n), so count must match LocalSandbox.
        ("write_file", "x\fx\n", "1 line"),
        ("write_file", "x\u2028x\n", "1 line"),
    ],
)
def test_block_message_line_desc(tool, content, expected_desc):
    PATH = "/mnt/user-data/outputs/report.md"
    args = {"description": "d", "path": PATH, "content": "v2"} if tool == "write_file" else {"description": "d", "path": PATH, "old_str": "a", "new_str": "b"}
    mw = _middleware({PATH: content})
    result = mw.wrap_tool_call(_make_request(tool, args), MagicMock())
    assert result.status == "error"
    assert f"{PATH} already exists ({expected_desc}) and you have not read" in result.content


@pytest.mark.parametrize("line_count", [401, 403, 404, 500])
def test_gate_block_on_numeric_line_count_is_recoverable(line_count):
    """Files with 401/403/404/500 lines must not be misclassified as HTTP error codes."""
    from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY

    PATH = "/mnt/user-data/outputs/report.md"
    # Build a file with exactly `line_count` lines (no trailing newline).
    content = "\n" * (line_count - 1) + "x"
    mw = _middleware({PATH: content})
    result = mw.wrap_tool_call(
        _make_request("write_file", {"description": "d", "path": PATH, "content": "v2"}),
        MagicMock(),
    )
    assert result.status == "error"
    meta = (result.additional_kwargs or {}).get(TOOL_META_KEY)
    assert meta is not None, f"gate block on {line_count}-line file must carry deerflow_tool_meta"
    assert meta["recoverable_by_model"] is True, f"{line_count}-line file must not be classified as a fatal auth/server error"
    assert meta["recommended_next_action"] != "stop", f"{line_count}-line gate block must not tell the agent to stop"


class TestStampingGateBugFix:
    """In-band errors from read_file must not stamp a read mark (issue #6019)."""

    PATH = "/mnt/user-data/outputs/report.md"

    @pytest.mark.parametrize(
        "no_content_result",
        [
            pytest.param("READ_FILE_EMPTY_RANGE", id="empty_range"),
            pytest.param("READ_FILE_START_LINE_EXCEEDS", id="start_exceeds"),
            pytest.param("READ_FILE_INVALID_START_LINE", id="invalid_start"),
            pytest.param("READ_FILE_INVALID_END_LINE", id="invalid_end"),
        ],
    )
    def test_in_band_error_read_does_not_stamp_mark(self, no_content_result):
        from deerflow.agents.middlewares.read_before_write_middleware import READ_MARK_KEY
        from deerflow.sandbox import read_file_contract as c

        result_string = getattr(c, no_content_result)
        mw = _middleware({self.PATH: "a\nb\nc\n"})
        req = _make_request("read_file", {"description": "d", "path": self.PATH})
        res = mw.wrap_tool_call(
            req,
            lambda r: ToolMessage(content=result_string, tool_call_id="call-1", name="read_file"),
        )
        assert READ_MARK_KEY not in res.additional_kwargs, f"in-band error '{result_string}' must not stamp a read mark"

    def test_in_band_error_read_leaves_gate_closed(self):
        """A write after an in-band-error read must still be blocked."""
        from deerflow.agents.middlewares.read_before_write_middleware import READ_MARK_KEY
        from deerflow.sandbox.read_file_contract import READ_FILE_EMPTY_RANGE

        mw = _middleware({self.PATH: "a\nb\nc\n"})
        req = _make_request("read_file", {"description": "d", "path": self.PATH})
        read_res = mw.wrap_tool_call(
            req,
            lambda r: ToolMessage(content=READ_FILE_EMPTY_RANGE, tool_call_id="call-1", name="read_file"),
        )
        assert READ_MARK_KEY not in read_res.additional_kwargs
        write_req = _make_request(
            "write_file",
            {"description": "d", "path": self.PATH, "content": "x"},
            messages=[read_res],
        )
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="call-1", name="write_file"))
        result = mw.wrap_tool_call(write_req, handler)
        handler.assert_not_called()
        assert result.status == "error"

    @pytest.mark.parametrize(
        "content,line_range",
        [
            pytest.param("a\n\nb\n", {"start_line": 2, "end_line": 2}, id="both_bounds"),
            pytest.param("a\n\n", {"start_line": 2}, id="start_only"),
            pytest.param("\nb\n", {"end_line": 1}, id="end_only"),
            pytest.param("a\r\n\r\nb\r\n", {"start_line": 2, "end_line": 2}, id="crlf_both_bounds"),
            pytest.param("a\r\n\r\n", {"start_line": 2}, id="crlf_start_only"),
            pytest.param("\r\nb\r\n", {"end_line": 1}, id="crlf_end_only"),
        ],
    )
    def test_blank_line_range_stamps_full_hash_and_allows_write(self, tmp_path, monkeypatch, content, line_range):
        """Valid blank ranges satisfy the gate like other successful ranged reads."""
        from types import SimpleNamespace

        from deerflow.agents.middlewares.read_before_write_middleware import READ_MARK_KEY, ReadBeforeWriteMiddleware
        from deerflow.sandbox import tools as sandbox_tools
        from deerflow.sandbox.local.local_sandbox import LocalSandbox
        from deerflow.sandbox.read_file_contract import READ_FILE_EMPTY

        outputs = tmp_path / "outputs"
        outputs.mkdir()
        (outputs / "report.md").write_text(content, encoding="utf-8", newline="")
        runtime = SimpleNamespace(
            state={"sandbox": {"sandbox_id": "local:t-test"}, "thread_data": {"outputs_path": str(outputs)}},
            context={"thread_id": "t-test"},
        )
        monkeypatch.setattr(sandbox_tools, "ensure_sandbox_initialized", lambda runtime: LocalSandbox("t-test"))
        monkeypatch.setattr(sandbox_tools, "ensure_thread_directories_exist", lambda runtime: None)
        mw = ReadBeforeWriteMiddleware()
        read_req = ToolCallRequest(
            tool_call={"name": "read_file", "args": {"path": self.PATH, **line_range}, "id": "read-blank"},
            tool=None,
            state=runtime.state,
            runtime=runtime,
        )

        def read_handler(request):
            return ToolMessage(
                content=sandbox_tools.read_file_tool.func(runtime=request.runtime, **request.tool_call["args"]),
                tool_call_id=request.tool_call["id"],
                name="read_file",
            )

        read_res = mw.wrap_tool_call(read_req, read_handler)
        assert read_res.content == READ_FILE_EMPTY
        assert read_res.additional_kwargs[READ_MARK_KEY] == {"path": self.PATH, "hash": _sha(content)}

        write_req = ToolCallRequest(
            tool_call={"name": "write_file", "args": {"path": self.PATH, "content": "updated"}, "id": "write-after-blank"},
            tool=None,
            state={**runtime.state, "messages": [read_res]},
            runtime=runtime,
        )
        handler = MagicMock(return_value=ToolMessage(content="OK", tool_call_id="write-after-blank", name="write_file"))
        result = mw.wrap_tool_call(write_req, handler)
        handler.assert_called_once_with(write_req)
        assert result.status == "success"

    def test_empty_file_read_still_stamps_mark(self):
        """READ_FILE_EMPTY (genuine empty-file read) must still stamp a mark."""
        from deerflow.agents.middlewares.read_before_write_middleware import READ_MARK_KEY
        from deerflow.sandbox.read_file_contract import READ_FILE_EMPTY

        mw = _middleware({self.PATH: ""})
        req = _make_request("read_file", {"description": "d", "path": self.PATH})
        res = mw.wrap_tool_call(
            req,
            lambda r: ToolMessage(content=READ_FILE_EMPTY, tool_call_id="call-1", name="read_file"),
        )
        assert READ_MARK_KEY in res.additional_kwargs, "a full read of a genuinely empty file must stamp a read mark"
