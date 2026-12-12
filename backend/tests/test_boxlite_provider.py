"""Unit tests for the BoxLite community provider.
These run in CI without BoxLite installed: they cover the lazy-import error path,
provider lifecycle, the path-safety guards, and the warm pool lifecycle — none of
which need a live box.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import types

import pytest
from pydantic import ValidationError

from deerflow.community.boxlite import box as box_module
from deerflow.community.boxlite.box import BoxliteBox
from deerflow.community.boxlite.provider import BoxliteProvider, _import_simplebox
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.trace_context import get_current_trace_id, request_trace_context

_LEGACY_COLLIDING_IDENTITIES = (
    ("user-9721", "thread-9721"),
    ("user-94361", "thread-94361"),
)

# ── Fake BoxLite SDK ──────────────────────────────────────────────────


class _FakeBox:
    """A fake SimpleBox that records lifecycle calls without starting real VMs."""

    def __init__(self, *, image=None, name=None, memory_mib=None, cpus=None, **kwargs):
        self.id = name or "auto-gen-id"
        self.name = name
        self._image = image
        self._started = False
        self._stopped = False
        self._exec_history: list[tuple] = []

    async def start(self):
        self._started = True

    async def exec(self, *argv, env=None, timeout=None):
        self._exec_history.append((argv, env, timeout))
        _FakeResult = type("_FakeResult", (), {"stdout": "", "stderr": "", "exit_code": 0})
        # Health check: box.execute_command("echo ok") → exec("sh", "-lc", "echo ok")
        if len(argv) >= 3 and argv[0] == "sh" and argv[1] == "-lc" and argv[2] == "echo ok":
            return type("_FakeResult", (), {"stdout": "ok\n", "stderr": "", "exit_code": 0})()
        if len(argv) >= 3 and argv[0] == "sh" and argv[1] == "-lc" and "__DF_SEARCH_STATUS__:" in argv[2]:
            # A search that ran and found nothing (see sandbox/remote_search.py).
            return type("_FakeResult", (), {"stdout": "\n__DF_SEARCH_STATUS__:1\n", "stderr": "", "exit_code": 0})()
        return _FakeResult()

    async def stop(self):
        self._stopped = True


def _fake_run(coro, *, timeout=None):
    """Sync runner that executes coroutines on a temporary event loop (no daemon thread)."""
    return asyncio.run(coro)


# ── Config stub ───────────────────────────────────────────────────────


def _stub_config(sandbox_attrs=None):
    """Stub get_app_config to return a config with given sandbox attrs."""
    attrs = sandbox_attrs or {}
    stub = types.SimpleNamespace(sandbox=types.SimpleNamespace(**attrs))
    return stub


def _no_boxlite(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import boxlite`` raise, regardless of whether it is installed."""
    monkeypatch.setitem(sys.modules, "boxlite", None)


@pytest.fixture(autouse=True)
def _no_existing_boxlite_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep provider startup reconciliation isolated from the real SDK state."""

    class _EmptyRuntime:
        async def list_info(self):
            return []

    class _EmptyBoxlite:
        @staticmethod
        def default():
            return _EmptyRuntime()

    monkeypatch.setattr("deerflow.community.boxlite.provider._import_boxlite_runtime", lambda: _EmptyBoxlite)


def test_import_simplebox_missing_raises_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_boxlite(monkeypatch)
    with pytest.raises(ImportError, match=r"deerflow-harness\[boxlite\]"):
        _import_simplebox()


def test_acquire_without_boxlite_raises_and_shuts_down_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stub config so the provider constructs without a config.yaml on disk.
    stub = types.SimpleNamespace(sandbox=types.SimpleNamespace())
    monkeypatch.setattr("deerflow.community.boxlite.provider.get_app_config", lambda: stub)
    _no_boxlite(monkeypatch)

    provider = BoxliteProvider()
    try:
        with pytest.raises(ImportError, match=r"deerflow-harness\[boxlite\]"):
            provider.acquire("thread-1", user_id="u")
    finally:
        provider.shutdown()  # must not raise even though no box was ever created
    # Idempotent shutdown.
    provider.shutdown()


def test_guard_traversal() -> None:
    assert BoxliteBox._guard_traversal("/mnt/user-data/workspace/a.txt") == "/mnt/user-data/workspace/a.txt"
    assert BoxliteBox._guard_traversal("relative/ok.txt") == "relative/ok.txt"
    with pytest.raises(PermissionError):
        BoxliteBox._guard_traversal("/mnt/user-data/../etc/passwd")
    with pytest.raises(ValueError):
        BoxliteBox._guard_traversal("")


def test_download_file_guards_reject_before_touching_box() -> None:
    # ``run`` must never be called: both guards raise before any exec.
    def _fail_run(_coro: object) -> None:
        raise AssertionError("download_file must reject the path before running a command")

    box = BoxliteBox("box-id", box=object(), run=_fail_run)
    with pytest.raises(PermissionError):
        box.download_file("/etc/passwd")  # outside the /mnt/user-data prefix
    with pytest.raises(PermissionError):
        box.download_file("/mnt/user-data/../etc/passwd")  # traversal


def test_execute_command_rejects_invalid_env_key() -> None:
    def _fail_run(_coro: object) -> None:
        raise AssertionError("execute_command must reject a bad env key before running")

    box = BoxliteBox("box-id", box=object(), run=_fail_run)
    with pytest.raises(ValueError, match=r"POSIX"):
        box.execute_command("echo hi", env={"BAD KEY": "x"})


def test_execute_command_forwards_timeout_to_sdk_and_loop_runner() -> None:
    """Command timeout must bound both BoxLite exec and the loop bridge future."""
    run_timeouts: list[float | None] = []

    def _recording_run(coro, *, timeout=None):
        run_timeouts.append(timeout)
        return asyncio.run(coro)

    fake = _FakeBox(name="box-id")
    box = BoxliteBox("box-id", box=fake, run=_recording_run)

    output = box.execute_command("echo ok", timeout=5)

    assert "ok" in output
    assert fake._exec_history[-1] == (("sh", "-lc", "echo ok"), None, 5)
    assert run_timeouts == [5]


def test_execute_command_appends_exit_marker_when_failure_has_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """LocalSandbox parity: a nonzero exit survives in the output text even
    when the command produced output (acceptance-checklist evidence)."""
    box = BoxliteBox("box-id", box=object(), run=_fake_run)
    monkeypatch.setattr(
        box,
        "_exec",
        lambda *argv, **kwargs: types.SimpleNamespace(exit_code=1, stdout="5 passed, 1 error\n", stderr=""),
    )

    assert box.execute_command("make test") == "5 passed, 1 error\n\nExit Code: 1"


def test_execute_command_bridge_timeout_appends_exit_marker() -> None:
    """The real loop-bridge deadline produces exit code 124 (#6847)."""
    from deerflow.community.boxlite.provider import _EventLoopThread

    started, cancelled = threading.Event(), threading.Event()
    terminal_failures = []

    class SlowBox:
        async def exec(self, *argv, env=None, timeout=None):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    loop_thread = _EventLoopThread()
    box = BoxliteBox("box-id", box=SlowBox(), run=loop_thread.run, on_terminal_failure=lambda *args: terminal_failures.append(args))
    try:
        assert box.execute_command("sleep 9999", timeout=0.05) == "Error: command timed out\nExit Code: 124"
        assert started.wait(1)
        assert cancelled.wait(1), "bridge timeout must cancel its submitted coroutine"
        assert terminal_failures == []
    finally:
        loop_thread.close()


@pytest.mark.parametrize("error_message", [None, "execution timed out"])
def test_execute_command_preserves_sdk_wait_failure_exit_code(error_message: str | None) -> None:
    """SDK-returned failure results are distinct from bridge TimeoutError."""

    class FailedBox:
        async def exec(self, *argv, env=None, timeout=None):
            return types.SimpleNamespace(exit_code=-1, stdout="partial output", stderr="", error_message=error_message)

    box = BoxliteBox("box-id", box=FailedBox(), run=_fake_run)
    assert box.execute_command("sleep 9999", timeout=5) == "partial output\nExit Code: -1"


def _read_kind(argv: tuple[str, ...]) -> str:
    """Name the shell step read_file ran: the base64 read, the plain read, or the probe."""
    assert argv[:2] == ("sh", "-lc"), argv
    script = argv[2]
    if script.startswith("test -e "):
        return "probe"
    assert "__DF_READ_STATUS__" in script and "head -c " in script, script
    return "base64" if script.endswith("| base64") else "plain"


def _read_result(payload: bytes | str, *, status: str = "0", stderr: str = "", encode: bool = True) -> types.SimpleNamespace:
    """Reply as the bounded read script does: payload, then the read status."""
    if encode:
        raw = (payload if isinstance(payload, bytes) else payload.encode("utf-8")) + f"\n__DF_READ_STATUS__:{status}\n".encode("ascii")
        return types.SimpleNamespace(exit_code=0, stdout=base64.b64encode(raw).decode("ascii"), stderr=stderr)
    text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
    return types.SimpleNamespace(exit_code=0, stdout=f"{text}\n__DF_READ_STATUS__:{status}\n", stderr=stderr)


_BASE64_MISSING = types.SimpleNamespace(exit_code=127, stdout="", stderr="sh: base64: not found")


def test_read_file_supports_optional_line_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        # The adapter reads bytes through base64: SimpleBox.exec would
        # otherwise decode stdout with errors="replace".
        return _read_result(b"line 1\nline 2\nline 3\nline 4\nline 5")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    assert box.read_file("/mnt/user-data/workspace/range.txt") == "line 1\nline 2\nline 3\nline 4\nline 5"
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=2, end_line=4) == "line 2\nline 3\nline 4"
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=4) == "line 4\nline 5"
    assert box.read_file("/mnt/user-data/workspace/range.txt", end_line=2) == "line 1\nline 2"
    # A start past EOF comes back empty rather than raising, and a negative
    # start reads from the first line instead of wrapping around.
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=99) == ""
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=-1) == "line 1\nline 2\nline 3\nline 4\nline 5"
    assert box.read_file("/mnt/user-data/workspace/range.txt", end_line=-1) == ""
    assert all(_read_kind(call) == "base64" and "/mnt/user-data/workspace/range.txt" in call[2] for call in calls)


