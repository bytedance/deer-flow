"""Exercise the benchmark through the real provider with an offline SDK transport."""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import httpx
import pytest

from deerflow.community.opensandbox import provider as provider_module
from deerflow.config.app_config import AppConfig, get_app_config, pop_current_app_config, push_current_app_config
from deerflow.config.sandbox_config import SandboxConfig
from scripts.benchmark.sandbox import bench_provider as bench
from scripts.benchmark.sandbox import summarize

pytestmark = pytest.mark.benchmark


COLD_ARGS = ["--provider", "opensandbox", "--scenario", "cold_unique_thread", "--no-warmpool", "--warmup-iterations", "0", "--iterations", "3", "--idle-timeout", "0", "--output"]


class Remote:
    def __init__(self, number):
        self.id = f"offline-remote-{number}"
        self.destroy_calls = 0
        self.destroy_error = False
        self.command_error = False
        self.commands = SimpleNamespace(run=self.run)
        self.files = Mock(spec_set=["write_file"])
        self.state = ""

    def run(self, command, **kwargs):
        if self.command_error:
            raise RuntimeError("offline command failure")
        if "__DF_OUTPUT_SYNC__" in command:
            output = "\n__DF_OUTPUT_SYNC__:0:0:0"
        elif 'write_text("benchmark-state-42")' in command:
            self.state = "benchmark-state-42"
            output = "written"
        elif 'Path("/tmp/warm_state.txt").read_text()' in command:
            output = self.state
        else:
            output = ""
        return SimpleNamespace(exit_code=0, logs=SimpleNamespace(stdout=[SimpleNamespace(text=output)], stderr=[]), result=[])

    def renew(self, timeout):
        pass

    def destroy(self):
        self.destroy_calls += 1
        if self.destroy_error:
            raise RuntimeError("sentinel-private-sdk-error")


@pytest.fixture
def transport(monkeypatch, tmp_path):
    remotes = []
    requests = []
    lock = threading.Lock()

    def create(image, **kwargs):
        with lock:
            remote = Remote(len(remotes) + 1)
            remotes.append(remote)
            requests.append({"image": image, **kwargs})
        return remote

    monkeypatch.setattr(provider_module, "_import_sdk", lambda: (SimpleNamespace(create=create), SimpleNamespace, SimpleNamespace))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    skills_root = tmp_path / "skills"
    monkeypatch.setenv("DEER_FLOW_SKILLS_PATH", str(skills_root))
    skill = skills_root / "public" / "bench-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"---\nname: bench-skill\ndescription: Benchmark fixture\n---\n")
    config = AppConfig(
        sandbox=SandboxConfig(
            use="deerflow.community.opensandbox:OpenSandboxProvider",
            image="test-image@sha256:fixture",
            api_key="sentinel-api-key",
            domain="sandbox.invalid:443",
            protocol="https",
            request_timeout=17,
            ready_timeout=19,
            use_server_proxy=True,
            environment={"BENCH_SECRET": "sentinel-environment"},
        )
    )
    # Benchmark worker threads load the config from disk outside the caller's context.
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config.model_dump_json(exclude_unset=True), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))
    push_current_app_config(config)
    try:
        yield SimpleNamespace(remotes=remotes, requests=requests, config=config, skill=skill)
    finally:
        pop_current_app_config()


def test_factory_preserves_connection_config_without_exporting_secrets(transport):
    provider, snapshot = bench._make_opensandbox_provider({"replicas": 2, "idle_timeout": 0, "image": None})
    try:
        assert get_app_config() is transport.config
        assert transport.config.sandbox.image == "test-image@sha256:fixture"
        sid = provider.acquire("thread", user_id="owner")
        transport.remotes[0].files.write_file.assert_any_call(ANY, transport.skill.read_bytes(), mode=644)
        request = transport.requests[0]
        assert request["image"] == "test-image@sha256:fixture"
        assert request["env"] == {"BENCH_SECRET": "sentinel-environment"}
        assert vars(request["connection_config"]) == {
            "api_key": "sentinel-api-key",
            "domain": "sandbox.invalid:443",
            "protocol": "https",
            "request_timeout": timedelta(seconds=17),
            "use_server_proxy": True,
        }
        assert request["ready_timeout"].total_seconds() == 19
        assert snapshot == {"image": request["image"], "replicas": 2, "idle_timeout": 0}
        assert "sentinel" not in json.dumps(snapshot)
        provider.release(sid)
    finally:
        provider.shutdown()


