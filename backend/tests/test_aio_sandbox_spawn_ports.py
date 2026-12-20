"""Port reservations follow whether a local sandbox may have been started."""

import errno
import json
import logging
import subprocess
from types import SimpleNamespace

import pytest

from deerflow.community.aio_sandbox import local_backend
from deerflow.utils import network

BASE_PORT = 38080


def make_backend(monkeypatch, runtime="docker", *, restricted=False, environment=None):
    allocator = network.PortAllocator()
    # Exercise real allocation/release bookkeeping without binding host sockets.
    monkeypatch.setattr(
        allocator,
        "_is_port_available",
        lambda port: port not in allocator._reserved_ports,
    )
    monkeypatch.setattr(network, "_global_port_allocator", allocator)
    monkeypatch.setattr(local_backend.LocalContainerBackend, "_detect_runtime", lambda self: runtime)
    monkeypatch.setattr(local_backend, "_resolve_docker_bind_host", lambda: "127.0.0.1")
    monkeypatch.setenv("DEER_FLOW_SANDBOX_HOST", "localhost")
    monkeypatch.delenv("DEER_FLOW_SANDBOX_NETWORK", raising=False)
    if restricted:
        monkeypatch.setattr(
            local_backend.LocalContainerBackend,
            "_require_restricted_network_support",
            lambda self: None,
        )
        monkeypatch.setattr(
            local_backend.LocalContainerBackend,
            "_docker_server_is_desktop",
            lambda self: False,
        )
    backend = local_backend.LocalContainerBackend(
        image="offline-sandbox:unused",
        base_port=BASE_PORT,
        container_prefix="offline-sandbox",
        config_mounts=[],
        environment=environment or {},
        network_config={"mode": "allowlist" if restricted else "open"},
    )
    return backend, allocator


def published_port(cmd):
    return int(cmd[cmd.index("-p") + 1].split(":")[-2])


def run_labels(cmd):
    """Return the labels a ``docker run`` command passed to the runtime."""
    return dict(value.split("=", 1) for flag, value in zip(cmd, cmd[1:], strict=False) if flag == "--label")


def assert_port_reserved(allocator):
    with pytest.raises(RuntimeError, match="No available port"):
        allocator.allocate(BASE_PORT, max_range=1)