def test_read_file_raises_on_non_utf8_bytes() -> None:
    # Drive the adapter through the fake SimpleBox.exec boundary: the SDK
    # decodes exec stdout with errors="replace", so the adapter must request
    # base64 and decode the recovered bytes strictly.
    payload = "省份,城市\n".encode("gbk")

    class _Base64Box(_FakeBox):
        async def exec(self, *argv, env=None, timeout=None):
            assert _read_kind(argv) == "base64" and "/mnt/user-data/workspace/gbk.csv" in argv[2]
            assert timeout == box_module._READ_TIMEOUT_SECONDS
            return _read_result(payload)

    box = BoxliteBox("box-id", box=_Base64Box(name="box-id"), run=_fake_run)

    with pytest.raises(UnicodeDecodeError):
        box.read_file("/mnt/user-data/workspace/gbk.csv")


def test_str_replace_edits_a_file_that_starts_with_the_error_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    # read_file raises on a failed read, so text beginning with "Error:" is
    # file content. The provider declares marks_read_failures, which tells
    # str_replace to edit it instead of refusing the result as a failed read.
    from deerflow.sandbox.tools import str_replace_tool

    source = "Error: timeout\nretry after 30s\n"
    written: list[str] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)
    monkeypatch.setattr(box, "read_file", lambda path: source)
    monkeypatch.setattr(box, "write_file", lambda path, content, append=False: written.append(content))
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: box)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)
    runtime = types.SimpleNamespace(state={"sandbox": {"sandbox_id": "box-id"}}, context={"thread_id": "t1"})

    result = str_replace_tool.func(
        runtime=runtime,
        description="replace in a log",
        path="/mnt/user-data/outputs/log.txt",
        old_str="30s",
        new_str="60s",
    )

    assert result == "OK"
    assert written == ["Error: timeout\nretry after 60s\n"]


def test_read_file_falls_back_to_cat_when_base64_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/a.csv"
    text = "省份,城市\n广东,深圳\n"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        if _read_kind(argv) == "base64":
            return _BASE64_MISSING
        assert _read_kind(argv) == "plain" and path in argv[2]
        return _read_result(text, encode=False)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    assert box.read_file(path) == text
    assert box.read_file(path, start_line=2, end_line=2) == "广东,深圳"
    assert [_read_kind(call) for call in calls[:2]] == ["base64", "plain"]


def test_read_file_cat_fallback_rejects_non_utf8_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/gbk.csv"
    # SimpleBox.exec decodes with errors="replace"; the fallback sees U+FFFD.
    lossy = "省份,城市\n".encode("gbk").decode("utf-8", errors="replace")
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        if _read_kind(argv) == "base64":
            return _BASE64_MISSING
        return _read_result(lossy, encode=False)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(UnicodeDecodeError):
        box.read_file(path)


def test_read_file_cat_fallback_missing_file_raises_file_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/missing.csv"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        kind = _read_kind(argv)
        if kind == "base64":
            return _BASE64_MISSING
        if kind == "plain":
            return _read_result("", status="1", stderr=f"head: {path}: No such file or directory", encode=False)
        return types.SimpleNamespace(exit_code=1, stdout="", stderr="")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(FileNotFoundError):
        box.read_file(path)
    assert [_read_kind(call) for call in calls] == ["base64", "plain", "probe"]


def test_read_file_falls_back_when_the_base64_read_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/a.csv"
    text = "hello 你好\n"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        if _read_kind(argv) == "base64":
            # An exec failure reported as an errno, not a "not found" string.
            raise FileNotFoundError("[Errno 2] No such file or directory: 'base64'")
        return _read_result(text, encode=False)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    assert box.read_file(path) == text
    assert [_read_kind(call) for call in calls] == ["base64", "plain"]


def test_read_file_reads_utf8_when_exec_reports_execvp_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/a.csv"
    text = "hello 你好\n"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        if _read_kind(argv) == "base64":
            # execvp's diagnostic names no command at all.
            return types.SimpleNamespace(exit_code=1, stdout="", stderr="failed to execvp: No such file or directory")
        return _read_result(text, encode=False)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    assert box.read_file(path) == text
    assert [_read_kind(call) for call in calls] == ["base64", "plain"]


