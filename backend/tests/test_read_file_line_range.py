"""read_file tool line-range handling for one-sided (single-bound) ranges.

Previously ``read_file`` only sliced when BOTH ``start_line`` and ``end_line``
were supplied; a lone ``start_line`` (or lone ``end_line``) was silently ignored
and the whole file was returned. These tests pin the one-sided range contract:
tail-from-start, head-to-end, rejection of non-positive line numbers, and clean
error strings for an inverted range or a start beyond EOF (instead of an
empty/garbage slice).
"""

import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import START, StateGraph
from langgraph.prebuilt import ToolNode

from deerflow.agents.thread_state import ThreadState
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox.local.local_sandbox import LocalSandbox
from deerflow.sandbox.read_failure import ReadFailureText
from deerflow.sandbox.read_file_contract import READ_FILE_EMPTY
from deerflow.sandbox.tools import read_file_tool

_FIVE_LINES = "line1\nline2\nline3\nline4\nline5"
type _AsyncReadFixture = tuple[Callable[..., Awaitable[ToolMessage]], SandboxConfig, LocalSandbox]


def _local_runtime(tmp_path: Path) -> SimpleNamespace:
    for sub in ("workspace", "uploads", "outputs"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    thread_data = {
        "workspace_path": str(tmp_path / "workspace"),
        "uploads_path": str(tmp_path / "uploads"),
        "outputs_path": str(tmp_path / "outputs"),
    }
    return SimpleNamespace(
        state={"sandbox": {"sandbox_id": "local:t1"}, "thread_data": thread_data},
        context={"thread_id": "t1"},
    )


def _remote_runtime(tmp_path: Path, monkeypatch, *, marks_read_failures: bool) -> SimpleNamespace:
    runtime = _local_runtime(tmp_path)
    runtime.state["sandbox"]["sandbox_id"] = "sb-remote"
    provider = SimpleNamespace(get=lambda _sandbox_id: SimpleNamespace(marks_read_failures=marks_read_failures))
    monkeypatch.setattr("deerflow.sandbox.tools.get_sandbox_provider", lambda: provider)
    return runtime


def _read(tmp_path, monkeypatch, **kwargs) -> str:
    runtime = _local_runtime(tmp_path)
    (tmp_path / "uploads" / "five.txt").write_text(_FIVE_LINES, encoding="utf-8", newline="\n")
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: LocalSandbox("t1"))
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    return read_file_tool.func(
        runtime=runtime,
        description="read a line range",
        path="/mnt/user-data/uploads/five.txt",
        **kwargs,
    )


def test_only_start_line_returns_tail_from_that_line(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, start_line=3)
    assert result == "line3\nline4\nline5"


def test_only_end_line_returns_head_up_to_that_line(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, end_line=2)
    assert result == "line1\nline2"


def test_start_line_zero_returns_clean_error(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, start_line=0)
    assert "start_line must be >= 1" in result
    assert "line1" not in result


def test_start_line_negative_returns_clean_error(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, start_line=-1)
    assert "start_line must be >= 1" in result
    assert "line5" not in result


def test_start_line_greater_than_end_line_returns_clean_error(tmp_path, monkeypatch) -> None:
    from deerflow.sandbox.read_file_contract import READ_FILE_EMPTY_RANGE

    result = _read(tmp_path, monkeypatch, start_line=4, end_line=2)
    assert result == READ_FILE_EMPTY_RANGE
    # No garbage slice content leaked into the error.
    assert "line4" not in result


def test_start_line_beyond_eof_returns_clean_error(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, start_line=99)
    assert "start_line exceeds file length" in result


def test_both_bounds_still_slice_inclusive_range(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, start_line=2, end_line=4)
    assert result == "line2\nline3\nline4"


def test_only_end_line_zero_returns_clean_error(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, end_line=0)
    assert "end_line must be >= 1" in result
    # No leaked line content in the error.
    assert "line1" not in result


def test_only_end_line_negative_returns_clean_error(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, end_line=-1)
    assert "end_line must be >= 1" in result
    assert "line4" not in result


def test_end_line_past_eof_clamps_to_last_line(tmp_path, monkeypatch) -> None:
    result = _read(tmp_path, monkeypatch, end_line=99)
    assert result == _FIVE_LINES


