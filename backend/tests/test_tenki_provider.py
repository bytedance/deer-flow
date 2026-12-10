"""Unit tests for the Tenki community sandbox provider.

These run in CI without ``tenki`` installed: they cover the lazy-import
error path, provider lifecycle, path-safety guards, the native ``fs`` file
round-trip, warm-pool mechanics, and scope resolution — none of which need a live
sandbox. A single opt-in integration test (``test_integration_real_sandbox``)
exercises a real Tenki microVM end to end when ``TENKI_API_KEY`` is set.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import types

import pytest

from deerflow.community.tenki.provider import _BOOTSTRAP_TIMEOUT, TenkiSandboxProvider, _import_client
from deerflow.community.tenki.sandbox import TenkiSandbox
from deerflow.config.app_config import AppConfig
from deerflow.sandbox.read_failure import ReadFailureText

# ── Fake Tenki SDK ────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, exit_code: int = 0, stdout: bytes = b"", stderr: bytes = b"", timed_out: bool = False) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out

    @property
    def stdout_text(self) -> str:
        return self.stdout.decode(errors="replace")

    @property
    def stderr_text(self) -> str:
        return self.stderr.decode(errors="replace")


class _FakeSessionTerminatedError(RuntimeError):
    """Stand-in whose class name matches a Tenki terminal error."""


# Rename so ``type(e).__name__`` matches the adapter's terminal-name set.
_FakeSessionTerminatedError.__name__ = "SessionTerminatedError"


class _FakeMissingFileError(Exception):
    """Stand-in for ``tenki_sandbox.errors.FileNotFoundError`` (matched by name)."""


_FakeMissingFileError.__name__ = "FileNotFoundError"


class _FakeFileInfo:
    def __init__(self, path: str, size: int) -> None:
        self.path = path
        self.size = size
        self.is_dir = False


class _FakeFS:
    """In-memory stand-in for Tenki's native ``sandbox.fs`` API."""

    _READ_FRAME = 64  # small, so multi-frame reads are exercised

    def __init__(self, owner: _FakeSandbox) -> None:
        self._owner = owner
        self.read_bytes_calls: list[str] = []
        self.read_text_calls: list[str] = []

    def _guard(self) -> None:
        if self._owner.fs_error is not None:
            raise self._owner.fs_error

    def mkdir(self, path: str, *, recursive: bool = True, mode: int = 0o755) -> None:
        self._guard()
        self._owner.dirs.add(path)

    def read_bytes(self, path: str) -> bytes:
        self._guard()
        self.read_bytes_calls.append(path)
        if path not in self._owner.files:
            raise _FakeMissingFileError(f"no such file or directory: {path}")
        return self._owner.files[path]

    def read_text(self, path: str, *, encoding: str = "utf-8") -> str:
        self.read_text_calls.append(path)
        return self.read_bytes(path).decode(encoding, errors="replace")

    def read_stream(self, path: str, *, offset: int = 0, length: int = 0, chunk_bytes: int = 0):
        # A generator, like the real SDK: errors surface while iterating.
        data = self.read_bytes(path)
        for i in range(0, len(data), self._READ_FRAME):
            yield data[i : i + self._READ_FRAME]

    def write_stream(self, path: str, chunks, *, mode: int = 0o644, truncate: bool = True, sync: bool = False) -> None:
        self._guard()
        frames = list(chunks)
        self._owner.write_frame_counts.append(len(frames))
        self._owner.files[path] = b"".join(frames)

    def stat(self, path: str) -> _FakeFileInfo:
        self._guard()
        if path not in self._owner.files:
            raise _FakeMissingFileError(f"no such file or directory: {path}")
        return _FakeFileInfo(path, len(self._owner.files[path]))


def _search_inner(script: str) -> str:
    """The grep/find command inside ``remote_search_command``, or ``script`` itself."""
    if "__DF_SEARCH_STATUS__:" not in script:
        return script
    return script[script.index("{ ") + 2 : script.index('; echo $? > "$_st"; }')]


class _FakeSandbox:
    """A fake tenki ``Sandbox``: a native ``fs`` API plus the handful of shell
    commands the adapter still emits for search, backed by one in-memory
    filesystem — so file and search round-trips are exercised for real.
    """

    def __init__(
        self,
        *,
        exec_error: Exception | None = None,
        close_error: Exception | None = None,
        fs_error: Exception | None = None,
        wait_ready_error: Exception | None = None,
    ) -> None:
        self.id = "remote-session-id"
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.write_frame_counts: list[int] = []
        self.exec_calls: list[dict] = []
        self.exec_error = exec_error
        self.close_error = close_error
        self.fs_error = fs_error
        self.wait_ready_error = wait_ready_error
        self.wait_ready_calls = 0
        self.closed = False
        self.fs = _FakeFS(self)

    def wait_ready(self, timeout: float = 180) -> None:
        self.wait_ready_calls += 1
        if self.wait_ready_error is not None:
            raise self.wait_ready_error

    def exec(self, *argv: str, cwd=None, env=None, timeout=None):
        self.exec_calls.append({"argv": argv, "cwd": cwd, "env": env, "timeout": timeout})
        if self.exec_error is not None:
            raise self.exec_error
        if argv[:2] == ("sh", "-lc"):
            return self._run_script(argv[2])
        return _FakeResult()

    def _run_script(self, script: str) -> _FakeResult:
        if script == "echo ok":
            return _FakeResult(stdout=b"ok\n")
        if script == "failing-tests":
            return _FakeResult(exit_code=1, stdout=b"5 passed, 1 error\n")
        if "BOOTSTRAP_OK" in script:  # provider create-time bootstrap script
            return _FakeResult(stdout=b"BOOTSTRAP_OK\n")
        if "__DF_SEARCH_STATUS__:" in script:
            return self._search(script)
        if script.startswith("find ") or "find -H " in script:
            match = re.search(r"(?:^|[\s;{])find(?:\s+-[HLP])*\s+(\S+)", script)
            root = match.group(1).strip("'\"") if match else ""
            hits = [p for p in self.files if p == root or p.startswith(f"{root.rstrip('/')}/")]
            listing = ("\n".join(hits) + "\n") if hits else ""
            if "__DF_FIND_STATUS__:" in script:
                status = 0 if hits else 1
                marker = "0" if hits else "missing"
                return _FakeResult(stdout=f"{listing}\n__DF_FIND_STATUS__:{marker}\n".encode(), exit_code=status)
            return _FakeResult(stdout=listing.encode())
        if script.startswith("grep "):
            # grep <flags> -e <pattern> <root> 2>/dev/null | head -N
            tokens = shlex.split(script)
            needle, root = tokens[tokens.index("-e") + 1], tokens[tokens.index("-e") + 2]
            lines = []
            for path, blob in sorted(self.files.items()):
                if not path.startswith(root):
                    continue
                for n, text in enumerate(blob.decode(errors="replace").splitlines(), start=1):
                    if needle in text:
                        lines.append(f"{path}:{n}:{text}")
            return _FakeResult(stdout=("\n".join(lines) + "\n").encode() if lines else b"")
        return _FakeResult()

    def _search(self, script: str) -> _FakeResult:
        # remote_search_command: a root-existence check, then the wrapped search and its status marker.
        root = shlex.split(re.search(r"\[ ! -e (.+?) \]; then", script).group(1))[0].rstrip("/") or "/"
        if not any(p == root or p.startswith(f"{root}/") for p in (*self.files, *self.dirs)):
            return _FakeResult(stdout=b"__DF_SEARCH_STATUS__:missing\n")
        inner = _search_inner(script)
        listing = self._run_script(inner).stdout_text
        status = 0 if listing or inner.startswith("find ") else 1
        return _FakeResult(stdout=f"{listing}\n__DF_SEARCH_STATUS__:{status}\n".encode())

    def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class _FakeWorkspace:
    """Mirrors tenki 1.0.2 ``IdentityWorkspace``: id and name, no ``projects``."""

    def __init__(self, id: str, name: str) -> None:
        self.id = id
        self.name = name