def test_read_file_missing_file_classifies_from_the_read_status(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/missing.csv"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        if _read_kind(argv) == "base64":
            return _read_result(b"", status="1", stderr=f"head: {path}: No such file or directory")
        return types.SimpleNamespace(exit_code=1, stdout="", stderr="")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(FileNotFoundError):
        box.read_file(path)
    assert [_read_kind(call) for call in calls] == ["base64", "probe"]


def test_read_file_missing_path_containing_permission_denied_is_creatable(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/Permission denied.log"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        if _read_kind(argv) == "base64":
            return _read_result(b"", status="1", stderr=f"head: '{path}': No such file or directory")
        return types.SimpleNamespace(exit_code=1, stdout="", stderr="")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(FileNotFoundError):
        box.read_file(path)
    assert [_read_kind(call) for call in calls] == ["base64", "probe"]


def test_read_file_real_permission_denied_with_path_phrase_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/Permission denied.log"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        assert _read_kind(argv) == "base64", "real permission errors need no probe"
        return _read_result(b"", status="1", stderr=f"head: '{path}': Permission denied")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(PermissionError):
        box.read_file(path)
    assert [_read_kind(call) for call in calls] == ["base64"]


def test_read_file_ambiguous_missing_error_probes_existing_file(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/exists.csv"
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        if _read_kind(argv) != "probe":
            # execvp's missing command also says "No such file or directory".
            return types.SimpleNamespace(exit_code=1, stdout="", stderr="failed to execvp: No such file or directory")
        return types.SimpleNamespace(exit_code=0, stdout="", stderr="")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(OSError) as exc_info:
        box.read_file(path)
    assert not isinstance(exc_info.value, FileNotFoundError)
    assert exc_info.value.errno == errno.EIO


def test_read_file_ambiguous_missing_error_probes_absent_file(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/missing.csv"
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        if _read_kind(argv) != "probe":
            return types.SimpleNamespace(exit_code=1, stdout="", stderr="failed to execvp: No such file or directory")
        return types.SimpleNamespace(exit_code=1, stdout="", stderr="")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(FileNotFoundError):
        box.read_file(path)


def test_read_file_maps_permission_denied_to_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/locked.csv"
    calls: list[tuple[str, ...]] = []
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        calls.append(argv)
        assert _read_kind(argv) == "base64", "permission errors need no probe"
        return _read_result(b"", status="1", stderr=f"head: {path}: Permission denied")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(PermissionError):
        box.read_file(path)
    assert [_read_kind(call) for call in calls] == ["base64"]


def test_read_file_decodes_wrapped_base64_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/mnt/user-data/workspace/lines.txt"
    payload = b"line 1\nline 2\n" * 40
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        assert _read_kind(argv) == "base64"
        wrapped = base64.encodebytes(payload + b"\n__DF_READ_STATUS__:0\n").decode("ascii")
        return types.SimpleNamespace(exit_code=0, stdout=wrapped, stderr="")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    assert box.read_file(path) == payload.decode("utf-8")


@pytest.mark.parametrize("encode", [True, False], ids=["base64", "plain"])
def test_read_file_refuses_a_file_past_the_cap(monkeypatch: pytest.MonkeyPatch, encode: bool) -> None:
    # The read asks for one byte past the cap; getting it back means the file
    # is larger, and only a raised error makes the write gate block an edit.
    monkeypatch.setattr(box_module, "_MAX_READ_FILE_SIZE", 8)
    box = BoxliteBox("box-id", box=object(), run=_fake_run)
    scripts: list[str] = []

    def _fake_exec(*argv: str, **_kwargs):
        scripts.append(argv[2])
        if _read_kind(argv) == "base64" and not encode:
            return _BASE64_MISSING
        return _read_result(b"x" * 9, encode=encode)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(OSError, match="read part of it with bash") as excinfo:
        box.read_file("/mnt/user-data/workspace/big.log")
    assert excinfo.value.errno == errno.EFBIG
    assert all("head -c 9 -- " in script for script in scripts)


@pytest.mark.parametrize("encode", [True, False], ids=["base64", "plain"])
def test_read_file_refuses_a_file_the_box_reports_past_the_cap(monkeypatch: pytest.MonkeyPatch, encode: bool) -> None:
    # The size check in the box refuses the file before any payload is sent.
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        if _read_kind(argv) == "base64" and not encode:
            return _BASE64_MISSING
        assert _read_kind(argv) != "probe"
        return _read_result(b"", status="too-large", encode=encode)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(OSError, match="read part of it with bash") as excinfo:
        box.read_file("/mnt/user-data/workspace/sparse.log")
    assert excinfo.value.errno == errno.EFBIG


def test_bounded_read_script_keeps_a_relative_path_an_operand_of_find() -> None:
    # find takes no "--", so "-delete" would run as an action on the cwd.
    script = box_module._bounded_read_script("-delete", 8, encode=False)

    assert "find -H ./-delete -prune -size +8c" in script
    assert "head -c 9 -- -delete" in script


def test_read_file_plain_fallback_reports_a_cut_multibyte_character_as_oversized(monkeypatch: pytest.MonkeyPatch) -> None:
    # The cap can cut a multibyte character, which SimpleBox decodes to U+FFFD;
    # the size decides first so a large UTF-8 file is not reported as binary.
    monkeypatch.setattr(box_module, "_MAX_READ_FILE_SIZE", 8)
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        if _read_kind(argv) == "base64":
            return _BASE64_MISSING
        return _read_result(b"abcdefg" + "你".encode()[:2], encode=False)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(OSError) as excinfo:
        box.read_file("/mnt/user-data/workspace/big.txt")
    assert excinfo.value.errno == errno.EFBIG


@pytest.mark.parametrize("encode", [True, False], ids=["base64", "plain"])
def test_read_file_refuses_a_special_file(monkeypatch: pytest.MonkeyPatch, encode: bool) -> None:
    box = BoxliteBox("box-id", box=object(), run=_fake_run)

    def _fake_exec(*argv: str, **_kwargs):
        if _read_kind(argv) == "base64" and not encode:
            return _BASE64_MISSING
        assert _read_kind(argv) != "probe", "a special file needs no probe"
        return _read_result(b"", status="not-regular", encode=encode)

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(OSError, match="Not a regular file") as excinfo:
        box.read_file("/mnt/user-data/workspace/pipe")
    assert excinfo.value.errno == errno.EINVAL


def test_read_file_times_out_without_a_second_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # The loop bridge raises TimeoutError at the deadline. The plain fallback
    # would wait a second deadline on the same file, so the timeout ends the read.
    box = BoxliteBox("box-id", box=object(), run=_fake_run)
    timeouts: list[float | None] = []

    def _fake_exec(*argv: str, env=None, timeout=None):
        timeouts.append(timeout)
        raise TimeoutError()

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(TimeoutError) as excinfo:
        box.read_file("/mnt/user-data/workspace/pipe")
    assert excinfo.value.errno == errno.ETIMEDOUT
    assert timeouts == [box_module._READ_TIMEOUT_SECONDS]


def test_download_file_refuses_a_file_the_box_reports_past_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    box = BoxliteBox("box-id", box=object(), run=_fake_run)
    monkeypatch.setattr(box, "_exec", lambda *argv, **_kwargs: _read_result(b"", status="too-large"))

    with pytest.raises(OSError, match="maximum download size of 16 bytes") as excinfo:
        box.download_file("/mnt/user-data/outputs/sparse.bin", max_bytes=16)
    assert excinfo.value.errno == errno.EFBIG


def test_download_file_bounds_the_read_time_and_refuses_a_special_file(monkeypatch: pytest.MonkeyPatch) -> None:
    box = BoxliteBox("box-id", box=object(), run=_fake_run)
    timeouts: list[float | None] = []

    def _fake_exec(*argv: str, env=None, timeout=None):
        timeouts.append(timeout)
        assert _read_kind(argv) == "base64"
        return _read_result(b"", status="not-regular")

    monkeypatch.setattr(box, "_exec", _fake_exec)

    with pytest.raises(OSError, match="Not a regular file") as excinfo:
        box.download_file("/mnt/user-data/outputs/pipe")
    assert excinfo.value.errno == errno.EINVAL
    assert timeouts == [box_module._READ_TIMEOUT_SECONDS]


def test_grep_always_prints_filename_for_single_file_paths() -> None:
    fake = _FakeBox(name="box-id")
    box = BoxliteBox("box-id", box=fake, run=_fake_run)

    box.grep("/mnt/user-data/uploads/report.md", "needle")

    grep_commands = [argv[0][2] for argv in fake._exec_history if argv[0][:2] == ("sh", "-lc") and "grep -r " in argv[0][2]]
    assert grep_commands
    assert "-H" in grep_commands[-1].split()


def test_execute_command_invalidates_box_on_terminal_transport_error() -> None:
    invalidated: list[tuple[str, str]] = []

    def _failing_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("vsock disconnected")

    box = BoxliteBox(
        "box-id",
        box=_FakeBox(name="box-id"),
        run=_failing_run,
        on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)),
    )

    output = box.execute_command("echo hi")

    assert output == "Error: vsock disconnected"
    assert invalidated == [("box-id", "vsock disconnected")]


def test_execute_command_does_not_invalidate_on_regular_command_error() -> None:
    invalidated: list[tuple[str, str]] = []

    def _failing_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("user command failed")

    box = BoxliteBox(
        "box-id",
        box=_FakeBox(name="box-id"),
        run=_failing_run,
        on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)),
    )

    output = box.execute_command("echo hi")

    assert output == "Error: user command failed"
    assert invalidated == []


def test_execute_command_does_not_invalidate_on_retryable_transport_message() -> None:
    invalidated: list[tuple[str, str]] = []

    def _failing_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("transport not ready, retry later")

    box = BoxliteBox(
        "box-id",
        box=_FakeBox(name="box-id"),
        run=_failing_run,
        on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)),
    )

    output = box.execute_command("echo hi")

    assert output == "Error: transport not ready, retry later"
    assert invalidated == []


def test_execute_command_uses_overridable_terminal_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidated: list[tuple[str, str]] = []
    monkeypatch.setattr(BoxliteBox, "TERMINAL_ERROR_MARKERS", ("custom terminal marker",))
    monkeypatch.setattr(BoxliteBox, "RETRYABLE_ERROR_MARKERS", ())

    def _failing_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("custom terminal marker")

    box = BoxliteBox(
        "box-id",
        box=_FakeBox(name="box-id"),
        run=_failing_run,
        on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)),
    )

    output = box.execute_command("echo hi")

    assert output == "Error: custom terminal marker"
    assert invalidated == [("box-id", "custom terminal marker")]


def test_execute_command_closed_box_returns_without_error_log(caplog) -> None:
    box = BoxliteBox("box-id", box=_FakeBox(name="box-id"), run=_fake_run)
    box.close()

    with caplog.at_level(logging.ERROR, logger="deerflow.community.boxlite.box"):
        output = box.execute_command("echo hi")

    assert output == "Error: sandbox has been closed"
    assert "Failed to execute command in BoxLite box" not in caplog.text


def test_sandbox_id_deterministic(monkeypatch):
    """_sandbox_id produces the same id for the same inputs."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    provider = BoxliteProvider()
    id1 = provider._sandbox_id("thread-1", "user-a")
    id2 = provider._sandbox_id("thread-1", "user-a")
    assert id1 == id2
    assert len(id1) == 16


def test_sandbox_id_different_users(monkeypatch):
    """Different users produce different ids for the same thread."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    provider = BoxliteProvider()
    id_a = provider._sandbox_id("thread-1", "user-a")
    id_b = provider._sandbox_id("thread-1", "user-b")
    assert id_a != id_b


def test_sandbox_id_different_threads(monkeypatch):
    """Different threads produce different ids for the same user."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    provider = BoxliteProvider()
    id_a = provider._sandbox_id("thread-1", "user-a")
    id_b = provider._sandbox_id("thread-2", "user-a")
    assert id_a != id_b


def test_idle_timeout_zero_is_preserved_and_disables_reaper(monkeypatch):
    """idle_timeout=0 is a valid config value and disables the reaper thread."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"idle_timeout": 0}),
    )

    provider = BoxliteProvider()

    assert provider._config["idle_timeout"] == 0
    assert provider._idle_checker_thread is None
    provider.shutdown()


