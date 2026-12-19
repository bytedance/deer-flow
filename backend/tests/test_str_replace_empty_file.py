"""str_replace tool behaviour with an empty file or an empty ``old_str``.

An empty file used to short-circuit to ``"OK"`` regardless of ``old_str``,
so a real substring replacement silently "succeeded" without changing anything
and without telling the model the target was missing. The fix only returns
``"OK"`` on an empty file when ``old_str`` is itself empty (a no-op edit);
a non-empty ``old_str`` now reports the string was not found.

The mirror case is an empty ``old_str`` against a *non-empty* file. ``old_str
not in content`` cannot reject ``""`` because ``"" in content`` is always true,
so it reached ``str.replace("", new_str)``, which inserts at every character
boundary and rewrote the file while still returning ``"OK"``. An empty
``old_str`` is now a no-op whatever the file holds.

It also pins the two sides of the read-failure check: a local file whose
content starts with ``Error:`` stays editable because the local provider
returns plain text and raises on a failed read, while an unmarked remote
``Error:`` result from a provider that does not declare ``marks_read_failures``
is still refused instead of being written back.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from deerflow.constants import READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE, WRITE_ELISION_PLACEHOLDER_TEMPLATE
from deerflow.sandbox.local.local_sandbox import LocalSandbox
from deerflow.sandbox.tools import str_replace_tool, write_file_tool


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


def _str_replace(
    tmp_path,
    monkeypatch,
    *,
    old_str: str,
    new_str: str = "x",
    content: str = "",
    replace_all: bool = False,
) -> tuple[str, str]:
    runtime = _local_runtime(tmp_path)
    target = tmp_path / "outputs" / "empty.txt"
    target.write_text(content, encoding="utf-8")
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: LocalSandbox("t1"))
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    result = str_replace_tool.func(
        runtime=runtime,
        description="replace in empty file",
        path="/mnt/user-data/outputs/empty.txt",
        old_str=old_str,
        new_str=new_str,
        replace_all=replace_all,
    )
    return result, target.read_text(encoding="utf-8")


@pytest.mark.parametrize("operation", ["str_replace", "write_file"])
def test_in_place_encoding_error_preserves_original_file(tmp_path, monkeypatch, operation):
    runtime = _local_runtime(tmp_path)
    target = tmp_path / "outputs" / "report.md"
    original = b"precious line\r\n"
    target.write_bytes(original)
    path = "/mnt/user-data/outputs/report.md"
    monkeypatch.setattr("deerflow.sandbox.local.local_sandbox.sys", SimpleNamespace(platform="other"))
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: LocalSandbox("t1"))
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)

    if operation == "str_replace":
        result = str_replace_tool.func(runtime=runtime, path=path, old_str="precious", new_str="fixed\ud83d")
    else:
        monkeypatch.setenv("DEERFLOW_WRITE_FILE_MAX_BYTES", "0")
        result = write_file_tool.func(runtime=runtime, path=path, content="fixed\ud83d")

    assert "UnicodeEncodeError" in result
    assert target.read_bytes() == original


def test_empty_file_with_non_empty_old_str_reports_not_found(tmp_path, monkeypatch) -> None:
    result, _ = _str_replace(tmp_path, monkeypatch, old_str="something")
    assert result.startswith("Error: String to replace not found in file")
    assert "empty.txt" in result


def test_empty_file_with_empty_old_str_returns_ok(tmp_path, monkeypatch) -> None:
    # An empty old_str is a no-op edit and remains a benign "OK" on an empty file.
    result, _ = _str_replace(tmp_path, monkeypatch, old_str="")
    assert result == "OK"


def test_non_empty_file_with_empty_old_str_is_a_no_op(tmp_path, monkeypatch) -> None:
    # The same no-op contract has to hold once the file has content: str.replace("")
    # would otherwise insert new_str at every character boundary.
    source = "def main():\n    return 1\n"
    result, after = _str_replace(tmp_path, monkeypatch, old_str="", new_str="# header\n", content=source)
    assert result == "OK"
    assert after == source


def test_non_empty_file_with_empty_old_str_and_replace_all_is_a_no_op(tmp_path, monkeypatch) -> None:
    source = "def main():\n    return 1\n"
    result, after = _str_replace(tmp_path, monkeypatch, old_str="", new_str="X", content=source, replace_all=True)
    assert result == "OK"
    assert after == source


@pytest.mark.parametrize(
    "placeholder",
    [READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=512, tool_name="str_replace"), WRITE_ELISION_PLACEHOLDER_TEMPLATE.format(chars=512)],
    ids=["read-before-write", "tool-output-budget"],
)
def test_str_replace_can_remove_a_stored_placeholder(tmp_path, monkeypatch, placeholder: str) -> None:
    result, after = _str_replace(tmp_path, monkeypatch, old_str=placeholder, new_str="", content=f"before\n{placeholder}\nafter\n")

    assert result == "OK"
    assert after == "before\n\nafter\n"


def test_a_local_file_starting_with_Error_is_still_editable(tmp_path, monkeypatch) -> None:
    # The local provider raises on a failed read, so this prefix is real
    # content rather than a read-error string.
    source = "Error: disk usage is high\nsecond line\n"
    result, after = _str_replace(
        tmp_path,
        monkeypatch,
        old_str="disk usage is high",
        new_str="disk usage is normal",
        content=source,
    )

    assert result == "OK"
    assert after == "Error: disk usage is normal\nsecond line\n"


class _UnmarkedRemoteSandbox:
    """A duck-typed provider that still reports a failed read as a bare string."""

    def __init__(self) -> None:
        self.id = "custom-remote"
        self.error = "Error: cannot read /mnt/user-data/outputs/report.py: connection reset"
        self.writes: list[tuple[str, str]] = []

    def read_file(self, path: str) -> str:
        return self.error

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        self.writes.append((path, content))


def test_an_unmarked_remote_read_error_is_refused(monkeypatch) -> None:
    # An out-of-tree provider that does not set marks_read_failures keeps the
    # older guard: the error text comes back unchanged. old_str matches inside
    # the message on purpose, which is exactly the write-back this prevents.
    sandbox = _UnmarkedRemoteSandbox()
    runtime = SimpleNamespace(state={"sandbox": {"sandbox_id": "custom-remote"}}, context={"thread_id": "t1"})
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    result = str_replace_tool.func(
        runtime=runtime,
        description="replace in remote file",
        path="/mnt/user-data/outputs/report.py",
        old_str="report",
        new_str="summary",
    )

    assert result == sandbox.error
    assert sandbox.writes == []