class _FakeIdentity:
    def __init__(self, workspaces: list[_FakeWorkspace]) -> None:
        self.workspaces = workspaces


class _FakeClient:
    def __init__(self, *, workspaces=None, sandbox_factory=None, **kwargs) -> None:
        self.create_count = 0
        self.create_kwargs: list[dict] = []
        self._sandbox_factory = sandbox_factory or (lambda: _FakeSandbox())
        self.last_sandbox: _FakeSandbox | None = None
        self._by_id: dict[str, _FakeSandbox] = {}
        self._workspaces = workspaces if workspaces is not None else [_FakeWorkspace("ws1", "Workspace")]

    def who_am_i(self):
        return _FakeIdentity(self._workspaces)

    # Keyword-only and deliberately WITHOUT **kwargs, mirroring tenki 1.0.2's
    # Client.create. The 0.4.0-era double accepted **kwargs, so it swallowed the
    # project_id the real 1.x rejects and the suite passed against a provider
    # that could not create a sandbox. An unexpected kwarg must be a TypeError
    # here exactly as it is against the real SDK.
    def create(
        self,
        *,
        name=None,
        workspace_id=None,
        sticky=False,
        wait=True,
        max_duration=None,
        image=None,
        cpu_cores=None,
        memory_mb=None,
        env=None,
    ):
        kwargs = {
            "name": name,
            "workspace_id": workspace_id,
            "sticky": sticky,
            "wait": wait,
        }
        for key, value in (
            ("max_duration", max_duration),
            ("image", image),
            ("cpu_cores", cpu_cores),
            ("memory_mb", memory_mb),
            ("env", env),
        ):
            if value is not None:
                kwargs[key] = value
        self.create_count += 1
        self.create_kwargs.append(kwargs)
        sandbox = self._sandbox_factory()
        sandbox.id = f"sb{self.create_count}"
        self._by_id[sandbox.id] = sandbox
        self.last_sandbox = sandbox
        return sandbox

    def get(self, sandbox_id):
        return self._by_id[sandbox_id]


# ── Config stub ───────────────────────────────────────────────────────


def _stub_config(sandbox_attrs=None):
    attrs = sandbox_attrs or {}
    return types.SimpleNamespace(sandbox=types.SimpleNamespace(**attrs))


def _install(monkeypatch, *, client=None, config_attrs=None):
    """Construct a provider with get_app_config + _import_client stubbed."""
    monkeypatch.setattr(
        "deerflow.community.tenki.provider.get_app_config",
        lambda: _stub_config(config_attrs),
    )
    if client is not None:
        monkeypatch.setattr(
            "deerflow.community.tenki.provider._import_client",
            lambda: lambda **kw: client,
        )
    provider = TenkiSandboxProvider()
    return provider


def _no_tenki(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tenki_sandbox", None)


# ── Lazy import ────────────────────────────────────────────────────────


def test_import_client_missing_raises_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_tenki(monkeypatch)
    with pytest.raises(ImportError, match=r"deerflow-harness\[tenki\]"):
        _import_client()


def test_acquire_without_tenki_raises_and_shuts_down_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("deerflow.community.tenki.provider.get_app_config", lambda: _stub_config())
    _no_tenki(monkeypatch)
    provider = TenkiSandboxProvider()
    try:
        with pytest.raises(ImportError, match=r"deerflow-harness\[tenki\]"):
            provider.acquire("thread-1", user_id="u")
    finally:
        provider.shutdown()
    provider.shutdown()  # idempotent


# ── Adapter: guards, env, output, terminal detection ──────────────────


def test_guard_traversal() -> None:
    assert TenkiSandbox._guard_traversal("/mnt/user-data/workspace/a.txt") == "/mnt/user-data/workspace/a.txt"
    assert TenkiSandbox._guard_traversal("relative/ok.txt") == "relative/ok.txt"
    with pytest.raises(PermissionError):
        TenkiSandbox._guard_traversal("/mnt/user-data/../etc/passwd")
    with pytest.raises(ValueError):
        TenkiSandbox._guard_traversal("")


def test_resolve_path_remaps_virtual_prefix_to_home() -> None:
    box = TenkiSandbox("sb", _FakeSandbox(), home_dir="/home/tenki")
    assert box._resolve_path("/mnt/user-data") == "/home/tenki"
    assert box._resolve_path("/mnt/user-data/workspace/a.txt") == "/home/tenki/workspace/a.txt"
    # Non-virtual absolute paths pass through unchanged.
    assert box._resolve_path("/etc/hostname") == "/etc/hostname"
    with pytest.raises(PermissionError):
        box._resolve_path("/mnt/user-data/../etc/passwd")


def test_download_file_guards_reject_before_touching_sandbox() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    with pytest.raises(PermissionError):
        box.download_file("/etc/passwd")  # outside the virtual prefix
    with pytest.raises(PermissionError):
        box.download_file("/mnt/user-data/../etc/passwd")  # traversal
    assert fake.exec_calls == []  # guards raised before any exec


def test_execute_command_rejects_invalid_env_key() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    with pytest.raises(ValueError, match=r"POSIX"):
        box.execute_command("echo hi", env={"BAD KEY": "x"})


def test_execute_command_formats_stdout_and_forwards_env_timeout() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake, default_env={"BASE": "1"})
    out = box.execute_command("echo ok", env={"EXTRA": "2"}, timeout=5)
    assert out == "ok\n"  # combined output is returned verbatim (matches boxlite/e2b)
    call = fake.exec_calls[-1]
    assert call["argv"] == ("sh", "-lc", "echo ok")
    assert call["env"] == {"BASE": "1", "EXTRA": "2"}
    assert call["timeout"] == 5
    assert call["cwd"] is None  # no forced cwd; runs in sandbox default dir