def test_contract_constants_parity_with_localsandbox() -> None:
    """count_file_lines must agree with LocalSandbox line numbering and all no-content
    strings must remain in READ_FILE_NO_CONTENT_RESULTS."""
    from deerflow.sandbox.read_file_contract import (
        READ_FILE_INVALID_RANGE,
        READ_FILE_NO_CONTENT_RESULTS,
        count_file_lines,
    )

    assert READ_FILE_INVALID_RANGE in READ_FILE_NO_CONTENT_RESULTS

    # Parity with LocalSandbox.read_file (Python text-mode, universal \n only):
    assert count_file_lines("") == 0
    assert count_file_lines("line1\n") == 1
    assert count_file_lines("line1\nline2\n") == 2
    assert count_file_lines("line1\nline2") == 2  # no trailing newline
    assert count_file_lines("page\fend\n") == 1  # \f not a line separator
    assert count_file_lines("x\u2028y\n") == 1  # \u2028 not a line separator


def _model_read(tmp_path, monkeypatch, content, *, directory="uploads", **kwargs):
    runtime = _local_runtime(tmp_path)
    runtime.tool_call_id = "read-1"
    (tmp_path / directory / "five.txt").write_bytes(content)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: LocalSandbox("t1"))
    return read_file_tool.func(runtime=runtime, path=f"/mnt/user-data/{directory}/five.txt", **kwargs)


@pytest.mark.parametrize("directory", ["uploads", "workspace"])
def test_short_model_range_labels_original_source_lines(tmp_path, monkeypatch, directory) -> None:
    result = _model_read(
        tmp_path,
        monkeypatch,
        "first\r\nsource\u2028note\r\n\r\n12 | literal payload\r\nlast\r\n".encode(),
        directory=directory,
        start_line=2,
        end_line=4,
    )
    assert result.content == ("Source lines (for exact edits, copy the text after the first ' | '):\n2 | source\u2028note\n3 | \n4 | 12 | literal payload")
    assert result.status == "success"
    assert result.additional_kwargs["deerflow_tool_meta"]["status"] == "success"


@pytest.mark.parametrize("start_line", [1, 2])
def test_model_start_only_range_labels_trailing_blank_line(tmp_path, monkeypatch, start_line) -> None:
    result = _model_read(tmp_path, monkeypatch, b"a\nb\n\n", start_line=start_line)

    assert result.content.split("\n")[1:] == ["1 | a", "2 | b", "3 | "][start_line - 1 :]


def test_model_full_read_keeps_original_display(tmp_path, monkeypatch) -> None:
    assert _model_read(tmp_path, monkeypatch, _FIVE_LINES.encode()).content == _FIVE_LINES


def test_model_range_with_over_forty_actual_lines_keeps_original_display(tmp_path, monkeypatch) -> None:
    content = "\n".join(f"line{number}" for number in range(1, 43))
    assert _model_read(tmp_path, monkeypatch, content.encode(), start_line=2).content == "\n".join(content.split("\n")[1:])


@pytest.mark.parametrize(
    ("source_end", "bounds", "first", "last"),
    [
        (111, {"start_line": 97}, 97, 111),
        (111, {"end_line": 25}, 1, 25),
        (5, {"start_line": 1, "end_line": 41}, 1, 5),
        (69, {"start_line": 30, "end_line": 150}, 30, 69),
    ],
    ids=["short-tail", "short-head", "eof-shortens-window", "forty-actual-lines"],
)
def test_short_model_range_uses_effective_start_and_actual_line_count(
    tmp_path,
    monkeypatch,
    source_end,
    bounds,
    first,
    last,
) -> None:
    content = "\n".join(f"line{number}" for number in range(1, source_end + 1))
    result = _model_read(tmp_path, monkeypatch, content.encode(), **bounds)
    rows = result.content.split("\n")[1:]
    assert rows == [f"{number} | line{number}" for number in range(first, last + 1)]


@pytest.mark.parametrize("limit", [85, 240])
def test_numbered_display_does_not_change_output_when_it_exceeds_budget(tmp_path, monkeypatch, limit) -> None:
    content = ("a" * 48 + "\n" + "b" * 48 + "\n" + "c" * 106).encode()
    monkeypatch.setattr(
        "deerflow.config.app_config.get_app_config",
        lambda: SimpleNamespace(sandbox=SimpleNamespace(read_file_output_max_chars=limit)),
    )
    model = _model_read(tmp_path, monkeypatch, content, start_line=1, end_line=3)
    raw = read_file_tool.func(
        runtime=_local_runtime(tmp_path),
        path="/mnt/user-data/uploads/five.txt",
        start_line=1,
        end_line=3,
    )
    assert model.content == raw
    assert len(model.content) <= limit