@pytest.mark.parametrize("runtime", ["docker", "container"])
@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError])
def test_unstarted_cli_releases_port_for_repeated_create_attempts(monkeypatch, runtime, error_type):
    backend, allocator = make_backend(monkeypatch, runtime)
    attempted_ports = []
    error = error_type("container executable could not start")

    def fail_spawn(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        attempted_ports.append(published_port(cmd))
        raise error

    monkeypatch.setattr(local_backend.subprocess, "run", fail_spawn)
    for attempt in range(3):
        with pytest.raises(error_type) as raised:
            backend.create("thread", f"sandbox-{attempt}")
        assert raised.value is error

    assert attempted_ports == [BASE_PORT] * 3
    # Recovery can reuse the original port rather than consuming the range.
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


@pytest.mark.parametrize("runtime", ["docker", "container"])
@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError])
def test_failed_create_does_not_release_a_successors_port(monkeypatch, runtime, error_type):
    backend, allocator = make_backend(monkeypatch, runtime)
    error = error_type("first executable could not start")
    attempted_ports = []
    released_ports = []
    successor_infos = []
    release_port = local_backend.release_port

    def run(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        name = cmd[cmd.index("--name") + 1]
        attempted_ports.append((name, published_port(cmd)))
        if name == "offline-sandbox-first":
            raise error
        assert name == "offline-sandbox-successor"
        return SimpleNamespace(stdout="successor-container\n")

    def release_and_reassign(port):
        released_ports.append(port)
        release_port(port)
        if not successor_infos:
            # Interleave a real successful create after release but before the
            # failed create unwinds. A second release would free its new owner.
            successor_infos.append(backend.create("successor-thread", "successor"))

    monkeypatch.setattr(local_backend.subprocess, "run", run)
    monkeypatch.setattr(local_backend, "release_port", release_and_reassign)
    with pytest.raises(error_type) as raised:
        backend.create("first-thread", "first")

    assert raised.value is error
    assert attempted_ports == [
        ("offline-sandbox-first", BASE_PORT),
        ("offline-sandbox-successor", BASE_PORT),
    ]
    assert released_ports == [BASE_PORT]
    assert successor_infos[0].container_id == "successor-container"
    assert_port_reserved(allocator)


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_successful_create_keeps_its_port_reserved(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)

    def started(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        assert published_port(cmd) == BASE_PORT
        return SimpleNamespace(stdout="started-container\n")

    monkeypatch.setattr(local_backend.subprocess, "run", started)
    info = backend.create("thread", "sandbox")

    assert info.container_id == "started-container"
    assert info.sandbox_url == f"http://localhost:{BASE_PORT}"
    assert_port_reserved(allocator)


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_rejected_run_keeps_existing_error_and_port_release(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)

    def rejected(cmd, **kwargs):
        if cmd[:2] == [runtime, "inspect"]:
            name = cmd[-1]
            return SimpleNamespace(stdout="", stderr=f"Error: No such container: {name}", returncode=1)
        assert cmd[:2] == [runtime, "run"]
        raise subprocess.CalledProcessError(1, cmd, stderr="daemon rejected start")

    monkeypatch.setattr(local_backend.subprocess, "run", rejected)
    with pytest.raises(RuntimeError, match="Failed to start sandbox container: daemon rejected start"):
        backend.create("thread", "sandbox")

    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


def test_rejected_run_reconciles_its_own_created_leftover_before_retrying(monkeypatch):
    """A non-zero ``docker run`` can still have created the container.

    Docker creates the container before the start phase rejects a host-port
    bind, and ``--rm`` never removes a container that did not run. The failed
    attempt must keep its reservation until the name is proven vacant or its
    own leftover is removed, instead of leaking a Created container that the
    next attempt trips over as a name conflict.
    """
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Id": "created-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }
    removed = []
    run_ports = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            run_ports.append(published_port(cmd))
            if len(run_ports) == 1:
                # The daemon created this container before rejecting the bind.
                leftover["Config"]["Labels"] = run_labels(cmd)
                raise subprocess.CalledProcessError(1, cmd, stderr="failed to bind host port 127.0.0.1:38080/tcp: address already in use")
            return SimpleNamespace(stdout="started-container\n", stderr="", returncode=0)
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            removed.append(cmd[-1])
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", fake_run)
    info = backend.create("thread", "sandbox")

    assert removed == ["created-generation"]
    assert run_ports == [BASE_PORT, BASE_PORT + 1]
    assert info.sandbox_url == f"http://localhost:{BASE_PORT + 1}"
    # The failed port is free again; the started container keeps its own.
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT
    with pytest.raises(RuntimeError, match="No available port"):
        allocator.allocate(BASE_PORT + 1, max_range=1)


def test_repeated_name_conflicts_do_not_leak_port_reservations(monkeypatch):
    """Docker refusing the name proves this attempt created no container.

    Without freeing that attempt's reservation, every retry would strand one
    port until the global pool is exhausted.
    """
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    foreign = {
        "Id": "foreign-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {
            "Labels": {
                "deerflow.role": "sandbox",
                "deerflow.sandbox_id": "sandbox",
                "deerflow.network_mode": "open",
                "deerflow.start_token": "another-start",
            }
        },
        "NetworkSettings": {"Networks": {}},
    }
    attempted_ports = []

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([foreign]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            raise AssertionError("another start's container must not be removed")
        assert cmd[:2] == ["docker", "run"]
        attempted_ports.append(published_port(cmd))
        raise subprocess.CalledProcessError(1, cmd, stderr=f'Conflict. The container name "/{container_name}" is already in use by container "peer"')

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    monkeypatch.setattr(backend, "discover", lambda sandbox_id: None)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="already in use by container"):
            backend.create("thread", "sandbox")
        assert backend._unknown_cleanup_ports.get("sandbox", {}) == {}

    assert attempted_ports == [BASE_PORT] * 3
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