def test_execute_command_appends_exit_marker_when_failure_has_output() -> None:
    """LocalSandbox parity: a nonzero exit survives in the output text even
    when the command produced output (acceptance-checklist evidence)."""
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    assert box.execute_command("failing-tests") == "5 passed, 1 error\n\nExit Code: 1"


def test_execute_command_returns_error_as_text() -> None:
    box = TenkiSandbox("sb", _FakeSandbox(exec_error=RuntimeError("boom")))
    assert box.execute_command("echo hi") == "Error: boom"


@pytest.mark.parametrize("exit_code", [0, 143])
@pytest.mark.parametrize("stdout,stderr", [(b"partial output", b"diagnostic"), (b"", b"")])
def test_execute_command_reports_timeout_and_preserves_output(monkeypatch, exit_code, stdout, stderr) -> None:
    fake = _FakeSandbox()
    monkeypatch.setattr(fake, "_run_script", lambda script: _FakeResult(exit_code=exit_code, stdout=stdout, stderr=stderr, timed_out=True))
    invalidated = []
    box = TenkiSandbox("sb", fake, on_terminal_failure=lambda *args: invalidated.append(args))

    output = box.execute_command("sleep 10", timeout=1)

    assert "Error: command timed out" in output
    assert output.endswith("Exit Code: 124")
    assert stdout.decode() in output
    assert stderr.decode() in output
    assert len(fake.exec_calls) == 1
    assert fake.exec_calls[0]["timeout"] == 1
    assert not invalidated
    assert not box.is_closed


def test_execute_command_closed_returns_error() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.close()
    assert box.execute_command("echo hi") == "Error: sandbox has been closed"


def test_terminal_failure_triggers_callback() -> None:
    invalidated: list[tuple[str, str]] = []
    box = TenkiSandbox(
        "sb",
        _FakeSandbox(exec_error=_FakeSessionTerminatedError("session gone")),
        on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)),
    )
    out = box.execute_command("echo hi")
    assert out == "Error: session gone"
    assert invalidated == [("sb", "session gone")]


def test_regular_error_does_not_trigger_terminal_callback() -> None:
    invalidated: list[tuple[str, str]] = []
    box = TenkiSandbox(
        "sb",
        _FakeSandbox(exec_error=RuntimeError("user command failed")),
        on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)),
    )
    box.execute_command("echo hi")
    assert invalidated == []


def test_transient_transport_error_is_not_retried_and_not_evicted() -> None:
    # exec is not idempotent, so a transient transport error must NOT be retried
    # (re-running could double a command's side effects or duplicate a base64
    # write chunk). It surfaces as text, and — not being a terminal session
    # error — does not evict the sandbox.
    invalidated: list[tuple[str, str]] = []
    fake = _FakeSandbox(exec_error=RuntimeError("UNAVAILABLE: Socket closed"))
    box = TenkiSandbox("sb", fake, on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)))
    out = box.execute_command("echo ok")
    assert out.startswith("Error:")
    assert len(fake.exec_calls) == 1  # executed exactly once — no retry
    assert invalidated == []  # transient, not terminal → sandbox not evicted


def test_connection_error_is_terminal() -> None:
    invalidated: list[tuple[str, str]] = []
    box = TenkiSandbox(
        "sb",
        _FakeSandbox(exec_error=ConnectionError("reset")),
        on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)),
    )
    box.execute_command("echo hi")
    assert invalidated == [("sb", "reset")]


def test_close_is_idempotent() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.close()
    box.close()  # idempotent
    assert box.is_closed is True
    assert fake.closed is True


def test_close_failure_leaves_sandbox_retryable() -> None:
    # Marking the adapter closed before a failed termination would strand a
    # running (billed) microVM with no handle left to retry it.
    fake = _FakeSandbox(close_error=RuntimeError("terminate rejected"))
    box = TenkiSandbox("sb", fake)
    with pytest.raises(RuntimeError, match="terminate rejected"):
        box.close()
    assert box.is_closed is False  # still ours to terminate

    fake.close_error = None
    box.close()
    assert box.is_closed is True


def test_close_treats_terminal_error_as_already_gone() -> None:
    fake = _FakeSandbox(close_error=_FakeSessionTerminatedError("session gone"))
    box = TenkiSandbox("sb", fake)
    box.close()  # nothing left to terminate → not an error
    assert box.is_closed is True


# ── Adapter: native fs file round-trip ────────────────────────────────


def test_file_round_trip_text() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/note.txt", "hello world")
    assert box.read_file("/mnt/user-data/workspace/note.txt") == "hello world"


def test_write_creates_parent_directory() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.write_file("/mnt/user-data/workspace/nested/note.txt", "hi")
    assert "/home/tenki/workspace/nested" in fake.dirs


def test_file_round_trip_large_binary_streams_in_frames() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    data = bytes(range(256)) * 8192  # 2 MB → more than one 1 MiB upload frame
    box.update_file("/mnt/user-data/outputs/blob.bin", data)
    assert fake.write_frame_counts[-1] > 1
    assert box.download_file("/mnt/user-data/outputs/blob.bin") == data


def test_append_accumulates() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/log.txt", "a")
    box.write_file("/mnt/user-data/workspace/log.txt", "b", append=True)
    assert box.read_file("/mnt/user-data/workspace/log.txt") == "ab"


def test_append_to_missing_file_creates_it() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/new.txt", "first", append=True)
    assert box.read_file("/mnt/user-data/workspace/new.txt") == "first"


def test_read_missing_file_returns_error() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())

    content = box.read_file("/mnt/user-data/workspace/nope.txt")

    assert content.startswith("Error:")
    assert isinstance(content, ReadFailureText)


def test_read_file_raises_on_non_utf8() -> None:
    # The SDK's read_text decodes with errors="replace"; the adapter must ask
    # the native fs for bytes and decode strictly so str_replace cannot write
    # U+FFFD back.
    fake = _FakeSandbox()
    path = "/mnt/user-data/workspace/gbk.csv"
    resolved = "/home/tenki/workspace/gbk.csv"
    fake.files[resolved] = "省份,城市\n".encode("gbk")
    box = TenkiSandbox("sb", fake)

    with pytest.raises(UnicodeDecodeError):
        box.read_file(path)

    assert fake.fs.read_bytes_calls == [resolved]
    assert fake.fs.read_text_calls == []


