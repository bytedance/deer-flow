"""AIO transport failures must not leave a shell generation reusable."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from agent_sandbox.core.api_error import ApiError

from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox, _ScopedShellSession


@pytest.fixture
def sandbox():
    with patch("deerflow.community.aio_sandbox.aio_sandbox.AioSandboxClient"):
        yield AioSandbox(id="recovery-test", base_url="http://localhost:8080")


def completed(output="/test\n/test/file\n\n__DF_FIND_STATUS__:0\n"):
    return SimpleNamespace(data=SimpleNamespace(output=output, exit_code=0, status="completed"))


@pytest.mark.parametrize("session_id", [None, "old-session"])
@pytest.mark.parametrize("error_type", [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError])
def test_list_dir_transport_failure_fences_before_cleanup_and_recovers(sandbox, session_id, error_type):
    sandbox._default_shell_corrupted = session_id is not None
    sandbox._recovery_session_id = session_id
    client = sandbox._client
    client.shell.exec_command.side_effect = [error_type("connection lost"), completed()]

    cleanup_states = []

    def cleanup(*args, **kwargs):
        cleanup_states.append((sandbox._recovery_session_id, sandbox._default_shell_corrupted))
        raise httpx.ReadError("cleanup also failed")

    client.shell.cleanup_session.side_effect = cleanup
    with pytest.raises(OSError, match="unknown"):
        sandbox.list_dir("/test")
    assert client.shell.exec_command.call_count == 1
    assert sandbox._default_shell_corrupted
    assert sandbox._recovery_session_id is None
    assert sandbox._lock.acquire(blocking=False)
    sandbox._lock.release()
    if session_id:
        assert cleanup_states == [(None, True)]
        client.shell.cleanup_session.assert_called_once_with(session_id, request_options={"timeout_in_seconds": 5, "max_retries": 0})
    else:
        client.shell.cleanup_session.assert_not_called()
    assert sandbox.list_dir("/test") == ["/test", "/test/file"]
    replacement = client.shell.create_session.call_args.kwargs["id"]
    assert replacement != session_id
    assert client.shell.exec_command.call_args.kwargs["id"] == replacement


@pytest.mark.parametrize("session_id", [None, "missing-session"])
def test_list_dir_missing_session_is_forgotten_without_replaying(sandbox, session_id):
    sandbox._default_shell_corrupted = session_id is not None
    sandbox._recovery_session_id = session_id
    client = sandbox._client
    client.shell.exec_command.side_effect = [ApiError(status_code=404, body={"message": "Shell session not found"}), completed()]
    with pytest.raises(OSError):
        sandbox.list_dir("/test")
    assert client.shell.exec_command.call_count == 1
    assert sandbox._default_shell_corrupted
    assert sandbox._recovery_session_id is None
    client.shell.cleanup_session.assert_not_called()
    assert sandbox.list_dir("/test") == ["/test", "/test/file"]
    replacement = client.shell.create_session.call_args.kwargs["id"]
    assert replacement != session_id
    assert client.shell.exec_command.call_args.kwargs["id"] == replacement


@pytest.mark.parametrize("status,body", [(404, {"message": "route not found"}), (503, {"message": "session not found"}), (404, "session not found")])
def test_list_dir_other_api_errors_do_not_discard_recovery_session(sandbox, status, body):
    sandbox._default_shell_corrupted = True
    sandbox._recovery_session_id = "keep-session"
    sandbox._client.shell.exec_command.side_effect = ApiError(status_code=status, body=body)
    with pytest.raises(OSError):
        sandbox.list_dir("/test")
    assert sandbox._recovery_session_id == "keep-session"
    sandbox._client.shell.create_session.assert_not_called()
    sandbox._client.shell.cleanup_session.assert_not_called()


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("error_type", [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError])
def test_command_transport_failure_fences_without_replay(sandbox, scoped, error_type):
    client = sandbox._client
    sandbox._default_shell_corrupted = True
    sandbox._recovery_session_id = "default-session"
    sandbox._scoped_shell_sessions["task"] = _ScopedShellSession(session_id="scoped-session")
    client.shell.exec_command.side_effect = [error_type("connection lost"), completed("recovered")]
    invoke = (lambda: sandbox.execute_command_in_scope("echo test", scope_id="task")) if scoped else (lambda: sandbox.execute_command("echo test"))
    result = invoke()
    assert "unknown" in result
    assert "not retried" in result
    assert client.shell.exec_command.call_count == 1
    if scoped:
        assert sandbox._scoped_shell_sessions["task"].session_id is None
        assert sandbox._recovery_session_id == "default-session"
    else:
        assert sandbox._recovery_session_id is None
        assert sandbox._scoped_shell_sessions["task"].session_id == "scoped-session"
    client.shell.cleanup_session.assert_called_once_with("scoped-session" if scoped else "default-session", request_options={"timeout_in_seconds": 5, "max_retries": 0})
    assert invoke() == "recovered"
    assert client.shell.exec_command.call_args.kwargs["id"] == client.shell.create_session.call_args.kwargs["id"]


@pytest.mark.parametrize("scoped", [False, True])
def test_replacement_transport_failure_is_cleaned_up_without_third_attempt(sandbox, scoped):
    client = sandbox._client
    sandbox._default_shell_corrupted = True
    sandbox._recovery_session_id = "default-session"
    sandbox._scoped_shell_sessions["task"] = _ScopedShellSession(session_id="scoped-session")
    first = ApiError(status_code=404, body={"message": "Session not found"})
    client.shell.exec_command.side_effect = [
        first,
        httpx.RemoteProtocolError("connection dropped during recovery"),
    ]
    result = sandbox.execute_command_in_scope("echo test", scope_id="task") if scoped else sandbox.execute_command("echo test")
    assert "unknown" in result
    assert "not retried" in result
    assert client.shell.exec_command.call_count == 2
    replacement = client.shell.create_session.call_args.kwargs["id"]
    assert client.shell.cleanup_session.call_args.args == (replacement,)
    assert client.shell.cleanup_session.call_args.kwargs == {"request_options": {"timeout_in_seconds": 5, "max_retries": 0}}
    assert (sandbox._scoped_shell_sessions["task"].session_id if scoped else sandbox._recovery_session_id) is None


@pytest.fixture()
def sdk_client(monkeypatch):
    """Serve actual Fern-generated requests through an offline transport."""
    from agent_sandbox import Sandbox as RealClient

    import deerflow.community.aio_sandbox.aio_sandbox as module

    clients = []

    def create(handler, on_failure):
        http = httpx.Client(transport=httpx.MockTransport(handler))
        clients.append(http)
        monkeypatch.setattr(
            module,
            "AioSandboxClient",
            lambda **kwargs: RealClient(**{**kwargs, "httpx_client": http}),
        )
        return module.AioSandbox("test", "https://sandbox.example", on_failure=on_failure)

    yield create
    for client in clients:
        client.close()


@pytest.mark.parametrize(
    ("invoke", "path", "raises"),
    [
        (lambda sb: sb.execute_command("printf side-effect"), "/v1/shell/exec", False),
        (lambda sb: sb.read_file("/mnt/user-data/report"), "/v1/file/download", False),
        (
            lambda sb: sb.download_file("/mnt/user-data/report"),
            "/v1/file/download",
            True,
        ),
        (
            lambda sb: sb.write_file("/mnt/user-data/report", "x", append=True),
            "/v1/file/write",
            True,
        ),
        (
            lambda sb: sb.update_file("/mnt/user-data/report", b"x"),
            "/v1/file/write",
            True,
        ),
        (lambda sb: sb.list_dir("/mnt/user-data"), "/v1/shell/exec", True),
        (lambda sb: sb.glob("/mnt/user-data", "*.txt"), "/v1/file/glob", True),
        (lambda sb: sb.grep("/mnt/user-data", "line"), "/v1/file/grep", True),
    ],
)
@pytest.mark.parametrize("failure", ["lost-response", "unavailable"])
def test_request_fails_once_and_reports_client_outside_io_lock(sdk_client, invoke, path, raises, failure):
    from deerflow.sandbox.recovery import SandboxFailureEvidence

    requests, reports = [], []

    def handle(request):
        requests.append(request.url.path)
        if failure == "lost-response":
            raise httpx.ReadError("lost response", request=request)
        return httpx.Response(503, text="upstream unavailable")

    def report(client, evidence):
        reports.append((client, evidence, client._lock.locked()))

    sandbox = sdk_client(handle, report)
    if raises:
        with pytest.raises((OSError, httpx.TransportError, ApiError)):
            invoke(sandbox)
    else:
        result = invoke(sandbox)
        assert result.startswith("Error:")
        if path == "/v1/shell/exec":
            assert "unknown" in result
    assert requests == [path]
    assert reports == [(sandbox, SandboxFailureEvidence.SUSPECT, False)]


@pytest.mark.parametrize("status", [403, 404])
def test_sdk_file_errors_do_not_report_instance_failure(sdk_client, status):
    requests, reports = [], []

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(status, json={"message": "file unavailable"})

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    assert sandbox.read_file("/mnt/user-data/missing").startswith("Error:")
    assert requests == ["/v1/file/download"]
    assert not reports


@pytest.mark.parametrize("use_bash", [False, True])
def test_managed_command_with_lost_session_after_submit_is_never_replayed(sdk_client, use_bash):
    from deerflow.sandbox.command_scope import command_owner

    requests, reports = [], []

    def handle(request):
        route = request.url.path
        requests.append(route)
        if route == "/v1/shell/wait" or route == "/v1/bash/output":
            return httpx.Response(404, json={"message": "Session not found"})
        if route == "/v1/shell/exec":
            data = {"session_id": "accepted", "command": "printf side-effect", "status": "running"}
        elif route == "/v1/bash/exec":
            data = {"session_id": "session", "command_id": "accepted", "command": "printf side-effect", "status": "running"}
        else:
            data = None
        return httpx.Response(200, json={"success": True, "message": "ok", "data": data})

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    with command_owner(sandbox, "run"):
        result = sandbox.execute_command("printf side-effect", env={"X": "1"} if use_bash else None)
    assert "outcome is unknown" in result
    assert "not retried" in result
    assert requests.count("/v1/bash/exec" if use_bash else "/v1/shell/exec") == 1
    assert not reports


def test_close_transport_never_cleans_sessions_on_replaced_remote(sandbox):
    client = sandbox._client
    sandbox._recovery_session_id = "old-default"
    sandbox._scoped_shell_sessions["run"] = _ScopedShellSession(session_id="old-scoped")
    sandbox._mark_session_creation_ambiguous("bash", "old-bash")

    sandbox.close_transport()
    sandbox.close()

    client.shell.cleanup_session.assert_not_called()
    client.bash.close_session.assert_not_called()
    client._client_wrapper.httpx_client.httpx_client.close.assert_called_once()
    assert sandbox._closed and sandbox._client is None


@pytest.mark.parametrize("response", [{"success": False, "data": None}, {"success": True, "data": {"status": "running"}}])
def test_command_with_unusable_receipt_is_not_repeated(sdk_client, response):
    requests, reports = [], []

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(200, json=response)

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    result = sandbox.execute_command("printf side-effect")
    assert "outcome is unknown" in result and "not retried" in result
    assert requests == ["/v1/shell/exec"]
    assert sandbox.requires_container_recycle
    assert not reports


@pytest.mark.parametrize("plane", ["shell", "bash"])
@pytest.mark.parametrize("status", [200, 204, 403])
def test_command_with_non_json_response_preserves_submission_boundary(sdk_client, plane, status):
    submissions, reports = [], []
    session_key = "id" if plane == "shell" else "session_id"
    env = {"X": "1"} if plane == "bash" else None

    def handle(request):
        route = request.method, request.url.path
        if route == ("POST", f"/v1/{plane}/sessions/create"):
            return httpx.Response(200, json={"success": True, "data": None})
        if plane == "bash" and submissions and route == ("POST", f"/v1/bash/sessions/{submissions[-1]['session_id']}/close"):
            return httpx.Response(200, json={"success": True})
        if route != ("POST", f"/v1/{plane}/exec"):
            pytest.fail(f"Unexpected request: {route}")
        payload = json.loads(request.content)
        submissions.append(payload)
        if len(submissions) == 1:
            if status == 204:
                return httpx.Response(204)
            return httpx.Response(status, text="plain text response")
        data = {"command": payload["command"], "session_id": payload.get(session_key, "default"), "status": "completed", "exit_code": 0}
        if plane == "shell":
            data["output"] = "second finished"
        else:
            data.update(command_id="second", stdout="second finished")
        return httpx.Response(200, json={"success": True, "data": data})

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    result = sandbox.execute_command("printf first", env=env)
    assert len(submissions) == 1
    if status < 300:
        assert "outcome is unknown and was not retried" in result
        assert sandbox.requires_container_recycle
    else:
        assert "plain text response" in result
        assert not sandbox.requires_container_recycle

    assert sandbox.execute_command("printf second", env=env) == "second finished"
    assert [payload["command"].splitlines()[-1] for payload in submissions] == ["printf first", "printf second"]
    if plane == "bash" or status < 300:
        assert submissions[1][session_key] and submissions[1][session_key] != submissions[0].get(session_key)
    else:
        assert session_key not in submissions[0] and session_key not in submissions[1]
    assert not reports


def test_failure_observer_error_preserves_original_result(sdk_client):
    from deerflow.sandbox.recovery import SandboxFailureEvidence

    requests, reports = [], []

    def handle(request):
        requests.append(request.url.path)
        raise httpx.ConnectError("connection refused", request=request)

    def report(client, evidence):
        reports.append((client, evidence))
        raise RuntimeError("observer unavailable")

    sandbox = sdk_client(handle, report)
    assert "not submitted" in sandbox.execute_command("printf side-effect")
    assert reports == [(sandbox, SandboxFailureEvidence.SUSPECT)]
    assert requests == ["/v1/shell/exec"]


def test_cyclic_exception_cause_preserves_file_error(sdk_client):
    failures, reports = [], []

    def handle(request):
        error = RuntimeError("SDK failure")
        failures.append(error)
        raise error from error

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    with pytest.raises(RuntimeError, match="SDK failure") as caught:
        sandbox.write_file("/mnt/user-data/report", "text")
    assert failures == [caught.value]
    assert not reports


@pytest.mark.parametrize("headers_received", [True, False])
def test_read_file_distinguishes_interrupted_file_body_from_missing_response(sdk_client, headers_received):
    from deerflow.sandbox.recovery import SandboxFailureEvidence

    reports, failures = [], []

    class IncompleteFile(httpx.SyncByteStream):
        def __iter__(self):
            yield b"partial"
            failures.append("body")
            raise httpx.RemoteProtocolError("incomplete file response")

    def handle(request):
        if headers_received:
            return httpx.Response(200, stream=IncompleteFile())
        failures.append("connection")
        raise httpx.RemoteProtocolError("server disconnected", request=request)

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    assert "unreadable" in sandbox.read_file("/mnt/user-data/report")
    if headers_received:
        assert failures == ["body"] and reports == []
    else:
        assert failures == ["connection"] and reports == [(sandbox, SandboxFailureEvidence.SUSPECT)]


@pytest.mark.parametrize("scope_id", [None, "task"])
@pytest.mark.parametrize("lost_status", [False, True])
def test_unknown_shell_outcome_replaces_only_the_next_commands_session(sdk_client, scope_id, lost_status):
    from deerflow.sandbox.command_scope import command_owner

    submissions = []
    reports = []

    def handle(request):
        route = request.url.path
        if route == "/v1/shell/wait":
            return httpx.Response(404, json={"message": "Session not found"})
        if route == "/v1/shell/exec":
            submission = json.loads(request.content)
            submissions.append(submission)
            if len(submissions) == 1:
                if not lost_status:
                    return httpx.Response(200, json={"success": False, "data": None})
                data = {"session_id": "accepted", "command": submission["command"], "status": "running"}
            else:
                data = {"session_id": submission["id"], "command": submission["command"], "status": "completed", "exit_code": 0, "output": "recovered"}
        else:
            data = None
        return httpx.Response(200, json={"success": True, "message": "ok", "data": data})

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    with command_owner(sandbox, "run"):
        result = sandbox.execute_command_in_scope("printf first", scope_id=scope_id)
    assert "outcome is unknown" in result and "not retried" in result
    assert len(submissions) == 1
    assert sandbox.execute_command_in_scope("printf second", scope_id=scope_id) == "recovered"
    assert len(submissions) == 2
    assert submissions[0]["command"].endswith("printf first")
    assert submissions[1]["command"] == "printf second"
    assert submissions[1]["id"] and submissions[1]["id"] != submissions[0].get("id")
    assert not reports


def test_recovery_seal_waits_for_stream_and_rejects_old_handle_without_remote_cleanup(sdk_client):
    from deerflow.sandbox.recovery import SandboxRecoveryDeferredError

    reading, finish = threading.Event(), threading.Event()
    requests = []

    class PausedStream(httpx.SyncByteStream):
        def __iter__(self):
            reading.set()
            assert finish.wait(5)
            yield b"ok"

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(200, stream=PausedStream())

    sandbox = sdk_client(handle, None)
    sandbox._scoped_shell_sessions["owner"] = _ScopedShellSession(session_id="old-scoped")
    sandbox._command_scopes.get("owner")
    with ThreadPoolExecutor(max_workers=2) as pool:
        data = pool.submit(sandbox.read_file, "/file")
        try:
            assert reading.wait(5)
            assert pool.submit(sandbox.try_seal_for_recovery).result(timeout=1) is False
        finally:
            finish.set()
        assert data.result(timeout=5) == "ok"
    assert sandbox.try_seal_for_recovery()
    assert sandbox.try_seal_for_recovery()
    with pytest.raises(SandboxRecoveryDeferredError):
        sandbox.execute_command("printf after-retirement")
    with pytest.raises(SandboxRecoveryDeferredError):
        sandbox.write_file("/file", "after-retirement")
    sandbox.cancel_command_scope("owner")
    sandbox.release_command_scope("owner")
    assert "owner" not in sandbox._scoped_shell_sessions
    sandbox.close()
    assert requests == ["/v1/file/download"]


@pytest.mark.parametrize("output_data", [None, {"invalid": True}])
def test_managed_bash_incomplete_status_after_submission_is_unknown(sdk_client, output_data):
    from deerflow.sandbox.command_scope import command_owner

    requests, reports = [], []

    def handle(request):
        route = request.url.path
        requests.append(route)
        if route == "/v1/bash/exec":
            data = {"session_id": "session", "command_id": "accepted", "command": "append-report", "status": "running"}
        elif route == "/v1/bash/output":
            data = output_data
        else:
            data = None
        return httpx.Response(200, json={"success": True, "data": data})

    sandbox = sdk_client(handle, lambda *args: reports.append(args))
    with command_owner(sandbox, "run"):
        result = sandbox.execute_command("append-report", env={"X": "1"})

    assert "outcome is unknown and was not retried" in result
    assert sandbox.requires_container_recycle
    assert requests.count("/v1/bash/exec") == 1
    assert requests.count("/v1/bash/output") == 1
    assert not reports
