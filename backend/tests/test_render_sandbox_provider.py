"""Render sandbox provider: adapter and lifecycle against a fake SDK client.

The fake keeps a per-sandbox in-memory filesystem and runs exec commands
through a small script table, so these tests need neither ``render`` nor a
network. ``test_integration_real_sandbox`` runs against a real Render sandbox
when ``DEER_FLOW_RUN_LIVE_TESTS=1``, ``RENDER_API_KEY`` and
``RENDER_WORKSPACE_ID`` are set.
"""

from __future__ import annotations

import errno
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from deerflow.community.render_sandbox import provider as provider_module
from deerflow.community.render_sandbox import sandbox as sandbox_module
from deerflow.community.render_sandbox.provider import RenderSandboxProvider
from deerflow.community.render_sandbox.sandbox import ExecResult, RenderSandbox, _build_command
from deerflow.sandbox.read_failure import ReadFailureText

# ── fakes ───────────────────────────────────────────────────────────────


class SandboxNotFoundError(Exception):
    pass


class SandboxEndedError(Exception):
    pass


class SandboxFileNotFoundError(Exception):
    pass


class _Output(SimpleNamespace):
    pass


class _Exit(SimpleNamespace):
    pass


class FakeClient:
    """Stands in for ``render.sandbox.client_sync.SyncSandboxClient``."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, bytes]] = {}
        self.commands: list[tuple[str, str]] = []
        self.created: list[dict] = []
        self.terminated: list[str] = []
        self.exec_result = None  # (stdout, stderr, exit_code) override
        self.exec_error: Exception | None = None
        self.copy_error: Exception | None = None
        self.terminate_error: Exception | None = None
        self.wait_error: Exception | None = None
        self._n = 0

    # lifecycle
    def create(self, **kwargs):
        self._n += 1
        sid = f"sbx-{self._n}"
        self.created.append({"id": sid, **kwargs})
        self.files[sid] = {}
        return SimpleNamespace(id=sid, status="creating")

    def wait_until_running(self, sandbox_id, **kwargs):
        if self.wait_error:
            raise self.wait_error
        return SimpleNamespace(id=sandbox_id, status="running")

    def terminate(self, sandbox_id):
        if self.terminate_error:
            raise self.terminate_error
        self.terminated.append(sandbox_id)

    # data plane
    def exec(self, sandbox_id, command):
        self.commands.append((sandbox_id, command))
        if self.exec_error:
            raise self.exec_error
        if self.exec_result is not None:
            stdout, stderr, code = self.exec_result
        else:
            stdout, stderr, code = self._run(sandbox_id, command)
        events = []
        if stdout:
            events.append(_Output(stream="stdout", data=stdout))
        if stderr:
            events.append(_Output(stream="stderr", data=stderr))
        events.append(_Exit(exit_code=code))
        return iter(events)

    def _run(self, sid, command):
        fs = self.files[sid]
        if "BOOTSTRAP_OK" in command:
            return "BOOTSTRAP_OK\n", "", 0
        if "echo ok" in command:
            return "ok\n", "", 0
        m = re.search(r"\[ -f (\S+) \] \|\|", command)
        if m and "mktemp" in command:
            path = shlex.split(m.group(1))[0]
            if path not in fs:
                return "", f"No such file: {path}\n", 3
            limit = int(re.search(r"head -c (\d+)", command).group(1))
            staged = f"/tmp/.deerflow-dl.{len(fs)}"
            fs[staged] = fs[path][:limit]
            return staged, "", 0
        m = re.search(r"cat (\S+) >> (\S+);", command)
        if m:
            staged, target = (shlex.split(x)[0] for x in m.groups())
            fs[target] = fs.get(target, b"") + fs.pop(staged)
            return "", "", 0
        if command.startswith("rm -f "):
            fs.pop(shlex.split(command[6:])[0], None)
            return "", "", 0
        return "ran\n", "", 0

    def copy_to(self, sandbox_id, local_path, remote_path):
        if self.copy_error:
            raise self.copy_error
        with open(local_path, "rb") as fh:
            self.files[sandbox_id][remote_path] = fh.read()

    def copy_from(self, sandbox_id, remote_path, local_path):
        if self.copy_error:
            raise self.copy_error
        fs = self.files[sandbox_id]
        if remote_path not in fs:
            if any(p.startswith(remote_path.rstrip("/") + "/") for p in fs):
                os.makedirs(local_path)
                return local_path
            raise SandboxFileNotFoundError(remote_path)
        with open(local_path, "wb") as fh:
            fh.write(fs[remote_path])
        return local_path


def _box(client: FakeClient | None = None, **kwargs) -> tuple[RenderSandbox, FakeClient]:
    client = client or FakeClient()
    client.files.setdefault("sbx-test", {})
    return RenderSandbox("sb", client, "sbx-test", **kwargs), client


@pytest.fixture
def provider(monkeypatch):
    client = FakeClient()
    config = SimpleNamespace(sandbox=SimpleNamespace(api_key="rnd_test", workspace_id="tea-test", idle_timeout=0, environment={"PYTHONUNBUFFERED": "1"}))
    monkeypatch.setattr(provider_module, "get_app_config", lambda: config)
    monkeypatch.setattr(provider_module.atexit, "register", lambda fn: None)
    prov = RenderSandboxProvider()
    prov._client = client
    yield prov, client
    prov._shutdown_complete = True


# ── command building ────────────────────────────────────────────────────


def test_build_command_exports_quoted_env_and_wraps_timeout():
    cmd = _build_command("echo $A", {"A": "x y'z"}, 2.5)
    lines = cmd.split("\n")
    assert lines[0] == "export A='x y'\"'\"'z'"
    assert lines[1] == "exec timeout -k 5s 3s bash -c 'echo $A'"


def test_build_command_without_timeout_runs_script_directly():
    assert _build_command("ls", None, None) == "ls"


@pytest.mark.skipif(os.name != "posix" or shutil.which("timeout") is None, reason="needs bash and coreutils timeout")
def test_build_command_runs_in_bash_with_env_and_timeout():
    cmd = _build_command('printf %s "$A"', {"A": "a b"}, 5)
    assert subprocess.run(["bash", "-c", cmd], capture_output=True, text=True).stdout == "a b"
    slow = subprocess.run(["bash", "-c", _build_command("sleep 5", None, 1)])
    assert slow.returncode == 124


# ── execute_command ─────────────────────────────────────────────────────


def test_execute_command_merges_default_and_call_env():
    box, client = _box(default_env={"A": "1", "B": "2"})
    assert box.execute_command("echo", env={"B": "3"}) == "ran\n"
    command = client.commands[-1][1]
    assert "export A=1" in command and "export B=3" in command and "export B=2" not in command


def test_execute_command_rejects_invalid_env_key():
    box, _ = _box()
    with pytest.raises(ValueError):
        box.execute_command("echo", env={"bad-key": "x"})


def test_execute_command_formats_streams_and_exit_code():
    box, client = _box()
    client.exec_result = ("out", "err", 2)
    assert box.execute_command("x") == "out\nerr\nExit Code: 2"
    client.exec_result = ("", "", 1)
    assert box.execute_command("x") == "Command exited with code 1"
    client.exec_result = ("", "", 0)
    assert box.execute_command("x") == "(no output)"


def test_execute_command_reports_timeout_and_keeps_output():
    box, client = _box()
    client.exec_result = ("partial", "", 124)
    assert box.execute_command("sleep 9", timeout=1) == "partial\nError: command timed out\nExit Code: 124"
    # Without a timeout, exit 124 is just the command's own exit code.
    assert box.execute_command("exit 124") == "partial\nExit Code: 124"


def test_execute_command_returns_errors_as_text_and_evicts_only_on_terminal():
    calls = []
    box, client = _box(on_terminal_failure=lambda sid, reason: calls.append(sid))
    client.exec_error = TimeoutError("read timed out")
    assert box.execute_command("x").startswith("Error: read timed out")
    assert calls == []
    client.exec_error = SandboxEndedError("terminated")
    assert box.execute_command("x").startswith("Error:")
    assert calls == ["sb"]


def _hanging_exec(release: threading.Event, *events):
    """An exec stream that yields ``events`` and then blocks until released."""

    def stream(sandbox_id, command):
        yield from events
        release.wait(10)

    return stream


def test_exec_watchdog_returns_partial_output_when_stream_never_ends(monkeypatch):
    monkeypatch.setattr(sandbox_module, "_KILL_GRACE_SECONDS", 0)
    monkeypatch.setattr(sandbox_module, "_WATCHDOG_SLACK_SECONDS", 0.2)
    box, client = _box()
    release = threading.Event()
    client.exec = _hanging_exec(release, _Output(stream="stdout", data="partial"))
    started = time.monotonic()
    try:
        assert box.execute_command("setsid sleep 999 &", timeout=0.1) == "partial\nError: command timed out\nExit Code: 124"
    finally:
        release.set()
    assert time.monotonic() - started < 5


def test_exec_watchdog_raises_stream_errors_in_caller_thread(monkeypatch):
    calls = []
    box, client = _box(on_terminal_failure=lambda sid, reason: calls.append(reason))

    def stream(sandbox_id, command):
        yield _Output(stream="stdout", data="x")
        raise SandboxEndedError("ended")

    client.exec = stream
    assert box.execute_command("x", timeout=5).startswith("Error: ended")
    assert calls == ["ended"]


def test_closed_sandbox_refuses_work():
    box, client = _box()
    box.close()
    assert box.execute_command("x") == "Error: sandbox has been closed"
    assert client.terminated == ["sbx-test"]


# ── close ───────────────────────────────────────────────────────────────


def test_close_is_idempotent_and_failure_stays_retryable():
    box, client = _box()
    client.terminate_error = RuntimeError("503")
    with pytest.raises(RuntimeError):
        box.close()
    assert not box.is_closed
    client.terminate_error = None
    box.close()
    box.close()
    assert client.terminated == ["sbx-test"]


def test_close_treats_missing_sandbox_as_gone():
    box, client = _box()
    client.terminate_error = SandboxNotFoundError("gone")
    box.close()
    assert box.is_closed


# ── files ───────────────────────────────────────────────────────────────


def test_write_and_read_round_trip_binary_safe():
    box, client = _box()
    box.write_file("/mnt/user-data/workspace/a.txt", "héllo\nworld")
    assert box.read_file("/mnt/user-data/workspace/a.txt") == "héllo\nworld"
    box.update_file("/mnt/user-data/outputs/b.bin", bytes(range(256)))
    assert client.files["sbx-test"]["/mnt/user-data/outputs/b.bin"] == bytes(range(256))


def test_read_file_ranges_and_missing_file_marker():
    box, _ = _box()
    box.write_file("/mnt/user-data/f", "1\n2\n3\n4")
    assert box.read_file("/mnt/user-data/f", start_line=2, end_line=3) == "2\n3"
    missing = box.read_file("/mnt/user-data/nope")
    assert isinstance(missing, ReadFailureText)
    assert missing.startswith("Error:")


def test_read_file_raises_on_non_utf8():
    box, client = _box()
    client.files["sbx-test"]["/mnt/user-data/x"] = b"\xff\xfe"
    with pytest.raises(UnicodeDecodeError):
        box.read_file("/mnt/user-data/x")


def test_read_file_on_directory_is_a_marked_failure():
    box, _ = _box()
    box.write_file("/mnt/user-data/dir/f", "x")
    assert isinstance(box.read_file("/mnt/user-data/dir"), ReadFailureText)


def test_append_concatenates_in_sandbox_and_cleans_staging():
    box, client = _box()
    box.write_file("/mnt/user-data/log", "a")
    box.write_file("/mnt/user-data/log", "b", append=True)
    box.write_file("/mnt/user-data/new", "c", append=True)
    fs = client.files["sbx-test"]
    assert fs["/mnt/user-data/log"] == b"ab"
    assert fs["/mnt/user-data/new"] == b"c"
    assert not [p for p in fs if p.startswith("/tmp/")]


def test_traversal_is_rejected():
    box, _ = _box()
    with pytest.raises(PermissionError):
        box.write_file("/mnt/user-data/../etc/passwd", "x")


def test_download_file_round_trip_and_cleans_staging():
    box, client = _box()
    client.files["sbx-test"]["/mnt/user-data/outputs/i.png"] = b"\x89PNG"
    assert box.download_file("/mnt/user-data/outputs/i.png") == b"\x89PNG"
    assert not [p for p in client.files["sbx-test"] if p.startswith("/tmp/")]


@pytest.mark.parametrize("size", [0, 4, 5, 9])
def test_download_file_enforces_cap_on_received_bytes(size):
    box, client = _box()
    client.files["sbx-test"]["/mnt/user-data/outputs/f"] = b"x" * size
    if size > 4:
        with pytest.raises(OSError) as error:
            box.download_file("/mnt/user-data/outputs/f", max_bytes=4)
        assert error.value.errno == errno.EFBIG
        # Staging copied at most limit + 1 bytes out of the sandbox.
        assert all(len(b) <= 5 for p, b in client.files["sbx-test"].items() if p.startswith("/tmp/"))
    else:
        assert box.download_file("/mnt/user-data/outputs/f", max_bytes=4) == b"x" * size


@pytest.mark.parametrize("max_bytes", [None, 100 * 1024 * 1024 + 1])
def test_caller_cannot_raise_default_download_ceiling(max_bytes):
    from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT

    box, client = _box()
    client.files["sbx-test"]["/mnt/user-data/outputs/f"] = b""
    box.download_file("/mnt/user-data/outputs/f", max_bytes=max_bytes)
    staged = [c for _, c in client.commands if "head -c" in c]
    assert f"head -c {DEFAULT_DOWNLOAD_LIMIT + 1} " in staged[-1]


def test_download_file_guards_and_missing_file():
    box, client = _box()
    with pytest.raises(PermissionError):
        box.download_file("/etc/passwd")
    with pytest.raises(PermissionError):
        box.download_file("/mnt/user-data/../etc/passwd")
    with pytest.raises(OSError) as error:
        box.download_file("/mnt/user-data/outputs/missing")
    assert error.value.errno == errno.ENOENT


@pytest.mark.skipif(os.name != "posix" or shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("name", ['a"b.png', "$(touch pwned).png", "a'b c.png"])
def test_download_staging_treats_filename_as_data(tmp_path, name):
    box, client = _box()
    client.exec_result = ("", "", 0)
    box_path = f"/mnt/user-data/outputs/{name}"
    try:
        box.download_file(box_path)
    except OSError:
        pass
    stage = next(c for _, c in client.commands if "mktemp" in c)
    # Run the staging script against a real directory: a missing file reports
    # its name verbatim and runs no substitution; a present file stages.
    local = tmp_path / "outputs" / name
    script = stage.replace(shlex.quote(box_path), shlex.quote(str(local)))
    missing = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert missing.returncode == 3
    assert missing.stderr == f"No such file: {local}\n"
    assert not (tmp_path / "pwned").exists()
    local.parent.mkdir()
    local.write_bytes(b"png")
    present = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True)
    assert present.returncode == 0, present.stderr
    staged = present.stdout
    try:
        assert open(staged, "rb").read() == b"png"
    finally:
        os.unlink(staged)


def test_copy_terminal_failure_evicts():
    calls = []
    box, client = _box(on_terminal_failure=lambda sid, reason: calls.append(reason))
    client.copy_error = SandboxNotFoundError("gone")
    with pytest.raises(SandboxNotFoundError):
        box.write_file("/mnt/user-data/a", "x")
    assert calls == ["gone"]


# ── search ──────────────────────────────────────────────────────────────


def test_glob_and_grep_parse_shell_output(monkeypatch):
    box, _ = _box()
    root = "/mnt/user-data/workspace"
    monkeypatch.setattr(box, "_sh", lambda script, **kw: ExecResult(f"{root}/a.py\n{root}/b.txt\n\n__DF_SEARCH_STATUS__:0\n", "", 0))
    matches, truncated = box.glob(root, "*.py")
    assert matches == [f"{root}/a.py"] and not truncated
    monkeypatch.setattr(box, "_sh", lambda script, **kw: ExecResult(f"{root}/a.py:3:import os\n\n__DF_SEARCH_STATUS__:0\n", "", 0))
    hits, _ = box.grep(root, "import")
    assert [(h.path, h.line_number, h.line) for h in hits] == [(f"{root}/a.py", 3, "import os")]


def test_grep_uses_fixed_strings_for_literal(monkeypatch):
    box, _ = _box()
    seen = []
    monkeypatch.setattr(box, "_sh", lambda script, **kw: seen.append(script) or ExecResult("__DF_SEARCH_STATUS__:1\n", "", 0))
    box.grep("/mnt/user-data", "a.b", literal=True)
    assert " -F " in seen[0] and " -H " in seen[0]


# ── provider lifecycle ──────────────────────────────────────────────────


def test_acquire_creates_named_sandbox_with_lifetime_and_bootstraps(provider):
    prov, client = provider
    sid = prov.acquire("thread-1", user_id="u1")
    created = client.created[0]
    assert created["name"] == f"deer-flow-{sid}"
    assert created["timeout_seconds"] == provider_module.DEFAULT_MAX_DURATION
    assert created["wait"] is False
    assert created["env"] == {"PYTHONUNBUFFERED": "1"}
    assert any("BOOTSTRAP_OK" in c for _, c in client.commands)
    assert prov.acquire("thread-1", user_id="u1") == sid
    assert len(client.created) == 1


def test_zero_max_duration_leaves_lifetime_to_render(provider):
    prov, client = provider
    prov._config["max_duration"] = 0
    prov.acquire("t", user_id="u")
    assert "timeout_seconds" not in client.created[0]


def test_sandbox_id_isolates_users(provider):
    prov, _ = provider
    assert prov.acquire("t", user_id="a") != prov.acquire("t", user_id="b")


def test_release_parks_and_reacquire_reclaims(provider):
    prov, client = provider
    sid = prov.acquire("t", user_id="u")
    prov.release(sid)
    assert prov.get(sid) is None
    assert prov.acquire("t", user_id="u") == sid
    assert len(client.created) == 1 and client.terminated == []


def test_readiness_failure_terminates_new_sandbox(provider):
    prov, client = provider
    client.wait_error = RuntimeError("errored")
    with pytest.raises(RuntimeError):
        prov.acquire("t", user_id="u")
    assert client.terminated == ["sbx-1"]


def test_terminal_failure_evicts_and_next_acquire_recreates(provider):
    prov, client = provider
    sid = prov.acquire("t", user_id="u")
    client.exec_error = SandboxEndedError("ended")
    prov.get(sid).execute_command("x")
    assert prov.get(sid) is None and client.terminated == ["sbx-1"]
    client.exec_error = None
    prov.acquire("t", user_id="u")
    assert len(client.created) == 2


def test_shutdown_terminates_active_and_warm(provider):
    prov, client = provider
    a = prov.acquire("a", user_id="u")
    prov.acquire("b", user_id="u")
    prov.release(a)
    prov.shutdown()
    assert sorted(client.terminated) == ["sbx-1", "sbx-2"]
    with pytest.raises(RuntimeError):
        prov.acquire("c", user_id="u")


def test_load_config_rejects_invalid_environment_key(monkeypatch):
    config = SimpleNamespace(sandbox=SimpleNamespace(environment={"bad-key": "x"}))
    monkeypatch.setattr(provider_module, "get_app_config", lambda: config)
    with pytest.raises(ValueError):
        RenderSandboxProvider()


# ── live ────────────────────────────────────────────────────────────────


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("DEER_FLOW_RUN_LIVE_TESTS") != "1", reason="Set DEER_FLOW_RUN_LIVE_TESTS=1 to run live tests with real external APIs")
@pytest.mark.skipif(not (os.environ.get("RENDER_API_KEY") and os.environ.get("RENDER_WORKSPACE_ID")), reason="needs RENDER_API_KEY and RENDER_WORKSPACE_ID")
def test_integration_real_sandbox(monkeypatch):
    pytest.importorskip("render")
    config = SimpleNamespace(sandbox=SimpleNamespace(idle_timeout=0, max_duration=900))
    monkeypatch.setattr(provider_module, "get_app_config", lambda: config)
    prov = RenderSandboxProvider()
    try:
        sid = prov.acquire("live-thread", user_id="live-user")
        box = prov.get(sid)
        assert box.execute_command("echo $HELLO", env={"HELLO": "world"}).strip() == "world"
        assert "Exit Code: 124" in box.execute_command("sleep 30", timeout=2)
        box.write_file("/mnt/user-data/workspace/a.txt", "one\n")
        box.write_file("/mnt/user-data/workspace/a.txt", "two\n", append=True)
        assert box.read_file("/mnt/user-data/workspace/a.txt") == "one\ntwo\n"
        box.update_file("/mnt/user-data/outputs/b.bin", bytes(range(256)))
        assert box.download_file("/mnt/user-data/outputs/b.bin") == bytes(range(256))
        assert "/mnt/user-data/workspace/a.txt" in box.list_dir("/mnt/user-data/workspace")
        assert box.glob("/mnt/user-data", "**/*.txt")[0] == ["/mnt/user-data/workspace/a.txt"]
        assert [m.line_number for m in box.grep("/mnt/user-data/workspace", "two")[0]] == [2]
        prov.release(sid)
        assert prov.acquire("live-thread", user_id="live-user") == sid
    finally:
        prov.shutdown()


def test_tempfile_module_is_used_for_staging():
    # Guards the assumption the adapter relies on: staging dirs are removed.
    before = set(os.listdir(tempfile.gettempdir()))
    box, _ = _box()
    box.write_file("/mnt/user-data/z", "z")
    box.read_file("/mnt/user-data/z")
    leaked = [n for n in set(os.listdir(tempfile.gettempdir())) - before if n.startswith("deerflow-render-")]
    assert leaked == []