def test_read_file_non_utf8_through_real_sdk() -> None:
    # Optional-SDK contract: keep the real Tenki client and sandbox, and fake
    # only the RPC transport. This runs when the tenki extra is installed and
    # skips in the default offline CI.
    pytest.importorskip("tenki_sandbox")
    from tenki_sandbox._pb import pb
    from tenki_sandbox.client import Client
    from tenki_sandbox.models import SandboxInfo
    from tenki_sandbox.sandbox import Sandbox

    class FakeRPC:
        def __init__(self) -> None:
            self.reads: list[str] = []

        def create_session_credential(self, request):
            return pb.CreateSessionCredentialResponse()

        def read_file(self, request):
            self.reads.append(request.path)
            return pb.ReadFileResponse(content="省份,城市\n".encode("gbk"))

        def close(self) -> None:
            pass

    rpc = FakeRPC()
    box = TenkiSandbox("sb", Sandbox(Client(rpc=rpc), SandboxInfo(id="sb")))

    with pytest.raises(UnicodeDecodeError):
        box.read_file("/mnt/user-data/workspace/gbk.csv")

    assert rpc.reads == ["/home/tenki/workspace/gbk.csv"]


def test_read_file_supports_bounded_ranges() -> None:
    """The tools layer passes ``start_line``/``end_line`` on every ranged read."""
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/range.txt", "line 1\nline 2\nline 3\nline 4\nline 5")
    assert box.read_file("/mnt/user-data/workspace/range.txt") == "line 1\nline 2\nline 3\nline 4\nline 5"
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=2, end_line=4) == "line 2\nline 3\nline 4"
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=4) == "line 4\nline 5"
    assert box.read_file("/mnt/user-data/workspace/range.txt", end_line=2) == "line 1\nline 2"
    # A start past EOF comes back empty rather than raising: the tool layer's
    # "(start_line exceeds file length)" message and the truncated-read
    # continuation path both depend on that contract.
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=99) == ""
    # Negative bounds clamp like LocalSandbox instead of wrapping around.
    assert box.read_file("/mnt/user-data/workspace/range.txt", start_line=-1) == ("line 1\nline 2\nline 3\nline 4\nline 5")
    assert box.read_file("/mnt/user-data/workspace/range.txt", end_line=-1) == ""


def test_download_missing_file_raises_oserror() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    with pytest.raises(OSError):
        box.download_file("/mnt/user-data/outputs/nope.bin")


def test_download_cap_counts_bytes_actually_received(monkeypatch) -> None:
    # The cap must not rely on a separate size probe: a file that grows between
    # the probe and the read would slip past it.
    monkeypatch.setattr("deerflow.community.tenki.sandbox._MAX_DOWNLOAD_SIZE", 100)
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    fake.files["/home/tenki/outputs/big.bin"] = b"x" * 500
    with pytest.raises(OSError) as excinfo:
        box.download_file("/mnt/user-data/outputs/big.bin")
    assert excinfo.value.errno == errno.EFBIG


def test_download_size_cap_does_not_evict_sandbox(monkeypatch) -> None:
    # Hitting the size cap is a client-side limit, not a dead session — the
    # sandbox must stay live.
    monkeypatch.setattr("deerflow.community.tenki.sandbox._MAX_DOWNLOAD_SIZE", 100)
    invalidated: list[tuple[str, str]] = []
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake, on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)))
    fake.files["/home/tenki/outputs/big.bin"] = b"x" * 500
    with pytest.raises(OSError):
        box.download_file("/mnt/user-data/outputs/big.bin")
    assert invalidated == []


def test_download_terminal_transport_error_evicts_sandbox() -> None:
    # A ConnectionError mid-stream is an OSError subclass and terminal; the old
    # `except OSError: raise` re-raised it before _note_failure, so a session
    # that died mid-download never got evicted.
    invalidated: list[tuple[str, str]] = []
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake, on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)))
    box.write_file("/mnt/user-data/outputs/f.bin", "payload")
    fake.fs_error = ConnectionError("connection reset mid-stream")
    with pytest.raises(ConnectionError):
        box.download_file("/mnt/user-data/outputs/f.bin")
    assert invalidated == [("sb", "connection reset mid-stream")]


def test_fs_terminal_failure_evicts_sandbox() -> None:
    invalidated: list[tuple[str, str]] = []
    fake = _FakeSandbox(fs_error=_FakeSessionTerminatedError("session gone"))
    box = TenkiSandbox("sb", fake, on_terminal_failure=lambda sid, reason: invalidated.append((sid, reason)))
    with pytest.raises(Exception, match="session gone"):
        box.write_file("/mnt/user-data/workspace/a.txt", "x")
    assert invalidated == [("sb", "session gone")]


# ── Adapter: returned paths stay caller-facing ────────────────────────


def test_search_results_use_virtual_paths() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/pkg/mod.py", "def foo():\n    return 42\n")

    assert box.list_dir("/mnt/user-data/workspace") == ["/mnt/user-data/workspace/pkg/mod.py"]

    found, truncated = box.glob("/mnt/user-data/workspace", "**/*.py")
    assert found == ["/mnt/user-data/workspace/pkg/mod.py"] and not truncated

    matches, _ = box.grep("/mnt/user-data/workspace", "return")
    assert [m.path for m in matches] == ["/mnt/user-data/workspace/pkg/mod.py"]
    assert matches[0].line_number == 2

    # Results feed straight back into the file APIs.
    assert box.read_file(found[0]).startswith("def foo()")


def test_access_control_path_maps_virtual_results_back_to_the_home() -> None:
    """The disabled-skill filter compares against skills.container_path, which
    uses the sandbox-internal home spelling, not the virtual prefix."""
    box = TenkiSandbox("sb", _FakeSandbox())
    home = box.artifact_root

    assert box.resolve_access_control_path("/mnt/user-data/skills/public/demo/SKILL.md") == f"{home}/skills/public/demo/SKILL.md"
    assert box.resolve_access_control_path(f"{home}/skills/public/demo/SKILL.md") == f"{home}/skills/public/demo/SKILL.md"
    assert box.resolve_access_control_path("/mnt/skills/public/demo/SKILL.md") == "/mnt/skills/public/demo/SKILL.md"


def test_disabled_skill_filter_resolves_the_tenki_virtual_alias(monkeypatch) -> None:
    """The provider mapping and the tools filter must agree on the spelling:
    a result reported under the virtual prefix is checked against the backing
    home path the configured skills root uses."""
    from deerflow.sandbox import tools as sandbox_tools

    box = TenkiSandbox("sb", _FakeSandbox())
    home = box.artifact_root
    monkeypatch.setattr(sandbox_tools, "_get_skills_container_path", lambda: f"{home}/skills")
    monkeypatch.setattr(sandbox_tools, "_is_disabled_skill_path", lambda path, user_id=None: "secret-skill" in path)

    kept = sandbox_tools._drop_disabled_skill_paths(
        [
            "/mnt/user-data/skills/public/secret-skill/SKILL.md",
            "/mnt/user-data/skills/public/open-skill/SKILL.md",
        ],
        sandbox=box,
    )

    assert kept == ["/mnt/user-data/skills/public/open-skill/SKILL.md"]