@pytest.mark.parametrize("cold", [False, True])
def test_cli_measures_real_reclaim_and_destroys_all_created_remotes(transport, tmp_path, cold):
    output = tmp_path / "results.jsonl"
    args = ["--provider", "opensandbox", "--iterations", "2", "--idle-timeout", "0", "--output", str(output)]
    if cold:
        args.append("--no-warmpool")
    assert bench.main(args) == 0
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [row["warm_hit"] for row in rows] == [False, not cold]
    assert all(row["success"] and row["provider"] == "opensandbox" for row in rows)
    assert all(row["health_check_skip_seconds"] is None for row in rows)
    # One separate warm-up remote, then two cold remotes or one reused remote.
    assert len(transport.remotes) == (3 if cold else 2)
    assert all(remote.destroy_calls == 1 for remote in transport.remotes)
    assert "sentinel" not in output.read_text(encoding="utf-8")


def test_state_reuse_preserves_remote_files(transport, tmp_path):
    output = tmp_path / "state.jsonl"
    assert bench.main(["--provider", "opensandbox", "--workload", "state_reuse", "--iterations", "2", "--idle-timeout", "0", "--output", str(output)]) == 0
    assert transport.remotes[-1].state == "benchmark-state-42"


def test_replica_pressure_keeps_concurrent_scopes_separate(transport, tmp_path):
    output = tmp_path / "pressure.jsonl"
    assert (
        bench.main(
            [
                "--provider",
                "opensandbox",
                "--scenario",
                "replica_pressure",
                "--iterations",
                "4",
                "--concurrency",
                "2",
                "--users",
                "2",
                "--replicas",
                "1",
                "--idle-timeout",
                "0",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert all(row["active_at_acquire"] == 2 and row["success"] for row in rows)
    assert len({row["sandbox_id"] for row in rows}) == 2
    assert all(remote.destroy_calls == 1 for remote in transport.remotes)


def test_failed_command_still_releases_and_destroys_remote(transport):
    provider, _ = bench._make_opensandbox_provider({"idle_timeout": 0})
    sid = provider.acquire("thread", user_id="owner")
    transport.remotes[0].command_error = True
    try:
        row = bench._run_one_turn(provider, "opensandbox", "warm_same_thread", "noop", "true", 0, 1, "owner", "thread", True)
        assert not row.success
        assert row.sandbox_id == sid
        assert transport.remotes[0].destroy_calls == 1
        assert not provider._warm_pool and not provider._sandboxes
    finally:
        provider.shutdown()


def test_failed_destroy_invalidates_measurement_and_fails_shutdown(transport):
    provider, _ = bench._make_opensandbox_provider({"idle_timeout": 0})
    provider.acquire("thread", user_id="owner")
    transport.remotes[0].destroy_error = True
    try:
        row = bench._run_one_turn(provider, "opensandbox", "warm_same_thread", "noop", "true", 0, 1, "owner", "thread", True)
        assert not row.success
        assert "offline-remote-1" in row.error
        assert "sentinel-private-sdk-error" not in row.error
    finally:
        with pytest.raises(RuntimeError, match="cleanup"):
            provider.shutdown()
    # atexit must not repeat the error or pretend that a closed SDK client retried it.
    provider.shutdown()
    assert transport.remotes[0].destroy_calls == 1


@pytest.mark.parametrize("failed", [0, 2])
def test_failed_retire_fails_only_its_own_iteration(transport, monkeypatch, tmp_path, failed):
    original_factory = bench.PROVIDER_FACTORIES["opensandbox"]

    def factory(config):
        provider, snapshot = original_factory(config)
        original_create = provider._create_sandbox

        def create(*args, **kwargs):
            sandbox = original_create(*args, **kwargs)
            transport.remotes[-1].destroy_error = len(transport.remotes) == failed + 1
            return sandbox

        provider._create_sandbox = create
        return provider, snapshot

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, "opensandbox", factory)
    output = tmp_path / "cold-cleanup.jsonl"
    with pytest.raises(RuntimeError, match=f"offline-remote-{failed + 1}"):
        bench.main([*COLD_ARGS, str(output)])
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [row["success"] for row in rows] == [index != failed for index in range(3)] + [False]
    assert rows[-1]["scenario"] == "shutdown"
    assert [remote.destroy_calls for remote in transport.remotes] == [1, 1, 1]


def test_failed_retire_during_release_fails_its_iteration(transport, monkeypatch):
    provider, _ = bench._make_opensandbox_provider({"idle_timeout": 0})

    def lose_remote(sandbox, **kwargs):
        transport.remotes[0].destroy_error = True
        provider._invalidate_sandbox(sandbox, "terminal failure")

    monkeypatch.setattr(provider, "_sync_outputs_to_host", lose_remote)

    def turn(iteration):
        return bench._run_one_turn(provider, "opensandbox", "warm_same_thread", "noop", "true", iteration, 1, "owner", "thread", True)

    try:
        assert [turn(0).success, turn(1).success] == [False, True]
    finally:
        with pytest.raises(RuntimeError, match="offline-remote-1"):
            provider.shutdown()


def test_shutdown_attempts_every_remote_before_reporting_failure(transport):
    provider, _ = bench._make_opensandbox_provider({"idle_timeout": 0})
    provider.acquire("first", user_id="owner")
    provider.acquire("second", user_id="owner")
    transport.remotes[0].destroy_error = True
    with pytest.raises(RuntimeError, match="cleanup"):
        provider.shutdown()
    assert [remote.destroy_calls for remote in transport.remotes] == [1, 1]


def test_shutdown_failure_is_also_visible_in_jsonl(transport, monkeypatch, tmp_path):
    original_factory = bench.PROVIDER_FACTORIES["opensandbox"]

    def factory(config):
        provider, snapshot = original_factory(config)
        original_create = provider._create_sandbox

        def create(*args, **kwargs):
            sandbox = original_create(*args, **kwargs)
            transport.remotes[-1].destroy_error = True
            return sandbox

        provider._create_sandbox = create
        return provider, snapshot

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, "opensandbox", factory)
    output = tmp_path / "cleanup.jsonl"
    with pytest.raises(RuntimeError, match="cleanup"):
        bench.main(["--provider", "opensandbox", "--iterations", "1", "--warmup-iterations", "0", "--idle-timeout", "0", "--output", str(output)])
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["success"]
    assert rows[-1]["scenario"] == "shutdown"
    assert rows[-1]["success"] is False
    assert "sentinel-private-sdk-error" not in output.read_text(encoding="utf-8")
    assert summarize.main([str(output), "--json"]) == 1


def test_image_override_and_failed_construction_restore_config(transport):
    provider, snapshot = bench._make_opensandbox_provider({"image": "override-image", "idle_timeout": 0})
    try:
        assert snapshot["image"] == "override-image"
        assert get_app_config() is transport.config
        assert transport.config.sandbox.image == "test-image@sha256:fixture"
    finally:
        provider.shutdown()
    bad = transport.config.model_copy(update={"sandbox": transport.config.sandbox.model_copy(update={"request_timeout": -1})})
    push_current_app_config(bad)
    try:
        with pytest.raises(ValueError, match="request_timeout"):
            bench._make_opensandbox_provider({})
        assert get_app_config() is bad
    finally:
        pop_current_app_config()


def test_idle_reaping_forces_a_new_remote(transport, monkeypatch, tmp_path):
    clock = [100.0]
    # Warm-pool idle age is written and read on the monotonic clock, so freeze
    # that one and let the benchmark's sleep advance it. Freezing `time.time`
    # instead leaves both ends of the comparison on the real clock: the entry
    # never expires, the reaper removes nothing, and the next turn is a warm hit.
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bench.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    output = tmp_path / "idle.jsonl"
    assert (
        bench.main(
            [
                "--provider",
                "opensandbox",
                "--scenario",
                "idle_timeout",
                "--iterations",
                "1",
                "--warmup-iterations",
                "0",
                "--idle-timeout",
                "1",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [row["warm_hit"] for row in rows] == [False, False]
    assert all(row["success"] for row in rows)
    assert len(transport.remotes) == 2
    assert all(remote.destroy_calls == 1 for remote in transport.remotes)


def test_failed_idle_reap_retire_fails_shutdown_and_records_jsonl(transport, monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bench.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    original_factory = bench.PROVIDER_FACTORIES["opensandbox"]

    def factory(config):
        provider, snapshot = original_factory(config)
        original_create = provider._create_sandbox

        def create(*args, **kwargs):
            sandbox = original_create(*args, **kwargs)
            if len(transport.remotes) == 1:
                transport.remotes[0].destroy_error = True
            return sandbox

        provider._create_sandbox = create
        return provider, snapshot

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, "opensandbox", factory)
    output = tmp_path / "idle-cleanup.jsonl"
    with pytest.raises(RuntimeError, match="offline-remote-1"):
        bench.main(
            [
                "--provider",
                "opensandbox",
                "--scenario",
                "idle_timeout",
                "--iterations",
                "1",
                "--warmup-iterations",
                "0",
                "--idle-timeout",
                "1",
                "--output",
                str(output),
            ]
        )
    text = output.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.splitlines()]
    assert [row["warm_hit"] for row in rows[:-1]] == [False, False]
    assert rows[-1]["scenario"] == "shutdown"
    assert rows[-1]["success"] is False
    assert "offline-remote-1" in rows[-1]["error"]
    assert "sentinel-private-sdk-error" not in text
    assert [remote.destroy_calls for remote in transport.remotes] == [1, 1]
    assert summarize.main([str(output), "--json"]) == 1


@pytest.fixture
def real_sdk(monkeypatch, tmp_path):
    """Run the real SDK clients over a fake HTTP transport; `delete_failures` counts the DELETEs to fail per sandbox."""
    pytest.importorskip("opensandbox")
    from opensandbox.config.connection_sync import ConnectionConfigSync
    from opensandbox.models.execd import RunCommandOpts
    from opensandbox.sync import SandboxSync
    from opensandbox.transport.retry import RetryPolicy

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bench.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    sandboxes: dict[str, dict[str, object]] = {}
    delete_requests: list[str] = []
    delete_failures: dict[str, float] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "execd.test":
            if path == "/ping":
                return httpx.Response(200)
            if path == "/command":
                command = json.loads(request.read())["command"]
                events: list[dict[str, object]] = []
                if "__DF_OUTPUT_SYNC__" in command:
                    events.append({"type": "stdout", "text": "\n__DF_OUTPUT_SYNC__:0:0:0", "timestamp": 1})
                events.append({"type": "execution_complete", "timestamp": 2})
                body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())
            return httpx.Response(404, json={"code": "UNEXPECTED", "message": path})

        parts = path.split("/")
        if request.method == "POST" and path == "/v1/sandboxes":
            body = json.loads(request.read())
            sandbox_id = f"sbx-{len(sandboxes) + 1}"
            sandboxes[sandbox_id] = {"state": "Running", "metadata": body.get("metadata") or {}}
            return httpx.Response(
                202,
                json={
                    "id": sandbox_id,
                    "status": {"state": "Running"},
                    "entrypoint": ["tail"],
                    "createdAt": "2026-11-29T00:00:00Z",
                    "metadata": sandboxes[sandbox_id]["metadata"],
                },
            )
        if len(parts) >= 4 and parts[4:5] == ["endpoints"]:
            return httpx.Response(200, json={"endpoint": "execd.test", "headers": {"x-test-sandbox": parts[3]}})
        sandbox_id = parts[3] if len(parts) > 3 else ""
        sandbox = sandboxes.get(sandbox_id)
        if sandbox is None:
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "sandbox not found"})
        if request.method == "POST" and parts[4:] == ["renew-expiration"]:
            return httpx.Response(200, json={"expiresAt": "2026-11-30T00:00:00Z"})
        if request.method == "DELETE":
            delete_requests.append(sandbox_id)
            if delete_failures.get(sandbox_id, 0) > 0:
                delete_failures[sandbox_id] -= 1
                return httpx.Response(500, json={"code": "INTERNAL_ERROR", "message": "sentinel-private-sdk-error"})
            sandbox["state"] = "Terminated"
            return httpx.Response(204)
        if request.method == "GET" and len(parts) == 4:
            return httpx.Response(
                200,
                json={
                    "id": sandbox_id,
                    "status": {"state": sandbox["state"]},
                    "entrypoint": ["tail"],
                    "createdAt": "2026-11-29T00:00:00Z",
                    "metadata": sandbox["metadata"],
                },
            )
        return httpx.Response(404, json={"code": "UNEXPECTED", "message": f"{request.method} {path}"})

    mock_transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        provider_module,
        "_import_sdk",
        lambda: (SandboxSync, partial(ConnectionConfigSync, transport=mock_transport, retry_policy=RetryPolicy(max_retries=0)), RunCommandOpts),
    )
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    monkeypatch.setenv("DEER_FLOW_SKILLS_PATH", str(skills_root))
    config = AppConfig(
        sandbox=SandboxConfig(
            use="deerflow.community.opensandbox:OpenSandboxProvider",
            image="test-image@sha256:fixture",
            api_key="sentinel-api-key",
            domain="opensandbox.test",
            protocol="http",
            request_timeout=17,
            ready_timeout=19,
        )
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config.model_dump_json(exclude_unset=True), encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(config_path))
    push_current_app_config(config)
    try:
        yield SimpleNamespace(sandboxes=sandboxes, delete_requests=delete_requests, delete_failures=delete_failures)
    finally:
        pop_current_app_config()