@pytest.mark.parametrize("content", ["Error: remote read unavailable", " (start_line exceeds file length) "])
def test_model_range_preserves_in_band_read_failure_text(tmp_path, monkeypatch, content) -> None:
    runtime = _remote_runtime(tmp_path, monkeypatch, marks_read_failures=False)
    runtime.tool_call_id = "read-1"
    monkeypatch.setattr("deerflow.sandbox.tools._read_file_from_sandbox", lambda *args, **kwargs: content)

    result = read_file_tool.func(runtime=runtime, path="/mnt/user-data/uploads/five.txt", start_line=2, end_line=4)

    assert result.content == content


def test_model_range_labels_genuine_error_prefixed_local_content(tmp_path, monkeypatch) -> None:
    """The local provider raises on a failed read, so an ``Error:``-prefixed
    string from it is genuine content and receives the `N | ` labels."""
    runtime = _local_runtime(tmp_path)
    runtime.tool_call_id = "read-1"
    monkeypatch.setattr("deerflow.sandbox.tools._read_file_from_sandbox", lambda *args, **kwargs: "Error: timeout\nretry after 60s")

    result = read_file_tool.func(runtime=runtime, path="/mnt/user-data/uploads/five.txt", start_line=1, end_line=2)

    assert result.content == ("Source lines (for exact edits, copy the text after the first ' | '):\n1 | Error: timeout\n2 | retry after 60s")


def test_model_range_labels_genuine_error_prefixed_content_on_a_marking_provider(tmp_path, monkeypatch) -> None:
    """A provider that marks failed reads returns genuine content starting with
    ``Error:`` as plain text, so the labeled range display applies to it."""
    runtime = _remote_runtime(tmp_path, monkeypatch, marks_read_failures=True)
    runtime.tool_call_id = "read-1"
    monkeypatch.setattr("deerflow.sandbox.tools._read_file_from_sandbox", lambda *args, **kwargs: "Error: timeout\nretry after 60s")

    result = read_file_tool.func(runtime=runtime, path="/mnt/user-data/uploads/five.txt", start_line=1, end_line=2)

    assert result.content == ("Source lines (for exact edits, copy the text after the first ' | '):\n1 | Error: timeout\n2 | retry after 60s")