def test_grep_glob_keeps_its_directory_prefix() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/src/a.js", "const x = 1;\n")
    box.write_file("/mnt/user-data/workspace/vendor/b.js", "const x = 2;\n")

    matches, _ = box.grep("/mnt/user-data/workspace", "const x", glob="src/*.js")
    assert [m.path for m in matches] == ["/mnt/user-data/workspace/src/a.js"]


def test_grep_passes_capital_h_so_single_file_matches_parse() -> None:
    # Without -H, `grep -r` on a path that resolves to a single file prints
    # "line:text" and the file:line:text unpack drops every match. The flag must
    # always be present regardless of the other options.
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.write_file("/mnt/user-data/workspace/a.txt", "needle here\n")
    box.grep("/mnt/user-data/workspace", "needle")
    grep_scripts = [_search_inner(c["argv"][2]) for c in fake.exec_calls if c["argv"][:2] == ("sh", "-lc") and _search_inner(c["argv"][2]).startswith("grep ")]
    assert grep_scripts and "-H" in shlex.split(grep_scripts[0])


def test_grep_single_file_path_with_matching_glob() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/a.txt", "needle here\n")

    matches, truncated = box.grep("/mnt/user-data/workspace/a.txt", "needle", glob="*.txt")

    assert [m.path for m in matches] == ["/mnt/user-data/workspace/a.txt"]
    assert truncated is False


def _grep_script(fake: _FakeSandbox) -> list[str]:
    scripts = [_search_inner(c["argv"][2]) for c in fake.exec_calls if c["argv"][:2] == ("sh", "-lc") and _search_inner(c["argv"][2]).startswith("grep ")]
    assert scripts, "no grep command was issued"
    return shlex.split(scripts[0])


def test_grep_literal_uses_fixed_string_flag() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.write_file("/mnt/user-data/workspace/a.txt", "a.b\n")
    box.grep("/mnt/user-data/workspace", "a.b", literal=True)
    tokens = _grep_script(fake)
    assert "-F" in tokens and "-E" not in tokens  # -F matches the pattern literally
    assert "-i" in tokens  # case-insensitive is still the default


def test_grep_case_sensitive_omits_ignore_case_flag() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.write_file("/mnt/user-data/workspace/a.txt", "Needle\n")
    box.grep("/mnt/user-data/workspace", "Needle", case_sensitive=True)
    tokens = _grep_script(fake)
    assert "-i" not in tokens  # case-sensitive → no -i
    assert "-E" in tokens


def test_glob_include_dirs_adds_directory_type_to_find() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.write_file("/mnt/user-data/workspace/a.txt", "x")  # glob searches an existing root
    box.glob("/mnt/user-data/workspace", "*", include_dirs=True)
    find_scripts = [_search_inner(c["argv"][2]) for c in fake.exec_calls if c["argv"][:2] == ("sh", "-lc") and _search_inner(c["argv"][2]).startswith("find ")]
    assert find_scripts and "-type d" in find_scripts[-1]  # dirs requested, not just files


def test_list_dir_forwards_max_depth() -> None:
    fake = _FakeSandbox()
    box = TenkiSandbox("sb", fake)
    box.write_file("/mnt/user-data/workspace/a.txt", "x")
    box.list_dir("/mnt/user-data/workspace", max_depth=4)
    find_scripts = [c["argv"][2] for c in fake.exec_calls if c["argv"][:2] == ("sh", "-lc") and "find " in c["argv"][2]]
    assert find_scripts and "-maxdepth 4" in find_scripts[-1]


def test_paths_outside_the_virtual_prefix_are_reported_as_is() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())
    assert box._virtual_path("/etc/hostname") == "/etc/hostname"
    assert box._virtual_path("/home/tenki") == "/mnt/user-data"


# ── Provider: id derivation ───────────────────────────────────────────


def test_sandbox_id_deterministic(monkeypatch):
    provider = _install(monkeypatch)
    assert provider._sandbox_id("t1", "u1") == provider._sandbox_id("t1", "u1")
    assert len(provider._sandbox_id("t1", "u1")) == 16  # 64-bit, like community/e2b_sandbox


def test_sandbox_id_distinct_users_and_threads(monkeypatch):
    provider = _install(monkeypatch)
    assert provider._sandbox_id("t1", "u1") != provider._sandbox_id("t1", "u2")
    assert provider._sandbox_id("t1", "u1") != provider._sandbox_id("t2", "u1")


def test_idle_timeout_zero_disables_reaper(monkeypatch):
    provider = _install(monkeypatch, config_attrs={"idle_timeout": 0})
    assert provider._config["idle_timeout"] == 0
    assert provider._idle_checker_thread is None
    provider.shutdown()


def test_load_config_rejects_invalid_environment_key(monkeypatch):
    # The config `environment` is merged into every command; a bad key must
    # fail fast at load time, like the per-call env in execute_command, not
    # surface as a confusing SDK error at create/exec time.
    monkeypatch.setattr("deerflow.community.tenki.provider.get_app_config", lambda: _stub_config({"environment": {"bad-key": "1"}}))
    with pytest.raises(ValueError, match=r"POSIX"):
        TenkiSandboxProvider()


def test_load_config_accepts_valid_environment_key(monkeypatch):
    provider = _install(monkeypatch, config_attrs={"environment": {"PYTHONUNBUFFERED": "1"}})
    assert provider._config["environment"] == {"PYTHONUNBUFFERED": "1"}
    provider.shutdown()


# ── Provider: acquire / create / warm pool ────────────────────────────


def test_create_passes_prefixed_name_and_scope(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid = provider.acquire("thread-1", user_id="u1")
    assert sid in provider._sandboxes
    kwargs = client.create_kwargs[0]
    assert kwargs["name"].startswith("deer-flow-tenki-")
    assert kwargs["workspace_id"] == "ws1"
    # Tenki 1.x has no project layer; passing one is a TypeError against the SDK.
    assert "project_id" not in kwargs
    provider.shutdown()


def test_create_waits_client_side_and_configures_lifetime(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client, config_attrs={"max_duration": 7200})
    provider.acquire("thread-1", user_id="u1")
    kwargs = client.create_kwargs[0]
    # wait=False keeps the handle on our side of create() so a readiness failure
    # is still terminable (see the next test).
    assert kwargs["wait"] is False
    assert client.last_sandbox.wait_ready_calls == 1
    # Without an explicit lifetime, Tenki reaps the sandbox out from under a
    # long-lived thread at its default (~30 min).
    assert kwargs["max_duration"] == 7200
    assert kwargs["sticky"] is False
    provider.shutdown()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("false", False), ("0", False), ("off", False), ("no", False), ("FALSE", False), ("true", True), ("1", True), ("on", True), ("yes", True)],
)
def test_create_sticky_from_environment(monkeypatch, tmp_path, value, expected):
    monkeypatch.setenv("TEST_TENKI_STICKY", value)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\nsandbox:\n  use: deerflow.community.tenki:TenkiSandboxProvider\n  sticky: $TEST_TENKI_STICKY\n  idle_timeout: 0\n", encoding="utf-8")
    config = AppConfig.from_file(config_path)
    client = _FakeClient()
    monkeypatch.setattr("deerflow.community.tenki.provider.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.community.tenki.provider._import_client", lambda: lambda **kw: client)
    provider = TenkiSandboxProvider()
    try:
        provider.acquire("thread-1", user_id="u1")
        assert client.create_kwargs[0]["sticky"] is expected
    finally:
        provider.shutdown()