@pytest.mark.parametrize("recovers", [False, True])
def test_real_sdk_failed_idle_reap_retire_fails_shutdown_and_retries_manager(real_sdk, tmp_path, recovers):
    real_sdk.delete_failures["sbx-1"] = 1 if recovers else float("inf")
    output = tmp_path / "real-sdk-idle-cleanup.jsonl"
    args = ["--provider", "opensandbox", "--scenario", "idle_timeout", "--iterations", "1", "--warmup-iterations", "0", "--idle-timeout", "1", "--output", str(output)]
    with pytest.raises(RuntimeError, match="sbx-1"):
        bench.main(args)

    text = output.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in text.splitlines()]
    assert [row["warm_hit"] for row in rows[:-1]] == [False, False]
    assert rows[-1]["scenario"] == "shutdown"
    # The first failed DELETE fails the run either way. Only a remote that the
    # retry did not delete is listed for manual cleanup.
    assert rows[-1]["success"] is False
    assert "sbx-1" in rows[-1]["error"]
    assert ("unconfirmed" in rows[-1]["error"]) is not recovers
    assert "sentinel-private-sdk-error" not in text
    # Real SandboxSync.kill() failed during idle reap, shutdown destroyed sbx-2,
    # and real SandboxManagerSync retried DELETE for sbx-1 during shutdown.
    assert real_sdk.delete_requests == ["sbx-1", "sbx-2", "sbx-1"]
    assert real_sdk.sandboxes["sbx-1"]["state"] == ("Terminated" if recovers else "Running")
    assert real_sdk.sandboxes["sbx-2"]["state"] == "Terminated"
    assert summarize.main([str(output), "--json"]) == 1