@pytest.fixture
def async_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _AsyncReadFixture:
    runtime = _local_runtime(tmp_path)
    sandbox = LocalSandbox("local:t1")
    provider = SimpleNamespace(get=lambda _: sandbox, get_scoped=lambda *args, **kwargs: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.get_sandbox_provider", lambda: provider)
    config = SimpleNamespace(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"), authorization=None)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: config)
    graph = StateGraph(ThreadState).add_node("tools", ToolNode([read_file_tool])).add_edge(START, "tools").compile()

    async def read(*, filename: str = "source.txt", **bounds: int) -> ToolMessage:
        args = {"path": f"/mnt/user-data/uploads/{filename}", **bounds}
        call = AIMessage(content="", tool_calls=[{"name": "read_file", "args": args, "id": "read-page"}])
        result = await graph.ainvoke({**runtime.state, "messages": [call]}, {"configurable": {"thread_id": "t1"}})
        message = result["messages"][-1]
        assert isinstance(message, ToolMessage)
        return message

    return read, config.sandbox, sandbox


@pytest.mark.asyncio
@pytest.mark.parametrize(("column", "original_end"), [(1, 1), (98, 1), (1, 2)], ids=["from-start", "cross-digit-boundary", "bounded-range"])
async def test_async_read_follows_small_budget_column_hints(tmp_path: Path, async_read: _AsyncReadFixture, column: int, original_end: int) -> None:
    read, config, _ = async_read
    config.read_file_output_max_chars = 138
    line = "0123456789" * 100
    content = line + "\nafter\noutside range" if original_end == 2 else line
    (tmp_path / "uploads" / "source.txt").write_text(content, encoding="utf-8", newline="\n")

    bounds = {"start_line": 1, "end_line": original_end}
    if column > 1:
        bounds["start_column"] = column
    result = await read(**bounds)
    expected = line[column - 1 :]
    chunks = []
    resume_line = None
    # Each truncated page must return at least one character and the next call.
    for _ in expected:
        assert result.status == "success"
        assert len(result.content) <= config.read_file_output_max_chars
        if result.additional_kwargs["deerflow_tool_meta"]["status"] == "success":
            chunks.append(result.content)
            break
        body, separator, marker = result.content.rpartition("\n... [truncated:")
        assert separator, (column, result.content)
        continuation = re.search(r"start_line=(\d+), end_line=(\d+), start_column=(\d+)", marker)
        assert continuation is not None
        start, end, next_column = map(int, continuation.groups())
        if not chunks and original_end == 2:
            resume = re.search(r"start_line=(\d+) and any original end_line", marker)
            assert resume is not None
            resume_line = int(resume[1])
        assert start == end == 1
        assert next_column == column + len(body) > column
        chunks.append(body)
        column = next_column
        result = await read(start_line=start, end_line=end, start_column=column)
    assert "".join(chunks) == expected
    if original_end == 2:
        assert resume_line == 2
        assert (await read(start_line=resume_line, end_line=original_end)).content.endswith("\n2 | after")


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [50_000, 138], ids=["full-marker", "compact-marker"])
async def test_async_read_names_the_line_after_a_bounded_long_line(tmp_path: Path, async_read: _AsyncReadFixture, budget: int) -> None:
    read, config, _ = async_read
    config.read_file_output_max_chars = budget
    line = "y" * (budget + 10)
    (tmp_path / "uploads" / "source.txt").write_text(f"before\n{line}\nafter", encoding="utf-8", newline="\n")

    result = await read(start_line=2, end_line=2)

    assert result.status == "success"
    assert len(result.content) <= budget
    body, separator, marker = result.content.rpartition("\n... [truncated:")
    assert separator
    assert f"start_line=2, end_line=2, start_column={len(body) + 1}" in marker
    resume = re.search(r"beyond this range, use start_line=(\d+)", marker)
    assert resume is not None
    assert int(resume[1]) == 3
    assert "original end_line" not in marker

    remaining = await read(start_line=2, end_line=2, start_column=len(body) + 1)
    assert body + remaining.content == line
    assert (await read(start_line=int(resume[1]))).content.endswith("\n3 | after")


@pytest.mark.asyncio
async def test_async_read_suggests_smaller_line_ranges_at_120_chars(tmp_path: Path, async_read: _AsyncReadFixture) -> None:
    read, config, _ = async_read
    config.read_file_output_max_chars = 120
    lines = [f"line{number}" for number in range(30)]
    (tmp_path / "uploads" / "source.txt").write_text("\n".join(lines), encoding="utf-8")

    result = await read()

    assert len(result.content) <= config.read_file_output_max_chars
    assert "start_line/end_line" in result.content
    page = await read(start_line=1, end_line=2)
    assert page.content.split("\n")[1:] == ["1 | line0", "2 | line1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("with_crlf_lines", "original_bounds"),
    [(False, {}), (True, {}), (True, {"end_line": 3})],
    ids=["single-line-json", "crlf-middle-line", "bounded-crlf-middle-line"],
)
async def test_async_read_resumes_long_line_until_the_original_text_is_reassembled(tmp_path: Path, async_read: _AsyncReadFixture, with_crlf_lines: bool, original_bounds: dict[str, int]) -> None:
    read, config, _ = async_read
    line = json.dumps({"items": [f"{i:05d} 中文🙂" for i in range(25_000)], "unique_tail": "end-of-source"}, ensure_ascii=False)
    assert len(line) > 300_000
    prefix, suffix = ("before\r\n", "\r\nafter\r\n") if with_crlf_lines else ("", "")
    if original_bounds:
        suffix += "outside range\r\n"
    (tmp_path / "uploads" / "source.txt").write_bytes((prefix + line + suffix).encode())
    line_number = 2 if with_crlf_lines else 1
    result = await read(**original_bounds)
    column = 1
    chunks = []
    resume_line = None
    for page in range(10):
        assert result.status == "success"
        assert len(result.content) <= config.read_file_output_max_chars == 50_000
        body, separator, marker = result.content.rpartition("\n... [truncated:")
        if not separator:
            assert result.additional_kwargs["deerflow_tool_meta"]["status"] == "success"
            chunks.append(result.content)
            break
        assert result.additional_kwargs["deerflow_tool_meta"]["status"] == "partial_success"
        if page == 0 and with_crlf_lines:
            displayed_prefix = "before\n" if original_bounds else prefix
            assert body.startswith(displayed_prefix)
            body = body.removeprefix(displayed_prefix)
            resume = re.search(r"After finishing this line, continue with start_line=(\d+)", marker)
            assert resume is not None
            resume_line = int(resume[1])
        else:
            assert "After finishing this line" not in marker
        continuation = re.search(r"start_line=(\d+), end_line=(\d+), start_column=(\d+)", marker)
        assert continuation is not None
        start, end, next_column = map(int, continuation.groups())
        assert start == end == line_number
        assert next_column == column + len(body) > column
        chunks.append(body)
        column = next_column
        result = await read(start_line=start, end_line=end, start_column=column)
    else:
        pytest.fail("column pagination did not finish")

    assert len(chunks) >= 6
    assert "end-of-source" in chunks[-1]
    assert "".join(chunks) == line
    if with_crlf_lines:
        assert resume_line == 3
        assert (await read(start_line=resume_line, **original_bounds)).content.endswith("\n3 | after")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bounds", "error"),
    [
        ({"start_column": 1}, "explicit"),
        ({"start_line": 1, "start_column": 2}, "explicit"),
        ({"end_line": 1, "start_column": 2}, "explicit"),
        ({"start_line": 1, "end_line": 2, "start_column": 2}, "equal"),
        ({"start_line": 1, "end_line": 1, "start_column": 0}, "start_column must be >= 1"),
        ({"start_line": 1, "end_line": 1, "start_column": 4}, "start_column exceeds line length"),
        ({"start_line": 2, "end_line": 2, "start_column": 2}, "start_column exceeds line length"),
        ({"start_line": 4, "end_line": 4, "start_column": 2}, "start_line exceeds file length"),
    ],
)
async def test_async_read_reports_invalid_column_requests_as_errors(tmp_path: Path, async_read: _AsyncReadFixture, bounds: dict[str, int], error: str) -> None:
    read, _, _ = async_read
    (tmp_path / "uploads" / "source.txt").write_bytes("中🙂x\r\n\r\nz\r\n".encode())

    result = await read(**bounds)

    assert result.status == "error"
    assert result.additional_kwargs["deerflow_tool_meta"]["status"] == "error"
    assert error in result.content