def test_create_box_passes_prefixed_sandbox_id_as_name(monkeypatch):
    """_create_box gives BoxLite a DeerFlow-owned name prefix."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    # Inject fake SimpleBox and fake loop runner
    created_boxes = []

    class _RecordingBox(_FakeBox):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created_boxes.append(kwargs)

    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _RecordingBox,
    )

    provider = BoxliteProvider()
    # Replace _loop.run with our sync runner
    provider._loop.run = _fake_run

    box = provider._create_box("test-sandbox-id")
    assert len(created_boxes) == 1
    assert created_boxes[0]["name"] == "deer-flow-boxlite-test-sandbox-id"
    assert box.id == "test-sandbox-id"


def test_startup_reconciliation_adopts_prefixed_existing_boxes(monkeypatch):
    """Recovered boxes keep independent failure callbacks after warm-pool adoption."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    stopped: list[str] = []
    commands = []
    first_id = BoxliteProvider._sandbox_id("thread", "user")
    second_id = BoxliteProvider._sandbox_id("other-thread", "user")
    monkeypatch.setitem(sys.modules, "boxlite", types.SimpleNamespace(ExecResult=types.SimpleNamespace))

    class _NativeBox:
        def __init__(self, sandbox_id):
            self.sandbox_id = sandbox_id

        async def exec(self, command, args=None, env=None, tty=False, user=None, timeout_secs=None, cwd=None):
            commands.append((command, args, env, timeout_secs, threading.get_ident()))
            if args[-1] == "echo disconnected":
                raise RuntimeError("vsock disconnected")

            async def stream(*values):
                for value in values:
                    yield value

            async def wait():
                return types.SimpleNamespace(exit_code=0, error_message=None)

            return types.SimpleNamespace(stdout=lambda: stream("ok\n" if args[-1] == "echo ok" else "restored\n"), stderr=lambda: stream(), wait=wait)

        async def stop(self):
            stopped.append(self.sandbox_id)

    recovered = {f"deer-flow-boxlite-{sandbox_id}": _NativeBox(sandbox_id) for sandbox_id in (first_id, second_id)}

    class _Runtime:
        async def list_info(self):
            return [types.SimpleNamespace(name=name) for name in [*recovered, "unrelated-box", None]]

        async def get(self, name):
            return recovered[name]

    class _Boxlite:
        @staticmethod
        def default():
            return _Runtime()

    monkeypatch.setattr("deerflow.community.boxlite.provider._import_boxlite_runtime", lambda: _Boxlite)

    provider = BoxliteProvider()

    try:
        assert list(provider._warm_pool) == [first_id, second_id]
        first_box = provider._warm_pool[first_id][0]
        second_box = provider._warm_pool[second_id][0]
        assert provider.acquire("thread", user_id="user") == first_id
        assert provider.get(first_id) is first_box
        assert first_box.execute_command("echo restored", env={"KEY": "value"}, timeout=2) == "restored\n"
        assert commands == [
            ("sh", ["-lc", "echo ok"], None, 5, provider._loop._thread.ident),
            ("sh", ["-lc", "echo restored"], [("KEY", "value")], 2, provider._loop._thread.ident),
        ]

        assert first_box.execute_command("echo disconnected") == "Error: vsock disconnected"
        assert provider.get(first_id) is None
        assert stopped == [first_id]
        assert provider._warm_pool[second_id][0] is second_box
    finally:
        provider.shutdown()

    assert stopped == [first_id, second_id]


def test_release_parks_in_warm_pool(monkeypatch):
    """After release, box is in warm pool, not destroyed."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    # Acquire a box
    sid = provider.acquire("thread-1", user_id="u1")

    # Verify box is active
    assert sid in provider._boxes
    assert sid not in provider._warm_pool

    # Release
    provider.release(sid)

    # Verify box is in warm pool, not active
    assert sid not in provider._boxes
    assert sid in provider._warm_pool
    box, ts = provider._warm_pool[sid]
    assert isinstance(box, BoxliteBox)
    assert not box._box._stopped  # VM not destroyed


def test_acquire_reclaims_from_warm_pool(monkeypatch):
    """acquire reclaims a warm pool box for the same thread."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    # First acquire → create
    sid1 = provider.acquire("thread-1", user_id="u1")
    provider.release(sid1)

    # Second acquire → should reclaim from warm pool
    sid2 = provider.acquire("thread-1", user_id="u1")
    assert sid1 == sid2  # Same deterministic ID
    assert sid2 in provider._boxes
    assert sid2 not in provider._warm_pool


@pytest.mark.asyncio
async def test_acquire_async_propagates_request_trace_context(monkeypatch):
    """acquire_async must carry request ContextVars into the worker thread.

    Regression test (#5089): the dedicated-executor bridge replaced the
    inherited ``to_thread`` acquire (which copies contextvars). Without an
    explicit ``copy_context`` the worker thread reads the trace id bound by
    ``request_trace_context()`` as unset and logs ``trace_id=-``.
    """
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    seen: list[str | None] = []
    original = BoxliteProvider._acquire_scope_locked

    def spy(self, key, sandbox_id):
        # Runs inside the executor worker thread, under the copied context.
        seen.append(get_current_trace_id())
        return original(self, key, sandbox_id)

    monkeypatch.setattr(BoxliteProvider, "_acquire_scope_locked", spy)

    try:
        with request_trace_context("trace-boxlite-5089"):
            sid = await provider.acquire_async("thread-1", user_id="u1")
        assert sid
        assert seen == ["trace-boxlite-5089"]
    finally:
        # _fake_run uses asyncio.run, which cannot run inside this test's event
        # loop thread; shut down on a worker thread so box close() completes.
        await asyncio.to_thread(provider.shutdown)


@pytest.mark.parametrize("value", [float("inf"), "1e999"])
def test_sandbox_config_rejects_non_finite_health_check_skip_seconds(value):
    """`ge=0` alone lets a non-finite skip window through.

    `health_check_skip_seconds: 1e999` in config.yaml loads as the string
    "1e999" and pydantic's float coercion turns it into inf; `ge=0` accepts
    inf (inf >= 0). At the warm-reuse site the check `skip_seconds > 0 and
    (now - released_at) < skip_seconds` then holds forever, so recently
    released boxes are promoted without the health check permanently instead
    of failing fast at config load. `allow_inf_nan=False` (as already set on
    the sibling sandbox float fields) makes the config layer reject it.
    """
    with pytest.raises(ValidationError):
        SandboxConfig(
            use="deerflow.community.boxlite.provider:BoxliteProvider",
            health_check_skip_seconds=value,
        )


def test_explicit_recent_reclaim_skip_avoids_health_check(monkeypatch):
    """A configured skip window can reclaim recently released boxes without a ping."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"health_check_skip_seconds": 5}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    provider.release(sid)
    box, _ = provider._warm_pool[sid]

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("health check should be skipped for recently released boxes")

    monkeypatch.setattr(box, "execute_command", _fail_if_called)

    reclaimed = provider._reclaim_warm_pool(sid, ("u1", "thread-1"))
    assert reclaimed == sid
    assert sid in provider._boxes
    assert sid not in provider._warm_pool

    provider.shutdown()


def test_recent_reclaim_validates_by_default(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    provider.release(sid)
    box, _ = provider._warm_pool[sid]
    calls = 0
    original_execute = box.execute_command

    def _record_health_check(command: str, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original_execute(command, *args, **kwargs)

    monkeypatch.setattr(box, "execute_command", _record_health_check)

    reclaimed = provider._reclaim_warm_pool(sid, ("u1", "thread-1"))
    assert reclaimed == sid
    assert calls == 1
    assert sid in provider._boxes
    assert sid not in provider._warm_pool

    provider.shutdown()


def test_default_recent_reclaim_drops_dead_warm_box(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    provider.release(sid)
    box, _ = provider._warm_pool[sid]

    def _dead_health_check(command: str, *args, **kwargs):
        assert command == "echo ok"
        return "Error: vsock disconnected"

    monkeypatch.setattr(box, "execute_command", _dead_health_check)

    reclaimed = provider._reclaim_warm_pool(sid, ("u1", "thread-1"))
    assert reclaimed is None
    assert sid not in provider._boxes
    assert sid not in provider._warm_pool
    assert sid not in provider._skip_health_check_warm_ids
    assert box.is_closed is True

    provider.shutdown()


def test_dead_active_box_invalidation_closes_adapter(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"health_check_skip_seconds": 5}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    box = provider.get(sid)
    assert box is not None

    def _dead_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("vsock disconnected")

    box._run = _dead_run

    output = box.execute_command("echo hi")
    assert output == "Error: vsock disconnected"
    assert box._closed is True
    assert provider.get(sid) is None

    provider.shutdown()


def test_adopted_warm_pool_box_still_health_checks(monkeypatch):
    """Startup-adopted boxes must still pass a health check before reclaim."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"health_check_skip_seconds": 5}),
    )

    provider = BoxliteProvider()
    adopted = BoxliteBox(
        "adopted",
        _FakeBox(name="deer-flow-boxlite-adopted"),
        _fake_run,
        default_env={},
    )
    provider._warm_pool["adopted"] = (adopted, time.monotonic())
    calls = 0
    original_execute = adopted.execute_command

    def _record_health_check(command: str, *args, **kwargs):
        nonlocal calls
        calls += 1
        return original_execute(command, *args, **kwargs)

    monkeypatch.setattr(adopted, "execute_command", _record_health_check)

    reclaimed = provider._reclaim_warm_pool(
        "adopted",
        ("some-user", "some-thread"),
    )
    assert reclaimed == "adopted"
    assert calls == 1
    assert "adopted" in provider._boxes
    assert "adopted" not in provider._warm_pool

    provider.shutdown()


def test_dead_active_box_is_invalidated_after_command_failure(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"health_check_skip_seconds": 5}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    box = provider.get(sid)
    assert box is not None

    def _dead_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("vsock disconnected")

    box._run = _dead_run

    output = box.execute_command("echo hi")
    assert output == "Error: vsock disconnected"
    assert provider.get(sid) is None

    sid2 = provider.acquire("thread-1", user_id="u1")
    assert sid2 == sid
    assert provider.get(sid2) is not None

    provider.shutdown()


def test_stale_closed_adapter_cannot_invalidate_recreated_box(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"health_check_skip_seconds": 5}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    stale_box = provider.get(sid)
    assert stale_box is not None

    def _dead_run(coro, *, timeout=None):
        coro.close()
        raise RuntimeError("vsock disconnected")

    stale_box._run = _dead_run
    stale_box.execute_command("echo hi")
    assert provider.get(sid) is None

    provider._loop.run = _fake_run
    sid2 = provider.acquire("thread-1", user_id="u1")
    replacement = provider.get(sid2)
    assert sid2 == sid
    assert replacement is not None
    assert replacement is not stale_box

    stale_box.execute_command("echo again")

    assert provider.get(sid) is replacement
    assert replacement._closed is False

    provider.shutdown()