def test_real_sdk_failed_retire_fails_only_its_own_iteration(real_sdk, tmp_path):
    real_sdk.delete_failures["sbx-1"] = float("inf")
    output = tmp_path / "real-sdk-cold.jsonl"
    with pytest.raises(RuntimeError, match="sbx-1"):
        bench.main([*COLD_ARGS, str(output)])
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert [row["success"] for row in rows] == [False, True, True, False]
    assert rows[-1]["scenario"] == "shutdown"
    assert [sandbox["state"] for sandbox in real_sdk.sandboxes.values()] == ["Running", "Terminated", "Terminated"]


@pytest.mark.parametrize("extra", [["--fault-inject", "0"], ["--health-check-skip-seconds", "1"]])
def test_unsupported_options_fail_before_creating_resources(transport, extra):
    with pytest.raises(SystemExit, match="opensandbox"):
        bench.main(["--provider", "opensandbox", *extra])
    assert not transport.remotes


@pytest.mark.parametrize("provider", ["opensandbox", "boxlite", "aio-docker"])
@pytest.mark.parametrize("value", ["-5", "nan", "NaN", "-inf"])
def test_invalid_idle_timeout_fails_before_provider_creation(monkeypatch, provider, value):
    assert provider in bench.PROVIDER_FACTORIES

    def unexpected_provider(*args, **kwargs):
        pytest.fail("invalid idle timeout must be rejected before provisioning")

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, provider, unexpected_provider)
    with pytest.raises(SystemExit, match="idle timeout must be nonnegative"):
        bench.main(["--provider", provider, "--scenario", "warm_same_thread", f"--idle-timeout={value}"])