@pytest.mark.asyncio
async def test_async_read_column_one_keeps_line_display_and_empty_result(tmp_path: Path, async_read: _AsyncReadFixture) -> None:
    read, config, _ = async_read
    (tmp_path / "uploads" / "source.txt").write_bytes("中🙂x\r\n\r\n".encode())
    config.read_file_output_max_chars = 0

    whole = await read(start_line=1, end_line=1)
    assert whole.content.endswith("\n1 | 中🙂x")
    assert (await read(start_line=1, end_line=1, start_column=1)).content == whole.content
    assert (await read(start_line=1, end_line=1, start_column=2)).content == "🙂x"
    assert (await read(start_line=1, end_line=1, start_column=3)).content == "x"
    assert (await read(start_line=2, end_line=2, start_column=1)).content == READ_FILE_EMPTY


@pytest.mark.asyncio
async def test_async_read_column_preserves_file_and_provider_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_read: _AsyncReadFixture) -> None:
    read, _, sandbox = async_read
    (tmp_path / "uploads" / "binary.txt").write_bytes(b"\xff")
    bounds = {"start_line": 1, "end_line": 1, "start_column": 2}

    missing = await read(**bounds)
    binary = await read(filename="binary.txt", **bounds)
    monkeypatch.setattr(sandbox, "read_file", lambda *args, **kwargs: ReadFailureText("Error: provider read failed"))
    failed = await read(**bounds)

    assert all(result.status == "error" for result in (missing, binary, failed))
    assert missing.additional_kwargs["deerflow_tool_meta"]["error_type"] == "not_found"
    assert "binary file" in binary.content
    assert failed.content == "Error: provider read failed"
