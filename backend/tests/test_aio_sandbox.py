"""Tests for AioSandbox concurrent command serialization (#1433)."""

import errno
import json
import logging
import os
import shlex
import subprocess
import sys
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from support.scaling import LINEAR_LIMIT, growth


class _TeardownFirstScopeLock:
    """Let teardown clean a scope before one already-admitted waiter runs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.command_waiting = threading.Event()
        self.allow_command = threading.Event()
        self.command_done = threading.Event()

    def __enter__(self):
        if threading.current_thread().name == "queued-command":
            self.command_waiting.set()
            self.allow_command.wait(timeout=2)
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._lock.release()
        if threading.current_thread().name == "scope-teardown":
            self.allow_command.set()
            self.command_done.wait(timeout=2)


def test_local_sandbox_client_bypasses_environment_proxy():
    """Local sandbox API calls must not inherit HTTP_PROXY (#3441)."""
    from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

    sentinel_httpx = MagicMock()
    with (
        patch("deerflow.community.aio_sandbox.aio_sandbox.httpx.Client", return_value=sentinel_httpx) as client_cls,
        patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient") as sdk_cls,
    ):
        AioSandbox(id="test-sandbox", base_url="http://host.docker.internal:8080")

    client_cls.assert_called_once_with(timeout=600, follow_redirects=True, trust_env=False)
    sdk_cls.assert_called_once_with(
        base_url="http://host.docker.internal:8080",
        timeout=600,
        httpx_client=sentinel_httpx,
    )


def test_local_sandbox_client_forwards_trusted_relay_headers():
    from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

    sentinel_httpx = MagicMock()
    headers = {"X-DeerFlow-Relay-Token": "secret-token"}
    with (
        patch("deerflow.community.aio_sandbox.aio_sandbox.httpx.Client", return_value=sentinel_httpx),
        patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient") as sdk_cls,
    ):
        AioSandbox(
            id="test-sandbox",
            base_url="http://host.docker.internal:8080",
            request_headers=headers,
        )

    sdk_cls.assert_called_once_with(
        base_url="http://host.docker.internal:8080",
        timeout=600,
        headers=headers,
        httpx_client=sentinel_httpx,
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "https://sandbox.example.com",
        "http://8.8.8.8:8080",
        "http://[2606:4700:4700::1111]:8080",
    ],
)
def test_external_sandbox_client_keeps_environment_proxy_support(base_url: str):
    """Externally hosted sandbox URLs retain the SDK's default proxy behavior."""
    from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

    with (
        patch("deerflow.community.aio_sandbox.aio_sandbox.httpx.Client") as client_cls,
        patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient") as sdk_cls,
    ):
        AioSandbox(id="test-sandbox", base_url=base_url)

    client_cls.assert_not_called()
    sdk_cls.assert_called_once_with(base_url=base_url, timeout=600)


@pytest.fixture()
def sandbox():
    """Create an AioSandbox with a mocked client."""
    with patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient"):
        from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

        sb = AioSandbox(id="test-sandbox", base_url="http://localhost:8080")
        return sb


def test_lark_cli_broker_defaults_to_unverified(sandbox):
    """The constructor default must stay None (unverified).

    False would mean "attested non-broker" and authorize the plaintext
    credential-mount overlay, so a construction site that forgets to thread
    the attested value must fail closed instead (#6436 review).
    """
    assert sandbox.lark_cli_broker is None


def test_sandbox_info_from_dict_keeps_missing_broker_attestation_unverified():
    """A legacy record without the field must rehydrate as unverified (None),
    never as attested non-broker — otherwise a future persistence path would
    silently undo the fail-closed contract (#6436 review)."""
    from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo

    info = SandboxInfo.from_dict({"sandbox_id": "s", "sandbox_url": "http://x"})
    assert info.lark_cli_broker is None
    assert SandboxInfo.from_dict({"sandbox_id": "s", "sandbox_url": "http://x", "lark_cli_broker": False}).lark_cli_broker is False


def test_exec_command_appends_exit_marker_when_failure_has_output(sandbox):
    """The legacy exec path must propagate the structured exit_code into the
    output text (LocalSandbox parity) instead of discarding it."""
    sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="5 passed, 1 error\n", exit_code=1)))

    assert sandbox.execute_command("make test") == "5 passed, 1 error\n\nExit Code: 1"


def test_bash_exec_appends_exit_marker_when_failure_has_output(sandbox):
    """The bash.exec (env-bearing) path must propagate exit_code the same way."""
    sandbox._client.bash.exec = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(stdout="5 passed, 1 error\n", stderr="", exit_code=1)))

    assert sandbox.execute_command("make test", env={"A": "1"}) == "5 passed, 1 error\n\nExit Code: 1"


def _execute_with_open_session_stdin(command, env=None, *, shell="/bin/sh", terminal=False, **_kwargs):
    terminal_fds = None
    if terminal:
        import pty

        terminal_fds = pty.openpty()
    proc = subprocess.Popen(
        [shell, "-c", command],
        stdin=terminal_fds[1] if terminal_fds else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, **(env or {})},
    )
    try:
        # communicate() would close the inherited session stdin and mask the bug.
        proc.wait(timeout=5)
        stdout = proc.stdout.read().decode()
        return SimpleNamespace(data=SimpleNamespace(output=stdout, stdout=stdout, stderr=proc.stderr.read().decode(), exit_code=proc.returncode))
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()
        if terminal_fds:
            for fd in terminal_fds:
                os.close(fd)


@pytest.mark.skipif(os.name == "nt", reason="executes the POSIX sandbox shell transport")
@pytest.mark.parametrize("input_kind", ["session", "pipeline", "heredoc", "file"])
@pytest.mark.parametrize("execution_path", ["shell", "scope", "env"])
def test_command_preserves_transport_stdin_and_explicit_input(sandbox, tmp_path, input_kind, execution_path):
    """Model the actual AIO transports: shell PTY versus bash.exec's open pipe."""
    from deerflow.integrations.lark_broker import LARK_BROKER_URL_ENV

    # The shim ignores terminal input, while explicit input is drained to EOF.
    reader = f"{shlex.quote(sys.executable)} -c 'import sys; print(\"tty\" if sys.stdin.isatty() else repr(sys.stdin.read()))'"
    expected = "''\n" if execution_path == "env" else "tty\n"
    if input_kind == "pipeline":
        command = f"printf 'pipeline input' | {reader}"
        expected = "'pipeline input'\n"
    elif input_kind == "heredoc":
        command = f"{reader} <<'INPUT'\nheredoc input\nINPUT"
        expected = "'heredoc input\\n'\n"
    elif input_kind == "file":
        input_file = tmp_path / "input with spaces.txt"
        input_file.write_text("file input", encoding="utf-8")
        command = f"{reader} < {shlex.quote(str(input_file))}"
        expected = "'file input'\n"
    else:
        command = reader

    sandbox._client.bash.exec = _execute_with_open_session_stdin

    def execute_on_terminal(command, **kwargs):
        return _execute_with_open_session_stdin(command, terminal=True, **kwargs)

    sandbox._client.shell.exec_command = execute_on_terminal
    if execution_path == "env":
        result = sandbox.execute_command(command, env={LARK_BROKER_URL_ENV: "http://127.0.0.1:8788"})
        sandbox._client.bash.close_session.assert_called_once()
    elif execution_path == "scope":
        result = sandbox.execute_command_in_scope(command, scope_id="subagent")
    else:
        result = sandbox.execute_command(command)
    assert result == expected


@pytest.mark.skipif(os.name == "nt", reason="executes the Bash sandbox shell transport")
@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
@pytest.mark.parametrize("execution_path", ["shell", "scope", "env"])
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param("printf '%s' " + "\\" * 2, "\\", id="literal_backslash"),
        pytest.param("echo a \\\nb", "a b\n", id="internal_continuation"),
        pytest.param("printf '%s' '中文 \"quoted\" $HOME $(echo literal)'", '中文 "quoted" $HOME $(echo literal)', id="quoted_shell_characters"),
    ],
)
def test_command_preserves_line_continuations(sandbox, shell, execution_path, command, expected):
    """The transport delimiter must not become part of the original command."""

    def execute_in_shell(command, **kwargs):
        return _execute_with_open_session_stdin(command, shell=shell, **kwargs)

    sandbox._client.bash.exec = execute_in_shell
    sandbox._client.shell.exec_command = execute_in_shell
    if execution_path == "env":
        result = sandbox.execute_command(command, env={"REQUEST_VALUE": "present"})
    elif execution_path == "scope":
        result = sandbox.execute_command_in_scope(command, scope_id="subagent")
    else:
        result = sandbox.execute_command(command)
    assert result == expected


@pytest.mark.parametrize("execution_path", ["shell", "scope", "env"])
@pytest.mark.parametrize("command", ["echo a " + "\\", "printf '%s' " + "\\" * 3])
def test_command_delivers_trailing_backslash_unmodified(sandbox, execution_path, command):
    """A lone backslash at EOF is unspecified (bash drops it, dash keeps it),
    so assert the transport property instead: the command arrives byte-for-byte
    and nothing follows it that the backslash could consume."""
    delivered = []

    def capture(command, **kwargs):
        delivered.append(command)
        return SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0))

    sandbox._client.bash.exec = capture
    sandbox._client.shell.exec_command = capture
    if execution_path == "env":
        sandbox.execute_command(command, env={"REQUEST_VALUE": "present"})
        assert delivered == [f"exec < /dev/null\n{command}"]
    elif execution_path == "scope":
        sandbox.execute_command_in_scope(command, scope_id="subagent")
        assert delivered == [command]
    else:
        sandbox.execute_command(command)
        assert delivered == [command]


@pytest.mark.skipif(os.name == "nt", reason="executes the Bash sandbox shell transport")
@pytest.mark.parametrize("execution_path", ["shell", "scope", "env"])
@pytest.mark.parametrize(
    ("command", "expected", "exit_code"),
    [
        pytest.param("shopt -s extglob\ncase test.py in *.@(py|sh)) printf extglob-ok;; esac", "extglob-ok", 0, id="enable_extglob"),
        pytest.param("shopt -s expand_aliases\nalias project_status='printf alias-ok'\nproject_status", "alias-ok", 0, id="define_alias"),
        pytest.param("false | true\nprintf '%s' \"${PIPESTATUS[*]}\"", "1 0", 0, id="pipeline_status"),
        pytest.param("trap 'printf error-trap' ERR\nfalse", "error-trap", 1, id="error_trap"),
    ],
)
def test_command_preserves_bash_parsing_and_status(sandbox, execution_path, command, expected, exit_code):
    def execute_in_bash(command, **kwargs):
        return _execute_with_open_session_stdin(command, shell="/bin/bash", terminal=execution_path != "env", **kwargs)

    sandbox._client.bash.exec = execute_in_bash
    sandbox._client.shell.exec_command = execute_in_bash
    if execution_path == "env":
        result = sandbox.execute_command(command, env={"REQUEST_VALUE": "present"})
    elif execution_path == "scope":
        result = sandbox.execute_command_in_scope(command, scope_id="subagent")
    else:
        result = sandbox.execute_command(command)
    assert result == expected + (f"\nExit Code: {exit_code}" if exit_code else "")


@pytest.mark.skipif(os.name == "nt", reason="executes the POSIX sandbox shell transport")
def test_persistent_shell_preserves_session_state(sandbox, tmp_path):
    """PTY commands must not be rewritten or permanently close session fd0."""
    commands = []

    def record_command(command, **_kwargs):
        commands.append(command)
        return SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0))

    sandbox._client.shell.exec_command = record_command
    sandbox.execute_command(f"cd {shlex.quote(str(tmp_path))}; export SESSION_VALUE=preserved")
    sandbox.execute_command('printf "%s\\n" "$PWD" "$SESSION_VALUE"; exit 7')
    # Run the commands in one shell, as the persistent AIO session does.
    completed = subprocess.run(["/bin/sh", "-c", "\n".join(commands)], input=b"", capture_output=True, timeout=5)
    assert completed.returncode == 7
    assert completed.stdout.decode().splitlines() == [str(tmp_path), "preserved"]

    commands.clear()
    sandbox.execute_command("false")
    sandbox.execute_command('printf "%s" "$?"')
    completed = subprocess.run(["/bin/sh", "-c", "\n".join(commands)], input=b"", capture_output=True, timeout=5)
    assert completed.returncode == 0
    assert completed.stdout == b"1"

    commands.clear()
    sandbox.execute_command("false | true")
    sandbox.execute_command('printf "%s" "${PIPESTATUS[*]}"')
    completed = subprocess.run(["/bin/bash", "-c", "\n".join(commands)], input=b"", capture_output=True, timeout=5)
    assert completed.returncode == 0
    assert completed.stdout == b"1 0"

    commands.clear()
    sandbox.execute_command("trap 'printf error-trap' ERR")
    sandbox.execute_command("false")
    completed = subprocess.run(["/bin/bash", "-c", "\n".join(commands)], input=b"", capture_output=True, timeout=5)
    assert completed.returncode == 1
    assert completed.stdout == b"error-trap"

    commands.clear()
    sandbox.execute_command("true")
    completed = subprocess.run(["/bin/sh", "-c", commands[0] + '\nread session_input; printf "%s" "$session_input"'], input=b"session still open\n", capture_output=True, timeout=5)
    assert completed.returncode == 0
    assert completed.stdout == b"session still open"


@pytest.mark.parametrize("command", ["", " \t\n", "# comment\n \t# another comment"])
def test_empty_or_comment_only_command_keeps_session_status(sandbox, command):
    sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0)))
    sandbox.execute_command(command)
    assert sandbox._client.shell.exec_command.call_args.kwargs["command"] == command


class TestExecuteCommandSerialization:
    """Verify that concurrent exec_command calls are serialized."""

    def test_lock_prevents_concurrent_execution(self, sandbox):
        """Concurrent threads should not overlap inside execute_command."""
        call_log = []
        barrier = threading.Barrier(3)

        def slow_exec(command, **kwargs):
            call_log.append(("enter", command))
            import time

            time.sleep(0.05)
            call_log.append(("exit", command))
            return SimpleNamespace(data=SimpleNamespace(output=f"ok: {command}"))

        sandbox._client.shell.exec_command = slow_exec

        def worker(cmd):
            barrier.wait()  # ensure all threads contend for the lock simultaneously
            sandbox.execute_command(cmd)

        threads = []
        for i in range(3):
            t = threading.Thread(target=worker, args=(f"cmd-{i}",))
            threads.append(t)

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Verify serialization: each "enter" should be followed by its own
        # "exit" before the next "enter" (no interleaving).
        enters = [i for i, (action, _) in enumerate(call_log) if action == "enter"]
        exits = [i for i, (action, _) in enumerate(call_log) if action == "exit"]
        assert len(enters) == 3
        assert len(exits) == 3
        for e_idx, x_idx in zip(enters, exits):
            assert x_idx == e_idx + 1, f"Interleaved execution detected: {call_log}"