def test_name_conflict_adoption_releases_the_attempted_port(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    running = {
        "Id": "peer-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:10.000000000Z",
        "State": {"Running": True, "Status": "running"},
        "Config": {
            "Labels": {
                "deerflow.role": "sandbox",
                "deerflow.sandbox_id": "sandbox",
                "deerflow.network_mode": "open",
                "deerflow.start_token": "peer-start",
            }
        },
        "NetworkSettings": {"Networks": {}},
    }
    adopted = SimpleNamespace(requires_replacement=False)

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([running]), stderr="", returncode=0)
        assert cmd[:2] == ["docker", "run"]
        raise subprocess.CalledProcessError(1, cmd, stderr=f'Conflict. The container name "/{container_name}" is already in use by container "peer"')

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    monkeypatch.setattr(backend, "discover", lambda sandbox_id: adopted)
    info = backend.create("thread", "sandbox")

    assert info is adopted
    assert backend._unknown_cleanup_ports.get("sandbox", {}) == {}
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_uncertain_run_timeout_keeps_port_reserved(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)

    def timed_out(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        assert kwargs.get("timeout") == local_backend.LocalContainerBackend._START_TIMEOUT_SECONDS, kwargs
        raise subprocess.TimeoutExpired(cmd, timeout=1)

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    assert_port_reserved(allocator)


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_run_timeout_propagates_short_command_and_logs_redacted_details(monkeypatch, caplog, runtime):
    secret = "super-secret-api-key"
    host_path = "/host/private/skills"
    backend, allocator = make_backend(monkeypatch, runtime, environment={"API_KEY": secret})

    def timed_out(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        assert any(host_path in arg for arg in cmd)
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"], output="partial daemon stdout", stderr="partial daemon stderr")

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with caplog.at_level(logging.ERROR, logger=local_backend.logger.name):
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            backend.create("thread", "sandbox", extra_mounts=[(host_path, "/mnt/skills", True)])

    # The run worker persists and publishes str(exc), so the propagated
    # exception must not carry argv values a user may not see. Captured CLI
    # output is cleared as well so serializing the exception object is safe.
    message = str(caught.value)
    assert caught.value.cmd == [runtime, "run"]
    assert caught.value.output is None
    assert caught.value.stderr is None
    for exposed in (message, repr(caught.value)):
        assert secret not in exposed
        assert host_path not in exposed
    log_output = "\n".join(record.getMessage() for record in caplog.records)
    assert "API_KEY=<redacted>" in log_output
    assert host_path in log_output
    assert secret not in log_output
    assert_port_reserved(allocator)


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_timeout_registering_port_releases_after_confirmed_absent_teardown(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)

    def timed_out(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")
    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)

    # Restricted resource cleanup is unrelated to an open-mode port-only
    # reservation; confirmed absence is the release gate under test.
    monkeypatch.setattr(backend, "_cleanup_restricted_resources", lambda *args, **kwargs: None)
    backend.complete_absent_teardown("sandbox")

    assert "sandbox" not in backend._unknown_cleanup_ports
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_retry_after_timeout_reuses_port_once_runtime_confirms_absence(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)
    container_name = "offline-sandbox-sandbox"
    commands = []

    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")
    assert_port_reserved(allocator)

    def runtime_run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[:2] == [runtime, "inspect"]:
            return SimpleNamespace(stdout="[]", stderr=f"Error: No such container: {container_name}", returncode=1)
        assert cmd[:2] == [runtime, "run"]
        return SimpleNamespace(stdout="started-container\n", stderr="", returncode=0)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    info = backend.create("thread", "sandbox")

    assert info.container_id == "started-container"
    assert published_port(commands[-1]) == BASE_PORT
    assert_port_reserved(allocator)


def test_retry_removes_owned_created_container_before_starting(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    events = []
    leftover = {
        "Id": "leftover-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }

    def timed_out(cmd, **kwargs):
        # The container the timed-out run created carries the labels it was
        # given, including the per-start token recorded for reconciliation.
        leftover["Config"]["Labels"] = run_labels(cmd)
        events.append(("timeout", published_port(cmd)))
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")
    assert_port_reserved(allocator)

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            events.append(("remove", cmd[-1]))
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        assert cmd[:2] == ["docker", "run"]
        events.append(("run", published_port(cmd)))
        return SimpleNamespace(stdout="started-container\n", stderr="", returncode=0)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    info = backend.create("thread", "sandbox")

    assert info.container_id == "started-container"
    # Removal targets the inspected generation, not the reusable name.
    assert events == [("timeout", BASE_PORT), ("remove", "leftover-generation"), ("run", BASE_PORT)]
    assert_port_reserved(allocator)


def test_retry_keeps_a_created_container_it_cannot_prove_it_owns(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Id": "foreign-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }
    removed = []

    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            removed.append(cmd[-1])
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    backend._reconcile_uncertain_open_start("sandbox")

    # Not ours to remove; the foreign generation holding the name also proves
    # none of our uncertain attempts owns a container, so free the port.
    assert removed == []
    assert backend._unknown_cleanup_ports.get("sandbox", {}) == {}
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


@pytest.mark.parametrize(
    "labels",
    [{"deerflow.start_token": "another-start"}, {}],
    ids=["newer-generation", "no-start-token"],
)
def test_retry_never_removes_a_container_from_another_start(monkeypatch, caplog, labels):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    foreign = {
        "Id": "other-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:10.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {
            "Labels": {
                "deerflow.role": "sandbox",
                "deerflow.sandbox_id": "sandbox",
                "deerflow.network_mode": "open",
                **labels,
            }
        },
        "NetworkSettings": {"Networks": {}},
    }
    removed = []

    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([foreign]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            removed.append(cmd[-1])
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    with caplog.at_level(logging.WARNING, logger=local_backend.logger.name):
        backend._reconcile_uncertain_open_start("sandbox")

    # The same sandbox identity under the same name is not this start's
    # leftover; only the per-start label can prove provenance. The name cannot
    # belong to any of our uncertain attempts, so their reservations are freed.
    assert removed == []
    assert any("was not created by a recorded start" in record.getMessage() for record in caplog.records)
    assert backend._unknown_cleanup_ports.get("sandbox", {}) == {}
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


def test_retry_warns_when_it_retains_a_running_leftover(monkeypatch, caplog):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    running = {
        "Id": "running-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": True, "Status": "running"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }

    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([running]), stderr="", returncode=0)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    with caplog.at_level(logging.WARNING, logger=local_backend.logger.name):
        backend._reconcile_uncertain_open_start("sandbox")

    # The never-self-healing retention path must be visible to operators.
    assert any("cannot be proven to be a non-running leftover" in record.getMessage() for record in caplog.records)
    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)


def test_retry_keeps_port_when_uncertain_start_cannot_be_inspected(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")

    def timed_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def unreachable(cmd, **kwargs):
        raise OSError("daemon unreachable")

    monkeypatch.setattr(local_backend.subprocess, "run", unreachable)
    backend._reconcile_uncertain_open_start("sandbox")

    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)


@pytest.mark.parametrize("failure", ["timeout", "oserror"])
def test_retry_keeps_port_when_leftover_removal_is_uncertain(monkeypatch, failure):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Id": "leftover-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }

    def timed_out(cmd, **kwargs):
        leftover["Config"]["Labels"] = run_labels(cmd)
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")
    assert_port_reserved(allocator)

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout=15)
            raise OSError("cannot remove the leftover container")
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    backend._reconcile_uncertain_open_start("sandbox")

    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)