@pytest.mark.parametrize("provider", ["boxlite", "aio-docker"])
@pytest.mark.parametrize("value", ["-5", "nan", "NaN", "-inf"])
def test_invalid_health_check_skip_fails_before_provider_creation(monkeypatch, provider, value):
    assert provider in bench.PROVIDER_FACTORIES

    def unexpected_provider(*args, **kwargs):
        pytest.fail("invalid health-check skip must be rejected before provisioning")

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, provider, unexpected_provider)
    with pytest.raises(SystemExit, match="health-check skip seconds must be nonnegative"):
        bench.main(["--provider", provider, f"--health-check-skip-seconds={value}"])


@pytest.mark.parametrize("provider", ["opensandbox", "boxlite", "aio-docker"])
def test_idle_timeout_scenario_rejects_infinite_timeout_before_provider_creation(monkeypatch, provider):
    def unexpected_provider(*args, **kwargs):
        pytest.fail("an infinite idle_timeout scenario must be rejected before provisioning")

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, provider, unexpected_provider)

    with pytest.raises(SystemExit, match="finite positive idle timeout"):
        bench.main(["--provider", provider, "--scenario", "idle_timeout", "--idle-timeout=inf"])


@pytest.mark.parametrize("provider", ["boxlite", "aio-docker"])
@pytest.mark.parametrize("option", ["--idle-timeout", "--health-check-skip-seconds"])
@pytest.mark.parametrize("value", [None, "0", "2.5", "inf"])
def test_nonnegative_timing_values_reach_provider_factory(monkeypatch, tmp_path, provider, option, value):
    captured = []

    class FakeSandbox:
        def execute_command(self, command, timeout=None):
            return "ok"

    class FakeProvider:
        def __init__(self):
            self._lock = threading.Lock()
            self._warm_pool = {}

        def acquire(self, thread_id, *, user_id=None):
            return "sandbox-id"

        def get(self, sandbox_id):
            return FakeSandbox()

        def release(self, sandbox_id):
            return None

        def shutdown(self):
            return None

    def factory(config):
        captured.append(config)
        return FakeProvider(), {
            "image": config["image"],
            "replicas": config["replicas"],
            "idle_timeout": config["idle_timeout"],
            "health_check_skip_seconds": config["health_check_skip_seconds"],
        }

    monkeypatch.setitem(bench.PROVIDER_FACTORIES, provider, factory)
    output = tmp_path / f"{provider}-{option[2:]}-{value or 'default'}.jsonl"
    args = ["--provider", provider, "--iterations", "1", "--warmup-iterations", "0", "--output", str(output)]
    if value is not None:
        args.append(f"{option}={value}")

    assert bench.main(args) == 0
    key = option[2:].replace("-", "_")
    expected = float(value) if value is not None else {"idle_timeout": 600.0, "health_check_skip_seconds": 0.0}[key]
    assert captured[0][key] == expected
    assert json.loads(output.read_text(encoding="utf-8"))[key] == expected


@pytest.mark.parametrize("value", [0.0, 7.5, float("inf")])
def test_aio_factory_forwards_health_check_skip_to_config_and_snapshot(monkeypatch, value):
    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_module

    captured = {}

    class FakeAioProvider:
        def __init__(self):
            captured.update(vars(aio_module.get_app_config().sandbox))
            self._config = {"image": "resolved-aio-image"}

    monkeypatch.setattr(aio_module, "AioSandboxProvider", FakeAioProvider)

    provider, snapshot = bench._make_aio_provider({"health_check_skip_seconds": value})

    assert isinstance(provider, FakeAioProvider)
    assert captured["health_check_skip_seconds"] == value
    assert snapshot["health_check_skip_seconds"] == value
    assert snapshot["image"] == "resolved-aio-image"