def test_late_terminal_failure_from_replaced_box_keeps_replacement(monkeypatch):
    """A replaced generation's late failure must not close the recreated box.

    Unlike the stale-closed case above, this command is already past the
    ``_closed`` check when the scope is rebuilt, so its terminal failure
    reaches the provider after the replacement exists (#8619).
    """
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"health_check_skip_seconds": 5}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    old = provider.get(sid)
    assert old is not None

    slow_mode, entered, gate = threading.Event(), threading.Event(), threading.Event()

    def controlled_run(coro, *, timeout=None):
        if slow_mode.is_set():
            coro.close()
            entered.set()
            gate.wait(10)
            raise RuntimeError("vsock disconnected")
        return _fake_run(coro, timeout=timeout)

    old._run = controlled_run
    slow_mode.set()
    result: list[str] = []
    worker = threading.Thread(target=lambda: result.append(old.execute_command("echo slow")), daemon=True)
    try:
        worker.start()
        assert entered.wait(10)  # the command is inside the runner
        slow_mode.clear()
        provider._invalidate_box(sid, "vsock disconnected")  # a concurrent failure evicts this generation
        provider._loop.run = _fake_run
        sid2 = provider.acquire("thread-1", user_id="u1")
        replacement = provider.get(sid2)
        assert sid2 == sid
        assert replacement is not None
        assert replacement is not old
        gate.set()  # the in-flight command now fails terminally
        worker.join(10)
        assert not worker.is_alive()
        assert result == ["Error: vsock disconnected"]

        assert provider.get(sid2) is replacement
        assert replacement._closed is False
    finally:
        gate.set()
        worker.join(10)
        provider.shutdown()


def test_acquire_different_threads_dont_reclaim_each_other(monkeypatch):
    """Thread A's box can't be reclaimed by thread B."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid_a = provider.acquire("thread-a", user_id="u1")
    provider.release(sid_a)

    # Thread B acquires — should NOT get thread A's box
    sid_b = provider.acquire("thread-b", user_id="u1")
    assert sid_b != sid_a  # Different deterministic ID
    assert sid_a in provider._warm_pool  # A's box still in warm pool
    assert sid_b in provider._boxes  # B's box is new


def test_warm_pool_reclaim_failed_health_check_creates_new(monkeypatch):
    """Dead warm pool box is evicted and a new one created."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid1 = provider.acquire("thread-1", user_id="u1")
    provider.release(sid1)
    assert sid1 in provider._warm_pool

    # Corrupt the warm pool box: close it so health check fails
    box, _ = provider._warm_pool[sid1]
    box.close()  # Stop VM, marks _closed=True

    # Re-acquire — health check should fail on the dead box
    # A new box is created with the same deterministic ID
    sid2 = provider.acquire("thread-1", user_id="u1")
    assert sid2 == sid1  # Same deterministic ID
    assert sid2 in provider._boxes
    replacement = provider.get(sid2)
    assert replacement is not None
    assert replacement is not box
    assert replacement._closed is False


def test_concurrent_same_thread_acquire_creates_one_box(monkeypatch):
    """Concurrent acquires for one thread serialize before creating a named box."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run
    original_create_box = provider._create_box
    create_started = threading.Event()
    created: list[str] = []

    def slow_create_box(sandbox_id: str) -> BoxliteBox:
        create_started.set()
        time.sleep(0.1)
        created.append(sandbox_id)
        return original_create_box(sandbox_id)

    provider._create_box = slow_create_box  # type: ignore[method-assign]
    results: list[str] = []

    def acquire() -> None:
        results.append(provider.acquire("thread-1", user_id="u1"))

    first = threading.Thread(target=acquire)
    second = threading.Thread(target=acquire)
    first.start()
    assert create_started.wait(timeout=2)
    second.start()
    first.join(timeout=2)
    second.join(timeout=2)

    assert len(results) == 2
    assert results[0] == results[1]
    assert len(created) == 1
    assert results[0] in provider._boxes
    provider.shutdown()


def test_release_during_shutdown_closes_instead_of_reparking(monkeypatch):
    """release() must not park a VM after shutdown has begun."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid = provider.acquire("thread-1", user_id="u1")
    box = provider._boxes[sid]
    with provider._lock:
        provider._shutdown_called = True

    provider.release(sid)

    assert sid not in provider._boxes
    assert sid not in provider._warm_pool
    assert box._closed
    provider._loop.close()


def test_reset_parks_running_resources_for_later_cleanup(monkeypatch):
    """reset() stops thread reuse but leaves VMs tracked for cleanup."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid_active = provider.acquire("thread-active", user_id="u1")
    sid_warm = provider.acquire("thread-warm", user_id="u1")
    provider.release(sid_warm)
    active_box = provider._boxes[sid_active]
    warm_box = provider._warm_pool[sid_warm][0]
    checker_thread = provider._idle_checker_thread
    loop_thread = provider._loop._thread

    provider.reset()

    assert provider._boxes == {}
    assert provider._warm_pool[sid_active][0] is active_box
    assert provider._warm_pool[sid_warm][0] is warm_box
    assert provider._thread_boxes == {}
    with pytest.raises(RuntimeError, match="closed"):
        with provider._acquire_serializer.hold("k"):
            pass
    assert not active_box._closed
    assert not warm_box._closed
    assert not provider._shutdown_called
    assert not provider._idle_checker_stop.is_set()
    assert checker_thread is not None
    assert checker_thread.is_alive()
    assert loop_thread.is_alive()

    provider.shutdown()
    assert active_box._closed
    assert warm_box._closed
    assert provider._idle_checker_stop.is_set()
    assert not checker_thread.is_alive()


def test_reset_parked_resources_are_reaped_after_idle_timeout(monkeypatch):
    """VMs parked by reset remain visible to warm-pool idle cleanup."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid_active = provider.acquire("thread-active", user_id="u1")
    sid_warm = provider.acquire("thread-warm", user_id="u1")
    provider.release(sid_warm)
    active_box = provider._boxes[sid_active]
    warm_box = provider._warm_pool[sid_warm][0]

    provider.reset()

    provider._warm_pool[sid_active] = (active_box, time.monotonic() - 9999)
    provider._warm_pool[sid_warm] = (warm_box, time.monotonic() - 9999)
    provider._reap_expired_warm(idle_timeout=1)

    assert provider._warm_pool == {}
    assert active_box._closed
    assert warm_box._closed
    provider.shutdown()


# ── Task 6: Idle reaper ───────────────────────────────────────────────


def test_idle_reaper_destroys_expired_warm_boxes(monkeypatch):
    """Idle reaper daemon destroys warm pool boxes that exceed the idle timeout."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    # Use a very short check interval so the reaper runs quickly
    monkeypatch.setattr(BoxliteProvider, "IDLE_CHECK_INTERVAL", 0.1)
    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    # Acquire and release a box into the warm pool
    sid = provider.acquire("thread-1", user_id="u1")
    provider.release(sid)

    assert sid in provider._warm_pool

    # Backdate the warm-pool timestamp so it appears long-expired
    warm_box = provider._warm_pool[sid][0]
    provider._warm_pool[sid] = (warm_box, time.monotonic() - 9999)

    # Wait long enough for the reaper to detect and destroy it
    time.sleep(0.3)

    # Box should be gone from warm pool and closed
    assert sid not in provider._warm_pool
    assert warm_box._closed

    provider.shutdown()


# ── Task 7: Replica enforcement ───────────────────────────────────────


def test_replica_enforcement_evicts_oldest_warm(monkeypatch):
    """When warm pool exceeds replica limit, the oldest box is evicted."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"replicas": 2}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    # Fill warm pool with 2 boxes from different threads
    sid_a = provider.acquire("thread-a", user_id="u1")
    provider.release(sid_a)

    sid_b = provider.acquire("thread-b", user_id="u1")
    provider.release(sid_b)

    assert len(provider._warm_pool) == 2
    assert sid_a in provider._warm_pool
    assert sid_b in provider._warm_pool

    # Make sid_a definitely older by backdating its timestamp
    box_a = provider._warm_pool[sid_a][0]
    provider._warm_pool[sid_a] = (box_a, time.monotonic() - 100)
    # Refresh sid_b's timestamp so it's newer
    box_b = provider._warm_pool[sid_b][0]
    provider._warm_pool[sid_b] = (box_b, time.monotonic())

    # Acquiring a third thread triggers replica enforcement:
    # warm pool count (2) >= replicas (2) → evict oldest (sid_a)
    sid_c = provider.acquire("thread-c", user_id="u1")

    # Oldest (sid_a) should be evicted (gone from warm pool, closed)
    assert sid_a not in provider._warm_pool
    assert box_a._closed
    # Newer (sid_b) should remain in warm pool
    assert sid_b in provider._warm_pool
    # New box (sid_c) should be active
    assert sid_c in provider._boxes
    assert sid_c not in provider._warm_pool

    provider.shutdown()