def test_retry_keeps_port_when_leftover_started_before_removal(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Id": "leftover-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }

    def timed_out(cmd, **kwargs):
        leftover["Config"]["Labels"] = run_labels(cmd)
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            assert cmd[-1] == "leftover-generation"
            # A container that started between inspection and removal refuses
            # the non-forced removal; recovery must not stop it.
            return SimpleNamespace(
                stdout="",
                stderr=f"Error response from daemon: You cannot remove a running container {cmd[-1]}. Stop the container before attempting removal or force remove",
                returncode=1,
            )
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    backend._reconcile_uncertain_open_start("sandbox")

    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)


def test_retry_keeps_port_when_name_was_reused_after_leftover_disappeared(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Id": "leftover-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }
    replacement = {
        "Id": "new-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:10.000000000Z",
        "State": {"Running": True, "Status": "running"},
        "Config": {"Labels": {"deerflow.start_token": "newer-start"}},
        "NetworkSettings": {"Networks": {}},
    }
    inspections = []

    def timed_out(cmd, **kwargs):
        leftover["Config"]["Labels"] = run_labels(cmd)
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            inspections.append(cmd)
            if len(inspections) == 1:
                return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
            return SimpleNamespace(stdout=json.dumps([replacement]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            return SimpleNamespace(stdout="", stderr="Error: No such container: leftover-generation", returncode=1)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    backend._reconcile_uncertain_open_start("sandbox")

    # The name now belongs to a newer generation; keep both reservations.
    assert len(inspections) == 2
    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)


def test_retry_releases_port_when_leftover_disappeared_and_name_is_vacant(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Id": "leftover-generation",
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }
    inspections = []

    def timed_out(cmd, **kwargs):
        leftover["Config"]["Labels"] = run_labels(cmd)
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            inspections.append(cmd)
            if len(inspections) == 1:
                return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
            return SimpleNamespace(stdout="[]", stderr=f"Error: No such container: {container_name}", returncode=1)
        if cmd[:2] == ["docker", "rm"]:
            return SimpleNamespace(stdout="", stderr="Error: No such container: leftover-generation", returncode=1)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    backend._reconcile_uncertain_open_start("sandbox")

    assert len(inspections) == 2
    assert "sandbox" not in backend._unknown_cleanup_ports
    assert allocator.allocate(BASE_PORT, max_range=1) == BASE_PORT


def test_retry_keeps_port_when_leftover_has_no_runtime_generation(monkeypatch):
    backend, allocator = make_backend(monkeypatch, "docker")
    container_name = "offline-sandbox-sandbox"
    leftover = {
        "Name": f"/{container_name}",
        "Created": "2026-12-03T00:00:00.000000000Z",
        "State": {"Running": False, "Status": "created"},
        "Config": {"Labels": {}},
        "NetworkSettings": {"Networks": {}},
    }
    removals = []

    def timed_out(cmd, **kwargs):
        leftover["Config"]["Labels"] = run_labels(cmd)
        raise subprocess.TimeoutExpired(cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(local_backend.subprocess, "run", timed_out)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.create("thread", "sandbox")

    def runtime_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(stdout=json.dumps([leftover]), stderr="", returncode=0)
        if cmd[:2] == ["docker", "rm"]:
            removals.append(cmd)
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(cmd)

    monkeypatch.setattr(local_backend.subprocess, "run", runtime_run)
    backend._reconcile_uncertain_open_start("sandbox")

    # Without an immutable ID there is no safe removal target.
    assert removals == []
    assert backend._unknown_cleanup_ports["sandbox"].keys() == {BASE_PORT}
    assert_port_reserved(allocator)


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_unknown_run_io_error_keeps_port_reserved(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)
    error = OSError(errno.EIO, "cannot confirm the run outcome")

    def failed_io(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        raise error

    monkeypatch.setattr(local_backend.subprocess, "run", failed_io)
    with pytest.raises(OSError) as raised:
        backend.create("thread", "sandbox")

    assert raised.value is error
    assert_port_reserved(allocator)


@pytest.mark.parametrize("runtime", ["docker", "container"])
def test_post_start_logging_failure_keeps_port_reserved(monkeypatch, runtime):
    backend, allocator = make_backend(monkeypatch, runtime)
    started = []

    def successful_run(cmd, **kwargs):
        assert cmd[:2] == [runtime, "run"]
        started.append(published_port(cmd))
        return SimpleNamespace(stdout="started-container\n")

    def failing_log(message, *args, **kwargs):
        if message.startswith("Started container "):
            raise PermissionError("log sink became unwritable")

    monkeypatch.setattr(local_backend.subprocess, "run", successful_run)
    monkeypatch.setattr(local_backend.logger, "info", failing_log)
    with pytest.raises(PermissionError, match="log sink became unwritable"):
        backend.create("thread", "sandbox")

    assert started == [BASE_PORT]
    assert_port_reserved(allocator)


@pytest.mark.parametrize("error_type", [FileNotFoundError, PermissionError])
def test_restricted_spawn_failure_keeps_port_when_proxy_cleanup_is_uncertain(monkeypatch, error_type):
    backend, allocator = make_backend(monkeypatch, restricted=True)
    events = []
    monkeypatch.setattr(backend, "_restricted_resources_status", lambda sandbox_id: "missing")
    monkeypatch.setattr(backend, "_create_internal_network", lambda *args: None)
    monkeypatch.setattr(backend, "_create_egress_network", lambda *args: None)

    def started_proxy(*args):
        args[-1].proxy_may_exist = True
        events.append("proxy started")

    monkeypatch.setattr(backend, "_start_network_proxy", started_proxy)

    def fail_spawn(cmd, **kwargs):
        assert cmd[:2] == ["docker", "run"]
        events.append("sandbox spawn failed")
        raise error_type("sandbox executable could not start")

    def uncertain_cleanup(sandbox_id, **kwargs):
        events.append("cleanup unconfirmed")
        raise error_type("cannot confirm whether proxy stopped")

    def uncertain_inspection(*args, **kwargs):
        raise error_type("cannot inspect proxy")

    monkeypatch.setattr(local_backend.subprocess, "run", fail_spawn)
    monkeypatch.setattr(backend, "_cleanup_restricted_resources", uncertain_cleanup)
    monkeypatch.setattr(backend, "_inspect_container_entries", uncertain_inspection)
    with pytest.raises(error_type):
        backend.create("thread", "sandbox")

    assert events == ["proxy started", "sandbox spawn failed", "cleanup unconfirmed"]
    assert_port_reserved(allocator)