class TestShellFailureRecovery:
    """Recover shell sessions without repeating an ambiguous execution."""

    def test_next_command_uses_fresh_session_after_error_observation(self, sandbox):
        marker = "'ErrorObservation' object has no attribute 'exit_code'"
        shell = sandbox._client.shell
        shell.exec_command.side_effect = [
            SimpleNamespace(data=SimpleNamespace(output=marker)),
            SimpleNamespace(data=SimpleNamespace(output="success", exit_code=0)),
        ]

        assert "outcome is unknown" in sandbox.execute_command("first")
        assert shell.exec_command.call_count == 1
        shell.create_session.assert_not_called()
        assert sandbox.execute_command("next") == "success"
        assert shell.exec_command.call_args.kwargs["id"] == shell.create_session.call_args.kwargs["id"]
        assert [c.kwargs["command"] for c in shell.exec_command.call_args_list] == [
            "first",
            "next",
        ]

    def test_known_exit_code_keeps_marker_as_ordinary_output(self, sandbox):
        marker = "'ErrorObservation' object has no attribute 'exit_code'"
        shell = sandbox._client.shell
        shell.exec_command.return_value = SimpleNamespace(data=SimpleNamespace(output=marker, exit_code=0))
        assert sandbox.execute_command("print marker") == marker
        shell.exec_command.assert_called_once()
        shell.create_session.assert_not_called()

    @pytest.mark.parametrize("status", ["running", "pending"])
    def test_unknown_legacy_status_is_ambiguous_and_invalidates_default_session(self, sandbox, status):
        executions = 0

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=0,
                    status=status,
                )
            )

        sandbox._client.shell.exec_command = exec_command

        out = sandbox.execute_command("unsafe-to-repeat")

        assert executions == 1
        assert f"unexpected status '{status}'" in out
        assert "outcome is unknown" in out
        assert "not retried" in out
        assert "Exit Code:" not in out
        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id is None

    def test_unknown_legacy_status_cleans_up_explicit_recovery_session(self, sandbox):
        cleaned = []
        sandbox._recovery_session_id = "recovery-session"
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="partial", exit_code=0, status="weird_future_status")))
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned.append((session_id, kwargs))

        out = sandbox.execute_command("unsafe-to-repeat")

        assert "unexpected status 'weird_future_status'" in out
        assert "Exit Code:" not in out
        assert sandbox._recovery_session_id is None
        assert sandbox._default_shell_corrupted is True
        assert cleaned == [
            (
                "recovery-session",
                {
                    "request_options": {
                        "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                        "max_retries": 0,
                    }
                },
            )
        ]

    def test_no_change_timeout_invalidates_default_recovery_session(self, sandbox):
        executions = 0
        cleaned = []
        sandbox._recovery_session_id = "recovery-session"

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=None,
                    status="no_change_timeout",
                )
            )

        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned.append((session_id, kwargs))

        out = sandbox.execute_command("quiet-command")

        assert executions == 1
        assert "may still be running" in out
        assert sandbox._recovery_session_id is None
        assert sandbox._default_shell_corrupted is True
        assert cleaned == [
            (
                "recovery-session",
                {
                    "request_options": {
                        "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                        "max_retries": 0,
                    }
                },
            )
        ]

    def test_next_command_unknown_status_is_authoritative(self, sandbox):
        executions = 0
        created_ids = []
        cleaned = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            if executions == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="'ErrorObservation' object has no attribute 'exit_code'",
                        exit_code=None,
                        status="completed",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="retry partial",
                    exit_code=0,
                    status="pending",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned.append((session_id, kwargs))

        assert "outcome is unknown" in sandbox.execute_command("unsafe-to-repeat")
        assert executions == 1
        out = sandbox.execute_command("next-command")

        assert executions == 2
        assert len(created_ids) == 1
        assert "unexpected status 'pending'" in out
        assert "retry partial" in out
        assert "Exit Code:" not in out
        assert sandbox._recovery_session_id is None
        assert sandbox._default_shell_corrupted is True
        assert [session_id for session_id, _ in cleaned] == [created_ids[0]]

    def test_next_command_no_change_timeout_is_not_retained(self, sandbox):
        executions = 0
        created_ids = []
        cleaned = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            if executions == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="'ErrorObservation' object has no attribute 'exit_code'",
                        exit_code=None,
                        status="completed",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="replacement partial",
                    exit_code=None,
                    status="no_change_timeout",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned.append((session_id, kwargs))

        assert "outcome is unknown" in sandbox.execute_command("unsafe-to-repeat")
        assert executions == 1
        out = sandbox.execute_command("next-command")

        assert executions == 2
        assert "may still be running" in out
        assert "replacement partial" in out
        assert sandbox._recovery_session_id is None
        assert cleaned == [
            (
                created_ids[0],
                {
                    "request_options": {
                        "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                        "max_retries": 0,
                    }
                },
            )
        ]

    def test_cleanup_failure_preserves_ambiguous_command_result(self, sandbox):
        shell = sandbox._client.shell
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "old"
        shell.exec_command.return_value = SimpleNamespace(data=SimpleNamespace(output="'ErrorObservation' object has no attribute 'exit_code'"))
        shell.cleanup_session.side_effect = RuntimeError("cleanup boom")

        assert "outcome is unknown" in sandbox.execute_command("first")
        shell.exec_command.assert_called_once()
        shell.cleanup_session.assert_called_once()
        assert sandbox._recovery_session_id is None

    def test_failed_replacement_never_falls_back_to_corrupt_default(self, sandbox):
        created_ids: list[str] = []
        exec_ids: list[str | None] = []

        def mock_create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def mock_exec(command, **kwargs):
            session_id = kwargs.get("id")
            exec_ids.append(session_id)
            if len(exec_ids) <= 2:
                return SimpleNamespace(data=SimpleNamespace(output="'ErrorObservation' object has no attribute 'exit_code'"))
            return SimpleNamespace(data=SimpleNamespace(output="healthy"))

        sandbox._client.shell.create_session = mock_create_session
        sandbox._client.shell.exec_command = mock_exec

        assert "ErrorObservation" in sandbox.execute_command("first")
        assert "outcome is unknown" in sandbox.execute_command("second")
        assert sandbox.execute_command("third") == "healthy"
        assert exec_ids[0] is None
        assert exec_ids[1] == created_ids[0]
        # The next call creates another explicit session instead of touching
        # the already-proven-corrupt implicit default again.
        assert exec_ids[2] == created_ids[1]
        assert all(session_id is not None for session_id in exec_ids[1:])

    def test_no_retry_on_clean_output(self, sandbox):
        """Normal output should not trigger a retry."""
        call_count = 0

        def mock_exec(command, **kwargs):
            nonlocal call_count
            call_count += 1
            return SimpleNamespace(data=SimpleNamespace(output="all good"))

        sandbox._client.shell.exec_command = mock_exec

        result = sandbox.execute_command("echo hello")
        assert result == "all good"
        assert call_count == 1

    def test_missing_recovery_session_is_recreated_once_and_reused(self, sandbox):
        """An evicted lead recovery session must not poison every later call."""
        from agent_sandbox.core.api_error import ApiError

        created_ids: list[str] = []
        exec_ids: list[str | None] = []
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "evicted-lead-session"

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            session_id = kwargs.get("id")
            exec_ids.append(session_id)
            if session_id == "evicted-lead-session":
                raise ApiError(
                    status_code=404,
                    body={"message": f"Shell session not found: {session_id}"},
                )
            return SimpleNamespace(data=SimpleNamespace(output="healthy", exit_code=0))

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        assert sandbox.execute_command("first") == "healthy"
        assert sandbox.execute_command("second") == "healthy"
        assert len(created_ids) == 1
        assert exec_ids == ["evicted-lead-session", created_ids[0], created_ids[0]]

    def test_transport_timeout_marks_default_shell_untrusted_without_replay(self, sandbox):
        executions = 0

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            raise httpx.ReadTimeout("response stalled")

        sandbox._client.shell.exec_command = exec_command

        out = sandbox.execute_command("side-effect; sleep 30", timeout=3)

        assert executions == 1
        assert "outcome is unknown" in out
        assert "not retried" in out
        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id is None

        assert sandbox._lock.acquire(blocking=False) is True
        sandbox._lock.release()

    def test_transport_timeout_invalidates_default_recovery_session_without_replay(self, sandbox):
        cleaned_ids = []
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "recovery-session"
        sandbox._client.shell.exec_command = MagicMock(side_effect=httpx.ReadTimeout("response stalled"))
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned_ids.append((session_id, kwargs))

        out = sandbox.execute_command("side-effect; sleep 30", timeout=3)

        assert "outcome is unknown" in out
        assert "not retried" in out
        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id is None
        assert cleaned_ids == [
            (
                "recovery-session",
                {
                    "request_options": {
                        "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                        "max_retries": 0,
                    }
                },
            )
        ]

    def test_terminated_default_session_cleanup_failure_preserves_terminal_outcome(self, sandbox):
        from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

        executions = 0
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "terminated-session"

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=None,
                    status="terminated",
                )
            )

        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = MagicMock(side_effect=RuntimeError("cleanup failed"))

        out = sandbox.execute_command("unsafe-to-repeat", timeout=3)

        assert executions == 1
        assert "Command was terminated because its shell session ended." in out
        assert sandbox._recovery_session_id is None
        assert sandbox._default_shell_corrupted is True
        sandbox._client.shell.cleanup_session.assert_called_once_with(
            "terminated-session",
            request_options={
                "timeout_in_seconds": AioSandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )

    def test_terminated_recovery_session_is_invalidated_without_replay(self, sandbox):
        created_ids: list[str] = []
        exec_ids: list[str | None] = []
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "terminated-session"

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_ids.append(kwargs.get("id"))
            if len(exec_ids) == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="partial",
                        exit_code=None,
                        status="terminated",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="next-ok",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        first = sandbox.execute_command("unsafe-to-repeat", timeout=3)
        second = sandbox.execute_command("next-command", timeout=3)

        assert "terminated" in first.lower()
        assert second == "next-ok"
        assert exec_ids == ["terminated-session", created_ids[0]]
        assert len(created_ids) == 1

    def test_terminated_replacement_session_is_not_reused(self, sandbox):
        created_ids: list[str] = []
        exec_ids: list[str | None] = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_ids.append(kwargs.get("id"))
            if len(exec_ids) == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="'ErrorObservation' object has no attribute 'exit_code'",
                        status="completed",
                    )
                )
            if len(exec_ids) == 2:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="partial",
                        exit_code=None,
                        status="terminated",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="next-ok",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        first = sandbox.execute_command("unsafe-to-repeat", timeout=3)
        second = sandbox.execute_command("next-command", timeout=3)

        assert "outcome is unknown" in first
        assert "terminated" in second.lower()
        assert sandbox.execute_command("third") == "next-ok"
        assert exec_ids == [None, created_ids[0], created_ids[1]]
        assert len(created_ids) == 2