def test_replica_enforcement_counts_active_and_warm(monkeypatch):
    """replicas caps active + warm boxes, not warm boxes alone."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"replicas": 2}),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sid_active = provider.acquire("thread-active", user_id="u1")
    sid_warm = provider.acquire("thread-warm", user_id="u1")
    provider.release(sid_warm)
    warm_box = provider._warm_pool[sid_warm][0]

    sid_new = provider.acquire("thread-new", user_id="u1")

    assert sid_active in provider._boxes
    assert sid_new in provider._boxes
    assert sid_warm not in provider._warm_pool
    assert warm_box._closed
    provider.shutdown()


# ── Task 8: Shutdown and reset including warm pool ────────────────────


@pytest.mark.parametrize("thread_id", [None, "thread-late"])
def test_shutdown_rejects_and_closes_box_created_by_inflight_acquire(monkeypatch, thread_id):
    monkeypatch.setattr("deerflow.community.boxlite.provider.get_app_config", lambda: _stub_config({"idle_timeout": 0}))
    monkeypatch.setattr("deerflow.community.boxlite.provider._import_simplebox", lambda: _FakeBox)
    provider = BoxliteProvider()
    created = threading.Event()
    resume_create = threading.Event()
    shutdown_started = threading.Event()
    boxes = []
    acquired = []
    acquire_errors = []
    shutdown_errors = []
    closed_before_loop = []
    original_create = provider._create_box
    original_stop = provider._stop_idle_checker
    original_close_loop = provider._loop.close

    def paused_create(sandbox_id):
        box = original_create(sandbox_id)
        boxes.append(box)
        created.set()
        assert resume_create.wait(10)
        return box

    def signal_shutdown():
        original_stop()
        shutdown_started.set()

    def close_loop():
        closed_before_loop.append(boxes[0]._box._stopped)
        original_close_loop()

    def acquire():
        try:
            acquired.append(provider.acquire(thread_id, user_id="u1"))
        except Exception as error:
            acquire_errors.append(error)

    def shutdown():
        try:
            provider.shutdown()
        except Exception as error:
            shutdown_errors.append(error)

    monkeypatch.setattr(provider, "_create_box", paused_create)
    monkeypatch.setattr(provider, "_stop_idle_checker", signal_shutdown)
    monkeypatch.setattr(provider._loop, "close", close_loop)
    acquirer = threading.Thread(target=acquire)
    closer = threading.Thread(target=shutdown)
    try:
        acquirer.start()
        assert created.wait(5)
        closer.start()
        assert shutdown_started.wait(5)
        resume_create.set()
        acquirer.join(5)
        closer.join(5)
        assert not acquirer.is_alive()
        assert not closer.is_alive()
        assert acquired == []
        assert len(acquire_errors) == 1
        assert isinstance(acquire_errors[0], RuntimeError)
        assert "shutting down" in str(acquire_errors[0])
        assert shutdown_errors == []
        assert boxes[0].is_closed
        assert boxes[0]._box._stopped
        assert closed_before_loop == [True]
        assert provider._boxes == {}
        assert provider._thread_boxes == {}
        assert provider._active_box_identity == {}
        assert provider._warm_pool == {}
        assert provider._loop._loop.is_closed()
        provider.shutdown()
        assert closed_before_loop == [True]
    finally:
        resume_create.set()
        acquirer.join(5)
        if closer.ident is not None:
            closer.join(5)
        provider.shutdown()


def test_shutdown_acquire_drain_timeout_keeps_resources_owned_for_retry(monkeypatch):
    monkeypatch.setattr("deerflow.community.boxlite.provider.get_app_config", lambda: _stub_config({"idle_timeout": 0}))
    monkeypatch.setattr("deerflow.community.boxlite.provider._import_simplebox", lambda: _FakeBox)
    provider = BoxliteProvider()
    existing_id = provider.acquire("thread-existing", user_id="u1")
    existing_box = provider.get(existing_id)
    created = threading.Event()
    resume_create = threading.Event()
    acquired = []
    errors = []
    original_create = provider._create_box

    def paused_create(sandbox_id):
        box = original_create(sandbox_id)
        created.set()
        assert resume_create.wait(10)
        return box

    def acquire():
        try:
            acquired.append(provider.acquire("thread-late", user_id="u1"))
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(provider, "_create_box", paused_create)
    acquirer = threading.Thread(target=acquire)
    try:
        acquirer.start()
        assert created.wait(5)
        with monkeypatch.context() as timeout:
            timeout.setattr(threading.Condition, "wait_for", lambda self, predicate, timeout=None: False)
            with pytest.raises(RuntimeError, match="in-flight acquisitions"):
                provider.shutdown()
        assert not provider._shutdown_called
        assert provider.get(existing_id) is existing_box
        assert not existing_box.is_closed
        assert provider._loop._loop.is_running()
        resume_create.set()
        acquirer.join(5)
        assert not acquirer.is_alive()
        assert errors == []
        assert len(acquired) == 1
        late_box = provider.get(acquired[0])
        assert late_box is not None
        provider.shutdown()
        assert existing_box._box._stopped
        assert late_box._box._stopped
        assert provider._boxes == {}
        assert provider._loop._loop.is_closed()
    finally:
        resume_create.set()
        acquirer.join(5)
        provider.shutdown()


def test_shutdown_retries_only_private_loop_cleanup_after_join_timeout(monkeypatch):
    from deerflow.community.boxlite.provider import _BoxliteLoopShutdownTimeout

    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config({"idle_timeout": 0}),
    )

    provider = BoxliteProvider()
    provider._loop.close()

    class RetryLoop:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise _BoxliteLoopShutdownTimeout("BoxLite event-loop thread is still running after stop timeout")

    retry_loop = RetryLoop()
    provider._loop = retry_loop

    with pytest.raises(_BoxliteLoopShutdownTimeout, match="still running"):
        provider.shutdown()

    assert provider._shutdown_called is True
    assert provider._loop_cleanup_pending is True
    assert retry_loop.close_calls == 1

    with pytest.raises(RuntimeError, match="shutting down"):
        provider.acquire()

    provider.shutdown()

    assert provider._loop_cleanup_pending is False
    assert retry_loop.close_calls == 2

    provider.shutdown()
    assert retry_loop.close_calls == 2


def test_shutdown_stops_idle_reaper_and_destroys_all_boxes(monkeypatch):
    """shutdown stops the idle reaper thread and destroys all active + warm boxes."""
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    # Create one active box (thread-1) and one warm pool box (thread-2 released)
    sid_active = provider.acquire("thread-1", user_id="u1")
    sid_warm = provider.acquire("thread-2", user_id="u1")
    provider.release(sid_warm)

    assert sid_active in provider._boxes
    assert sid_warm in provider._warm_pool

    # Get box references before shutdown
    box_active = provider._boxes[sid_active]
    box_warm = provider._warm_pool[sid_warm][0]

    # Remember the idle checker thread
    checker_thread = provider._idle_checker_thread

    provider.shutdown()

    # Idle checker should be stopped
    assert provider._idle_checker_stop.is_set()
    assert checker_thread is not None
    assert not checker_thread.is_alive()

    # All boxes (active + warm) should be closed
    assert box_active._closed
    assert box_warm._closed

    # All collections should be empty
    assert len(provider._boxes) == 0
    assert len(provider._warm_pool) == 0
    assert len(provider._thread_boxes) == 0


def test_wider_id_separates_known_legacy_collision():
    identity_a, identity_b = _LEGACY_COLLIDING_IDENTITIES
    user_a, thread_a = identity_a
    user_b, thread_b = identity_b

    old_a = hashlib.sha256(f"{user_a}:{thread_a}".encode()).hexdigest()[:8]
    old_b = hashlib.sha256(f"{user_b}:{thread_b}".encode()).hexdigest()[:8]

    assert old_a == old_b
    assert BoxliteProvider._sandbox_id(thread_a, user_a) != BoxliteProvider._sandbox_id(
        thread_b,
        user_b,
    )


def test_forced_collision_never_overwrites_active_tenant(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider._import_simplebox",
        lambda: _FakeBox,
    )
    monkeypatch.setattr(
        BoxliteProvider,
        "_sandbox_id",
        staticmethod(lambda thread_id, user_id: "deadbeefdeadbeef"),
    )

    provider = BoxliteProvider()
    provider._loop.run = _fake_run

    sandbox_id = provider.acquire("thread-a", user_id="user-a")
    box_a = provider.get(sandbox_id)
    provider.release(sandbox_id)

    assert box_a is not None
    assert sandbox_id in provider._warm_pool

    with pytest.raises(RuntimeError, match="Sandbox ID collision"):
        provider.acquire("thread-b", user_id="user-b")

    assert provider._warm_pool[sandbox_id][0] is box_a
    assert not box_a.is_closed
    assert provider.acquire("thread-a", user_id="user-a") == sandbox_id
    assert provider.get(sandbox_id) is box_a
    provider.shutdown()


def test_late_same_tenant_collision_reuses_active_box(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )

    provider = BoxliteProvider()
    sandbox_id = "deadbeefdeadbeef"
    key = ("user-a", "thread-a")
    active = BoxliteBox(
        sandbox_id,
        _FakeBox(name=f"deer-flow-boxlite-{sandbox_id}"),
        _fake_run,
        default_env={},
    )
    duplicate = BoxliteBox(
        sandbox_id,
        _FakeBox(name=f"deer-flow-boxlite-{sandbox_id}"),
        _fake_run,
        default_env={},
    )

    monkeypatch.setattr(
        BoxliteProvider,
        "_sandbox_id",
        staticmethod(lambda thread_id, user_id: sandbox_id),
    )

    def _create_box_with_late_registration(_sandbox_id):
        with provider._lock:
            provider._boxes[sandbox_id] = active
            provider._active_box_identity[sandbox_id] = key
        return duplicate

    monkeypatch.setattr(provider, "_create_box", _create_box_with_late_registration)

    assert provider.acquire("thread-a", user_id="user-a") == sandbox_id
    assert duplicate.is_closed
    assert provider.get(sandbox_id) is active
    assert provider._thread_boxes[key] == sandbox_id
    provider.shutdown()


def test_failed_health_check_does_not_remove_swapped_warm_entry(monkeypatch):
    monkeypatch.setattr(
        "deerflow.community.boxlite.provider.get_app_config",
        lambda: _stub_config(),
    )

    provider = BoxliteProvider()
    stale = BoxliteBox(
        "shared-id",
        _FakeBox(name="deer-flow-boxlite-shared-id"),
        _fake_run,
        default_env={},
    )
    replacement = BoxliteBox(
        "shared-id",
        _FakeBox(name="deer-flow-boxlite-shared-id"),
        _fake_run,
        default_env={},
    )
    provider._warm_pool["shared-id"] = (stale, time.monotonic())
    provider._warm_pool_identity["shared-id"] = ("user-a", "thread-a")

    def _swap_during_health_check(*args, **kwargs):
        with provider._lock:
            provider._warm_pool["shared-id"] = (replacement, time.monotonic())
            provider._warm_pool_identity["shared-id"] = (
                "user-b",
                "thread-b",
            )
        return "not healthy"

    monkeypatch.setattr(stale, "execute_command", _swap_during_health_check)

    with pytest.raises(RuntimeError, match="Sandbox ID collision"):
        provider._reclaim_warm_pool(
            "shared-id",
            ("user-a", "thread-a"),
        )
    assert provider._warm_pool["shared-id"][0] is replacement
    assert provider._warm_pool_identity["shared-id"] == (
        "user-b",
        "thread-b",
    )
    assert not replacement.is_closed
    provider.shutdown()


def test_sandbox_id_matches_shared_identity():
    from deerflow.sandbox.identity import derive_sandbox_scope_token

    assert BoxliteProvider._sandbox_id("t-1", "u-1") == derive_sandbox_scope_token(user_id="u-1", thread_id="t-1")


def test_sandbox_id_none_user_quirk_pinned():
    """BoxLite passes user_id through raw; None renders as the literal "None".

    Quirk pinned per RFC #4741 §2.2 (its _thread_key uses "" instead, so the
    two disagree). NOT fixed here — unifying the resolution is a separate
    behavior-changing decision with its own follow-up issue.
    """
    from deerflow.sandbox.identity import derive_sandbox_scope_token

    assert BoxliteProvider._sandbox_id("t-1", None) == derive_sandbox_scope_token(user_id="None", thread_id="t-1")


def test_list_dir_and_glob_preserve_trailing_space_in_filename() -> None:
    # "notes.txt " (trailing space) is a legal Linux filename; find prints it
    # verbatim, one entry per line, so a per-line strip() corrupts the name.
    class _FindBox:
        async def exec(self, *argv, env=None, timeout=None):
            marker = "__DF_SEARCH_STATUS__" if "__DF_SEARCH_STATUS__:" in argv[2] else "__DF_FIND_STATUS__"
            return types.SimpleNamespace(stdout=f"/mnt/user-data/workspace/notes.txt \n\n{marker}:0\n", stderr="", exit_code=0)

    box = BoxliteBox("box-id", box=_FindBox(), run=_fake_run)

    assert box.list_dir("/mnt/user-data/workspace") == ["/mnt/user-data/workspace/notes.txt "]

    found, truncated = box.glob("/mnt/user-data/workspace", "notes*")
    assert found == ["/mnt/user-data/workspace/notes.txt "]
    assert truncated is False


@pytest.mark.parametrize("marker, error", [("missing", FileNotFoundError), ("1", OSError)])
def test_list_dir_classifies_empty_failure(marker, error) -> None:
    class _EmptyBox:
        async def exec(self, *argv, env=None, timeout=None):
            return types.SimpleNamespace(stdout=f"\n__DF_FIND_STATUS__:{marker}\n", stderr="", exit_code=1)

    box = BoxliteBox("box-id", box=_EmptyBox(), run=_fake_run)

    with pytest.raises(error) as exc:
        box.list_dir("/mnt/user-data/workspace")
    assert type(exc.value) is error


def test_list_dir_raises_oserror_when_find_exit_is_not_missing_path() -> None:
    # 127 (no binary) must not look like a missing path.
    class _MissingBinaryBox:
        async def exec(self, *argv, env=None, timeout=None):
            return types.SimpleNamespace(stdout="", stderr="", exit_code=127)

    box = BoxliteBox("box-id", box=_MissingBinaryBox(), run=_fake_run)

    with pytest.raises(OSError, match="exited with code 127"):
        box.list_dir("/mnt/user-data/workspace")


def test_list_dir_uses_find_H_to_dereference_start_point() -> None:
    captured: list[tuple] = []

    class _FindBox:
        async def exec(self, *argv, env=None, timeout=None):
            captured.append(argv)
            return types.SimpleNamespace(stdout="/mnt/user-data/workspace\n\n__DF_FIND_STATUS__:0\n", stderr="", exit_code=0)

    box = BoxliteBox("box-id", box=_FindBox(), run=_fake_run)

    assert box.list_dir("/mnt/user-data/workspace") == ["/mnt/user-data/workspace"]
    assert any(len(argv) >= 3 and "find -H " in str(argv[2]) for argv in captured)


# ── Remote grep/glob failure contract against a real POSIX sh (#5376) ─────────

_RS_POSIX = pytest.mark.skipif(
    os.name == "nt" or any(shutil.which(tool) is None for tool in ("sh", "head", "grep", "find")),
    reason="POSIX sh, head, grep and find required",
)


def _rs_env(tmp_path, failing: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if failing is not None:
        bin_dir = tmp_path / "fake-bin"
        bin_dir.mkdir()
        fake = bin_dir / failing
        fake.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
        fake.chmod(0o755)
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    return env


def _rs_box(tmp_path, monkeypatch, failing: str | None = None) -> BoxliteBox:
    box = BoxliteBox("box-id", box=_FakeBox(name="box-id"), run=_fake_run)
    shell_env = _rs_env(tmp_path, failing)

    def sh(script: str, env=None, timeout=None):
        # ``sh -c`` (not ``-lc``) keeps a login profile from overriding the fake PATH.
        # SimpleBox.exec decodes with errors="replace"; the host timeout only
        # turns a regression that blocks into a failure instead of a hung run.
        proc = subprocess.run(["sh", "-c", script], capture_output=True, encoding="utf-8", errors="replace", env=shell_env, check=False, timeout=30)
        return types.SimpleNamespace(stdout=proc.stdout, stderr=proc.stderr, exit_code=proc.returncode)

    monkeypatch.setattr(box, "_sh", sh)
    return box


def _rs_search(box, op: str, root: str):
    return box.grep(root, "needle") if op == "grep" else box.glob(root, "**/*.py")


@_RS_POSIX
@pytest.mark.parametrize("op", ["grep", "glob"])
def test_remote_search_missing_root_raises_file_not_found(tmp_path, monkeypatch, op) -> None:
    with pytest.raises(FileNotFoundError):
        _rs_search(_rs_box(tmp_path, monkeypatch), op, str(tmp_path / "missing"))


@_RS_POSIX
@pytest.mark.parametrize(("op", "binary"), [("grep", "grep"), ("glob", "find")])
def test_remote_search_missing_binary_raises_instead_of_no_matches(tmp_path, monkeypatch, op, binary) -> None:
    with pytest.raises(OSError, match="exited with code 127"):
        _rs_search(_rs_box(tmp_path, monkeypatch, failing=binary), op, str(tmp_path))


@_RS_POSIX
def test_remote_search_keeps_real_matches_and_genuine_no_match(tmp_path, monkeypatch) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def needle():\n", encoding="utf-8")
    box = _rs_box(tmp_path, monkeypatch)

    matches, _ = box.grep(str(tmp_path), "needle")
    assert [(os.path.basename(m.path), m.line_number) for m in matches] == [("app.py", 1)]
    assert box.grep(str(tmp_path), "zzz_nothing") == ([], False)
    found, _ = box.glob(str(tmp_path), "**/*.py")
    assert [os.path.basename(path) for path in found] == ["app.py"]
    assert box.glob(str(tmp_path), "*.md") == ([], False)


@_RS_POSIX
@pytest.mark.parametrize(("op", "entries", "truncated"), [("grep", 51, False), ("grep", 52, True), ("glob", 51, False), ("glob", 52, True)])
def test_remote_search_reports_truncation_when_the_cap_hides_filtered_results(tmp_path, monkeypatch, op, entries, truncated) -> None:
    # max_results=1 caps the raw stream at 51 lines, and every line falls outside
    # the glob, so nothing survives the Python-side filter. Only the cap decides
    # whether that empty result is complete; reporting it as such reads as "no
    # matches" while an in-scope file may sit past the cap.
    (tmp_path / "other").mkdir()
    for index in range(entries):
        (tmp_path / "other" / f"f{index}.js").write_text("needle\n", encoding="utf-8")
    box = _rs_box(tmp_path, monkeypatch)

    if op == "grep":
        result = box.grep(str(tmp_path), "needle", glob="src/*.js", max_results=1)
    else:
        result = box.glob(str(tmp_path), "src/*.js", max_results=1)

    assert result == ([], truncated)


@_RS_POSIX
@pytest.mark.parametrize(("op", "entries", "truncated"), [("grep", 1, False), ("grep", 2, True), ("glob", 1, False), ("glob", 2, True)])
def test_remote_search_exactly_full_is_not_truncated(tmp_path, monkeypatch, op, entries, truncated) -> None:
    # max_results=1 over a tree holding one in-scope match is a complete result:
    # the Python-side loop used to return on the max-th match without looking for
    # one more, so an exhausted search over a one-match tree read as cut off. A
    # second match keeps that report honest.
    (tmp_path / "src").mkdir()
    for index in range(entries):
        (tmp_path / "src" / f"f{index}.js").write_text("needle\n", encoding="utf-8")
    box = _rs_box(tmp_path, monkeypatch)

    if op == "grep":
        matches, reported = box.grep(str(tmp_path), "needle", glob="src/*.js", max_results=1)
    else:
        matches, reported = box.glob(str(tmp_path), "src/*.js", max_results=1)

    assert len(matches) == 1
    assert reported is truncated


@_RS_POSIX
def test_grep_glob_keeps_its_directory_prefix(tmp_path, monkeypatch) -> None:
    # grep has no portable --include, so the glob is applied in Python. Matching
    # only its basename broadened "src/*.js" to every *.js in the tree; the scope
    # must follow the same relative-to-root semantics as glob() (Tenki, E2B).
    for rel in ("src/a.js", "src/deep/b.js", "vendor/c.js"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("const needle = 1;\n", encoding="utf-8")
    box = _rs_box(tmp_path, monkeypatch)

    def grep_scope(glob: str) -> list[str]:
        matches, _ = box.grep(str(tmp_path), "needle", glob=glob)
        return sorted(os.path.relpath(m.path, tmp_path) for m in matches)

    def glob_scope(glob: str) -> list[str]:
        found, _ = box.glob(str(tmp_path), glob)
        return sorted(os.path.relpath(path, tmp_path) for path in found)

    assert grep_scope("src/*.js") == ["src/a.js"]
    for glob in ("src/*.js", "src/**/*.js", "**/*.js", "*.js"):
        assert grep_scope(glob) == glob_scope(glob), glob


@_RS_POSIX
def test_grep_single_file_path_with_matching_glob(tmp_path, monkeypatch) -> None:
    target = tmp_path / "a.txt"
    target.write_text("needle here\n", encoding="utf-8")
    box = _rs_box(tmp_path, monkeypatch)

    matches, truncated = box.grep(str(target), "needle", glob="*.txt")

    assert [m.path for m in matches] == [str(target)]
    assert truncated is False
    assert box.grep(str(target), "needle", glob="*.md") == ([], False)


def test_event_loop_thread_close_rejects_live_thread_after_timeout() -> None:
    from deerflow.community.boxlite.provider import (
        _BoxliteLoopShutdownTimeout,
        _EventLoopThread,
    )

    class FakeLoop:
        def __init__(self) -> None:
            self.running = True
            self.closed = False
            self.stop_calls = 0
            self.close_calls = 0

        def is_closed(self) -> bool:
            return self.closed

        def stop(self) -> None:
            self.stop_calls += 1

        def call_soon_threadsafe(self, callback) -> None:
            callback()

        def _write_to_self(self) -> None:
            return None

        def is_running(self) -> bool:
            return self.running

        def close(self) -> None:
            self.close_calls += 1
            self.closed = True

    class JoinControlledThread:
        def __init__(self) -> None:
            self.alive = True
            self.join_timeout: float | None = None

        def join(self, timeout: float | None = None) -> None:
            self.join_timeout = timeout

        def is_alive(self) -> bool:
            return self.alive

    loop_thread = _EventLoopThread.__new__(_EventLoopThread)
    loop_thread._loop = FakeLoop()
    loop_thread._thread = JoinControlledThread()

    with pytest.raises(_BoxliteLoopShutdownTimeout, match="still running"):
        loop_thread.close()

    assert loop_thread._thread.join_timeout == 5
    assert loop_thread._loop.close_calls == 0

    loop_thread._thread.alive = False
    loop_thread._loop.running = False
    loop_thread.close()

    assert loop_thread._loop.closed is True
    assert loop_thread._loop.close_calls == 1


def test_event_loop_thread_timeout_cancels_submitted_coroutine() -> None:
    from concurrent.futures import TimeoutError as FutureTimeoutError

    from deerflow.community.boxlite.provider import _EventLoopThread

    loop_thread = _EventLoopThread()
    started = threading.Event()
    cancelled = threading.Event()
    finished = threading.Event()
    release_holder: dict[str, asyncio.Event] = {}

    async def blocking_operation() -> None:
        release = asyncio.Event()
        release_holder["event"] = release
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            finished.set()

    try:
        with pytest.raises(FutureTimeoutError):
            loop_thread.run(blocking_operation(), timeout=0.05)

        assert started.wait(1.0)
        assert cancelled.wait(1.0), "timed-out BoxLite coroutine kept running on the private loop"
    finally:
        release = release_holder.get("event")
        if release is not None and loop_thread._loop is not None:
            loop_thread._loop.call_soon_threadsafe(release.set)
        finished.wait(1.0)
        loop_thread.close()


# ── Bounded read_file / download_file against a real POSIX sh ─────────────────

_READ_POSIX = pytest.mark.skipif(
    os.name == "nt" or not hasattr(os, "mkfifo") or any(shutil.which(tool) is None for tool in ("sh", "head", "base64")),
    reason="POSIX sh, head, base64 and mkfifo required",
)


def _special_file(tmp_path, kind: str) -> str:
    target = tmp_path / kind
    if kind == "fifo":
        # No writer ever opens it: a read that opens it waits forever.
        os.mkfifo(target)
    else:
        os.symlink("/dev/zero", target)
    return str(target)


@_READ_POSIX
@pytest.mark.parametrize("failing", [None, "base64"], ids=["base64", "plain"])
@pytest.mark.parametrize("kind", ["fifo", "dev-zero"])
def test_read_file_refuses_special_files_in_a_real_shell(tmp_path, monkeypatch, failing, kind) -> None:
    box = _rs_box(tmp_path, monkeypatch, failing=failing)

    with pytest.raises(OSError, match="Not a regular file") as excinfo:
        box.read_file(_special_file(tmp_path, kind))
    assert excinfo.value.errno == errno.EINVAL


@_READ_POSIX
@pytest.mark.parametrize("failing", [None, "base64"], ids=["base64", "plain"])
def test_read_file_reads_up_to_the_cap_in_a_real_shell(tmp_path, monkeypatch, failing) -> None:
    monkeypatch.setattr(box_module, "_MAX_READ_FILE_SIZE", 8)
    box = _rs_box(tmp_path, monkeypatch, failing=failing)
    (tmp_path / "fits.txt").write_bytes(b"12345678")
    (tmp_path / "big.txt").write_bytes(b"123456789")
    (tmp_path / "dir").mkdir()

    assert box.read_file(str(tmp_path / "fits.txt")) == "12345678"
    with pytest.raises(OSError, match="read part of it with bash") as excinfo:
        box.read_file(str(tmp_path / "big.txt"))
    assert excinfo.value.errno == errno.EFBIG
    with pytest.raises(FileNotFoundError):
        box.read_file(str(tmp_path / "missing.txt"))
    with pytest.raises(IsADirectoryError):
        box.read_file(str(tmp_path / "dir"))


@_READ_POSIX
@pytest.mark.parametrize("kind", ["fifo", "dev-zero"])
def test_download_file_refuses_special_files_in_a_real_shell(tmp_path, monkeypatch, kind) -> None:
    monkeypatch.setattr(box_module, "VIRTUAL_PATH_PREFIX", str(tmp_path))
    box = _rs_box(tmp_path, monkeypatch)

    with pytest.raises(OSError, match="Not a regular file") as excinfo:
        box.download_file(_special_file(tmp_path, kind))
    assert excinfo.value.errno == errno.EINVAL


@_READ_POSIX
def test_download_file_keeps_its_byte_cap_in_a_real_shell(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(box_module, "VIRTUAL_PATH_PREFIX", str(tmp_path))
    box = _rs_box(tmp_path, monkeypatch)
    (tmp_path / "report.bin").write_bytes(b"\x00\xff" * 8)

    assert box.download_file(str(tmp_path / "report.bin"), max_bytes=16) == b"\x00\xff" * 8
    with pytest.raises(OSError) as excinfo:
        box.download_file(str(tmp_path / "report.bin"), max_bytes=15)
    assert excinfo.value.errno == errno.EFBIG
    (tmp_path / "dir").mkdir()
    with pytest.raises(IsADirectoryError):
        box.download_file(str(tmp_path / "dir"))


@_READ_POSIX
@pytest.mark.parametrize("failing", [None, "base64"], ids=["base64", "plain"])
def test_read_file_refuses_a_huge_file_without_sending_it_in_a_real_shell(tmp_path, monkeypatch, failing) -> None:
    # A sparse file claims gigabytes; the size check refuses it in the box, so
    # the Gateway never receives the payload that head would have capped.
    box = _rs_box(tmp_path, monkeypatch, failing=failing)
    sent: list[int] = []
    run_sh = box._sh

    def sh(script: str, env=None, timeout=None):
        result = run_sh(script, env=env, timeout=timeout)
        sent.append(len(result.stdout))
        return result

    monkeypatch.setattr(box, "_sh", sh)
    sparse = tmp_path / "sparse.log"
    with open(sparse, "wb") as handle:
        handle.truncate(box_module._MAX_READ_FILE_SIZE + 1)

    with pytest.raises(OSError, match="read part of it with bash") as excinfo:
        box.read_file(str(sparse))
    assert excinfo.value.errno == errno.EFBIG
    assert max(sent) < 1024, sent