@pytest.mark.parametrize("value", [False, True, None])
def test_create_sticky_native_value(monkeypatch, value):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client, config_attrs={"sticky": value, "idle_timeout": 0})
    try:
        provider.acquire("thread-1", user_id="u1")
        assert client.create_kwargs[0]["sticky"] is bool(value)
    finally:
        provider.shutdown()


def test_sticky_rejects_invalid_boolean(monkeypatch):
    with pytest.raises(ValueError, match="valid boolean"):
        _install(monkeypatch, config_attrs={"sticky": "not-a-boolean"})


def test_create_default_lifetime_is_explicit(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    provider.acquire("thread-1", user_id="u1")
    assert client.create_kwargs[0]["max_duration"] == pytest.approx(4 * 60 * 60)
    provider.shutdown()


def test_create_terminates_the_microvm_when_readiness_fails(monkeypatch):
    client = _FakeClient(sandbox_factory=lambda: _FakeSandbox(wait_ready_error=RuntimeError("never became ready")))
    provider = _install(monkeypatch, client=client)
    with pytest.raises(RuntimeError, match="never became ready"):
        provider.acquire("thread-1", user_id="u1")
    # The session exists remotely even though create() failed — it must not leak.
    assert client.last_sandbox.closed is True
    assert provider._sandboxes == {}
    provider.shutdown()


def test_create_survives_bootstrap_failure(monkeypatch, caplog):
    # Bootstrap is best-effort: the file APIs still work via the home remap, so a
    # non-zero bootstrap must warn, not fail the acquire.
    class _BootstrapFailSandbox(_FakeSandbox):
        def _run_script(self, script: str) -> _FakeResult:
            if "BOOTSTRAP_OK" in script:
                return _FakeResult(exit_code=1, stderr=b"permission denied")
            return super()._run_script(script)

    client = _FakeClient(sandbox_factory=lambda: _BootstrapFailSandbox())
    provider = _install(monkeypatch, client=client)
    with caplog.at_level("WARNING"):
        sid = provider.acquire("thread-1", user_id="u1")
    box = provider.get(sid)
    assert box is not None and not box.is_closed  # usable despite bootstrap failure
    assert any("bootstrap" in r.message.lower() for r in caplog.records)
    provider.shutdown()


def test_bootstrap_is_non_interactive_and_time_bounded(monkeypatch):
    # The bootstrap runs under the per-scope acquire lock, so it must not hang:
    # `sudo -n` fails fast instead of blocking on a password prompt, and the exec
    # carries a timeout so any other stall drops to the warning path.
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    provider.acquire("thread-1", user_id="u1")
    bootstrap = next(c for c in client.last_sandbox.exec_calls if "BOOTSTRAP_OK" in (c["argv"][2] if len(c["argv"]) > 2 else ""))
    assert "sudo -n ln -sfn" in bootstrap["argv"][2]
    # Pin the actual bounded value, not merely "some timeout": a regression to
    # timeout=0 (no timeout in some SDKs) would slip past an `is not None` check.
    assert bootstrap["timeout"] == _BOOTSTRAP_TIMEOUT
    provider.shutdown()


def test_timed_out_bootstrap_warns_even_with_success_marker(monkeypatch, caplog):
    class _TimedOutBootstrap(_FakeSandbox):
        def _run_script(self, script: str) -> _FakeResult:
            if "BOOTSTRAP_OK" in script:
                return _FakeResult(stdout=b"BOOTSTRAP_OK\n", timed_out=True)
            return super()._run_script(script)

    provider = _install(monkeypatch, client=_FakeClient(sandbox_factory=_TimedOutBootstrap))
    try:
        with caplog.at_level("WARNING"):
            sid = provider.acquire("thread-1", user_id="u1")
        assert provider.get(sid) is not None
        assert any("bootstrap" in r.message and "timed_out=True" in r.message for r in caplog.records)
    finally:
        provider.shutdown()


@pytest.mark.parametrize("timed_out,exit_code", [(True, 0), (False, 1)])
def test_warm_pool_rejects_unsuccessful_probe_with_ok_output(monkeypatch, caplog, timed_out, exit_code):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    try:
        sid = provider.acquire("thread-1", user_id="u1")
        first = client.last_sandbox
        provider.release(sid)
        monkeypatch.setattr(
            first,
            "_run_script",
            lambda script: _FakeResult(stdout=b"ok\n", exit_code=exit_code, timed_out=timed_out),
        )

        with caplog.at_level(logging.WARNING):
            assert provider.acquire("thread-1", user_id="u1") == sid
        assert client.last_sandbox is not first
        assert first.closed
        failure = next(record.message for record in caplog.records if "health check failed" in record.message)
        assert sid in failure
        assert "ok\n" in failure
        assert f"Exit Code: {124 if timed_out else exit_code}" in failure
    finally:
        provider.shutdown()


@pytest.mark.parametrize(
    "stdout,stderr",
    [
        (b"ok\n", b"sh: warning: setlocale: LC_ALL: cannot change locale\n"),
        (b"profile loaded\nok\n", b""),
        (
            b"profile loaded\nok\n",
            b"sh: warning: setlocale: LC_ALL: cannot change locale\n",
        ),
    ],
)
def test_warm_pool_reclaims_healthy_probe_with_shell_noise(monkeypatch, caplog, stdout, stderr):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    try:
        sid = provider.acquire("thread-1", user_id="u1")
        first = client.last_sandbox
        provider.release(sid)
        monkeypatch.setattr(
            first,
            "_run_script",
            lambda script: _FakeResult(stdout=stdout, stderr=stderr),
        )
        calls_before = len(first.exec_calls)

        with caplog.at_level(logging.WARNING):
            assert provider.acquire("thread-1", user_id="u1") == sid
        assert client.create_count == 1
        assert client.last_sandbox is first
        assert not first.closed
        assert len(first.exec_calls) == calls_before + 1
        assert first.exec_calls[-1]["argv"] == ("sh", "-lc", "echo ok")
        assert first.exec_calls[-1]["timeout"] == 10
        assert not any("health check" in record.message for record in caplog.records)
    finally:
        provider.shutdown()


@pytest.mark.parametrize("stdout", [b"not ok\n", b"ok-ish\n", b""])
def test_warm_pool_logs_probe_without_exact_success_line(monkeypatch, caplog, stdout):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    try:
        sid = provider.acquire("thread-1", user_id="u1")
        first = client.last_sandbox
        provider.release(sid)
        monkeypatch.setattr(first, "_run_script", lambda script: _FakeResult(stdout=stdout))

        with caplog.at_level(logging.WARNING):
            assert provider.acquire("thread-1", user_id="u1") == sid
        assert client.create_count == 2
        assert client.last_sandbox is not first
        assert first.closed
        output = stdout.decode() if stdout else "(no output)"
        assert any(f"Tenki warm-pool sandbox {sid} health check failed: {output}" == record.message for record in caplog.records)
    finally:
        provider.shutdown()


def test_warm_pool_rejects_probe_error_containing_success_line(monkeypatch, caplog):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    try:
        sid = provider.acquire("thread-1", user_id="u1")
        first = client.last_sandbox
        provider.release(sid)
        first.exec_error = RuntimeError("probe transport failed\nok")

        with caplog.at_level(logging.WARNING):
            assert provider.acquire("thread-1", user_id="u1") == sid
        assert client.create_count == 2
        assert client.last_sandbox is not first
        assert first.closed
        assert any(f"Tenki warm-pool sandbox {sid} health check failed: Error: probe transport failed\nok" == record.message for record in caplog.records)
    finally:
        provider.shutdown()


def test_release_parks_in_warm_pool(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid = provider.acquire("thread-1", user_id="u1")
    provider.release(sid)
    assert sid not in provider._sandboxes
    assert sid in provider._warm_pool
    sandbox, _ = provider._warm_pool[sid]
    assert not sandbox.is_closed  # microVM not terminated
    provider.shutdown()


def test_acquire_reclaims_from_warm_pool(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid1 = provider.acquire("thread-1", user_id="u1")
    provider.release(sid1)
    sid2 = provider.acquire("thread-1", user_id="u1")
    assert sid1 == sid2
    assert client.create_count == 1  # reused, not recreated
    assert sid2 in provider._sandboxes
    provider.shutdown()


def test_different_threads_dont_reclaim_each_other(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid_a = provider.acquire("thread-a", user_id="u1")
    provider.release(sid_a)
    sid_b = provider.acquire("thread-b", user_id="u1")
    assert sid_b != sid_a
    assert sid_a in provider._warm_pool
    assert sid_b in provider._sandboxes
    provider.shutdown()


def test_warm_pool_reclaim_failed_health_check_creates_new(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid1 = provider.acquire("thread-1", user_id="u1")
    provider.release(sid1)
    # Kill the warm sandbox so the health check fails.
    sandbox, _ = provider._warm_pool[sid1]
    sandbox.close()
    sid2 = provider.acquire("thread-1", user_id="u1")
    assert sid2 == sid1  # same deterministic id
    assert client.create_count == 2  # a fresh sandbox was created
    replacement = provider.get(sid2)
    assert replacement is not None and not replacement.is_closed
    provider.shutdown()


def test_terminal_failure_evicts_active_sandbox(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid = provider.acquire("thread-1", user_id="u1")
    box = provider.get(sid)
    assert box is not None
    # Only fail command-time, not the create-time mkdir bootstrap.
    client.last_sandbox.exec_error = _FakeSessionTerminatedError("gone")
    box.execute_command("echo hi")  # terminal failure → invalidate
    assert provider.get(sid) is None
    provider.shutdown()


def test_concurrent_same_thread_acquire_creates_one_sandbox(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    original_create = provider._create_sandbox
    create_started = threading.Event()

    def slow_create(sandbox_id: str):
        create_started.set()
        time.sleep(0.1)
        return original_create(sandbox_id)

    provider._create_sandbox = slow_create  # type: ignore[method-assign]
    results: list[str] = []

    def worker():
        results.append(provider.acquire("thread-1", user_id="u1"))

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert create_started.wait(timeout=2)
    second.start()
    first.join(timeout=2)
    second.join(timeout=2)

    assert len(results) == 2
    assert results[0] == results[1]
    assert client.create_count == 1
    provider.shutdown()


def test_release_during_shutdown_closes_instead_of_reparking(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid = provider.acquire("thread-1", user_id="u1")
    box = provider._sandboxes[sid]
    with provider._lock:
        provider._shutdown_called = True
    provider.release(sid)
    assert sid not in provider._sandboxes
    assert sid not in provider._warm_pool
    assert box.is_closed


def test_reset_parks_running_for_later_cleanup(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid_active = provider.acquire("thread-active", user_id="u1")
    sid_warm = provider.acquire("thread-warm", user_id="u1")
    provider.release(sid_warm)
    active_box = provider._sandboxes[sid_active]
    provider.reset()
    assert provider._sandboxes == {}
    assert provider._warm_pool[sid_active][0] is active_box
    assert provider._thread_sandboxes == {}
    assert not active_box.is_closed
    provider.shutdown()
    assert active_box.is_closed


def test_reset_parks_running_with_monotonic_timestamp_for_idle_cleanup(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid_active = provider.acquire("thread-active", user_id="u1")
    active_box = provider._sandboxes[sid_active]
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(time, "time", lambda: 1_000_000.0)

    provider.reset()
    assert provider._sandboxes == {}
    assert provider._warm_pool[sid_active] == (active_box, 100.0)

    # Ten elapsed monotonic seconds exceed the configured timeout even though
    # the wall clock moves backwards. This is the reset writer missed by #6996.
    monkeypatch.setattr(time, "monotonic", lambda: 110.0)
    monkeypatch.setattr(time, "time", lambda: -1_000_000.0)
    provider._reap_expired_warm(idle_timeout=5)

    assert sid_active not in provider._warm_pool
    assert active_box.is_closed
    provider.shutdown()


def test_idle_reaper_destroys_expired_warm(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(TenkiSandboxProvider, "IDLE_CHECK_INTERVAL", 0.1)
    provider = _install(monkeypatch, client=client)
    sid = provider.acquire("thread-1", user_id="u1")
    provider.release(sid)
    warm_box = provider._warm_pool[sid][0]
    provider._warm_pool[sid] = (warm_box, time.monotonic() - 9999)
    time.sleep(0.3)
    assert sid not in provider._warm_pool
    assert warm_box.is_closed
    provider.shutdown()


def test_replica_enforcement_evicts_oldest_warm(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client, config_attrs={"replicas": 2})
    sid_a = provider.acquire("thread-a", user_id="u1")
    provider.release(sid_a)
    sid_b = provider.acquire("thread-b", user_id="u1")
    provider.release(sid_b)
    box_a = provider._warm_pool[sid_a][0]
    provider._warm_pool[sid_a] = (box_a, time.monotonic() - 100)
    provider._warm_pool[sid_b] = (provider._warm_pool[sid_b][0], time.monotonic())
    provider.acquire("thread-c", user_id="u1")
    assert sid_a not in provider._warm_pool
    assert box_a.is_closed
    assert sid_b in provider._warm_pool
    provider.shutdown()


def test_shutdown_destroys_all_and_stops_reaper(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    sid_active = provider.acquire("thread-1", user_id="u1")
    sid_warm = provider.acquire("thread-2", user_id="u1")
    provider.release(sid_warm)
    box_active = provider._sandboxes[sid_active]
    box_warm = provider._warm_pool[sid_warm][0]
    checker = provider._idle_checker_thread
    provider.shutdown()
    assert provider._idle_checker_stop.is_set()
    assert checker is not None and not checker.is_alive()
    assert box_active.is_closed and box_warm.is_closed
    assert provider._sandboxes == {} and provider._warm_pool == {}


# ── Provider: scope resolution ─────────────────────────────────────────


def test_scope_auto_resolves_single_workspace(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client)
    provider.acquire("thread-1", user_id="u1")
    assert client.create_kwargs[0]["workspace_id"] == "ws1"
    provider.shutdown()


def test_explicit_workspace_id_skips_lookup(monkeypatch):
    client = _FakeClient()
    provider = _install(monkeypatch, client=client, config_attrs={"workspace_id": "explicit"})
    provider.acquire("thread-1", user_id="u1")
    assert client.create_kwargs[0]["workspace_id"] == "explicit"
    provider.shutdown()


def test_ambiguous_workspace_raises(monkeypatch):
    client = _FakeClient(workspaces=[_FakeWorkspace("ws1", "A"), _FakeWorkspace("ws2", "B")])
    provider = _install(monkeypatch, client=client)
    with pytest.raises(ValueError, match="workspace_id"):
        provider.acquire("thread-1", user_id="u1")
    provider.shutdown()


def test_stale_project_id_is_ignored_with_a_warning(monkeypatch, caplog):
    """A 0.4.0-era config keeps booting; the dead key says so instead of going quiet.

    SandboxConfig is ``extra="allow"``, so an unread project_id would sit in
    config.yaml scoping nothing. It also used to short-circuit the identity
    lookup, so silently dropping it changes how scope resolves.
    """
    client = _FakeClient()
    with caplog.at_level(logging.WARNING, logger="deerflow.community.tenki.provider"):
        provider = _install(monkeypatch, client=client, config_attrs={"project_id": "proj_legacy"})
    assert "sandbox.project_id is ignored" in caplog.text
    provider.acquire("thread-1", user_id="u1")
    assert "project_id" not in client.create_kwargs[0]
    assert client.create_kwargs[0]["workspace_id"] == "ws1"
    provider.shutdown()


def test_create_rejects_project_id_like_the_real_sdk(monkeypatch):
    """Guards the hole that let the 1.x break through: the old double took **kwargs.

    tenki 1.0.2's Client.create is keyword-only with no **kwargs, so a stray
    project_id raises TypeError. The double must do the same or a provider that
    cannot create a sandbox goes on passing its tests.
    """
    client = _FakeClient()
    with pytest.raises(TypeError, match="project_id"):
        client.create(name="n", workspace_id="ws1", project_id="proj1")


# ── Live integration (opt-in) ──────────────────────────────────────────


@pytest.mark.skipif(
    not os.getenv("TENKI_API_KEY") and not os.getenv("TENKI_AUTH_TOKEN"),
    reason="requires a real Tenki API key (TENKI_API_KEY); network integration test",
)
def test_integration_real_sandbox(monkeypatch):
    monkeypatch.setattr("deerflow.community.tenki.provider.get_app_config", lambda: _stub_config())
    provider = TenkiSandboxProvider()
    try:
        sid = provider.acquire("it-thread", user_id="it-user")
        box = provider.get(sid)
        assert box is not None
        assert "42" in box.execute_command("python3 -c 'print(6 * 7)'")
        box.write_file("/mnt/user-data/workspace/it.txt", "tenki-e2e")
        assert box.read_file("/mnt/user-data/workspace/it.txt") == "tenki-e2e"
    finally:
        provider.shutdown()


def test_sandbox_id_matches_shared_identity():
    from deerflow.sandbox.identity import derive_sandbox_scope_token

    assert TenkiSandboxProvider._sandbox_id("t-1", "u-1") == derive_sandbox_scope_token(user_id="u-1", thread_id="t-1")
    assert TenkiSandboxProvider._sandbox_id("t-1", "") == derive_sandbox_scope_token(user_id="", thread_id="t-1")


def test_list_dir_raises_when_find_returns_no_entries() -> None:
    box = TenkiSandbox("sb", _FakeSandbox())

    with pytest.raises(FileNotFoundError):
        box.list_dir("/mnt/user-data/missing")


def test_list_dir_raises_oserror_when_find_exit_is_not_missing_path() -> None:
    # find exit 1 is "start point absent"; 127 (no binary) must not look missing.
    box = TenkiSandbox("sb", _FakeSandbox())
    box._sh = lambda *args, **kwargs: _FakeResult(exit_code=127)

    with pytest.raises(OSError, match="exited with code 127"):
        box.list_dir("/mnt/user-data/workspace")


def test_list_dir_and_glob_preserve_trailing_space_in_filename() -> None:
    # "notes.txt " (trailing space) is a legal Linux filename; find prints it
    # verbatim, one entry per line, so a per-line strip() corrupts the name.
    box = TenkiSandbox("sb", _FakeSandbox())
    box.write_file("/mnt/user-data/workspace/notes.txt ", "payload\n")

    assert box.list_dir("/mnt/user-data/workspace") == ["/mnt/user-data/workspace/notes.txt "]

    found, truncated = box.glob("/mnt/user-data/workspace", "notes*")
    assert found == ["/mnt/user-data/workspace/notes.txt "]
    assert truncated is False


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


def _rs_box(tmp_path, monkeypatch, failing: str | None = None) -> TenkiSandbox:
    box = TenkiSandbox("sb", _FakeSandbox())
    shell_env = _rs_env(tmp_path, failing)

    def sh(script: str, env=None, timeout=None) -> _FakeResult:
        # ``sh -c`` (not ``-lc``) keeps a login profile from overriding the fake PATH.
        proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=shell_env, check=False)
        return _FakeResult(exit_code=proc.returncode, stdout=proc.stdout.encode(), stderr=proc.stderr.encode())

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