class TestShellSessionCreationOwnership:
    """Shell session creation must be bounded and ambiguous outcomes quarantined."""

    def test_shell_create_uses_bounded_no_retry_request(self, sandbox):
        sandbox._default_shell_corrupted = True

        sandbox._client.shell.create_session = MagicMock(side_effect=lambda id, **kwargs: SimpleNamespace(data=SimpleNamespace(session_id=id)))
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="ok",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert sandbox.execute_command("echo ok") == "ok"

        kwargs = sandbox._client.shell.create_session.call_args.kwargs
        assert kwargs["request_options"] == {
            "timeout_in_seconds": 5,
            "max_retries": 0,
        }

    def test_shell_ambiguous_create_is_quarantined_without_exec(self, sandbox):
        sandbox._default_shell_corrupted = True
        create_session = MagicMock(side_effect=httpx.ReadTimeout("response stalled"))
        cleanup_session = MagicMock()
        exec_command = MagicMock()

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.cleanup_session = cleanup_session
        sandbox._client.shell.exec_command = exec_command

        out = sandbox.execute_command("unsafe-to-run")

        assert "session creation outcome is unknown" in out
        exec_command.assert_not_called()

        created_id = create_session.call_args.kwargs["id"]
        cleanup_session.assert_called_once_with(
            created_id,
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )
        assert sandbox.requires_container_recycle is True

    def test_shell_ambiguous_create_blocks_later_create_without_replay(
        self,
        sandbox,
    ):
        sandbox._default_shell_corrupted = True
        create_session = MagicMock(side_effect=httpx.ReadTimeout("response stalled"))
        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.cleanup_session = MagicMock()

        first = sandbox.execute_command("first")
        assert "session creation outcome is unknown" in first
        assert create_session.call_count == 1

        create_session.reset_mock()

        second = sandbox.execute_command("second")

        assert "earlier ambiguous create outcome" in second
        create_session.assert_not_called()

    def test_shell_connect_error_is_definite_and_does_not_quarantine(
        self,
        sandbox,
    ):
        create_session = MagicMock(side_effect=httpx.ConnectError("connection refused"))
        cleanup_session = MagicMock()

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.cleanup_session = cleanup_session

        assert sandbox.execute_command_in_scope("first", scope_id="create-failure").startswith("Error:")
        assert sandbox.requires_container_recycle is False
        cleanup_session.assert_not_called()

        sandbox.execute_command_in_scope("second", scope_id="create-failure")
        assert create_session.call_count == 2

    def test_shell_client_error_is_definite_and_does_not_quarantine(
        self,
        sandbox,
    ):
        from agent_sandbox.core.api_error import ApiError

        sandbox._client.shell.create_session = MagicMock(
            side_effect=ApiError(
                status_code=400,
                body={"message": "invalid request"},
            )
        )
        sandbox._client.shell.cleanup_session = MagicMock()

        assert sandbox.execute_command_in_scope("bad", scope_id="create-failure").startswith("Error:")
        assert sandbox.requires_container_recycle is False
        sandbox._client.shell.cleanup_session.assert_not_called()

    @pytest.mark.parametrize(
        ("status_code", "body"),
        [
            (500, {"message": "upstream failed after create"}),
            (200, "not-json"),
        ],
    )
    def test_shell_api_error_without_definite_failure_quarantines(
        self,
        sandbox,
        status_code,
        body,
    ):
        from agent_sandbox.core.api_error import ApiError

        sandbox._default_shell_corrupted = True
        sandbox._client.shell.create_session = MagicMock(
            side_effect=ApiError(
                status_code=status_code,
                body=body,
            )
        )
        sandbox._client.shell.cleanup_session = MagicMock()
        sandbox._client.shell.exec_command = MagicMock()

        out = sandbox.execute_command("unsafe")

        assert "session creation outcome is unknown" in out
        assert sandbox.requires_container_recycle is True
        sandbox._client.shell.exec_command.assert_not_called()
        sandbox._client.shell.cleanup_session.assert_called_once()

    def test_shell_create_already_in_flight_may_finish_but_no_new_create_starts_after_dirty(
        self,
        sandbox,
    ):
        first_entered = threading.Event()
        release_first = threading.Event()
        created_ids: list[str] = []
        exec_ids: list[str] = []
        create_calls = 0

        def create_session(id, **kwargs):
            nonlocal create_calls
            create_calls += 1
            created_ids.append(id)
            if create_calls == 1:
                first_entered.set()
                assert release_first.wait(timeout=10)
                raise httpx.ReadTimeout("first create stalled")
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.cleanup_session = MagicMock()
        sandbox._client.shell.exec_command = lambda command, **kwargs: (
            exec_ids.append(kwargs["id"])
            or SimpleNamespace(
                data=SimpleNamespace(
                    output="ok",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        first_results: list[str] = []

        def first_scope() -> None:
            first_results.append(
                sandbox.execute_command_in_scope(
                    "first",
                    scope_id="scope-a",
                )
            )

        thread = threading.Thread(target=first_scope)
        thread.start()
        assert first_entered.wait(timeout=10)

        # This create began while the plane was still CLEAN.
        assert (
            sandbox.execute_command_in_scope(
                "second",
                scope_id="scope-b",
            )
            == "ok"
        )
        owned_id = sandbox._scoped_shell_sessions["scope-b"].session_id
        assert owned_id is not None

        release_first.set()
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert "session creation outcome is unknown" in first_results[0]
        assert sandbox.requires_container_recycle is True

        # Existing confirmed ownership remains usable.
        assert (
            sandbox.execute_command_in_scope(
                "reuse",
                scope_id="scope-b",
            )
            == "ok"
        )
        assert exec_ids[-1] == owned_id

        before = create_calls
        blocked = sandbox.execute_command_in_scope(
            "new",
            scope_id="scope-c",
        )
        assert "earlier ambiguous create outcome" in blocked
        assert create_calls == before

    def test_in_flight_shell_create_does_not_fence_the_container(self, sandbox):
        """A pending create is transient, not an uncertain outcome.

        While the create is in flight the container is healthy, so a
        concurrent acquire must not read `requires_container_recycle` as a
        recycle reason and destroy a live run's runtime (#6436 review P1).
        Only the unresolved (ambiguous) outcome fences the container.
        """
        entered = threading.Event()
        release = threading.Event()
        results: list[str] = []

        def stalled_create(id, **kwargs):
            entered.set()
            assert release.wait(timeout=10)
            raise httpx.ReadTimeout("create stalled")

        sandbox._client.shell.create_session = stalled_create
        sandbox._client.shell.cleanup_session = MagicMock()

        thread = threading.Thread(target=lambda: results.append(sandbox.execute_command_in_scope("first", scope_id="scope-a")))
        thread.start()
        try:
            assert entered.wait(timeout=10)
            assert sandbox.has_pending_session_creates is True
            assert sandbox.requires_container_recycle is False
        finally:
            release.set()
            thread.join(timeout=2)
        assert not thread.is_alive()
        assert "session creation outcome is unknown" in results[0]
        assert sandbox.has_pending_session_creates is False
        assert sandbox.requires_container_recycle is True


class TestBashSessionCreationOwnership:
    """Bash env-session creation follows the same bounded ownership contract."""

    def test_bash_create_uses_bounded_no_retry_request(self, sandbox):
        sandbox._client.bash.create_session = MagicMock()
        sandbox._client.bash.exec = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    stdout="ok",
                    stderr="",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert (
            sandbox.execute_command(
                "echo $TOKEN",
                env={"TOKEN": "secret"},
            )
            == "ok"
        )

        kwargs = sandbox._client.bash.create_session.call_args.kwargs
        assert kwargs["request_options"] == {
            "timeout_in_seconds": 5,
            "max_retries": 0,
        }

    @pytest.mark.parametrize(
        "error_cls",
        [
            httpx.ReadTimeout,
            httpx.ReadError,
        ],
    )
    def test_bash_ambiguous_create_is_quarantined_without_exec(
        self,
        sandbox,
        error_cls,
    ):
        create_session = MagicMock(side_effect=error_cls("response became ambiguous"))
        close_session = MagicMock()
        exec_command = MagicMock()

        sandbox._client.bash.create_session = create_session
        sandbox._client.bash.close_session = close_session
        sandbox._client.bash.exec = exec_command

        out = sandbox.execute_command(
            "unsafe",
            env={"TOKEN": "secret"},
        )

        assert "session creation outcome is unknown" in out
        exec_command.assert_not_called()

        created_id = create_session.call_args.kwargs["session_id"]
        close_session.assert_called_once_with(
            created_id,
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )
        assert sandbox.requires_container_recycle is True

    def test_bash_ambiguous_create_blocks_later_create(self, sandbox):
        create_session = MagicMock(side_effect=httpx.ReadTimeout("response stalled"))
        sandbox._client.bash.create_session = create_session
        sandbox._client.bash.close_session = MagicMock()

        first = sandbox.execute_command(
            "first",
            env={"TOKEN": "secret"},
        )
        assert "session creation outcome is unknown" in first
        assert create_session.call_count == 1

        create_session.reset_mock()

        second = sandbox.execute_command(
            "second",
            env={"TOKEN": "secret"},
        )

        assert "earlier ambiguous create outcome" in second
        create_session.assert_not_called()

    def test_in_flight_bash_create_does_not_fence_the_container(self, sandbox):
        """The bash plane follows the same transient-pending contract."""
        entered = threading.Event()
        release = threading.Event()
        results: list[str] = []

        def stalled_create(session_id, **kwargs):
            entered.set()
            assert release.wait(timeout=10)
            raise httpx.ReadTimeout("create stalled")

        sandbox._client.bash.create_session = stalled_create
        sandbox._client.bash.close_session = MagicMock()
        sandbox._client.bash.exec = MagicMock()

        thread = threading.Thread(
            target=lambda: results.append(
                sandbox.execute_command(
                    "echo $TOKEN",
                    env={"TOKEN": "secret"},
                )
            )
        )
        thread.start()
        try:
            assert entered.wait(timeout=10)
            assert sandbox.has_pending_session_creates is True
            assert sandbox.requires_container_recycle is False
            sandbox._client.bash.exec.assert_not_called()
        finally:
            release.set()
            thread.join(timeout=2)
        assert not thread.is_alive()
        assert "session creation outcome is unknown" in results[0]
        assert sandbox.has_pending_session_creates is False
        assert sandbox.requires_container_recycle is True

    def test_shell_creation_quarantine_does_not_block_bash_plane(
        self,
        sandbox,
    ):
        sandbox._default_shell_corrupted = True
        sandbox._client.shell.create_session = MagicMock(side_effect=httpx.ReadTimeout("shell stalled"))
        sandbox._client.shell.cleanup_session = MagicMock()

        assert "session creation outcome is unknown" in sandbox.execute_command("shell")

        sandbox._client.bash.create_session = MagicMock()
        sandbox._client.bash.exec = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    stdout="bash-ok",
                    stderr="",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert (
            sandbox.execute_command(
                "echo $TOKEN",
                env={"TOKEN": "secret"},
            )
            == "bash-ok"
        )

    def test_bash_creation_quarantine_does_not_block_shell_plane(
        self,
        sandbox,
    ):
        sandbox._client.bash.create_session = MagicMock(side_effect=httpx.ReadTimeout("bash stalled"))
        sandbox._client.bash.close_session = MagicMock()

        assert "session creation outcome is unknown" in sandbox.execute_command(
            "bash",
            env={"TOKEN": "secret"},
        )

        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="shell-ok",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert sandbox.execute_command("shell") == "shell-ok"

    def test_bash_connect_error_is_definite_and_does_not_quarantine(
        self,
        sandbox,
    ):
        sandbox._client.bash.create_session = MagicMock(side_effect=httpx.ConnectError("connection refused"))
        sandbox._client.bash.close_session = MagicMock()

        out = sandbox.execute_command(
            "echo x",
            env={"TOKEN": "secret"},
        )

        assert out.startswith("Error:")
        assert sandbox.requires_container_recycle is False
        sandbox._client.bash.close_session.assert_not_called()

    def test_close_retries_ambiguous_creation_cleanup_without_clearing_tombstones(
        self,
        sandbox,
    ):
        shell_cleanup = MagicMock()
        bash_close = MagicMock()

        sandbox._default_shell_corrupted = True
        sandbox._client.shell.create_session = MagicMock(side_effect=httpx.ReadTimeout("shell stalled"))
        sandbox._client.shell.cleanup_session = shell_cleanup

        sandbox.execute_command("shell")
        shell_id = sandbox._client.shell.create_session.call_args.kwargs["id"]
        assert shell_cleanup.call_count == 1

        sandbox._client.bash.create_session = MagicMock(side_effect=httpx.ReadTimeout("bash stalled"))
        sandbox._client.bash.close_session = bash_close

        sandbox.execute_command(
            "bash",
            env={"TOKEN": "secret"},
        )
        bash_id = sandbox._client.bash.create_session.call_args.kwargs["session_id"]
        assert bash_close.call_count == 1
        assert sandbox.requires_container_recycle is True

        sandbox.close()

        assert shell_cleanup.call_count == 2
        assert shell_cleanup.call_args_list[-1].args == (shell_id,)
        assert shell_cleanup.call_args_list[-1].kwargs["request_options"] == {
            "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
        }

        assert bash_close.call_count == 2
        assert bash_close.call_args_list[-1].args == (bash_id,)
        assert bash_close.call_args_list[-1].kwargs["request_options"] == {
            "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
        }

        # Cleanup is compensation, not proof that a late create cannot commit.
        assert sandbox.requires_container_recycle is True


class TestScopedShellSessions:
    """Concurrent subagents use independent persistent shell sessions (#5128)."""

    def test_scoped_command_forwards_same_timeout_budget(self, sandbox):
        sandbox._client.shell.create_session = MagicMock()
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="ok",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert (
            sandbox.execute_command_in_scope(
                "echo ok",
                timeout=3,
                scope_id="subagent-a",
            )
            == "ok"
        )

        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["hard_timeout"] == 3
        assert kwargs["request_options"] == {
            "timeout_in_seconds": 8,
            "max_retries": 0,
        }

    def test_transport_timeout_invalidates_scoped_session_without_replay(self, sandbox):
        executions = 0
        cleaned_ids = []

        sandbox._client.shell.create_session = MagicMock()

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            raise httpx.ReadTimeout("response stalled")

        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned_ids.append((session_id, kwargs))

        out = sandbox.execute_command_in_scope(
            "side-effect; sleep 30",
            timeout=3,
            scope_id="subagent-a",
        )

        assert executions == 1
        assert "outcome is unknown" in out
        assert "not retried" in out
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None
        assert len(cleaned_ids) == 1
        assert cleaned_ids[0][1]["request_options"] == {
            "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
        }

    def test_terminated_scoped_session_is_invalidated_without_replay(self, sandbox):
        executions = 0
        created_ids = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            if executions == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="partial",
                        exit_code=None,
                        status="terminated",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="next-ok",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        first = sandbox.execute_command_in_scope(
            "unsafe-to-repeat",
            timeout=3,
            scope_id="subagent-a",
        )
        second = sandbox.execute_command_in_scope(
            "next-command",
            timeout=3,
            scope_id="subagent-a",
        )

        assert "terminated" in first.lower()
        assert second == "next-ok"
        assert executions == 2
        assert len(created_ids) == 2

    def test_no_change_timeout_invalidates_scoped_session_without_replay(self, sandbox):
        executions = 0
        created_ids = []
        cleaned = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=None,
                    status="no_change_timeout",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned.append((session_id, kwargs))

        out = sandbox.execute_command_in_scope("quiet-command", scope_id="subagent-a")

        assert executions == 1
        assert "may still be running" in out
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None
        assert cleaned == [
            (
                created_ids[0],
                {
                    "request_options": {
                        "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                        "max_retries": 0,
                    }
                },
            )
        ]

    def test_transport_timeout_cleanup_failure_does_not_replace_primary_outcome(self, sandbox):
        sandbox._client.shell.create_session = MagicMock()
        sandbox._client.shell.exec_command = MagicMock(side_effect=httpx.ReadTimeout("response stalled"))
        sandbox._client.shell.cleanup_session = MagicMock(side_effect=RuntimeError("cleanup failed"))

        out = sandbox.execute_command_in_scope(
            "unsafe-to-repeat",
            timeout=3,
            scope_id="subagent-a",
        )

        assert "outcome is unknown" in out
        assert "cleanup failed" not in out

    def test_transport_timeout_during_replacement_is_ambiguous_without_replay(self, sandbox):
        from agent_sandbox.core.api_error import ApiError

        executions = 0
        created_ids = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            if executions == 1:
                raise ApiError(
                    status_code=404,
                    body={"message": "session not found"},
                )
            raise httpx.ReadTimeout("response stalled")

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        out = sandbox.execute_command_in_scope(
            "unsafe-to-repeat",
            timeout=3,
            scope_id="subagent-a",
        )

        assert "outcome is unknown" in out
        assert "not retried" in out
        assert executions == 2
        assert len(created_ids) == 2
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None

    def test_different_scopes_execute_concurrently(self, sandbox):
        active = 0
        max_active = 0
        active_lock = threading.Lock()
        start_barrier = threading.Barrier(2)
        session_ids: list[str] = []

        def create_session(id, **kwargs):
            session_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def overlapping_exec(command, **kwargs):
            nonlocal active, max_active
            with active_lock:
                active += 1
                max_active = max(max_active, active)
            start_barrier.wait(timeout=1)
            with active_lock:
                active -= 1
            return SimpleNamespace(data=SimpleNamespace(output=command, exit_code=0))

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = overlapping_exec

        outputs: list[str] = []

        def worker(scope_id: str):
            outputs.append(
                sandbox.execute_command_in_scope(
                    scope_id,
                    scope_id=scope_id,
                )
            )

        threads = [
            threading.Thread(target=worker, args=("subagent-a",)),
            threading.Thread(target=worker, args=("subagent-b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(outputs) == ["subagent-a", "subagent-b"]
        assert max_active == 2
        assert len(set(session_ids)) == 2

    def test_same_scope_remains_serialized(self, sandbox):
        call_log: list[tuple[str, str]] = []
        start_barrier = threading.Barrier(3)

        sandbox._client.shell.create_session = lambda id, **kwargs: SimpleNamespace(data=SimpleNamespace(session_id=id))

        def slow_exec(command, **kwargs):
            call_log.append(("enter", command))
            import time

            time.sleep(0.03)
            call_log.append(("exit", command))
            return SimpleNamespace(data=SimpleNamespace(output=command, exit_code=0))

        sandbox._client.shell.exec_command = slow_exec

        def worker(command: str):
            start_barrier.wait()
            sandbox.execute_command_in_scope(command, scope_id="one-subagent")

        threads = [threading.Thread(target=worker, args=(f"cmd-{index}",)) for index in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        for index in range(0, len(call_log), 2):
            assert call_log[index][0] == "enter"
            assert call_log[index + 1] == ("exit", call_log[index][1])

    def test_corrupt_scoped_session_is_replaced_and_reused(self, sandbox):
        created_ids: list[str] = []
        cleaned_ids: list[str] = []
        exec_ids: list[str] = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_ids.append(kwargs["id"])
            if len(exec_ids) == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="'ErrorObservation' object has no attribute 'exit_code'",
                        exit_code=None,
                    )
                )
            return SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0))

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned_ids.append(session_id)

        assert "outcome is unknown" in sandbox.execute_command_in_scope("first", scope_id="subagent-a")
        assert len(created_ids) == 1
        assert cleaned_ids == [created_ids[0]]
        assert exec_ids == [created_ids[0]]

        assert sandbox.execute_command_in_scope("second", scope_id="subagent-a") == "ok"
        assert exec_ids == created_ids
        assert len(created_ids) == 2

        sandbox.release_command_scope("subagent-a")
        assert cleaned_ids == created_ids

    def test_missing_scoped_session_is_recreated_and_reused(self, sandbox):
        """A server-side session loss must not pin the scope to a stale id."""
        from agent_sandbox.core.api_error import ApiError

        created_ids: list[str] = []
        exec_ids: list[str] = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_ids.append(kwargs["id"])
            if len(exec_ids) == 1:
                raise ApiError(
                    headers={"server": "nginx/1.18.0 (Ubuntu)"},
                    status_code=404,
                    body={"success": False, "message": "Session not found", "data": None, "hint": None},
                )
            return SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0))

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        assert sandbox.execute_command_in_scope("first", scope_id="subagent-a") == "ok"
        assert len(created_ids) == 2
        assert exec_ids == created_ids

        assert sandbox.execute_command_in_scope("second", scope_id="subagent-a") == "ok"
        assert exec_ids[-1] == created_ids[1]

    def test_missing_scoped_session_recovery_is_bounded(self, sandbox):
        """A missing replacement session is reported after one recovery attempt."""
        from agent_sandbox.core.api_error import ApiError

        created_ids: list[str] = []
        exec_ids: list[str] = []
        cleaned_ids: list[str] = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_ids.append(kwargs["id"])
            raise ApiError(
                headers={"server": "nginx/1.18.0 (Ubuntu)"},
                status_code=404,
                body={"success": False, "message": "Session not found", "data": None},
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned_ids.append(session_id)

        result = sandbox.execute_command_in_scope("first", scope_id="subagent-a")

        assert result.startswith("Error:")
        assert len(created_ids) == 2
        assert exec_ids == created_ids
        assert cleaned_ids == [created_ids[1]]
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None

    def test_other_scoped_404_does_not_rotate_session(self, sandbox):
        """Only the structured missing-session response is recoverable."""
        from agent_sandbox.core.api_error import ApiError

        created_ids: list[str] = []
        exec_ids: list[str] = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_ids.append(kwargs["id"])
            raise ApiError(
                headers={"server": "nginx/1.18.0 (Ubuntu)"},
                status_code=404,
                body={"success": False, "message": "Not Found", "data": None},
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        result = sandbox.execute_command_in_scope("first", scope_id="subagent-a")

        assert result.startswith("Error:")
        assert len(created_ids) == 1
        assert exec_ids == created_ids
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id == created_ids[0]

    def test_queued_command_cannot_restart_session_after_scope_release(self, sandbox):
        created_ids: list[str] = []
        executed_commands: list[str] = []
        cleaned_ids: list[str] = []

        sandbox._client.shell.create_session = lambda id, **kwargs: created_ids.append(id)
        sandbox._client.shell.exec_command = lambda command, **kwargs: executed_commands.append(command) or SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0))
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned_ids.append(session_id)

        assert sandbox.execute_command_in_scope("initial", scope_id="subagent-a") == "ok"
        scoped = sandbox._scoped_shell_sessions["subagent-a"]
        controlled_lock = _TeardownFirstScopeLock()
        scoped.lock = controlled_lock
        queued_results: list[str] = []

        def queued_command() -> None:
            try:
                queued_results.append(sandbox.execute_command_in_scope("late", scope_id="subagent-a"))
            finally:
                controlled_lock.command_done.set()

        command_thread = threading.Thread(target=queued_command, name="queued-command")
        command_thread.start()
        assert controlled_lock.command_waiting.wait(timeout=10)
        teardown_thread = threading.Thread(
            target=sandbox.release_command_scope,
            args=("subagent-a",),
            name="scope-teardown",
        )
        teardown_thread.start()
        command_thread.join(timeout=2)
        teardown_thread.join(timeout=2)

        assert not command_thread.is_alive()
        assert not teardown_thread.is_alive()
        assert queued_results == ["Error: sandbox command scope is no longer active"]
        assert len(created_ids) == 1
        assert executed_commands == ["initial"]
        assert cleaned_ids == created_ids

    def test_queued_command_cannot_restart_session_while_sandbox_closes(self, sandbox):
        created_ids: list[str] = []
        executed_commands: list[str] = []
        cleaned_ids: list[str] = []

        sandbox._client.shell.create_session = lambda id, **kwargs: created_ids.append(id)
        sandbox._client.shell.exec_command = lambda command, **kwargs: executed_commands.append(command) or SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0))
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned_ids.append(session_id)

        assert sandbox.execute_command_in_scope("initial", scope_id="subagent-a") == "ok"
        scoped = sandbox._scoped_shell_sessions["subagent-a"]
        controlled_lock = _TeardownFirstScopeLock()
        scoped.lock = controlled_lock
        queued_results: list[str] = []

        def queued_command() -> None:
            try:
                queued_results.append(sandbox.execute_command_in_scope("late", scope_id="subagent-a"))
            finally:
                controlled_lock.command_done.set()

        command_thread = threading.Thread(target=queued_command, name="queued-command")
        command_thread.start()
        assert controlled_lock.command_waiting.wait(timeout=10)
        teardown_thread = threading.Thread(target=sandbox.close, name="scope-teardown")
        teardown_thread.start()
        command_thread.join(timeout=2)
        teardown_thread.join(timeout=2)

        assert not command_thread.is_alive()
        assert not teardown_thread.is_alive()
        assert queued_results == ["Error: sandbox command scope is no longer active"]
        assert len(created_ids) == 1
        assert executed_commands == ["initial"]
        assert cleaned_ids == created_ids

    def test_scoped_unknown_status_is_ambiguous_without_replay(self, sandbox):
        executions = 0
        created_ids = []
        cleaned = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=0,
                    status="running",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.cleanup_session = lambda session_id, **kwargs: cleaned.append((session_id, kwargs))

        out = sandbox.execute_command_in_scope("unsafe-to-repeat", scope_id="subagent-a")

        assert executions == 1
        assert len(created_ids) == 1
        assert "unexpected status 'running'" in out
        assert "Exit Code:" not in out
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None
        assert [session_id for session_id, _ in cleaned] == [created_ids[0]]
        assert cleaned[0][1]["request_options"] == {
            "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
            "max_retries": 0,
        }

    @pytest.mark.parametrize("status", ["pending", "weird_future_status"])
    def test_env_unknown_status_is_ambiguous_without_success_rendering(self, sandbox, status):
        sandbox._client.bash.exec = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(stdout="partial", stderr="", exit_code=0, status=status)))

        out = sandbox.execute_command("unsafe-to-repeat", env={"TOKEN": "secret"})

        assert sandbox._client.bash.exec.call_count == 1
        assert f"unexpected status '{status}'" in out
        assert "outcome is unknown" in out
        assert "not retried" in out
        assert "Exit Code:" not in out

    def test_env_command_keeps_fresh_bash_exec_semantics(self, sandbox):
        sandbox._client.bash.exec = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(stdout="ok", stderr="", exit_code=0)))

        assert (
            sandbox.execute_command_in_scope(
                "echo $TOKEN",
                env={"TOKEN": "secret"},
                scope_id="subagent-a",
            )
            == "ok"
        )
        sandbox._client.bash.exec.assert_called_once()
        session_id = sandbox._client.bash.create_session.call_args.kwargs["session_id"]
        assert sandbox._client.bash.exec.call_args.kwargs["session_id"] == session_id
        sandbox._client.bash.close_session.assert_called_once_with(
            session_id,
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )
        sandbox._client.shell.create_session.assert_not_called()
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None
        sandbox.release_command_scope("subagent-a")
        assert sandbox._scoped_shell_sessions == {}

    def test_env_session_cleanup_failure_does_not_mask_command_output(self, sandbox):
        sandbox._client.bash.exec = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(stdout="ok", stderr="", exit_code=0)))
        sandbox._client.bash.close_session = MagicMock(side_effect=RuntimeError("cleanup failed"))

        assert sandbox.execute_command("echo $TOKEN", env={"TOKEN": "secret"}) == "ok"

    def test_missing_session_with_failed_replacement_does_not_execute_third_time(self, sandbox):
        from agent_sandbox.core.api_error import ApiError

        executions = 0

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            if executions == 1:
                raise ApiError(
                    status_code=404,
                    body={"message": "Session not found"},
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="'ErrorObservation' object has no attribute 'exit_code'",
                    exit_code=None,
                )
            )

        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.create_session = lambda id, **kwargs: SimpleNamespace(data=SimpleNamespace(session_id=id))

        result = sandbox.execute_command_in_scope("unsafe-to-repeat", scope_id="subagent-a")

        assert "ErrorObservation" in result
        assert executions == 2
        assert sandbox._scoped_shell_sessions["subagent-a"].session_id is None

    def test_closed_sandbox_rejects_new_scope_without_leaking_session(self, sandbox):
        client = sandbox._client

        sandbox.close()

        assert sandbox.execute_command_in_scope("echo late", scope_id="subagent-late") == "Error: sandbox client is closed"
        assert sandbox._scoped_shell_sessions == {}
        client.shell.create_session.assert_not_called()

    def test_release_command_scope_uses_bounded_cleanup(self, sandbox):
        from deerflow.community.aio_sandbox.aio_sandbox import _ScopedShellSession

        sandbox._scoped_shell_sessions["scope-a"] = _ScopedShellSession(session_id="session-a")
        sandbox._client.shell.cleanup_session = MagicMock()

        sandbox.release_command_scope("scope-a")

        sandbox._client.shell.cleanup_session.assert_called_once_with(
            "session-a",
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )


class TestBashExecUnsupportedFailFast:
    """Regression tests for #3921: sandbox images older than all-in-one-sandbox
    1.9.x have no ``/v1/bash/exec`` route, so every env-bearing command (skills
    declaring ``required-secrets``) hit a bare nginx 404 that the model kept
    retrying. The sandbox must fail fast with an actionable, operator-facing
    error instead."""

    def _api_error_404(self):
        from agent_sandbox.core.api_error import ApiError

        return ApiError(
            headers={"server": "nginx/1.18.0 (Ubuntu)"},
            status_code=404,
            body={"success": False, "message": "Not Found", "data": None},
        )

    def test_bash_exec_404_returns_actionable_error(self, sandbox):
        """A 404 from bash.exec must explain the image capability gap and the
        remediation (upgrade image), not surface the raw nginx error."""
        sandbox._client.bash.exec = MagicMock(side_effect=self._api_error_404())

        out = sandbox.execute_command("echo $TOK", env={"TOK": "secret-v"})

        assert out.startswith("Error:")
        # Actionable: names the missing capability and the minimum image version.
        assert "/v1/bash/exec" in out
        assert "1.9.3" in out
        assert "required-secrets" in out
        # Not the raw upstream 404 body the model can't act on.
        assert "nginx" not in out

    def test_bash_exec_404_is_cached_and_stops_retry_storm(self, sandbox):
        """After one 404 the capability gap is remembered on the instance:
        follow-up env-bearing calls return the same actionable error without
        another HTTP round-trip (the original bug produced 4 consecutive 404s
        as the model retried variants of the command)."""
        sandbox._client.bash.exec = MagicMock(side_effect=self._api_error_404())

        first = sandbox.execute_command("cmd-1", env={"TOK": "v"})
        second = sandbox.execute_command("cmd-2", env={"TOK": "v"})

        assert sandbox._client.bash.exec.call_count == 1
        assert first == second
        assert "1.9.3" in second

    def test_bash_exec_non_404_error_is_not_cached(self, sandbox):
        """Transient failures (e.g. 500) must not permanently disable the env
        path — the next env-bearing call should try bash.exec again."""
        from agent_sandbox.core.api_error import ApiError

        sandbox._client.bash.exec = MagicMock(side_effect=ApiError(status_code=500, body="boom"))

        first = sandbox.execute_command("cmd-1", env={"TOK": "v"})
        second = sandbox.execute_command("cmd-2", env={"TOK": "v"})

        assert sandbox._client.bash.exec.call_count == 2
        assert first.startswith("Error:")
        assert "1.9.3" not in first
        assert second.startswith("Error:")

    def test_env_less_path_unaffected_after_404(self, sandbox):
        """The legacy persistent-shell path must keep working on an image
        without bash.exec — only env injection is unavailable there."""
        sandbox._client.bash.exec = MagicMock(side_effect=self._api_error_404())
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="plain ok")))

        sandbox.execute_command("cmd", env={"TOK": "v"})
        out = sandbox.execute_command("echo plain")

        assert out == "plain ok"
        sandbox._client.shell.exec_command.assert_called_once()

    def test_bash_exec_success_does_not_mark_unsupported(self, sandbox):
        """A healthy bash.exec keeps the env path fully enabled."""
        sandbox._client.bash.exec = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(stdout="ok", stderr=None)))

        first = sandbox.execute_command("cmd-1", env={"TOK": "v"})
        second = sandbox.execute_command("cmd-2", env={"TOK": "v"})

        assert first == "ok"
        assert second == "ok"
        assert sandbox._client.bash.exec.call_count == 2

    def test_bash_exec_missing_session_retries_without_latching_unsupported(self, sandbox):
        """A transient loss after explicit creation must retry once and keep the
        capability enabled for subsequent env-bearing commands."""
        from agent_sandbox.core.api_error import ApiError

        missing = ApiError(status_code=404, body={"message": "Session not found: transient"})
        sandbox._client.bash.exec = MagicMock(side_effect=[missing, SimpleNamespace(data=SimpleNamespace(stdout="ok", stderr=None))])

        assert sandbox.execute_command("cmd", env={"TOK": "v"}) == "ok"
        assert sandbox._bash_exec_unsupported is False
        assert sandbox._client.bash.exec.call_count == 2
        assert sandbox._client.bash.create_session.call_count == 2

    def test_bash_exec_repeated_missing_session_does_not_latch_capability_gap(self, sandbox):
        from agent_sandbox.core.api_error import ApiError

        missing = ApiError(status_code=404, body={"message": "Session not found"})
        sandbox._client.bash.exec = MagicMock(side_effect=missing)

        out = sandbox.execute_command("cmd", env={"TOK": "v"})

        assert out == "Error: bash.exec session disappeared after retry"
        assert sandbox._bash_exec_unsupported is False
        assert sandbox._client.bash.exec.call_count == 2


class TestListDirSerialization:
    """Verify that list_dir also acquires the lock."""

    def test_list_dir_uses_lock(self, sandbox):
        """list_dir should hold the lock during execution."""
        lock_was_held = []

        original_exec = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="/a\n/b\n\n__DF_FIND_STATUS__:0\n", exit_code=0)))

        def tracking_exec(command, **kwargs):
            lock_was_held.append(sandbox._lock.locked())
            return original_exec(command, **kwargs)

        sandbox._client.shell.exec_command = tracking_exec

        result = sandbox.list_dir("/test")
        assert result == ["/a", "/b"]
        assert lock_was_held == [True], "list_dir must hold the lock during exec_command"

    def test_list_dir_raises_when_exec_fails(self, sandbox):
        sandbox._client.shell.exec_command = MagicMock(side_effect=RuntimeError("sandbox down"))

        with pytest.raises(OSError, match="Failed to list directory"):
            sandbox.list_dir("/test")

    @pytest.mark.parametrize("marker, error", [("missing", FileNotFoundError), ("1", OSError)])
    def test_list_dir_classifies_empty_failure(self, sandbox, marker, error):
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output=f"\n__DF_FIND_STATUS__:{marker}\n", exit_code=1)))

        with pytest.raises(error) as exc:
            sandbox.list_dir("/missing")
        assert type(exc.value) is error

    def test_list_dir_raises_oserror_when_result_data_is_none(self, sandbox):
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=None))

        with pytest.raises(OSError, match="Failed to list directory"):
            sandbox.list_dir("/test")

    def test_list_dir_raises_oserror_when_find_exit_is_not_missing_path(self, sandbox):
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="", exit_code=127)))

        with pytest.raises(OSError, match="exited with code 127"):
            sandbox.list_dir("/test")

    def test_list_dir_uses_find_H(self, sandbox):
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="/test\n\n__DF_FIND_STATUS__:0\n", exit_code=0)))

        sandbox.list_dir("/test")

        command = sandbox._client.shell.exec_command.call_args.kwargs["command"]
        assert "find -H " in command
        assert "\\( -type f -o -type d \\)" in command

    def test_list_dir_uses_recovery_session_after_ambiguous_command(self, sandbox):
        created_ids = []
        exec_calls = []

        def create_session(id, **kwargs):
            created_ids.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def exec_command(command, **kwargs):
            exec_calls.append(kwargs)
            if len(exec_calls) == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="partial",
                        exit_code=None,
                        status="no_change_timeout",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="/a\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.exec_command = exec_command

        command_result = sandbox.execute_command("quiet-command", timeout=3)
        listing = sandbox.list_dir("/test")

        assert "may still be running" in command_result
        assert sandbox._default_shell_corrupted is True
        assert listing == ["/a"]
        assert len(created_ids) == 1
        assert exec_calls[0].get("id") is None
        assert exec_calls[1]["id"] == created_ids[0]
        assert sandbox._recovery_session_id == created_ids[0]

    def test_list_dir_reuses_existing_recovery_session(self, sandbox):
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "recovery-session"
        sandbox._client.shell.create_session = MagicMock()
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="/a\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert sandbox.list_dir("/test") == ["/a"]

        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["id"] == "recovery-session"
        sandbox._client.shell.create_session.assert_not_called()

    def test_list_dir_keeps_healthy_implicit_shell(self, sandbox):
        sandbox._client.shell.create_session = MagicMock()
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="/a\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert sandbox.list_dir("/test") == ["/a"]

        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert "id" not in kwargs
        sandbox._client.shell.create_session.assert_not_called()

    def test_list_dir_keeps_implicit_shell_after_hard_timeout(self, sandbox):
        calls = []

        def exec_command(command, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return SimpleNamespace(
                    data=SimpleNamespace(
                        output="partial",
                        exit_code=None,
                        status="hard_timeout",
                    )
                )
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="/a\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.exec_command = exec_command
        sandbox._client.shell.create_session = MagicMock()

        command_result = sandbox.execute_command("sleep 30", timeout=3)
        listing = sandbox.list_dir("/test")

        assert "Exit Code: 124" in command_result
        assert listing == ["/a"]
        assert sandbox._default_shell_corrupted is False
        assert "id" not in calls[1]
        sandbox._client.shell.create_session.assert_not_called()

    def test_list_dir_does_not_fall_back_to_implicit_shell_when_recovery_creation_fails(
        self,
        sandbox,
    ):
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = None
        sandbox._client.shell.create_session = MagicMock(side_effect=RuntimeError("session creation failed"))
        sandbox._client.shell.exec_command = MagicMock()

        with pytest.raises(OSError, match="Failed to list directory"):
            sandbox.list_dir("/test")

        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id is None
        sandbox._client.shell.exec_command.assert_not_called()


class TestListDirTimeout:
    """list_dir owns a directory-operation deadline, independent of bash_command_timeout (#5644).

    ``list_dir`` shells out to ``find`` while holding ``self._lock``, on whichever
    shell generation #5634 selects: the implicit persistent session, or the
    explicit recovery session once the implicit one has been fenced. Before this
    contract it sent only the SDK's 600s ``no_change_timeout`` and used the SDK
    client's 600s transport budget, so a wedged ``find`` held the sandbox lock for
    the full SDK timeout. These tests pin the directory deadline, the
    returned-status matrix, the target-generation fencing, and the "exception
    must release the lock" liveness invariant.
    """

    def test_list_dir_passes_hard_timeout_and_bounded_request_options(self, sandbox):
        """find runtime <= 60s, request wait <= 65s, no retry; idle guard cannot preempt it."""
        calls = []

        def exec_command(command, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="/a\n/b\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.exec_command = exec_command

        assert sandbox.list_dir("/test") == ["/a", "/b"]

        budget = type(sandbox)._LIST_DIR_TIMEOUT_SECONDS
        assert budget == 60.0
        assert len(calls) == 1
        assert calls[0]["hard_timeout"] == budget
        assert calls[0]["request_options"] == {"timeout_in_seconds": 65, "max_retries": 0}
        # no_change_timeout must not be the binding constraint: it stays strictly above
        # the hard timeout, so a find that is merely quiet still dies on hard_timeout.
        assert calls[0]["no_change_timeout"] > budget

    def test_list_dir_transport_timeout_releases_lock_and_fences_implicit_shell(self, sandbox):
        """A host transport timeout is ambiguous: fence the implicit shell, replay nothing, free the lock."""
        calls = []

        def exec_command(command, **kwargs):
            calls.append(kwargs)
            raise httpx.ReadTimeout("response stalled")

        sandbox._client.shell.exec_command = exec_command

        with pytest.raises(OSError, match="Failed to list directory") as exc:
            sandbox.list_dir("/test")

        assert "unknown" in str(exc.value)
        assert len(calls) == 1, "an ambiguous list_dir outcome must never be replayed"
        assert sandbox._default_shell_corrupted is True
        assert sandbox._lock.acquire(blocking=False) is True, "list_dir must release the lock after a transport timeout"
        sandbox._lock.release()

    def test_list_dir_transport_timeout_fences_targeted_recovery_session(self, sandbox):
        """An ambiguous list_dir on the recovery session must drop that generation, not keep it."""
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "recovery-session"
        cleanup_session = MagicMock()
        sandbox._client.shell.cleanup_session = cleanup_session
        sandbox._client.shell.exec_command = MagicMock(side_effect=httpx.ConnectTimeout("connect stalled"))

        with pytest.raises(OSError):
            sandbox.list_dir("/test")

        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["id"] == "recovery-session"
        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id is None
        cleanup_session.assert_called_once_with(
            "recovery-session",
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )

    def test_list_dir_hard_timeout_raises_without_fencing_shell(self, sandbox):
        """hard_timeout is a definite termination: raise, but keep the targeted generation reusable."""
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "recovery-session"
        sandbox._client.shell.cleanup_session = MagicMock()
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="/a\n/b\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=None,
                    status="hard_timeout",
                )
            )
        )

        with pytest.raises(TimeoutError) as exc:
            sandbox.list_dir("/test")

        assert type(exc.value) is TimeoutError
        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["id"] == "recovery-session"
        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id == "recovery-session"
        sandbox._client.shell.cleanup_session.assert_not_called()
        assert sandbox._lock.acquire(blocking=False) is True
        sandbox._lock.release()

    def test_list_dir_partial_output_with_hard_timeout_is_not_a_listing(self, sandbox):
        """Partial find stdout under hard_timeout must never be returned as a complete listing."""
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(output="/a\n/b\n", exit_code=None, status="hard_timeout"),
            )
        )

        with pytest.raises(TimeoutError):
            sandbox.list_dir("/test")

    @pytest.mark.parametrize("status", ["no_change_timeout", "terminated", "running", "pending", "weird_future_status"])
    def test_list_dir_ambiguous_status_does_not_return_partial_listing(self, sandbox, status):
        """Ambiguous statuses raise, never parse, and fence the generation that ran the listing."""
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "recovery-session"
        cleanup_session = MagicMock()
        sandbox._client.shell.cleanup_session = cleanup_session
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(output="/a\n/b\n", exit_code=0, status=status),
            )
        )

        with pytest.raises(OSError, match="Failed to list directory") as exc:
            sandbox.list_dir("/test")

        assert type(exc.value) is OSError
        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["id"] == "recovery-session"
        assert sandbox._default_shell_corrupted is True
        assert sandbox._recovery_session_id is None
        cleanup_session.assert_called_once_with(
            "recovery-session",
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )

    def test_list_dir_completed_status_preserves_existing_parsing(self, sandbox):
        """A completed find still follows the shared stdout contract, including missing-path classification."""
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="/test\n/test/sub\n\n__DF_FIND_STATUS__:0\n",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert sandbox.list_dir("/test") == ["/test", "/test/sub"]

        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(output="\n__DF_FIND_STATUS__:missing\n", exit_code=1, status="completed"),
            )
        )

        with pytest.raises(FileNotFoundError):
            sandbox.list_dir("/missing")


class TestNoChangeTimeout:
    """Verify that no_change_timeout is forwarded to every exec_command call."""

    def test_execute_command_forwards_hard_timeout_and_bounded_request(self, sandbox):
        calls = []

        def exec_command(command, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="ok",
                    exit_code=0,
                    status="completed",
                )
            )

        sandbox._client.shell.exec_command = exec_command

        assert sandbox.execute_command("echo ok", timeout=3) == "ok"

        assert calls == [
            {
                "no_change_timeout": 600,
                "hard_timeout": 3,
                "request_options": {
                    "timeout_in_seconds": 8,
                    "max_retries": 0,
                },
            }
        ]

    @pytest.mark.parametrize(
        ("configured_timeout", "explicit_timeout", "expected_hard_timeout", "expected_request_timeout"),
        [
            (42, None, 42, 47),
            (42.5, None, 42.5, 48),
            (42, 10, 10, 15),
        ],
    )
    def test_execute_command_uses_configured_default_or_explicit_timeout(
        self,
        configured_timeout,
        explicit_timeout,
        expected_hard_timeout,
        expected_request_timeout,
    ):
        from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

        with patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient"):
            configured_sandbox = AioSandbox(
                id="configured-timeout-sandbox",
                base_url="http://localhost:8080",
                default_command_timeout=configured_timeout,
            )
        configured_sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0, status="completed")))

        configured_sandbox.execute_command("echo ok", timeout=explicit_timeout)

        kwargs = configured_sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["hard_timeout"] == expected_hard_timeout
        assert kwargs["request_options"] == {
            "timeout_in_seconds": expected_request_timeout,
            "max_retries": 0,
        }

    @pytest.mark.parametrize("invalid_timeout", [float("nan"), float("inf"), float("-inf"), 0, -1])
    def test_default_command_timeout_must_be_positive_and_finite(self, invalid_timeout):
        from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox

        with patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient"):
            with pytest.raises(ValueError, match="default_command_timeout must be positive"):
                AioSandbox(
                    id="invalid-timeout-sandbox",
                    base_url="http://localhost:8080",
                    default_command_timeout=invalid_timeout,
                )

    def test_execute_command_without_injected_default_preserves_default_timeout(self, sandbox):
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="ok", exit_code=0, status="completed")))

        sandbox.execute_command("echo ok")

        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["hard_timeout"] == sandbox._DEFAULT_HARD_TIMEOUT
        assert kwargs["request_options"] == {
            "timeout_in_seconds": 605,
            "max_retries": 0,
        }

    def test_execute_command_uses_default_hard_timeout_when_timeout_is_none(self, sandbox):
        sandbox._client.shell.exec_command = MagicMock(
            return_value=SimpleNamespace(
                data=SimpleNamespace(
                    output="ok",
                    exit_code=0,
                    status="completed",
                )
            )
        )

        assert sandbox.execute_command("echo ok") == "ok"

        kwargs = sandbox._client.shell.exec_command.call_args.kwargs
        assert kwargs["hard_timeout"] == sandbox._DEFAULT_HARD_TIMEOUT
        assert kwargs["request_options"]["max_retries"] == 0
        assert kwargs["request_options"]["timeout_in_seconds"] > kwargs["hard_timeout"]

    def test_hard_timeout_is_rendered_as_timeout_without_replay(self, sandbox):
        executions = 0

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=None,
                    status="hard_timeout",
                )
            )

        sandbox._client.shell.exec_command = exec_command

        out = sandbox.execute_command("side-effect; sleep 30", timeout=3)

        assert executions == 1
        assert "partial" in out
        assert "Command timed out after 3 seconds and was terminated." in out
        assert out.endswith("Exit Code: 124")

    def test_hard_timeout_keeps_default_recovery_session(self, sandbox):
        calls = []
        sandbox._default_shell_corrupted = False
        sandbox._recovery_session_id = "recovery-session"
        sandbox._client.shell.exec_command = lambda command, **kwargs: (
            calls.append(kwargs)
            or SimpleNamespace(
                data=SimpleNamespace(
                    output="partial" if len(calls) == 1 else "ok",
                    exit_code=None if len(calls) == 1 else 0,
                    status="hard_timeout" if len(calls) == 1 else "completed",
                )
            )
        )
        sandbox._client.shell.cleanup_session = MagicMock()

        first = sandbox.execute_command("sleep 30", timeout=3)
        second = sandbox.execute_command("echo ok", timeout=3)

        assert "Command timed out after 3 seconds" in first
        assert second == "ok"
        assert [call["id"] for call in calls] == ["recovery-session", "recovery-session"]
        assert sandbox._recovery_session_id == "recovery-session"
        assert sandbox._default_shell_corrupted is False
        sandbox._client.shell.cleanup_session.assert_not_called()

    def test_hard_timeout_keeps_scoped_session(self, sandbox):
        from deerflow.community.aio_sandbox.aio_sandbox import _ScopedShellSession

        calls = []
        sandbox._scoped_shell_sessions["scope"] = _ScopedShellSession(session_id="scoped-session")
        sandbox._client.shell.exec_command = lambda command, **kwargs: (
            calls.append(kwargs)
            or SimpleNamespace(
                data=SimpleNamespace(
                    output="partial" if len(calls) == 1 else "ok",
                    exit_code=None if len(calls) == 1 else 0,
                    status="hard_timeout" if len(calls) == 1 else "completed",
                )
            )
        )
        sandbox._client.shell.cleanup_session = MagicMock()

        first = sandbox.execute_command_in_scope("sleep 30", scope_id="scope", timeout=3)
        second = sandbox.execute_command_in_scope("echo ok", scope_id="scope", timeout=3)

        assert "Command timed out after 3 seconds" in first
        assert second == "ok"
        assert [call["id"] for call in calls] == ["scoped-session", "scoped-session"]
        assert sandbox._scoped_shell_sessions["scope"].session_id == "scoped-session"
        assert sandbox._default_shell_corrupted is False
        sandbox._client.shell.cleanup_session.assert_not_called()

    @pytest.mark.parametrize("status", [None, "completed"])
    def test_terminal_statuses_keep_ordinary_exit_code_rendering(self, sandbox, status):
        out = sandbox._render_shell_output(
            "partial",
            7,
            status=status,
            timeout=3,
        )

        assert out == "partial\nExit Code: 7"

    def test_no_change_timeout_is_reported_without_replay(self, sandbox):
        executions = 0
        calls = []

        def exec_command(command, **kwargs):
            nonlocal executions
            executions += 1
            calls.append(kwargs)
            return SimpleNamespace(
                data=SimpleNamespace(
                    output="partial",
                    exit_code=None,
                    status="no_change_timeout",
                )
            )

        sandbox._client.shell.exec_command = exec_command

        out = sandbox.execute_command("quiet-command", timeout=900)

        assert executions == 1
        assert calls[0]["no_change_timeout"] == 905
        assert "no output change" in out
        assert "905 seconds" in out
        assert "may still be running" in out
        assert "Exit Code: 124" not in out

    def test_execute_command_passes_no_change_timeout(self, sandbox):
        """execute_command should pass no_change_timeout to exec_command."""
        calls = []

        def mock_exec(command, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(data=SimpleNamespace(output="ok"))

        sandbox._client.shell.exec_command = mock_exec

        sandbox.execute_command("echo hello")

        assert len(calls) == 1
        assert calls[0].get("no_change_timeout") == 605

    def test_fresh_session_passes_no_change_timeout(self, sandbox):
        """The fresh session after an ambiguous result should also pass no_change_timeout."""
        calls = []

        def mock_exec(command, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return SimpleNamespace(data=SimpleNamespace(output="'ErrorObservation' object has no attribute 'exit_code'"))
            return SimpleNamespace(data=SimpleNamespace(output="ok"))

        sandbox._client.shell.exec_command = mock_exec

        sandbox.execute_command("echo hello")

        assert len(calls) == 1
        sandbox.execute_command("next")
        assert len(calls) == 2
        assert calls[0].get("no_change_timeout") == 605
        assert calls[1].get("no_change_timeout") == 605

    def test_list_dir_passes_no_change_timeout(self, sandbox):
        """list_dir should pass no_change_timeout to exec_command."""
        calls = []

        def mock_exec(command, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(data=SimpleNamespace(output="/a\n/b\n\n__DF_FIND_STATUS__:0\n", exit_code=0))

        sandbox._client.shell.exec_command = mock_exec

        sandbox.list_dir("/test")

        assert len(calls) == 1
        assert calls[0].get("no_change_timeout") == sandbox._DEFAULT_NO_CHANGE_TIMEOUT


class _AioFileRoutes:
    """The AIO file routes as observed on AIO 1.11.0, served under the real SDK.

    ``/v1/file/read`` turns ``\\r\\n`` and ``\\r`` into ``\\n``. ``/v1/file/download``
    streams the stored bytes, answers 404 for a missing path and 400 for a
    directory. ``/v1/file/write`` stores the JSON ``content`` as given, ``\\r``
    included. ``streams`` serves a path from an iterator of chunks instead, to
    observe how much of a large or broken body the client consumed, and
    ``failures`` makes a download of a path fail in the transport.
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.streams: dict[str, Iterator[bytes]] = {}
        self.failures: dict[str, type[httpx.TransportError]] = {}
        #: Paths whose download answers with this HTTP status instead of content.
        self.statuses: dict[str, int] = {}
        self.routes: list[str] = []
        self.download_bytes = 0

    def _stream_file(self, data: bytes) -> Iterator[bytes]:
        self.download_bytes += len(data)
        yield data

    @staticmethod
    def _envelope(status: int, message: str, data=None) -> httpx.Response:
        return httpx.Response(status, json={"success": status == 200, "message": message, "data": data, "hint": None})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route = request.url.path
        self.routes.append(route)
        if route == "/v1/file/download":
            path = request.url.params["path"]
            if path in self.failures:
                raise self.failures[path]("connection reset", request=request)
            if path in self.statuses:
                return self._envelope(self.statuses[path], f"forced HTTP {self.statuses[path]}: {path}")
            if path in self.streams:
                return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=self.streams.pop(path))
            if path in self.files:
                return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=self._stream_file(self.files[path]))
            if any(name.startswith(path.rstrip("/") + "/") for name in self.files):
                return self._envelope(400, f"Path is not a file: {path}")
            return self._envelope(404, f"File does not exist: {path}")
        body = json.loads(request.content)
        if route == "/v1/file/write":
            data = body["content"].encode("utf-8")
            self.files[body["file"]] = self.files.get(body["file"], b"") + data if body.get("append") else data
            return self._envelope(200, "File written successfully", {"file": body["file"], "bytes_written": len(data)})
        if route == "/v1/file/read":
            text = self.files[body["file"]].decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            return self._envelope(200, "File read successfully", {"content": text, "file": body["file"]})
        return self._envelope(404, "Not Found")


@pytest.fixture()
def aio_files(monkeypatch):
    """An ``AioSandbox`` whose real SDK client talks to ``_AioFileRoutes``, with the sandbox tools bound to it."""
    from agent_sandbox import Sandbox as RealSdkClient

    import deerflow.community.aio_sandbox.aio_sandbox as aio_module

    routes = _AioFileRoutes()
    transport_client = httpx.Client(transport=httpx.MockTransport(routes), follow_redirects=True)
    monkeypatch.setattr(aio_module, "AioSandboxClient", lambda **kwargs: RealSdkClient(**{**kwargs, "httpx_client": transport_client}))
    sandbox = aio_module.AioSandbox(id="test-sandbox", base_url="http://localhost:8080")
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)
    try:
        yield sandbox, routes
    finally:
        transport_client.close()


def _tool_runtime() -> SimpleNamespace:
    return SimpleNamespace(state={"sandbox": {"sandbox_id": "test-sandbox"}}, context={"thread_id": "t1"})


class TestReadFile:
    """``/v1/file/read`` turns every line ending into "\\n" and its ranges also
    end lines at a bare "\\r", \\f and Unicode separators. ``read_file`` takes the
    stored bytes from the download route instead and slices ranges like
    ``LocalSandbox``, so a full read returns the endings as stored and a ranged
    read numbers the lines that ``count_file_lines`` counts."""

    def test_read_file_returns_line_endings_as_stored(self, aio_files):
        sandbox, routes = aio_files
        routes.files["/mnt/user-data/workspace/run.bat"] = b"a\r\nb\rc\n"

        assert sandbox.read_file("/mnt/user-data/workspace/run.bat") == "a\r\nb\rc\n"
        assert routes.routes == ["/v1/file/download"]

    @pytest.mark.parametrize(
        ("stored", "start_line", "end_line", "expected"),
        [
            pytest.param(b"one\r\ntwo\r\nthree\r\n", 2, 3, "two\nthree", id="crlf"),
            pytest.param(b"one\rtwo\nthree\n", 2, 2, "three", id="bare-cr-is-not-a-line-end"),
            pytest.param("one two\fx\nthree\n".encode(), 1, 1, "one two\fx", id="unicode-separators"),
            pytest.param(b"one\ntwo\n", 3, None, "", id="past-the-end"),
            pytest.param(b"one\ntwo\n", None, 1, "one", id="end-only"),
            pytest.param(b"a\n" + b"\r" * 5 + b"x\n", 2, 2, "\r" * 5 + "x", id="cr-run-then-text"),
            pytest.param(b"a\r\r\r\nb\r\n", 1, 2, "a\nb", id="several-crs-end-a-line"),
        ],
    )
    def test_ranged_read_file_ends_lines_only_at_lf(self, aio_files, stored, start_line, end_line, expected):
        sandbox, routes = aio_files
        routes.files["/mnt/user-data/workspace/f.txt"] = stored

        assert (
            sandbox.read_file(
                "/mnt/user-data/workspace/f.txt",
                start_line=start_line,
                end_line=end_line,
            )
            == expected
        )
        assert routes.routes == ["/v1/file/download"]

    def test_a_ranged_read_scans_a_run_of_carriage_returns_once(self, aio_files):
        # A run of "\r" followed by text made the ranged read quadratic in the
        # length of the run.
        sandbox, routes = aio_files

        def ranged_read(n: int) -> str:
            routes.files["/mnt/user-data/workspace/progress.log"] = b"a\n" + b"\r" * n + b"x\n"
            return sandbox.read_file("/mnt/user-data/workspace/progress.log", start_line=1, end_line=2)

        assert ranged_read(3) == "a\n\r\r\rx"
        assert growth(ranged_read, 4000) < LINEAR_LIMIT

    def test_read_file_reads_paths_outside_user_data(self, aio_files):
        # download_file() refuses paths outside /mnt/user-data; read_file must
        # keep reading skills and custom mounts.
        sandbox, routes = aio_files
        routes.files["/mnt/skills/custom/x/SKILL.md"] = b"---\r\nname: x\r\n"

        assert sandbox.read_file("/mnt/skills/custom/x/SKILL.md") == "---\r\nname: x\r\n"

    def test_read_file_does_not_wait_for_a_running_command(self, aio_files):
        sandbox, routes = aio_files
        routes.files["/mnt/user-data/workspace/f.txt"] = b"ok"
        results: list[str] = []

        with sandbox._lock:
            # A read that waited for the lock would park here; fail instead of hanging.
            reader = threading.Thread(target=lambda: results.append(sandbox.read_file("/mnt/user-data/workspace/f.txt")), daemon=True)
            reader.start()
            reader.join(timeout=10)
            finished = not reader.is_alive()
        reader.join()

        assert finished
        assert results == ["ok"]

    def test_an_oversized_file_raises_without_reading_the_rest(self, aio_files, monkeypatch):
        import deerflow.community.aio_sandbox.aio_sandbox as aio_module

        sandbox, routes = aio_files
        monkeypatch.setattr(aio_module, "_MAX_DOWNLOAD_SIZE", 4 * 1024 * 1024)
        chunks = iter([b"x" * (3 * 1024 * 1024), b"x" * (3 * 1024 * 1024), b"never read"])
        routes.streams["/mnt/user-data/workspace/huge.log"] = chunks

        with pytest.raises(OSError, match="larger than 4 MB; read part of it with bash") as raised:
            sandbox.read_file("/mnt/user-data/workspace/huge.log", start_line=1, end_line=10)
        assert raised.value.errno == errno.EFBIG
        assert next(chunks) == b"never read"

    def test_read_file_reports_a_binary_file_as_unreadable(self, aio_files):
        sandbox, routes = aio_files
        routes.files["/mnt/user-data/uploads/a.bin"] = b"\xafI~m\xd3"

        assert sandbox.read_file("/mnt/user-data/uploads/a.bin") == "Error: file not found or unreadable: /mnt/user-data/uploads/a.bin"

    def test_read_file_reports_a_directory_as_unreadable(self, aio_files):
        sandbox, routes = aio_files
        routes.files["/mnt/user-data/workspace/dir/inner.txt"] = b"x"

        assert sandbox.read_file("/mnt/user-data/workspace/dir") == "Error: file not found or unreadable: /mnt/user-data/workspace/dir"

    def test_read_file_reports_a_file_the_server_cannot_open_as_unreadable(self, aio_files):
        # The server sends headers before it opens the file, so a root-owned
        # file ends the response body early.
        def cut_off():
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body (received 0 bytes, expected 7)")
            yield b""

        sandbox, routes = aio_files
        routes.streams["/mnt/user-data/workspace/root600.txt"] = cut_off()

        assert sandbox.read_file("/mnt/user-data/workspace/root600.txt") == "Error: file not found or unreadable: /mnt/user-data/workspace/root600.txt"

    def test_read_file_marks_a_failed_read_as_failure_text(self, aio_files):
        from deerflow.sandbox.read_failure import ReadFailureText

        sandbox, routes = aio_files

        assert isinstance(sandbox.read_file("/mnt/user-data/workspace/missing.py"), ReadFailureText)

    def test_read_file_keeps_error_prefixed_content_unmarked(self, aio_files):
        from deerflow.sandbox.read_failure import ReadFailureText

        sandbox, routes = aio_files
        routes.files["/mnt/user-data/workspace/log.txt"] = b"Error: first entry\nsecond entry\n"

        content = sandbox.read_file("/mnt/user-data/workspace/log.txt")

        assert content == "Error: first entry\nsecond entry\n"
        assert not isinstance(content, ReadFailureText)

    def test_read_file_marks_an_http_failure_as_failure_text(self, aio_files):
        from deerflow.sandbox.read_failure import ReadFailureText

        sandbox, routes = aio_files
        routes.statuses["/mnt/user-data/workspace/busy.txt"] = 503

        content = sandbox.read_file("/mnt/user-data/workspace/busy.txt")

        assert content == "Error: failed to read /mnt/user-data/workspace/busy.txt (HTTP 503)"
        assert isinstance(content, ReadFailureText)

    def test_read_file_marks_a_non_efbig_oserror_as_failure_text(self, aio_files, monkeypatch):
        import deerflow.community.aio_sandbox.aio_sandbox as aio_module
        from deerflow.sandbox.read_failure import ReadFailureText

        sandbox, routes = aio_files
        routes.files["/mnt/user-data/workspace/broken.txt"] = b"content"
        monkeypatch.setattr(aio_module, "read_download_stream", lambda *args, **kwargs: (_ for _ in ()).throw(OSError(errno.EIO, "input/output error")))

        content = sandbox.read_file("/mnt/user-data/workspace/broken.txt")

        assert content == f"Error: [Errno {errno.EIO}] input/output error"
        assert isinstance(content, ReadFailureText)

    def test_read_file_marks_a_transport_failure_as_failure_text(self, aio_files):
        from deerflow.sandbox.read_failure import ReadFailureText

        sandbox, routes = aio_files
        routes.failures["/mnt/user-data/workspace/down.txt"] = httpx.ConnectError

        content = sandbox.read_file("/mnt/user-data/workspace/down.txt")

        assert content.startswith("Error:")
        assert isinstance(content, ReadFailureText)


_AIO_PATH = "/mnt/user-data/outputs/f.txt"


def _aio_str_replace(old_str: str, new_str: str, replace_all: bool = False, path: str = _AIO_PATH):
    from deerflow.sandbox.tools import str_replace_tool

    return str_replace_tool.func(runtime=_tool_runtime(), description="d", path=path, old_str=old_str, new_str=new_str, replace_all=replace_all)


@pytest.mark.parametrize("scenario", ["default", "syntax", "syntax-error", "read-error", "stale"])
def test_single_str_replace_on_aio_downloads_one_snapshot(aio_files, scenario):
    from _agent_e2e_helpers import build_single_tool_call_model
    from langchain_core.messages import HumanMessage, ToolMessage
    from support.str_replace import edit_agent

    from deerflow.agents.middlewares.harness_guard_middleware import HARNESS_GUARD_KEY, HarnessGuardMiddleware
    from deerflow.agents.middlewares.read_before_write_middleware import WRITE_BLOCK_KEY, ReadBeforeWriteMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
    from deerflow.config.harness_guard_config import HarnessGuardConfig

    sandbox, routes = aio_files
    path = "/mnt/user-data/workspace/test.py"
    source = 'value = "早"\r\n'.encode()
    routes.files[path] = source
    state = {"sandbox": {"sandbox_id": sandbox.id}, "messages": [HumanMessage(content="Edit the file")]}
    context = {"thread_id": "aio-single-edit"}
    gate = ReadBeforeWriteMiddleware()
    reader = edit_agent(build_single_tool_call_model(tool_name="read_file", tool_args={"path": path}), gate)
    read_state = reader.invoke(state, context=context)
    assert any(m.additional_kwargs.get("deerflow_read_mark") for m in read_state["messages"] if isinstance(m, ToolMessage))
    if scenario == "read-error":
        routes.statuses[path] = 503
    if scenario == "stale":
        source += b"# changed\n"
        routes.files[path] = source
    routes.routes.clear()
    routes.download_bytes = 0

    middleware = [gate]
    if scenario.startswith("syntax"):
        middleware.append(HarnessGuardMiddleware(HarnessGuardConfig(write_verify_syntax=True, block_on_syntax_error=True)))
    middleware.append(ToolErrorHandlingMiddleware())
    new_str = "(" if scenario == "syntax-error" else '"晚"'
    model = build_single_tool_call_model(tool_name="str_replace", tool_args={"path": path, "old_str": '"早"', "new_str": new_str})
    result = edit_agent(model, *middleware).invoke(read_state, context=context)
    message = [m for m in result["messages"] if isinstance(m, ToolMessage)][-1]
    successful = scenario in {"default", "syntax"}
    if successful:
        assert message.content == "OK"
    else:
        assert message.additional_kwargs[TOOL_META_KEY]["status"] == "error"
    if scenario == "stale":
        assert message.additional_kwargs[WRITE_BLOCK_KEY] == {"path": path, "tool": "str_replace"}
    if scenario == "syntax-error":
        assert message.additional_kwargs[HARNESS_GUARD_KEY]["reason"] == "syntax_error"
    assert routes.files[path] == (source.replace("早".encode(), "晚".encode()) if successful else source)
    assert routes.routes.count("/v1/file/write") == int(successful)
    assert routes.routes.count("/v1/file/download") == 1
    assert routes.download_bytes == (0 if scenario == "read-error" else len(source))


def _aio_ranged_read(start_line: int, end_line: int) -> str:
    from deerflow.sandbox.tools import read_file_tool

    return read_file_tool.func(runtime=_tool_runtime(), path=_AIO_PATH, start_line=start_line, end_line=end_line)


@pytest.mark.parametrize(
    ("stored", "old_str", "new_str", "expected"),
    [
        pytest.param(b"@echo off\r\nset NAME=old\r\necho %NAME%\r\n", "old", "new", b"@echo off\r\nset NAME=new\r\necho %NAME%\r\n", id="crlf"),
        pytest.param(b"one\rtwo old\rthree\r", "old", "new", b"one\rtwo new\rthree\r", id="cr-only"),
        pytest.param(b"one\r\ntwo old\nthree\rfour", "old", "new", b"one\r\ntwo new\nthree\rfour", id="mixed"),
        pytest.param(b"one\ntwo old\nthree\n", "old", "new", b"one\ntwo new\nthree\n", id="lf"),
        pytest.param(b"first\r\nsecond\r\n", "first\nsecond", "1\n2", b"1\r\n2\r\n", id="crlf-multiline-lf-old-str"),
    ],
)
def test_str_replace_on_aio_keeps_the_file_line_endings(aio_files, stored, old_str, new_str, expected):
    _, routes = aio_files
    routes.files[_AIO_PATH] = stored

    assert _aio_str_replace(old_str, new_str) == "OK"
    assert routes.files[_AIO_PATH] == expected
    assert routes.routes == ["/v1/file/download", "/v1/file/write"]


@pytest.mark.parametrize(
    ("stored", "lines", "first", "every"),
    [
        # Lines 1-3 end in CRLF, LF, LF; the same text occurs again with LF
        # only and with CRLF only. The ranged read is "a\nb\nc" either way,
        # and the first match in file order is the mixed one.
        pytest.param(b"a\r\nb\nc\nsep\na\nb\nc\n", (1, 3), b"A\r\nB\nC\nsep\na\nb\nc\n", b"A\r\nB\nC\nsep\nA\nB\nC\n", id="later-lf-only"),
        pytest.param(b"a\r\nb\nc\nsep\na\r\nb\r\nc\r\n", (1, 3), b"A\r\nB\nC\nsep\na\r\nb\r\nc\r\n", b"A\r\nB\nC\nsep\nA\r\nB\r\nC\r\n", id="later-crlf-only"),
        # An earlier plain occurrence still comes first.
        pytest.param(b"a\nb\nsep\na\r\nb\n", (4, 5), b"A\nB\nsep\na\r\nb\n", b"A\nB\nsep\nA\r\nB\n", id="earlier-lf-only"),
        # Lines 3-5 read as "c\nd\ne"; the span crosses from CRLF to LF.
        pytest.param(b"a\r\nb\r\nc\r\nd\ne\n", (3, 5), b"a\r\nb\r\nC\r\nD\nE\n", b"a\r\nb\r\nC\r\nD\nE\n", id="single-mixed-span"),
    ],
)
def test_str_replace_on_aio_edits_a_ranged_read_in_file_order(aio_files, stored, lines, first, every):
    # Each line of new_str keeps the ending of the line it replaces.
    _, routes = aio_files
    routes.files[_AIO_PATH] = stored
    old_str = _aio_ranged_read(*lines)
    new_str = old_str.upper()

    assert _aio_str_replace(old_str, new_str) == "OK"
    assert routes.files[_AIO_PATH] == first

    routes.files[_AIO_PATH] = stored
    assert _aio_str_replace(old_str, new_str, replace_all=True) == "OK"
    assert routes.files[_AIO_PATH] == every
    assert "/v1/file/read" not in routes.routes


def test_str_replace_on_aio_leaves_a_file_without_the_snippet_unchanged(aio_files):
    _, routes = aio_files
    routes.files[_AIO_PATH] = b"a\r\nb\nc\r\n"

    assert _aio_str_replace("a\nc", "x").startswith("Error: String to replace not found in file")
    assert routes.files[_AIO_PATH] == b"a\r\nb\nc\r\n"
    assert "/v1/file/write" not in routes.routes


def test_str_replace_on_aio_does_not_create_a_file_from_a_read_error(aio_files):
    # The missing file is reported as text, and "report" occurs in its path.
    # Without the guard the message would become the new file's content.
    _, routes = aio_files
    path = "/mnt/user-data/workspace/report.py"

    result = _aio_str_replace("report", "summary", path=path)

    assert result == f"Error: file not found or unreadable: {path}"
    assert path not in routes.files
    assert "/v1/file/write" not in routes.routes


def test_str_replace_on_aio_reports_the_read_error_before_looking_for_the_snippet(aio_files):
    # A missing file reports the read failure even when old_str does not occur
    # in the error message; the not-found message would hide the real cause.
    _, routes = aio_files
    path = "/mnt/user-data/workspace/missing.py"

    result = _aio_str_replace("absent", "x", path=path)

    assert result == f"Error: file not found or unreadable: {path}"
    assert "/v1/file/write" not in routes.routes


def test_str_replace_on_aio_does_not_overwrite_a_binary_file_with_the_read_error(aio_files):
    # The unreadable-file message contains the path, so "f.txt" matches it.
    _, routes = aio_files
    original = b"PK\x03\x04\x82\x00"
    routes.files[_AIO_PATH] = original

    result = _aio_str_replace("f.txt", "g.txt")

    assert result == f"Error: file not found or unreadable: {_AIO_PATH}"
    assert routes.files[_AIO_PATH] == original
    assert "/v1/file/write" not in routes.routes


def test_str_replace_on_aio_reports_a_missing_file_even_with_an_empty_old_str(aio_files):
    _, routes = aio_files
    path = "/mnt/user-data/workspace/missing.py"

    result = _aio_str_replace("", "x", path=path)

    assert result == f"Error: file not found or unreadable: {path}"
    assert "/v1/file/write" not in routes.routes


def test_str_replace_on_aio_edits_a_file_that_starts_with_the_error_prefix(aio_files):
    # A successful read stays plain text even when the file starts with the
    # provider failure text, so the edit happens normally.
    _, routes = aio_files
    source = b"Error: connection reset\nretry after 30s\n"
    routes.files[_AIO_PATH] = source

    result = _aio_str_replace("30s", "60s")

    assert result == "OK"
    assert routes.files[_AIO_PATH] == b"Error: connection reset\nretry after 60s\n"
    assert "/v1/file/write" in routes.routes


def test_str_replace_on_aio_edits_a_file_whose_error_prefix_is_not_at_the_start(aio_files):
    # The provider marks a failed read; the text itself does not decide, so
    # content that only contains the prefix stays editable.
    _, routes = aio_files
    routes.files[_AIO_PATH] = b"log\nError: disk full\nretry\n"

    result = _aio_str_replace("disk full", "disk ok")

    assert result == "OK"
    assert routes.files[_AIO_PATH] == b"log\nError: disk ok\nretry\n"


class TestOversizedFileGate:
    """A file over the download limit cannot be read, so read_file never marks
    it. The read-before-write gate blocks writes to it instead of failing
    open, and str_replace never writes an error string over it."""

    @pytest.fixture()
    def huge_file(self, aio_files, monkeypatch):
        import deerflow.community.aio_sandbox.aio_sandbox as aio_module

        sandbox, routes = aio_files
        monkeypatch.setattr(aio_module, "_MAX_DOWNLOAD_SIZE", 1024)
        routes.files["/mnt/user-data/workspace/huge.log"] = b"read me\n" * 512
        return routes

    @staticmethod
    def _gated_call(name: str, args: dict):
        from langchain_core.messages import ToolMessage
        from langgraph.prebuilt.tool_node import ToolCallRequest

        from deerflow.agents.middlewares.read_before_write_middleware import (
            WRITE_BLOCK_KEY,
            ReadBeforeWriteMiddleware,
        )
        from deerflow.sandbox.tools import str_replace_tool, write_file_tool

        tool = {"write_file": write_file_tool, "str_replace": str_replace_tool}[name]
        runtime = _tool_runtime()
        runtime.tool_call_id = "call-1"
        request = ToolCallRequest(tool_call={"name": name, "args": args, "id": "call-1"}, tool=tool, state={"messages": []}, runtime=runtime)

        def handler(req):
            result = tool.func(runtime=runtime, **req.tool_call["args"])
            return result if isinstance(result, ToolMessage) else ToolMessage(content=result, tool_call_id="call-1", name=name)

        result = ReadBeforeWriteMiddleware().wrap_tool_call(request, handler)
        return result, WRITE_BLOCK_KEY

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            pytest.param("write_file", {"path": "/mnt/user-data/workspace/huge.log", "content": "replaced"}, id="write_file"),
            pytest.param("write_file", {"path": "/mnt/user-data/workspace/huge.log", "content": "more", "append": True}, id="append"),
            pytest.param("str_replace", {"path": "/mnt/user-data/workspace/huge.log", "old_str": "read", "new_str": "x"}, id="str_replace"),
        ],
    )
    def test_a_write_over_an_oversized_file_is_blocked(self, huge_file, name, args):
        result, write_block_key = self._gated_call(name, args)

        assert result.status == "error"
        assert result.additional_kwargs[write_block_key]["tool"] == name
        assert "too large to read" in result.content
        assert huge_file.files["/mnt/user-data/workspace/huge.log"] == b"read me\n" * 512
        assert "/v1/file/write" not in huge_file.routes

    def test_str_replace_does_not_write_an_error_string_over_it(self, huge_file):
        # Without the gate, str_replace itself must still refuse: "read"
        # occurs in an error message and would be replaced inside it.
        result = _aio_str_replace("read", "x", path="/mnt/user-data/workspace/huge.log")

        assert result.startswith("Error: ")
        assert "/v1/file/write" not in huge_file.routes

    def test_a_new_file_is_still_created(self, huge_file):
        result, _ = self._gated_call("write_file", {"path": "/mnt/user-data/workspace/new.txt", "content": "fresh\r\n"})

        assert result.status != "error"
        assert huge_file.files["/mnt/user-data/workspace/new.txt"] == b"fresh\r\n"


class TestWriteFile:
    def test_append_uses_server_append_without_pre_read(self, sandbox):
        sandbox._client.file.read_file = MagicMock(side_effect=RuntimeError("read timed out"))
        sandbox._client.file.write_file = MagicMock()

        sandbox.write_file("/mnt/user-data/workspace/report.txt", "tail", append=True)

        sandbox._client.file.read_file.assert_not_called()
        sandbox._client.file.write_file.assert_called_once_with(
            file="/mnt/user-data/workspace/report.txt",
            content="tail",
            append=True,
        )

    def test_overwrite_keeps_existing_request_shape(self, sandbox):
        sandbox._client.file.write_file = MagicMock()

        sandbox.write_file("/mnt/user-data/workspace/report.txt", "replacement")

        sandbox._client.file.write_file.assert_called_once_with(
            file="/mnt/user-data/workspace/report.txt",
            content="replacement",
        )


class TestConcurrentFileWrites:
    """Verify file write paths do not lose concurrent updates."""

    def test_append_should_preserve_both_parallel_writes(self, sandbox):
        storage = {"content": "seed\n"}
        state_lock = threading.Lock()

        def write_back(*, file, content, append=False, **kwargs):
            with state_lock:
                if append:
                    storage["content"] += content
                else:
                    storage["content"] = content
            return SimpleNamespace(data=SimpleNamespace())

        sandbox.read_file = MagicMock(side_effect=AssertionError("native append must not pre-read"))
        sandbox._client.file.write_file = write_back

        barrier = threading.Barrier(2)

        def writer(payload: str):
            barrier.wait()
            sandbox.write_file("/tmp/shared.log", payload, append=True)

        threads = [
            threading.Thread(target=writer, args=("A\n",)),
            threading.Thread(target=writer, args=("B\n",)),
        ]

        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert storage["content"] in {"seed\nA\nB\n", "seed\nB\nA\n"}

    def test_file_and_dir_ops_do_not_wait_for_running_lead_shell_command(self, sandbox):
        """A long lead shell command must not block subagent file writes, downloads, list_dir, or find-based glob."""
        sandbox._default_shell_corrupted = True
        sandbox._recovery_session_id = "recovery-lead"

        lead_running = threading.Event()
        release_lead = threading.Event()
        created_sessions: list[str] = []
        cleaned_sessions: list[str] = []
        exec_session_ids: list[tuple[str, str | None]] = []
        writes: list[tuple[str, str, str | None]] = []

        def create_session(id, **kwargs):
            created_sessions.append(id)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def cleanup_session(session_id, **kwargs):
            cleaned_sessions.append(session_id)

        def exec_command(command, **kwargs):
            sid = kwargs.get("id")
            exec_session_ids.append((command, sid))
            if command == "sleep 60":
                lead_running.set()
                assert release_lead.wait(timeout=5), "timed out waiting to release lead command"
                return SimpleNamespace(data=SimpleNamespace(output="lead done", exit_code=0, status="completed"))
            return SimpleNamespace(data=SimpleNamespace(output="/mnt/user-data/workspace/a.txt\n\n__DF_FIND_STATUS__:0\n", exit_code=0, status="completed"))

        def write_file(*, file, content, append=False, encoding=None, **kwargs):
            writes.append((file, content, encoding))
            return SimpleNamespace(data=SimpleNamespace())

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.cleanup_session = cleanup_session
        sandbox._client.shell.exec_command = exec_command
        sandbox._client.file.write_file = write_file
        sandbox._client.file.download_file = MagicMock(return_value=iter([b"payload"]))

        lead_results: list[object] = []
        lead_thread = threading.Thread(target=lambda: lead_results.append(sandbox.execute_command("sleep 60")), daemon=True)
        lead_thread.start()

        subagent_results: dict[str, object] = {}
        subagent_errors: list[BaseException] = []
        subagent_done = threading.Event()

        def run_subagent_ops() -> None:
            try:
                sandbox.write_file("/mnt/user-data/workspace/out.txt", "hello")
                sandbox.update_file("/mnt/user-data/workspace/bin.dat", b"raw")
                subagent_results["download"] = sandbox.download_file("/mnt/user-data/workspace/in.bin")
                subagent_results["list_dir"] = sandbox.list_dir("/mnt/user-data/workspace")
                subagent_results["glob"] = sandbox.glob("/mnt/user-data/workspace", "*.txt", include_dirs=True)
            except BaseException as exc:  # pragma: no cover - surfaced below
                subagent_errors.append(exc)
            finally:
                subagent_done.set()

        subagent_thread = threading.Thread(target=run_subagent_ops, daemon=True)
        finished_while_lead_running = False
        try:
            assert lead_running.wait(timeout=10), "lead command did not start"
            subagent_thread.start()
            finished_while_lead_running = subagent_done.wait(timeout=10)
        finally:
            release_lead.set()
            lead_thread.join(timeout=10)
            subagent_thread.join(timeout=10)

        assert not subagent_errors
        assert finished_while_lead_running, "file/dir operations blocked behind running lead shell command"
        assert lead_results == ["lead done"]
        assert subagent_results["download"] == b"payload"
        assert subagent_results["list_dir"] == ["/mnt/user-data/workspace/a.txt"]
        assert subagent_results["glob"] == (["/mnt/user-data/workspace/a.txt"], False)
        assert len(writes) == 2
        # list_dir and find-based glob must each use an ephemeral session distinct from recovery-lead and clean it up.
        non_lead_sessions = [sid for cmd, sid in exec_session_ids if cmd != "sleep 60"]
        assert len(non_lead_sessions) == 2
        assert all(sid is not None and sid != "recovery-lead" for sid in non_lead_sessions)
        assert set(non_lead_sessions) == set(created_sessions)
        assert set(non_lead_sessions) == set(cleaned_sessions)

    def test_concurrent_ephemeral_find_sessions_are_bounded_to_one(self, sandbox):
        """Parallel list_dir/glob calls while lead holds _lock must allocate at most one ephemeral session at a time."""
        lead_running = threading.Event()
        release_lead = threading.Event()
        first_find_entered = threading.Event()
        release_first_find = threading.Event()
        active_ephemeral = 0
        max_active_ephemeral = 0
        counter_lock = threading.Lock()

        def create_session(id, **kwargs):
            nonlocal active_ephemeral, max_active_ephemeral
            with counter_lock:
                active_ephemeral += 1
                max_active_ephemeral = max(max_active_ephemeral, active_ephemeral)
            return SimpleNamespace(data=SimpleNamespace(session_id=id))

        def cleanup_session(session_id, **kwargs):
            nonlocal active_ephemeral
            with counter_lock:
                active_ephemeral -= 1

        def exec_command(command, **kwargs):
            if command == "sleep 60":
                lead_running.set()
                assert release_lead.wait(timeout=10)
                return SimpleNamespace(data=SimpleNamespace(output="lead done", exit_code=0, status="completed"))
            if not first_find_entered.is_set():
                first_find_entered.set()
                assert release_first_find.wait(timeout=10)
            return SimpleNamespace(data=SimpleNamespace(output="/mnt/user-data/workspace/a.txt\n\n__DF_FIND_STATUS__:0\n", exit_code=0, status="completed"))

        sandbox._client.shell.create_session = create_session
        sandbox._client.shell.cleanup_session = cleanup_session
        sandbox._client.shell.exec_command = exec_command

        lead_thread = threading.Thread(target=lambda: sandbox.execute_command("sleep 60"), daemon=True)
        done_a = threading.Event()
        done_b = threading.Event()
        results: list[list[str]] = []

        def run_list(done_event: threading.Event) -> None:
            try:
                results.append(sandbox.list_dir("/mnt/user-data/workspace"))
            finally:
                done_event.set()

        t_a = threading.Thread(target=run_list, args=(done_a,), daemon=True)
        t_b = threading.Thread(target=run_list, args=(done_b,), daemon=True)
        lead_thread.start()
        try:
            assert lead_running.wait(timeout=10)
            t_a.start()
            assert first_find_entered.wait(timeout=10)
            t_b.start()
            release_first_find.set()
            assert done_a.wait(timeout=10)
            assert done_b.wait(timeout=10)
        finally:
            release_first_find.set()
            release_lead.set()
            lead_thread.join(timeout=10)
            t_a.join(timeout=10)
            t_b.join(timeout=10)

        assert len(results) == 2
        assert max_active_ephemeral == 1
        assert active_ephemeral == 0

    def test_list_dir_falls_back_to_default_shell_on_http_501_session_create(self, monkeypatch):
        """HTTP 501 from /v1/shell/sessions/create is a definite failure that reaches the default-shell fallback without quarantining the sandbox."""
        import json

        from agent_sandbox import Sandbox as RealSdkClient

        import deerflow.community.aio_sandbox.aio_sandbox as aio_module

        lead_running = threading.Event()
        saw_501 = threading.Event()
        release_lead = threading.Event()
        shell_create_attempts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal shell_create_attempts
            path = request.url.path
            if path == "/v1/shell/sessions/create":
                shell_create_attempts += 1
                saw_501.set()
                return httpx.Response(501, json={"success": False, "message": "Not Implemented"})
            if path == "/v1/shell/exec":
                body = json.loads(request.content.decode("utf-8"))
                if body.get("command") == "sleep 60":
                    lead_running.set()
                    assert release_lead.wait(timeout=10), "timed out waiting to release lead command"
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "message": "ok",
                            "data": {"session_id": "default", "command": "sleep 60", "status": "completed", "output": "lead done", "exit_code": 0},
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "message": "ok",
                        "data": {
                            "session_id": "default",
                            "command": body.get("command", ""),
                            "status": "completed",
                            "output": "/mnt/user-data/workspace/a.txt\n\n__DF_FIND_STATUS__:0\n",
                            "exit_code": 0,
                        },
                    },
                )
            return httpx.Response(404, json={"success": False, "message": "Not Found"})

        transport_client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        monkeypatch.setattr(aio_module, "AioSandboxClient", lambda **kwargs: RealSdkClient(**{**kwargs, "httpx_client": transport_client}))
        real_sandbox = aio_module.AioSandbox(id="sb-501", base_url="http://localhost:8080")

        lead_results: list[str] = []
        list_results: list[list[str]] = []
        list_errors: list[BaseException] = []

        def run_list() -> None:
            try:
                list_results.append(real_sandbox.list_dir("/mnt/user-data/workspace"))
            except BaseException as exc:  # pragma: no cover - surfaced below
                list_errors.append(exc)

        lead_thread = threading.Thread(target=lambda: lead_results.append(real_sandbox.execute_command("sleep 60")), daemon=True)
        list_thread = threading.Thread(target=run_list, daemon=True)
        try:
            lead_thread.start()
            assert lead_running.wait(timeout=10), "lead command did not start"
            list_thread.start()
            assert saw_501.wait(timeout=10), "ephemeral session create did not hit HTTP 501"
            release_lead.set()
            lead_thread.join(timeout=10)
            list_thread.join(timeout=10)
        finally:
            release_lead.set()
            real_sandbox.close()
            transport_client.close()

        assert not list_errors
        assert shell_create_attempts == 1
        assert lead_results == ["lead done"]
        assert list_results == [["/mnt/user-data/workspace/a.txt"]]
        assert not real_sandbox.requires_container_recycle

    def test_close_drains_inflight_bash_session_create_before_final_cleanup_snapshot(self, monkeypatch):
        """close() must drain active _use_client() operations before taking the final ambiguous-session cleanup snapshot."""
        import json

        from agent_sandbox import Sandbox as RealSdkClient

        import deerflow.community.aio_sandbox.aio_sandbox as aio_module

        create_started = threading.Event()
        release_create = threading.Event()
        created_session_ids: list[str] = []
        closed_session_ids: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/bash/sessions/create":
                body = json.loads(request.content.decode("utf-8"))
                created_session_ids.append(body["session_id"])
                create_started.set()
                assert release_create.wait(timeout=10), "timed out waiting to release bash create"
                raise httpx.ReadTimeout("timed out creating bash session", request=request)
            if path.startswith("/v1/bash/sessions/") and path.endswith("/close"):
                sid = path.removeprefix("/v1/bash/sessions/").removesuffix("/close")
                closed_session_ids.append(sid)
                return httpx.Response(200, json={"success": True, "message": "closed"})
            return httpx.Response(404, json={"success": False, "message": "Not Found"})

        transport_client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        monkeypatch.setattr(aio_module, "AioSandboxClient", lambda **kwargs: RealSdkClient(**{**kwargs, "httpx_client": transport_client}))
        real_sandbox = aio_module.AioSandbox(id="sb-close-drain", base_url="http://localhost:8080")

        # Wrap _ambiguous_session_creation_snapshot to assert _active_client_ops is already 0 when close() takes it.
        orig_snapshot = real_sandbox._ambiguous_session_creation_snapshot
        active_ops_at_snapshot: list[int] = []

        def observe_snapshot():
            active_ops_at_snapshot.append(real_sandbox._active_client_ops)
            return orig_snapshot()

        real_sandbox._ambiguous_session_creation_snapshot = observe_snapshot  # type: ignore[method-assign]

        # Wrap condition.wait_for so the test deterministically releases the in-flight create once close() starts draining.
        orig_wait_for = real_sandbox._client_use_condition.wait_for

        def notify_then_wait_for(predicate, timeout=None):
            release_create.set()
            return orig_wait_for(predicate, timeout=timeout)

        monkeypatch.setattr(real_sandbox._client_use_condition, "wait_for", notify_then_wait_for)

        cmd_results: list[str] = []
        cmd_thread = threading.Thread(
            target=lambda: cmd_results.append(real_sandbox.execute_command("echo hi", env={"DEMO": "1"})),
            daemon=True,
        )
        close_thread = threading.Thread(target=real_sandbox.close, daemon=True)
        try:
            cmd_thread.start()
            assert create_started.wait(timeout=10), "bash create did not start"
            close_thread.start()
            cmd_thread.join(timeout=10)
            close_thread.join(timeout=10)
        finally:
            release_create.set()
            transport_client.close()

        assert len(created_session_ids) == 1
        sid = created_session_ids[0]
        assert active_ops_at_snapshot == [0]
        # Initial ambiguous-create cleanup + close-time cleanup retry.
        assert closed_session_ids == [sid, sid]
        assert real_sandbox._client is None
        assert real_sandbox._closed is True

    def test_file_and_dir_ops_do_not_wait_for_running_env_bash_command(self, sandbox):
        """A long lead env-bearing bash command must not block subagent file writes, downloads, or list_dir."""
        lead_running = threading.Event()
        release_lead = threading.Event()

        def bash_exec(command, **kwargs):
            lead_running.set()
            assert release_lead.wait(timeout=10), "timed out waiting to release env bash command"
            return SimpleNamespace(data=SimpleNamespace(stdout="env done", stderr="", exit_code=0, status="completed"))

        sandbox._client.bash.create_session = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(session_id="bash-lead-1")))
        sandbox._client.bash.close_session = MagicMock()
        sandbox._client.bash.exec = bash_exec
        sandbox._client.file.write_file = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace()))
        sandbox._client.file.download_file = MagicMock(return_value=iter([b"bytes"]))
        sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="/mnt/user-data/workspace/f.txt\n\n__DF_FIND_STATUS__:0\n", exit_code=0, status="completed")))

        lead_results: list[object] = []
        lead_thread = threading.Thread(target=lambda: lead_results.append(sandbox.execute_command("sleep 60", env={"DEMO_MODE": "1"})), daemon=True)
        lead_thread.start()

        subagent_results: dict[str, object] = {}
        subagent_errors: list[BaseException] = []
        subagent_done = threading.Event()

        def run_subagent_ops() -> None:
            try:
                sandbox.write_file("/mnt/user-data/workspace/out.txt", "hello")
                sandbox.update_file("/mnt/user-data/workspace/bin.dat", b"raw")
                subagent_results["download"] = sandbox.download_file("/mnt/user-data/workspace/in.bin")
                subagent_results["list_dir"] = sandbox.list_dir("/mnt/user-data/workspace")
            except BaseException as exc:  # pragma: no cover - surfaced below
                subagent_errors.append(exc)
            finally:
                subagent_done.set()

        subagent_thread = threading.Thread(target=run_subagent_ops, daemon=True)
        finished_while_lead_running = False
        try:
            assert lead_running.wait(timeout=10), "env bash command did not start"
            subagent_thread.start()
            finished_while_lead_running = subagent_done.wait(timeout=10)
        finally:
            release_lead.set()
            lead_thread.join(timeout=10)
            subagent_thread.join(timeout=10)

        assert not subagent_errors
        assert finished_while_lead_running, "file/dir operations blocked behind running env bash command"
        assert lead_results == ["env done"]
        assert subagent_results["download"] == b"bytes"
        assert subagent_results["list_dir"] == ["/mnt/user-data/workspace/f.txt"]


class TestDownloadFile:
    """Tests for AioSandbox.download_file."""

    def test_returns_concatenated_bytes(self, sandbox):
        """download_file should join chunks from the client iterator into bytes."""
        sandbox._client.file.download_file = MagicMock(return_value=[b"hel", b"lo"])

        result = sandbox.download_file("/mnt/user-data/outputs/file.bin")

        assert result == b"hello"
        sandbox._client.file.download_file.assert_called_once_with(path="/mnt/user-data/outputs/file.bin")

    def test_returns_empty_bytes_for_empty_file(self, sandbox):
        """download_file should return b'' when the iterator yields nothing."""
        sandbox._client.file.download_file = MagicMock(return_value=iter([]))

        result = sandbox.download_file("/mnt/user-data/outputs/empty.bin")

        assert result == b""

    def test_pins_client_without_holding_shell_lock_during_download(self, sandbox):
        """download_file should track active client use for close() without holding the legacy shell lock."""
        observed: list[tuple[bool, int]] = []

        def tracking_download(path):
            observed.append((sandbox._lock.locked(), sandbox._active_client_ops))
            return iter([b"data"])

        sandbox._client.file.download_file = tracking_download

        sandbox.download_file("/mnt/user-data/outputs/file.bin")

        assert observed == [(False, 1)]
        assert sandbox._active_client_ops == 0

    def test_raises_oserror_on_client_error(self, sandbox):
        """download_file should wrap client exceptions as OSError."""
        sandbox._client.file.download_file = MagicMock(side_effect=RuntimeError("network error"))

        with pytest.raises(OSError, match="network error"):
            sandbox.download_file("/mnt/user-data/outputs/file.bin")

    def test_preserves_oserror_from_client(self, sandbox):
        """OSError raised by the client should propagate without re-wrapping."""
        sandbox._client.file.download_file = MagicMock(side_effect=OSError("disk error"))

        with pytest.raises(OSError, match="disk error"):
            sandbox.download_file("/mnt/user-data/outputs/file.bin")

    def test_rejects_path_outside_virtual_prefix_and_logs_error(self, sandbox, caplog):
        """download_file must reject downloads outside /mnt/user-data and log the reason."""
        sandbox._client.file.download_file = MagicMock()

        with caplog.at_level("ERROR"):
            with pytest.raises(PermissionError, match="must be under"):
                sandbox.download_file("/etc/passwd")

        assert "outside allowed directory" in caplog.text
        sandbox._client.file.download_file.assert_not_called()

    @pytest.mark.parametrize(
        "path",
        [
            "/mnt/workspace/../../etc/passwd",
            "../secret",
            "/a/b/../../../etc/shadow",
        ],
    )
    def test_rejects_path_traversal(self, sandbox, path):
        """download_file must reject paths containing '..' before calling the client."""
        sandbox._client.file.download_file = MagicMock()

        with pytest.raises(PermissionError, match="path traversal"):
            sandbox.download_file(path)

        sandbox._client.file.download_file.assert_not_called()

    def test_single_chunk(self, sandbox):
        """download_file should work correctly with a single-chunk response."""
        sandbox._client.file.download_file = MagicMock(return_value=[b"single-chunk"])

        result = sandbox.download_file("/mnt/user-data/outputs/single.bin")

        assert result == b"single-chunk"


class TestClose:
    """Verify AioSandbox.close() tears down the host-side HTTP client (#2872)."""

    def test_close_waits_for_download_stream_cleanup(self, sandbox):
        reading = threading.Event()
        allow_read = threading.Event()
        closing = threading.Event()
        stream_closed = threading.Event()
        close_observed_cleanup = []
        outcomes = []
        waited_for_reader = False

        class ObservedCondition:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def __enter__(self):
                return self._wrapped.__enter__()

            def __exit__(self, *args):
                return self._wrapped.__exit__(*args)

            def notify_all(self):
                return self._wrapped.notify_all()

            def wait_for(self, predicate, timeout=None):
                nonlocal waited_for_reader
                if threading.current_thread().name == "download-close":
                    if not predicate():
                        waited_for_reader = True
                    closing.set()
                return self._wrapped.wait_for(predicate, timeout=timeout)

        def stream():
            try:
                reading.set()
                assert allow_read.wait(timeout=5)
                yield b"data"
            finally:
                stream_closed.set()

        def close_client():
            close_observed_cleanup.append(stream_closed.is_set())

        http_client = MagicMock(spec=["close"])
        http_client.close.side_effect = close_client
        sandbox._client._client_wrapper = SimpleNamespace(httpx_client=SimpleNamespace(httpx_client=http_client))
        sandbox._client.file.download_file.return_value = stream()
        sandbox._client_use_condition = ObservedCondition(sandbox._client_use_condition)

        def download():
            try:
                outcomes.append(sandbox.download_file("/mnt/user-data/outputs/image.png", max_bytes=4))
            except BaseException as error:
                outcomes.append(error)

        reader = threading.Thread(target=download)
        closer = threading.Thread(target=sandbox.close, name="download-close")
        reader.start()
        try:
            assert reading.wait(timeout=5)
            closer.start()
            assert closing.wait(timeout=5)
            assert waited_for_reader
            http_client.close.assert_not_called()
            assert not stream_closed.is_set()
        finally:
            allow_read.set()
            reader.join(timeout=5)
            if closer.ident is not None:
                closer.join(timeout=5)
        assert not reader.is_alive()
        assert not closer.is_alive()
        assert outcomes == [b"data"]
        assert stream_closed.is_set()
        assert close_observed_cleanup == [True]
        http_client.close.assert_called_once_with()
        assert sandbox._client is None

    def test_close_calls_real_nested_httpx_client(self, sandbox):
        """close() must close the real httpx.Client at the bottom of the chain.

        Mirrors the actual Fern structure:
            Sandbox._client_wrapper.httpx_client  -> Fern HttpClient (no close())
                .httpx_client                     -> httpx.Client    (the real owner)

        The intermediate HttpClient deliberately exposes NO close(), so a naive
        one-level lookup (the original bug) would silently close nothing.
        """
        real_httpx = MagicMock(spec=["close"])
        fern_http = SimpleNamespace(httpx_client=real_httpx)  # no close on this layer
        sandbox._client._client_wrapper = SimpleNamespace(httpx_client=fern_http)

        sandbox.close()

        real_httpx.close.assert_called_once_with()

    def test_close_clears_client_reference(self, sandbox):
        """After close(), the client reference must be dropped (use-after-close safety)."""
        real_httpx = MagicMock(spec=["close"])
        fern_http = SimpleNamespace(httpx_client=real_httpx)
        sandbox._client._client_wrapper = SimpleNamespace(httpx_client=fern_http)

        sandbox.close()

        assert sandbox._client is None
        assert sandbox._closed is True

    def test_close_is_idempotent(self, sandbox):
        """Calling close() multiple times must close the underlying client at most once."""
        real_httpx = MagicMock(spec=["close"])
        fern_http = SimpleNamespace(httpx_client=real_httpx)
        sandbox._client._client_wrapper = SimpleNamespace(httpx_client=fern_http)

        sandbox.close()
        sandbox.close()
        sandbox.close()

        assert real_httpx.close.call_count == 1

    def test_close_swallows_exceptions(self, sandbox, caplog):
        """close() must be best-effort: client errors are logged but never raised."""
        real_httpx = MagicMock(spec=["close"])
        real_httpx.close.side_effect = RuntimeError("teardown boom")
        fern_http = SimpleNamespace(httpx_client=real_httpx)
        sandbox._client._client_wrapper = SimpleNamespace(httpx_client=fern_http)

        with caplog.at_level("WARNING"):
            sandbox.close()

        assert "Error closing AioSandbox client" in caplog.text

    def test_close_falls_back_to_client_close(self, sandbox):
        """If no nested httpx.Client is reachable, close() degrades to the client's own close()."""
        # Replace the mocked client with a stub that exposes only top-level close()
        client = MagicMock(spec=["close"])
        sandbox._client = client

        sandbox.close()

        client.close.assert_called_once_with()

    def test_close_when_no_close_attr_does_not_raise(self, sandbox):
        """A client without any close attribute must not crash close()."""
        sandbox._client = SimpleNamespace()  # no close, no _client_wrapper
        sandbox.close()  # must not raise
        assert sandbox._client is None

    def test_close_scoped_session_cleanup_uses_bounded_request(self, sandbox):
        from deerflow.community.aio_sandbox.aio_sandbox import _ScopedShellSession

        sandbox._scoped_shell_sessions["scope-a"] = _ScopedShellSession(session_id="session-a")
        cleanup_session = MagicMock()
        sandbox._client.shell.cleanup_session = cleanup_session

        sandbox.close()

        cleanup_session.assert_called_once_with(
            "session-a",
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )

    def test_close_recovery_session_cleanup_uses_bounded_request(self, sandbox):
        sandbox._recovery_session_id = "recovery-session"
        cleanup_session = MagicMock()
        sandbox._client.shell.cleanup_session = cleanup_session

        sandbox.close()

        cleanup_session.assert_called_once_with(
            "recovery-session",
            request_options={
                "timeout_in_seconds": sandbox._CLEANUP_REQUEST_TIMEOUT_SECONDS,
                "max_retries": 0,
            },
        )


def test_list_dir_preserves_trailing_space_in_filename(sandbox):
    """ "notes.txt " (trailing space) is a legal Linux filename; find prints it
    verbatim, one entry per line, so a per-line strip() corrupts the name."""
    sandbox._client.shell.exec_command = MagicMock(return_value=SimpleNamespace(data=SimpleNamespace(output="/test/notes.txt \n/test/sub\n\n__DF_FIND_STATUS__:0\n", exit_code=0)))

    assert sandbox.list_dir("/test") == ["/test/notes.txt ", "/test/sub"]


def test_read_file_missing_file_returns_actionable_error(aio_files, caplog):
    """A missing file must not leak the SDK's error text (headers included)
    to the model. The result must state the file is missing/unreadable so the
    agent can act on it (create it, pick another path) instead of retrying
    the same read or "fixing" a nonexistent file."""
    sandbox, _ = aio_files

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.aio_sandbox.aio_sandbox"):
        result = sandbox.read_file("/workspace/new_file.py")

    assert result == "Error: file not found or unreadable: /workspace/new_file.py"
    assert "headers" not in result


def test_read_file_missing_file_does_not_log_error_noise(aio_files, caplog):
    """Missing files are an expected outcome — ReadBeforeWriteMiddleware
    probes every new-file write — so the 404 must stay out of the
    error-level gateway log."""
    sandbox, _ = aio_files

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.aio_sandbox.aio_sandbox"):
        sandbox.read_file("/workspace/new_file.py")

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_read_file_success_returns_content(aio_files):
    sandbox, routes = aio_files
    routes.files["/workspace/a.txt"] = b"hello\n"

    assert sandbox.read_file("/workspace/a.txt") == "hello\n"
    assert routes.routes == ["/v1/file/download"]


def test_read_file_unexpected_error_still_logged(aio_files, caplog):
    """Other failures keep the error log and the generic error string; only
    a missing file is downgraded to debug."""
    sandbox, routes = aio_files
    routes.failures["/workspace/a.txt"] = httpx.ConnectError
    with caplog.at_level(logging.ERROR, logger="deerflow.community.aio_sandbox.aio_sandbox"):
        result = sandbox.read_file("/workspace/a.txt")

    assert result == "Error: connection reset"
    assert any(record.levelno >= logging.ERROR for record in caplog.records)
